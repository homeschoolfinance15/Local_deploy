"""releases + per-box update pin, "update now" and latest update report (milestone 7)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "releases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(length=48), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("manifest_url", sa.String(length=2048), nullable=False),
        sa.Column("signature_url", sa.String(length=2048), nullable=False),
        sa.Column("key_id", sa.String(length=16), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("prerelease", sa.Boolean(), nullable=False),
        sa.Column("stage", sa.String(length=10), nullable=False),
        sa.Column("withdrawn", sa.Boolean(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("staged_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("version"),
    )
    op.add_column("boxes", sa.Column("update_pin", sa.String(length=48), nullable=True))
    op.add_column(
        "boxes",
        sa.Column("update_now", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("boxes", sa.Column("update_report", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("boxes") as batch:  # SQLite can't DROP COLUMN in place
        batch.drop_column("update_report")
        batch.drop_column("update_now")
        batch.drop_column("update_pin")
    op.drop_table("releases")
