"""Models page backend: catalog + fit, installed models, install jobs, GGUF upload,
defaults, remove, memory bar (SPEC §8.3-8.4, ARCHITECTURE §3.6). Admin only."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from boxd.assistants.assistants import models_in_use
from boxd.engines.base import Engine, EngineError, normalize_model_name
from boxd.models.aliases import (
    DefaultNotLoaded,
    ModelNotAllowed,
    get_policy,
    list_aliases,
    set_default,
)
from boxd.models.jobs import JobManager
from boxd.models.upload import UploadError, disk_needed, receive
from boxd.system.hardware import refresh_disk, system_memory
from boxd.ui.deps import db_session, require_admin
from remote_deploy_shared import (
    CATEGORY_ALIASES,
    CATEGORY_CAPABILITY,
    Catalog,
    Category,
    Fit,
    HardwareProfile,
    fit,
    is_valid_model_ref,
)
from remote_deploy_shared.catalog import model_memory_budget

router = APIRouter(dependencies=[Depends(require_admin)])


def _engine(request: Request) -> Engine:
    return request.app.state.engine


def _jobs(request: Request) -> JobManager:
    return request.app.state.jobs


def _catalog(request: Request) -> Catalog:
    return request.app.state.catalog


def _hardware(request: Request) -> HardwareProfile:
    """The profile detected at startup, with current free disk space."""
    request.app.state.hardware = refresh_disk(
        request.app.state.hardware, request.app.state.settings.data_dir
    )
    return request.app.state.hardware


async def _category_of(engine: Engine, model: str) -> Category:
    try:
        caps = await engine.capabilities(model)
    except EngineError:
        return Category.chat
    return Category.embed if CATEGORY_CAPABILITY[Category.embed] in caps else Category.chat


@router.get("/models")
async def models_overview(request: Request, session: AsyncSession = Depends(db_session)) -> dict:
    engine, catalog, hw = _engine(request), _catalog(request), _hardware(request)
    aliases = await list_aliases(session)
    default_for: dict[str, list[str]] = {}
    for a in aliases:
        default_for.setdefault(normalize_model_name(a.model), []).append(a.name)

    engine_status: dict = {"ok": True, "error": None}
    installed, running = [], []
    try:
        installed = await engine.list_installed()
        running = await engine.running()
    except EngineError as e:
        engine_status = {"ok": False, "error": e.message}
    running_size = {normalize_model_name(r.name): r.size_bytes for r in running}
    installed_names = {normalize_model_name(m.name) for m in installed}

    installed_out = []
    for m in installed:
        name = normalize_model_name(m.name)
        entry = catalog.entry(m.name)
        installed_out.append(
            {
                "name": m.name,
                "size_bytes": m.size_bytes,
                "category": entry.category if entry else await _category_of(engine, m.name),
                "verified": entry is not None,
                "display_name": entry.name if entry else m.name,
                "running": name in running_size,
                "default_for": default_for.get(name, []),
            }
        )

    catalog_out = []
    for entry in catalog.entries:
        is_installed = normalize_model_name(entry.ref) in installed_names
        result = fit(entry, hw, installed=is_installed)
        catalog_out.append(
            entry.model_dump(mode="json")
            | {"fit": result.fit, "fit_reason": result.reason, "installed": is_installed}
        )

    alias_model = {a.name: a.model for a in aliases}
    defaults = []
    for category, alias in CATEGORY_ALIASES.items():
        suggested = catalog.suggested_default(category, hw)
        defaults.append(
            {
                "category": category,
                "alias": alias,
                "model": alias_model.get(alias),
                "suggested": suggested.ref if suggested else None,
            }
        )

    return {
        "engine": engine_status,
        "policy": await get_policy(session),
        "hardware": hw.model_dump(mode="json")
        | {"model_memory_bytes": hw.model_memory_bytes, "dedicated_gpu": hw.dedicated_gpu_memory},
        "defaults": defaults,
        "installed": installed_out,
        "catalog": catalog_out,
        "catalog_version": catalog.version,
        "memory": _memory_bar(hw, running, default_for),
    }


def _memory_bar(hw: HardwareProfile, running, default_for: dict[str, list[str]]) -> dict:
    """What is in model memory now. On shared-memory boxes "other" is everything else the
    system uses (OS, boxd, Open WebUI); a dedicated GPU only holds models."""
    models = [
        {
            "name": r.name,
            "bytes": r.vram_bytes if hw.dedicated_gpu_memory else r.size_bytes,
            "default_for": default_for.get(normalize_model_name(r.name), []),
        }
        for r in running
    ]
    in_models = sum(m["bytes"] for m in models)
    other = 0
    if not hw.dedicated_gpu_memory:
        total, available = system_memory()
        other = max(total - available - in_models, 0)
    return {
        "kind": "gpu"
        if hw.dedicated_gpu_memory
        else ("unified" if hw.unified_memory else "system"),
        "total_bytes": hw.model_memory_bytes,
        "budget_bytes": model_memory_budget(hw),
        "models": models,
        "other_bytes": other,
    }


class InstallBody(BaseModel):
    ref: str
    force: bool = False  # install even if the catalog says it won't fit in memory


@router.post("/models/install", status_code=202)
async def install_model(body: InstallBody, request: Request) -> dict:
    ref = body.ref.strip()
    if ref.startswith("https://"):  # pasted from the browser: https://hf.co/user/repo
        ref = ref.removeprefix("https://")
    if not is_valid_model_ref(ref):
        raise HTTPException(
            400,
            "Enter an Ollama model name like 'qwen2.5:7b' or a Hugging Face GGUF repo like "
            "'hf.co/user/repo:Q4_K_M'.",
        )
    entry = _catalog(request).entry(ref)
    if entry is not None:
        result = fit(entry, _hardware(request))
        if result.fit == Fit.wont_fit and (not body.force or "disk" in result.reason):
            raise HTTPException(400, result.reason)
    job = _jobs(request).start_install(ref, entry.category if entry else None)
    return job.as_json()


def _check_upload_name(request: Request, name: str) -> str:
    name = name.strip().lower()
    if (
        not is_valid_model_ref(name)
        or name.startswith(("hf.co/", "huggingface.co/"))
        or name.endswith(":")
    ):
        raise HTTPException(
            400, "Name it with letters, digits, '.', '-' or '_', e.g. 'acme-assistant:v1'."
        )
    if _catalog(request).entry(name) is not None:
        raise HTTPException(400, f"'{name}' is a catalog model's name. Choose another name.")
    if _jobs(request).running_for(name):
        raise HTTPException(409, f"'{name}' is being installed right now.")
    return name


@router.put("/models/upload", status_code=202)
async def upload_model(request: Request, name: str = Query(max_length=200)) -> dict:
    """The raw GGUF file as the body (``Content-Length`` required). Starts an install job."""
    name = _check_upload_name(request, name)
    length = request.headers.get("content-length", "")
    if not length.isdigit() or int(length) == 0:
        raise HTTPException(411, "Send the file with its size (Content-Length).")
    size = int(length)
    engine, jobs = _engine(request), _jobs(request)
    try:
        installed = {normalize_model_name(m.name) for m in await engine.list_installed()}
    except EngineError as e:
        raise HTTPException(503, e.message) from None
    if normalize_model_name(name) in installed:
        raise HTTPException(409, f"A model named '{name}' is already installed.")
    free = _hardware(request).disk_free_bytes
    if free < disk_needed(size):
        raise HTTPException(
            507,
            f"Not enough disk space: importing a {size / 1e9:.1f} GB file needs "
            f"{disk_needed(size) / 1e9:.1f} GB free ({free / 1e9:.1f} GB free now).",
        )
    if jobs.upload_busy:
        raise HTTPException(409, "Another model file is being uploaded. Try again after it.")
    jobs.upload_busy = True
    try:
        path, digest = await receive(request.stream(), request.app.state.settings.data_dir, size)
    except BaseException as e:
        jobs.upload_busy = False
        if isinstance(e, UploadError):
            raise HTTPException(e.status, e.message) from None
        if isinstance(e, ClientDisconnect):
            raise HTTPException(400, "The upload was interrupted.") from None
        raise
    return jobs.start_import(name, path, digest).as_json()


@router.get("/jobs")
async def list_jobs(request: Request) -> list[dict]:
    return [j.as_json() for j in _jobs(request).list()]


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, request: Request) -> dict:
    job = _jobs(request).get(job_id)
    if job is None:
        raise HTTPException(404, "No such job.")
    return job.as_json()


@router.delete("/jobs/{job_id}")
async def cancel_job(job_id: str, request: Request) -> dict:
    jobs = _jobs(request)
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "No such job.")
    await jobs.cancel(job_id)
    return job.as_json()


class DefaultBody(BaseModel):
    category: Category
    model: str


@router.post("/models/default")
async def set_category_default(
    body: DefaultBody, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    engine = _engine(request)
    try:
        caps = await engine.capabilities(body.model)
    except EngineError as e:
        if e.status == 404:
            raise HTTPException(400, f"Model '{body.model}' is not installed.") from None
        raise HTTPException(503, e.message) from None
    if CATEGORY_CAPABILITY[body.category] not in caps:
        kind = "an embedding" if body.category == Category.embed else "a chat"
        raise HTTPException(400, f"'{body.model}' is not {kind} model.")
    alias = CATEGORY_ALIASES[body.category]
    try:
        await set_default(session, engine, alias, body.model, body.category.value)
    except ModelNotAllowed as e:
        raise HTTPException(400, e.reason) from None
    except DefaultNotLoaded as e:
        return {
            "alias": alias,
            "model": body.model,
            "loaded": False,
            "warning": f"Saved, but it could not be loaded yet ({e.error.message}). "
            "The box keeps trying.",
        }
    except EngineError as e:
        raise HTTPException(503, e.message) from None
    return {"alias": alias, "model": body.model, "loaded": True, "warning": None}


@router.delete("/models/{name:path}")
async def remove_model(
    name: str, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    engine = _engine(request)
    wanted = normalize_model_name(name)
    used_by = [
        a.name for a in await list_aliases(session) if normalize_model_name(a.model) == wanted
    ]
    if used_by:
        raise HTTPException(
            409,
            f"'{name}' is the default model for {', '.join(used_by)}. "
            "Choose another default first.",
        )
    built_on = (await models_in_use(session)).get(wanted)
    if built_on:
        raise HTTPException(
            409,
            f"'{name}' is the base model of {', '.join(built_on)}. Change those first.",
        )
    if _jobs(request).running_for(name):
        raise HTTPException(409, f"'{name}' is still downloading. Cancel the download first.")
    try:
        await engine.unload(name)
    except EngineError:
        pass  # not loaded, or the engine will refuse the delete below anyway
    try:
        await engine.delete(name)
    except EngineError as e:
        status = 404 if e.status == 404 else 503
        raise HTTPException(status, e.message) from None
    return {"removed": name}
