"""Releases and rollouts (SPEC §11.4, ARCHITECTURE §5).

Release storage is GitHub Releases (SPEC §18 Q3): CI publishes ``manifest.json`` +
``manifest.json.sig`` + the bundles as a GitHub Release, and the CC *pulls*: it lists the
repository's releases (every ``release_poll_minutes`` and on "Check now"), downloads each
new manifest and its signature, and keeps it only if the signature checks out against the
trusted release keys. CI holds no CC credentials. The boxes verify everything again
themselves: the CC is never what makes a release trustworthy.

Rollout: a release starts at stage ``none`` and is promoted lab → beta → stable. A box
follows the stage of its config's update channel (lab boxes see lab, beta and stable
releases; beta boxes beta and stable; the rest stable only), unless pinned. The desired
release is the newest one the box may have, and only if it is newer than what the box runs
(boxes never downgrade: database migrations only go forward).
"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api.db import Database, utcnow
from cc_api.db.tables import Box, BoxConfigRow, Release
from cc_api.provisioning import ProvisioningError
from cc_api.settings import Settings
from remote_deploy_shared import signing
from remote_deploy_shared.device import CheckinResponse, UpdateReport, UpdateWindow
from remote_deploy_shared.release import (
    MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    ReleaseManifest,
    is_release_version,
    newer,
    release_key,
)

log = logging.getLogger("cc_api.releases")

STAGES = ("none", "lab", "beta", "stable")
# Which stages each update channel follows (UpdatePolicy.channel).
CHANNEL_STAGES = {
    "lab": {"lab", "beta", "stable"},
    "beta": {"beta", "stable"},
    "stable": {"stable"},
}
SIGNATURE_NAME = MANIFEST_NAME + signing.SIGNATURE_SUFFIX
MAX_LISTING_BYTES = 4 << 20


class ReleaseImportError(Exception):
    pass


def trusted_keys(settings: Settings) -> list[str]:
    return [*signing.RELEASE_PUBLIC_KEYS, *settings.release_public_keys]


# ── importing ────────────────────────────────────────────────────────────────


async def _get(http: httpx.AsyncClient, url: str, limit: int, headers=None) -> bytes:
    if urlsplit(url).scheme not in ("http", "https"):
        raise ReleaseImportError(f"Not an http(s) URL: {url[:200]}")
    try:
        async with http.stream("GET", url, headers=headers) as r:
            if r.status_code != 200:
                raise ReleaseImportError(f"HTTP {r.status_code} from {url}")
            data = b""
            async for chunk in r.aiter_bytes():
                data += chunk
                if len(data) > limit:
                    raise ReleaseImportError(f"Too large: {url}")
            return data
    except httpx.HTTPError as e:
        raise ReleaseImportError(f"Can't fetch {url}: {type(e).__name__}") from e


async def fetch_verified(
    http: httpx.AsyncClient, manifest_url: str, signature_url: str, keys: list[str]
) -> tuple[ReleaseManifest, str]:
    """The manifest and the id of the key that signed it, or ReleaseImportError."""
    raw = await _get(http, manifest_url, MAX_MANIFEST_BYTES)
    sig = await _get(http, signature_url, signing.MAX_SIGNATURE_FILE)
    try:
        key = signing.verify(raw, sig, keys)
    except signing.SignatureError as e:
        raise ReleaseImportError(f"Signature check failed: {e}") from e
    try:
        manifest = ReleaseManifest.model_validate_json(raw)
    except ValueError as e:
        raise ReleaseImportError(f"Not a valid release manifest: {e}") from e
    return manifest, key


async def import_release(
    session: AsyncSession,
    http: httpx.AsyncClient,
    settings: Settings,
    manifest_url: str,
    signature_url: str | None = None,
    *,
    source: str = "url",
    tag: str | None = None,
    prerelease: bool = False,
    published_at: datetime | None = None,
) -> Release:
    """Fetch, verify and store one release (not committed). An existing version is
    returned as it is."""
    signature_url = signature_url or manifest_url + signing.SIGNATURE_SUFFIX
    manifest, key = await fetch_verified(http, manifest_url, signature_url, trusted_keys(settings))
    if tag is not None and manifest.release != tag:
        raise ReleaseImportError(f"Tag {tag} holds release {manifest.release}")
    existing = await session.scalar(select(Release).where(Release.version == manifest.release))
    if existing is not None:
        return existing
    rel = Release(
        version=manifest.release,
        manifest=manifest.model_dump(mode="json"),
        manifest_url=manifest_url,
        signature_url=signature_url,
        key_id=key,
        notes=manifest.notes,
        source=source,
        prerelease=prerelease,
        published_at=published_at,
    )
    session.add(rel)
    await session.flush()
    log.info("imported release %s (key %s) from %s", rel.version, key, manifest_url)
    return rel


async def import_from_github(
    session: AsyncSession, http: httpx.AsyncClient, settings: Settings
) -> dict[str, list]:
    """Import every new release of ``settings.release_repo`` that carries a signed
    manifest. Commits. Returns what was imported and what was skipped (and why)."""
    repo = settings.release_repo.strip()
    if not repo:
        raise ReleaseImportError("No release repository configured (CC_RELEASE_REPO).")
    headers = {"Accept": "application/vnd.github+json"}
    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"
    url = f"{settings.github_api_url.rstrip('/')}/repos/{repo}/releases?per_page=30"
    try:
        listing = json.loads(await _get(http, url, MAX_LISTING_BYTES, headers))
    except ValueError as e:
        raise ReleaseImportError(f"GitHub's answer isn't JSON: {e}") from e
    if not isinstance(listing, list):
        raise ReleaseImportError("GitHub's answer isn't a list of releases.")
    known = set(await session.scalars(select(Release.version)))
    imported: list[str] = []
    skipped: list[dict[str, str]] = []
    for item in listing:
        if not isinstance(item, dict) or item.get("draft"):
            continue
        tag = str(item.get("tag_name") or "")
        version = tag.removeprefix("v")
        if not is_release_version(version):
            skipped.append({"tag": tag[:60], "reason": "tag isn't a release version (v1.2.3)"})
            continue
        if version in known:
            continue
        assets = {
            a.get("name"): a.get("browser_download_url")
            for a in item.get("assets") or []
            if isinstance(a, dict)
        }
        if not assets.get(MANIFEST_NAME) or not assets.get(SIGNATURE_NAME):
            skipped.append({"tag": tag, "reason": "no manifest.json + manifest.json.sig"})
            continue
        try:
            async with session.begin_nested():
                await import_release(
                    session,
                    http,
                    settings,
                    str(assets[MANIFEST_NAME]),
                    str(assets[SIGNATURE_NAME]),
                    source="github",
                    tag=version,
                    prerelease=bool(item.get("prerelease")),
                    published_at=_parse_time(item.get("published_at")),
                )
        except ReleaseImportError as e:
            skipped.append({"tag": tag, "reason": str(e)[:300]})
            continue
        imported.append(version)
    await session.commit()
    return {"imported": imported, "skipped": skipped}


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


async def poll_loop(db: Database, http: httpx.AsyncClient, settings: Settings) -> None:
    """Import new releases every ``release_poll_minutes`` (when a repository is set)."""
    if not settings.release_repo.strip():
        return
    while True:
        try:
            async with db.session() as s:
                result = await import_from_github(s, http, settings)
            if result["imported"]:
                log.info("new releases: %s", ", ".join(result["imported"]))
        except ReleaseImportError as e:
            log.warning("release check failed: %s", e)
        except Exception:
            log.exception("release check failed")
        await asyncio.sleep(max(settings.release_poll_minutes, 1) * 60)


# ── rollout ──────────────────────────────────────────────────────────────────


def box_channel(row: BoxConfigRow | None) -> str:
    updates = (row.spec if row else {}).get("updates") or {}
    channel = updates.get("channel")
    return channel if channel in CHANNEL_STAGES else "stable"


def box_window(row: BoxConfigRow | None) -> UpdateWindow:
    raw = (row.spec if row else {}).get("updates", {}).get("window")
    try:
        return UpdateWindow.model_validate(raw or {})
    except ValueError:
        return UpdateWindow()


async def target_release(
    session: AsyncSession, box: Box, row: BoxConfigRow | None
) -> Release | None:
    """The release this box should run: its pin, or the newest release rolled out to its
    channel. Withdrawn releases never count."""
    if box.update_pin:
        rel = await session.scalar(select(Release).where(Release.version == box.update_pin))
        return rel if rel is not None and not rel.withdrawn else None
    stages = CHANNEL_STAGES[box_channel(row)]
    candidates = list(
        await session.scalars(
            select(Release).where(Release.withdrawn.is_(False), Release.stage.in_(stages))
        )
    )
    return max(candidates, key=lambda r: release_key(r.version), default=None)


async def checkin_answer(session: AsyncSession, box: Box) -> CheckinResponse:
    """The update part of a check-in reply (support keys are added by the caller)."""
    row = await session.get(BoxConfigRow, box.id)
    target = await target_release(session, box, row)
    supersede_failure(box, target.version if target else None)
    current = (box.versions or {}).get("release")
    if target is None or not newer(target.version, current):
        box.update_now = False  # nothing to do (anymore)
        return CheckinResponse()
    return CheckinResponse(
        desired_release=target.version,
        manifest_url=target.manifest_url,
        signature_url=target.signature_url,
        window=box_window(row),
        update_now=box.update_now,
    )


def record_report(box: Box, report: UpdateReport | None) -> str | None:
    """Store the box's latest update attempt. Returns a box-event kind when it's news."""
    if report is None:
        return None
    new = report.model_dump(mode="json")
    old = box.update_report or {}
    box.update_report = new
    if (old.get("release"), old.get("state"), old.get("at")) == (
        new["release"],
        new["state"],
        new["at"],
    ):
        return None
    return {"ok": "update_ok", "failed": "update_failed", "rolled_back": "update_rolled_back"}.get(
        report.state.value
    )


def failed_update(box: Box) -> dict[str, Any] | None:
    """The latest update attempt, if it failed, the box still isn't on that release and the
    CC still wants it there (not ``superseded``). Fleet alert, "failing" on Releases."""
    rep = box.update_report or {}
    if rep.get("state") not in ("failed", "rolled_back") or rep.get("superseded"):
        return None
    if (box.versions or {}).get("release") == rep.get("release"):
        return None
    return rep


def supersede_failure(box: Box, target: str | None) -> None:
    """A failed attempt stops counting once the box's target is another release (it was
    withdrawn, the box was pinned elsewhere, or a newer one was rolled out)."""
    if (rep := failed_update(box)) is not None and rep.get("release") != target:
        box.update_report = {**rep, "superseded": True}


async def refresh_failures(session: AsyncSession, boxes: list[Box] | None = None) -> None:
    """``supersede_failure`` now, after an operator changed what boxes should run, instead
    of at each box's next check-in."""
    if boxes is None:
        boxes = list(await session.scalars(select(Box).where(Box.status != "revoked")))
    for box in boxes:
        if failed_update(box) is not None:
            target = await target_release(session, box, await session.get(BoxConfigRow, box.id))
            supersede_failure(box, target.version if target else None)


def release_json(rel: Release, on: int = 0, failing: int = 0) -> dict[str, Any]:
    components = {
        name: sorted({a.get("version", "") for a in platforms.values()})
        for name, platforms in (rel.manifest.get("components") or {}).items()
    }
    return {
        "version": rel.version,
        "stage": rel.stage,
        "withdrawn": rel.withdrawn,
        "prerelease": rel.prerelease,
        "notes": rel.notes,
        "source": rel.source,
        "key_id": rel.key_id,
        "manifest_url": rel.manifest_url,
        "components": components,
        "platforms": sorted(
            {p for plats in (rel.manifest.get("components") or {}).values() for p in plats}
        ),
        "published_at": rel.published_at.isoformat() if rel.published_at else None,
        "imported_at": rel.imported_at.isoformat(),
        "staged_at": rel.staged_at.isoformat() if rel.staged_at else None,
        "boxes_on": on,
        "boxes_failing": failing,
    }


async def get_release(session: AsyncSession, version: str) -> Release:
    rel = await session.scalar(select(Release).where(Release.version == version))
    if rel is None:
        raise ProvisioningError(404, "no_release", f"No release {version[:48]}.")
    return rel


def set_stage(rel: Release, stage: str) -> None:
    if stage not in STAGES:
        raise ProvisioningError(400, "bad_stage", f"Stage must be one of {', '.join(STAGES)}.")
    if rel.withdrawn and stage != "none":
        raise ProvisioningError(400, "withdrawn", "Restore the release before rolling it out.")
    rel.stage = stage
    rel.staged_at = utcnow()
