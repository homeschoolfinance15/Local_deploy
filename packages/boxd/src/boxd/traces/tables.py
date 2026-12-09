"""traces.db tables (ARCHITECTURE §3.4): recorded calls, grouped into sessions, plus feedback.

A separate database from box.db so the hot write path (every gateway call) never contends
with the control panel, and so traces can be backed up or wiped on their own. Times are unix
seconds (floats). ``app_id`` refers to box.db's apps table (no cross-database foreign key).

Every change here needs a matching migration in ``db/traces_migrations/versions``.
"""

from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, LargeBinary, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class TracesBase(DeclarativeBase):
    pass


class TraceSession(TracesBase):
    """One agent task or conversation: the calls an app made for it."""

    __tablename__ = "sessions"
    __table_args__ = (
        Index("ix_sessions_app_model_last", "app_id", "model", "last_at"),
        Index("ix_sessions_app_external", "app_id", "external_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    app_id: Mapped[int]
    external_id: Mapped[str | None] = mapped_column(String(200))  # X-Session-Id, chat id…
    agent_label: Mapped[str | None] = mapped_column(String(100))  # X-Box-Agent
    end_user: Mapped[str | None] = mapped_column(String(254))  # e.g. Open WebUI user email
    model: Mapped[str] = mapped_column(String(200))  # actual model of the first call
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    preview: Mapped[str] = mapped_column(String(300), default="")  # first user message
    started_at: Mapped[float]
    last_at: Mapped[float]
    call_count: Mapped[int] = mapped_column(default=0)
    # True while every call in it is a background task (Open WebUI titles, tags…).
    background: Mapped[bool] = mapped_column(default=False)
    rating: Mapped[int | None]  # +1 good, -1 bad


class Call(TracesBase):
    """One request through the gateway. Request and response are stored zstd-compressed JSON;
    streamed responses are reassembled into the non-streaming shape."""

    __tablename__ = "calls"
    __table_args__ = (Index("ix_calls_app_model_started", "app_id", "model", "started_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # = X-Box-Call-Id
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )  # None for embedding calls
    # The earlier call this one continues (its conversation is a prefix of this one's).
    parent_id: Mapped[str | None] = mapped_column(String(36))
    app_id: Mapped[int]
    kind: Mapped[str] = mapped_column(String(20))  # chat | background | completion | embedding
    alias: Mapped[str] = mapped_column(String(200))  # what the app asked for
    model: Mapped[str] = mapped_column(String(200))  # what answered
    started_at: Mapped[float]
    latency_ms: Mapped[int]
    prompt_tokens: Mapped[int | None]
    completion_tokens: Mapped[int | None]
    status: Mapped[str] = mapped_column(String(10))  # ok | error | aborted
    error: Mapped[str | None] = mapped_column(String(1000))
    h_full: Mapped[str | None] = mapped_column(String(64), index=True)  # see capture.py
    request_zst: Mapped[bytes] = mapped_column(LargeBinary)
    response_zst: Mapped[bytes | None] = mapped_column(LargeBinary)


class Feedback(TracesBase):
    """A rating and/or corrected answer, from the Training data page or the feedback API."""

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    call_id: Mapped[str | None] = mapped_column(
        ForeignKey("calls.id", ondelete="CASCADE"), index=True
    )
    rating: Mapped[int | None]
    correction_json: Mapped[Any | None] = mapped_column(JSON)  # replacement assistant message
    source: Mapped[str] = mapped_column(String(10))  # ui | api
    created_at: Mapped[float]
