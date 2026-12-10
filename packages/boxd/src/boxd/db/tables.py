"""box.db tables (ARCHITECTURE §3.4). Tables arrive with the milestone that needs them.

Every change here needs a matching Alembic migration in ``db/migrations/versions``;
``tests/test_service.py::test_migrations_match_tables`` fails if they drift apart.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class App(Base):
    """Anything calling the box API. One API key per app; the key identifies the app."""

    __tablename__ = "apps"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    preset: Mapped[str] = mapped_column(String(50), default="other")
    key_prefix: Mapped[str] = mapped_column(String(20))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    recording: Mapped[bool] = mapped_column(default=True)
    retention_days: Mapped[int | None] = mapped_column(default=None)  # None = forever
    disabled: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Alias(Base):
    """Stable model name apps use (``assistant``) → the actual model."""

    __tablename__ = "aliases"

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    category: Mapped[str] = mapped_column(String(20), default="chat")
    model: Mapped[str] = mapped_column(String(200))


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value_json: Mapped[Any] = mapped_column(JSON)


class User(Base):
    """Web UI login. Roles: admin (whole control panel), user (Open Chat + API docs)."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(10), default="user")
    must_change_password: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UISession(Base):
    """A login session. ``id`` is the SHA-256 of the cookie token (the token is not stored)."""

    __tablename__ = "ui_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[int]  # unix seconds (SQLite has no reliable tz-aware datetime compare)


class SyncState(Base):
    """Command Center sync bookkeeping: config ETag, applied defaults, flags, last errors."""

    __tablename__ = "sync_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value_json: Mapped[Any] = mapped_column(JSON)


class Group(Base):
    """A set of users (Settings → Groups, SPEC §13.2). ``builtin``: "Power users"."""

    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    description: Mapped[str] = mapped_column(String(500), default="")
    builtin: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GroupMember(Base):
    __tablename__ = "group_members"

    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class Assistant(Base):
    """A ready-made chatbot: served by boxd as its own model (SPEC §13.2)."""

    __tablename__ = "assistants"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)  # the model name
    name: Mapped[str] = mapped_column(String(100))
    base_model: Mapped[str] = mapped_column(String(200))
    instructions: Mapped[str] = mapped_column(String(20_000), default="")
    welcome: Mapped[str] = mapped_column(String(1000), default="")
    starters: Mapped[list[str]] = mapped_column(JSON, default=list)
    # temperature / top_p / max_tokens, only those set (assistants.items.ModelSettings)
    model_settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AssistantGroup(Base):
    __tablename__ = "assistant_groups"

    assistant_id: Mapped[int] = mapped_column(
        ForeignKey("assistants.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )


class Form(Base):
    """A fill-in workflow: fields + a prompt template, run on our own page (SPEC §13.2)."""

    __tablename__ = "forms"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(String(500), default="")
    base_model: Mapped[str] = mapped_column(String(200))
    instructions: Mapped[str] = mapped_column(String(20_000), default="")
    fields: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    template: Mapped[str] = mapped_column(String(20_000))
    # temperature / top_p / max_tokens, only those set (assistants.items.ModelSettings)
    model_settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FormGroup(Base):
    __tablename__ = "form_groups"

    form_id: Mapped[int] = mapped_column(
        ForeignKey("forms.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )


class UsageDaily(Base):
    """Calls per day, assistant or form, and person (0 = an app). SPEC §13.2 usage."""

    __tablename__ = "usage_daily"
    __table_args__ = (Index("ix_usage_daily_kind_item", "kind", "item_id"),)

    day: Mapped[str] = mapped_column(String(10), primary_key=True)  # YYYY-MM-DD, local time
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)  # assistant | form
    item_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(primary_key=True)
    calls: Mapped[int] = mapped_column(default=0)
    errors: Mapped[int] = mapped_column(default=0)
