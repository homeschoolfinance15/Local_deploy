"""Device API (``/device/*``, ARCHITECTURE §5): the only endpoints boxes call.

Auth: ``Authorization: Bearer <device token>`` (except enroll). Every request carries
``X-Protocol-Version``; unsupported versions get 426. Errors are
``{"detail": {"code", "message"}}``.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api import catalog as cc_catalog
from cc_api import fleet, provisioning, releases
from cc_api.db import utcnow
from cc_api.db.tables import Box, BoxConfigRow, Client
from cc_api.deps import client_ip, db_session
from cc_api.tailscale import RemoteAccessError
from remote_deploy_shared.device import (
    BOX_VERSION_HEADER,
    MAX_VERSION_LEN,
    METRICS_HEADER,
    PROTOCOL_HEADER,
    PROTOCOL_VERSION,
    BoxConfig,
    CheckinRequest,
    CheckinResponse,
    DeviceConfig,
    EnrollRequest,
    EnrollResponse,
    Heartbeat,
    HeartbeatAck,
    InstallProgress,
    RemoteAccessResponse,
)
from remote_deploy_shared.ratelimit import RateLimiter

MIN_PROTOCOL = 1


def error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


def check_protocol(request: Request) -> None:
    raw = request.headers.get(PROTOCOL_HEADER, "")
    if not raw.isdigit() or not MIN_PROTOCOL <= int(raw) <= PROTOCOL_VERSION:
        raise error(
            426,
            "protocol_unsupported",
            f"Protocol version {raw or 'missing'} not supported "
            f"(this Command Center speaks {MIN_PROTOCOL}-{PROTOCOL_VERSION}).",
        )


router = APIRouter(prefix="/device", dependencies=[Depends(check_protocol)])
# Claim codes: single-use + expiring + this brake on guessing (SPEC §15). Per IP.
enroll_failures = RateLimiter(limit=10, window=15 * 60)
# Successful USB-key enrollments per IP: a leaked key can't flood the Unassigned list.
usb_enrollments = RateLimiter(limit=10, window=3600)
# Tailscale keys are single-use; a box retrying every check-in shouldn't mint one each time.
remote_access_mints = RateLimiter(limit=1, window=10 * 60)


async def device_box(request: Request, session: AsyncSession = Depends(db_session)) -> Box:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    box = await provisioning.box_for_token(session, token) if token else None
    if box is None:
        raise error(401, "unknown_device", "Unknown or revoked device token.")
    return box


@router.post("/enroll")
async def enroll(
    body: EnrollRequest, request: Request, session: AsyncSession = Depends(db_session)
) -> EnrollResponse:
    ip = client_ip(request)
    # Slots are reserved before any await; a failure keeps its slot, anything else refunds.
    if not enroll_failures.attempt(ip):
        raise error(429, "rate_limited", "Too many failed attempts. Try again in 15 minutes.")
    usb = bool(body.enrollment_key)
    if usb and not usb_enrollments.attempt(ip):
        enroll_failures.refund(ip)
        raise error(429, "rate_limited", "Too many new machines from this network. Try later.")
    state = request.app.state
    try:
        catalog = await cc_catalog.published(session)
        resp = await provisioning.enroll(session, body, catalog, state.remote_access)
        await session.commit()
    except provisioning.ProvisioningError as e:
        if e.status not in (401, 404):
            enroll_failures.refund(ip)
        if usb:
            usb_enrollments.refund(ip)
        raise error(e.status, e.code, e.message) from None
    except BaseException:
        enroll_failures.refund(ip)
        if usb:
            usb_enrollments.refund(ip)
        raise
    enroll_failures.refund(ip)
    return resp


@router.get("/box-config")
async def box_config(
    box: Box = Depends(device_box), session: AsyncSession = Depends(db_session)
) -> BoxConfig:
    """The full install config (with secrets until Ready) for box-manager. A machine from
    the generic USB polls this until the operator assigns it (409 until then)."""
    box.last_seen_at = utcnow()
    row = await session.get(BoxConfigRow, box.id)
    client = await session.get(Client, box.client_id) if box.client_id else None
    if row is None or client is None or not box.name:
        await session.commit()
        raise error(409, "not_assigned", "Not assigned to a client yet.")
    cfg = provisioning.build_box_config(box, row, client, await provisioning.support_keys(session))
    await session.commit()
    return cfg


@router.post("/remote-access")
async def remote_access(
    request: Request, box: Box = Depends(device_box), session: AsyncSession = Depends(db_session)
) -> RemoteAccessResponse:
    """A fresh one-time Tailscale key, for a box whose remote access isn't set up yet
    (box-manager retries in the background, SPEC §6.3)."""
    box.last_seen_at = utcnow()
    await session.commit()
    if not box.name or box.status == "unassigned":
        return RemoteAccessResponse(error="Assign the machine to a client first.")
    key = str(box.id)
    if not remote_access_mints.attempt(key):  # reserved before the await; kept on success
        return RemoteAccessResponse(error="A key was issued recently; try again later.")
    try:
        join = await request.app.state.remote_access.mint_join(box.name)
    except RemoteAccessError as e:
        remote_access_mints.refund(key)
        return RemoteAccessResponse(error=str(e))
    except BaseException:
        remote_access_mints.refund(key)
        raise
    provisioning.add_event(session, box, "remote_access", "Issued a Tailscale key")
    await session.commit()
    return RemoteAccessResponse(tailscale=join)


@router.post("/progress")
async def progress(
    body: InstallProgress,
    box: Box = Depends(device_box),
    session: AsyncSession = Depends(db_session),
) -> dict:
    box.last_seen_at = utcnow()
    await provisioning.record_progress(session, box, body)
    await session.commit()
    return {"ok": True}


async def _device_config(session: AsyncSession, request: Request, box: Box) -> DeviceConfig:
    row = await session.get(BoxConfigRow, box.id)
    client = await session.get(Client, box.client_id) if box.client_id else None
    version = await cc_catalog.version(session)
    return provisioning.device_config(box, row, client, version)


@router.get("/config")
async def config(
    request: Request,
    response: Response,
    box: Box = Depends(device_box),
    session: AsyncSession = Depends(db_session),
):
    """Desired runtime config (ETag). Also the always-on presence signal: last seen,
    boxd version, and whether the client shares health info."""
    box.last_seen_at = utcnow()
    if version := request.headers.get(BOX_VERSION_HEADER):
        box.versions = {**box.versions, "boxd": version[:MAX_VERSION_LEN]}
    metrics = request.headers.get(METRICS_HEADER)
    if metrics in ("on", "off"):
        box.metrics_enabled = metrics == "on"
    cfg = await _device_config(session, request, box)
    await session.commit()
    etag = provisioning.config_etag(cfg)
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return cfg


@router.get("/catalog")
async def catalog(
    request: Request,
    response: Response,
    box: Box = Depends(device_box),
    session: AsyncSession = Depends(db_session),
):
    """The published model catalog. The ETag is its version, which boxes also see in
    their config's ``catalog_version``. Fetching it is how the CC learns a box has it."""
    published = await cc_catalog.published(session)
    box.versions = {**box.versions, "catalog": published.version}
    box.last_seen_at = utcnow()
    await session.commit()
    etag = '"' + published.version + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return published


@router.post("/heartbeat")
async def heartbeat(
    body: Heartbeat,
    request: Request,
    box: Box = Depends(device_box),
    session: AsyncSession = Depends(db_session),
) -> HeartbeatAck:
    if not await fleet.ingest_heartbeat(session, box, body):
        await session.rollback()
        raise error(
            429,
            "too_frequent",
            f"At most one heartbeat every {fleet.MIN_HEARTBEAT_INTERVAL.seconds} seconds.",
        )
    cfg = await _device_config(session, request, box)
    await session.commit()
    return HeartbeatAck(
        config_etag=provisioning.config_etag(cfg), heartbeat_interval_s=cfg.heartbeat_interval_s
    )


@router.post("/checkin")
async def checkin(
    body: CheckinRequest,
    box: Box = Depends(device_box),
    session: AsyncSession = Depends(db_session),
) -> CheckinResponse:
    """Update check-in (box-manager, always on): versions + the latest update attempt in;
    the release the box should run (SPEC §11.4) and the operator's SSH keys out."""
    box.last_seen_at = utcnow()
    box.versions = {**box.versions, **body.versions.model_dump(exclude_none=True)}
    if kind := releases.record_report(box, body.update):
        rep = body.update
        assert rep is not None
        provisioning.add_event(session, box, kind, f"{rep.release}: {rep.message}"[:2000])
    answer = await releases.checkin_answer(session, box)
    await session.commit()
    # Operator keys only go to machines the operator has verified and assigned (M18).
    keys = [] if box.status == "unassigned" else await provisioning.support_keys(session)
    return answer.model_copy(update={"support_keys": keys})
