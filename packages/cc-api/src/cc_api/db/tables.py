"""Command Center tables (ARCHITECTURE §5). Every change here needs a matching Alembic
migration in ``db/migrations/versions``; ``tests/test_cc_service.py`` fails on drift."""

from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import JSON, BigInteger, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from cc_api.db import UTCDateTime, utcnow

# SQLite only auto-increments INTEGER PRIMARY KEY.
BigIntPK = BigInteger().with_variant(Integer, "sqlite")


class Base(DeclarativeBase):
    type_annotation_map: ClassVar = {
        datetime: UTCDateTime,
        dict[str, Any]: JSON,
        list[Any]: JSON,
    }


class Operator(Base):
    """A person running the CC. One role for now: every operator can do everything."""

    __tablename__ = "operators"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(100), default="")
    password_hash: Mapped[str] = mapped_column(String(200))
    must_change_password: Mapped[bool] = mapped_column(default=True)
    totp_secret: Mapped[str | None] = mapped_column(String(64), default=None)
    totp_enabled: Mapped[bool] = mapped_column(default=False)
    totp_last_step: Mapped[int] = mapped_column(BigInteger, default=0)  # replay guard
    disabled: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(default=None)


class OperatorSession(Base):
    """``id`` is the SHA-256 of the cookie token (the token itself is not stored)."""

    __tablename__ = "operator_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    operator_id: Mapped[int] = mapped_column(
        ForeignKey("operators.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[datetime]


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    slug: Mapped[str] = mapped_column(String(63), unique=True)
    contact_name: Mapped[str] = mapped_column(String(200), default="")
    contact_email: Mapped[str] = mapped_column(String(254), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    # Feature flags for all of this client's boxes; a box's own flags override them.
    flags: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Box(Base):
    """A machine: configured in the wizard (pending) or enrolled from the generic USB
    (unassigned), then installing → ready. ``name`` is the mDNS / Tailscale hostname."""

    __tablename__ = "boxes"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[str] = mapped_column(String(36), unique=True)
    client_id: Mapped[int | None] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT"), index=True
    )
    name: Mapped[str | None] = mapped_column(String(63), unique=True)
    machine_type: Mapped[str] = mapped_column(String(20))
    # pending | installing | ready | failed | unassigned | revoked (see fleet.py)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    install_result: Mapped[str | None] = mapped_column(String(30), default=None)
    install_steps: Mapped[list[Any]] = mapped_column(default=list)
    device_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    hardware: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    hostname: Mapped[str] = mapped_column(String(253), default="")
    versions: Mapped[dict[str, Any]] = mapped_column(default=dict)
    metrics_enabled: Mapped[bool | None] = mapped_column(default=None)  # None = not known yet
    last_seen_at: Mapped[datetime | None] = mapped_column(default=None)  # any device call
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(default=None)
    latest_heartbeat: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    notes: Mapped[str] = mapped_column(Text, default="")
    # Unassigned (generic USB) machines only: the code on the machine's screen that the
    # operator must type to assign it. Cleared on assignment.
    assign_code: Mapped[str | None] = mapped_column(String(16), default=None)
    # Updates (SPEC §11.4): a release this box stays on / goes to regardless of rollout
    # stages; "Update now" (ignore the update window until the box is on its target); the
    # box's latest update attempt (UpdateReport as JSON).
    update_pin: Mapped[str | None] = mapped_column(String(48), default=None)
    update_now: Mapped[bool] = mapped_column(default=False)
    update_report: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    enrolled_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)


class BoxConfigRow(Base):
    """What the operator configured for a box. ``spec`` holds no secrets; ``secrets``
    (temp admin password, Wi-Fi password) is wiped when the box reports Ready."""

    __tablename__ = "box_configs"

    box_id: Mapped[int] = mapped_column(
        ForeignKey("boxes.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(default=1)
    spec: Mapped[dict[str, Any]]
    secrets: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class ClaimCode(Base):
    """Single-use, expiring code that links a freshly installed machine to its box."""

    __tablename__ = "claim_codes"

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    box_id: Mapped[int] = mapped_column(ForeignKey("boxes.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None] = mapped_column(default=None)


class HeartbeatRow(Base):
    """Heartbeat time series (retention: ``heartbeat_retention_days``)."""

    __tablename__ = "heartbeats"
    __table_args__ = (Index("ix_heartbeats_box_received", "box_id", "received_at"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True)
    box_id: Mapped[int] = mapped_column(ForeignKey("boxes.id", ondelete="CASCADE"))
    received_at: Mapped[datetime] = mapped_column(index=True)
    data: Mapped[dict[str, Any]]


class BoxEvent(Base):
    """Box timeline: created, enrolled, ready, config changed, revoked…"""

    __tablename__ = "box_events"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True)
    box_id: Mapped[int] = mapped_column(ForeignKey("boxes.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(default=utcnow)
    kind: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text, default="")
    operator_id: Mapped[int | None] = mapped_column(
        ForeignKey("operators.id", ondelete="SET NULL"), default=None
    )


class Release(Base):
    """A signed release imported from release storage (GitHub Releases). ``stage`` is how
    far it is rolled out: none → lab → beta → stable (the box config's update channel says
    which stage a box follows). Withdrawn releases are never offered again."""

    __tablename__ = "releases"

    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[str] = mapped_column(String(48), unique=True)
    manifest: Mapped[dict[str, Any]]
    manifest_url: Mapped[str] = mapped_column(String(2048))
    signature_url: Mapped[str] = mapped_column(String(2048))
    key_id: Mapped[str] = mapped_column(String(16))  # the release key that signed it
    notes: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(20), default="github")  # github | url
    prerelease: Mapped[bool] = mapped_column(default=False)
    stage: Mapped[str] = mapped_column(String(10), default="none")
    withdrawn: Mapped[bool] = mapped_column(default=False)
    published_at: Mapped[datetime | None] = mapped_column(default=None)
    imported_at: Mapped[datetime] = mapped_column(default=utcnow)
    staged_at: Mapped[datetime | None] = mapped_column(default=None)


class CCSetting(Base):
    """CC-wide settings (USB enrollment key hash, …)."""

    __tablename__ = "cc_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)


class CatalogEntryRow(Base):
    """One model in the operator's catalog (SPEC §14.1). ``entry`` is a
    ``remote_deploy_shared.catalog.CatalogEntry``; only published entries reach boxes and
    the New box wizard."""

    __tablename__ = "catalog_entries"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True)
    ref: Mapped[str] = mapped_column(String(200), unique=True)  # normalized (with a tag)
    entry: Mapped[dict[str, Any]]
    published: Mapped[bool] = mapped_column(default=False)
    position: Mapped[int] = mapped_column(default=0)  # order on the page and for boxes
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
