"""sessions, calls, feedback

Revision ID: t0001
Revises:
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "t0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sessions",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("app_id", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(200), nullable=True),
        sa.Column("agent_label", sa.String(100), nullable=True),
        sa.Column("end_user", sa.String(254), nullable=True),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=False),
        sa.Column("preview", sa.String(300), nullable=False),
        sa.Column("started_at", sa.Double(), nullable=False),
        sa.Column("last_at", sa.Double(), nullable=False),
        sa.Column("call_count", sa.Integer(), nullable=False),
        sa.Column("background", sa.Boolean(), nullable=False),
        sa.Column("rating", sa.Integer(), nullable=True),
    )
    op.create_index("ix_sessions_app_model_last", "sessions", ["app_id", "model", "last_at"])
    op.create_index("ix_sessions_app_external", "sessions", ["app_id", "external_id"])
    op.create_table(
        "calls",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(32),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
        sa.Column("parent_id", sa.String(36), nullable=True),
        sa.Column("app_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("alias", sa.String(200), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("started_at", sa.Double(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("error", sa.String(1000), nullable=True),
        sa.Column("h_full", sa.String(64), nullable=True, index=True),
        sa.Column("request_zst", sa.LargeBinary(), nullable=False),
        sa.Column("response_zst", sa.LargeBinary(), nullable=True),
    )
    op.create_index("ix_calls_app_model_started", "calls", ["app_id", "model", "started_at"])
    op.create_table(
        "feedback",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(32),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "call_id",
            sa.String(36),
            sa.ForeignKey("calls.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
        sa.Column("rating", sa.Integer(), nullable=True),
        sa.Column("correction_json", sa.JSON(), nullable=True),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("created_at", sa.Double(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("feedback")
    op.drop_table("calls")
    op.drop_table("sessions")
