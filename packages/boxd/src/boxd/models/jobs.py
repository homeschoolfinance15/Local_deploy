"""Model install jobs (ARCHITECTURE §3.6): downloads, and GGUF uploads being handed to the
engine. In memory only: an interrupted download simply resumes in Ollama when the install is
retried; an interrupted upload has to be sent again. box-ui polls ``/api/ui/jobs``.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from boxd.db import Database
from boxd.db.tables import Alias
from boxd.engines.base import Engine, EngineError, PullProgress, normalize_model_name
from boxd.models.aliases import DefaultNotLoaded, ModelNotAllowed, set_default
from remote_deploy_shared import CATEGORY_ALIASES, CATEGORY_CAPABILITY, Category

log = logging.getLogger("boxd.models")

JobStatus = Literal["running", "done", "failed", "cancelled"]
KEEP_FINISHED_SECONDS = 3600
MAX_FINISHED = 50


@dataclass
class Job:
    ref: str
    category: Category | None  # known for catalog installs; else detected after download
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    kind: Literal["install", "upload"] = "install"
    status: JobStatus = "running"
    phase: str = "starting"
    completed: int = 0
    total: int = 0
    error: str | None = None
    # Set when this install also became the default for its category (first model of it).
    became_default: str | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    _layers: dict[str, tuple[int, int]] = field(default_factory=dict, repr=False)

    @property
    def progress(self) -> float | None:
        """0..1 over all layers seen so far, None before sizes are known."""
        return self.completed / self.total if self.total else None

    def as_json(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "ref": self.ref,
            "category": self.category,
            "status": self.status,
            "phase": self.phase,
            "completed": self.completed,
            "total": self.total,
            "progress": self.progress,
            "error": self.error,
            "became_default": self.became_default,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class JobManager:
    def __init__(self, db: Database, engine: Engine):
        self.db = db
        self.engine = engine
        # Called when an install created a category's first alias (e.g. ``assistant``):
        # Chat lists aliases, so the Open WebUI sync should run now (set by the app).
        self.on_new_alias: Callable[[], None] | None = None
        self._jobs: dict[str, Job] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        # Two installs finishing together must not both create a category's first alias.
        self._default_lock = asyncio.Lock()
        # One GGUF upload at a time, from receiving the file until the engine has it.
        self.upload_busy = False

    def list(self) -> list[Job]:
        self._prune()
        return sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def running_for(self, ref: str) -> Job | None:
        name = normalize_model_name(ref)
        return next(
            (
                j
                for j in self._jobs.values()
                if j.status == "running" and normalize_model_name(j.ref) == name
            ),
            None,
        )

    def start_install(self, ref: str, category: Category | None = None) -> Job:
        """Start downloading ``ref``. Installing something already downloading returns the
        existing job."""
        if existing := self.running_for(ref):
            return existing
        job = Job(ref=ref, category=category)
        self._start(job, self.engine.pull(ref))
        return job

    def start_import(self, name: str, path: Path, digest: str) -> Job:
        """Install an uploaded GGUF file (``upload_busy`` must be set; it's cleared and the
        file deleted when the job ends)."""
        job = Job(ref=name, category=None, kind="upload")

        async def cleanup() -> None:
            await asyncio.to_thread(path.unlink, missing_ok=True)
            self.upload_busy = False

        self._start(job, self.engine.create_from_file(name, path, digest), cleanup)
        return job

    def _start(
        self,
        job: Job,
        events: AsyncIterator[PullProgress],
        cleanup: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._jobs[job.id] = job
        self._tasks[job.id] = asyncio.create_task(
            self._run(job, events, cleanup), name=f"{job.kind} {job.ref}"
        )

    async def cancel(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        if task is None:
            return False
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        return True

    async def aclose(self) -> None:
        """Cancel running jobs and wait for them (before the DB is disposed)."""
        for task in list(self._tasks.values()):
            task.cancel()
        for task in list(self._tasks.values()):
            with suppress(asyncio.CancelledError):
                await task

    async def _run(
        self,
        job: Job,
        events: AsyncIterator[PullProgress],
        cleanup: Callable[[], Awaitable[None]] | None,
    ) -> None:
        try:
            async for p in events:
                job.phase = p.status
                if p.digest and p.total:
                    job._layers[p.digest] = (p.completed, p.total)
                    job.completed = sum(c for c, _ in job._layers.values())
                    job.total = sum(t for _, t in job._layers.values())
            job.phase = "finishing"
            job.completed = job.total  # Ollama doesn't always report a small layer's last bytes
            await self._after_install(job)
            job.status = "done"
            job.phase = "installed"
            log.info("installed model %s", job.ref)
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.phase = "cancelled"
            raise
        except EngineError as e:
            job.status = "failed"
            job.error = e.message
            log.warning("installing %s failed: %s", job.ref, e.message)
        except Exception as e:  # a bug must still end the job visibly
            job.status = "failed"
            job.error = f"Internal error: {e}"
            log.exception("installing %s failed", job.ref)
        finally:
            if cleanup is not None:
                try:
                    await cleanup()
                except Exception:
                    log.exception("cleaning up after %s failed", job.ref)
            job.finished_at = time.time()
            self._tasks.pop(job.id, None)

    async def _after_install(self, job: Job) -> None:
        """Work out the category; the first model of a category becomes its default."""
        caps = await self.engine.capabilities(job.ref)
        if job.category is None:
            job.category = (
                Category.embed if CATEGORY_CAPABILITY[Category.embed] in caps else Category.chat
            )
        if CATEGORY_CAPABILITY[job.category] not in caps:
            return
        alias = CATEGORY_ALIASES[job.category]
        async with self._default_lock, self.db.session() as session:
            if await session.get(Alias, alias) is not None:
                return
            try:
                await set_default(session, self.engine, alias, job.ref, job.category.value)
            except DefaultNotLoaded:
                pass  # saved; boxd keeps retrying to load defaults
            except ModelNotAllowed:
                return
        job.became_default = alias
        if self.on_new_alias is not None:
            self.on_new_alias()

    def _prune(self) -> None:
        now = time.time()
        finished = sorted(
            (j for j in self._jobs.values() if j.finished_at is not None),
            key=lambda j: j.finished_at or 0,
            reverse=True,
        )
        for i, job in enumerate(finished):
            if i >= MAX_FINISHED or now - (job.finished_at or now) > KEEP_FINISHED_SECONDS:
                del self._jobs[job.id]
