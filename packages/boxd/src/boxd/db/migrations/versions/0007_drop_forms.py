"""remove forms (decided 2026-12-09: not worth the complexity)

Drops the form tables and their usage counts. The built-in "Forms" app stays, so traces of
past form runs keep their label in Training data.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("form_groups")
    op.drop_table("forms")
    op.execute("DELETE FROM usage_daily WHERE kind = 'form'")


def downgrade() -> None:
    """Empty tables (the forms themselves are gone)."""
    op.create_table(
        "forms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("base_model", sa.String(200), nullable=False),
        sa.Column("instructions", sa.String(20_000), nullable=False),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("fields", sa.JSON(), nullable=False),
        sa.Column("template", sa.String(20_000), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("model_settings", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.create_table(
        "form_groups",
        sa.Column(
            "form_id",
            sa.Integer(),
            sa.ForeignKey("forms.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "group_id",
            sa.Integer(),
            sa.ForeignKey("groups.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
