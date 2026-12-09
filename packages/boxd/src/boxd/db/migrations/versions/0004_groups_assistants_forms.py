"""groups (+ Power users with every existing user), assistants, forms (SPEC §13.2)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-09
"""

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

POWER_USERS = "Power users"
POWER_USERS_DESCRIPTION = "The full Chat: Workspace, tools, code interpreter, the plain model."


def _link(name: str, left: str, left_table: str) -> None:
    op.create_table(
        name,
        sa.Column(
            left,
            sa.Integer(),
            sa.ForeignKey(f"{left_table}.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "group_id",
            sa.Integer(),
            sa.ForeignKey("groups.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )


def upgrade() -> None:
    groups = op.create_table(
        "groups",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False, unique=True),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("builtin", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "group_members",
        sa.Column(
            "group_id",
            sa.Integer(),
            sa.ForeignKey("groups.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        ),
    )
    for table, extra in (
        ("assistants", [
            sa.Column("welcome", sa.String(1000), nullable=False),
            sa.Column("starters", sa.JSON(), nullable=False),
        ]),
        ("forms", [
            sa.Column("description", sa.String(500), nullable=False),
            sa.Column("fields", sa.JSON(), nullable=False),
            sa.Column("template", sa.String(20_000), nullable=False),
        ]),
    ):  # fmt: skip
        op.create_table(
            table,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("slug", sa.String(64), nullable=False, unique=True),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("base_model", sa.String(200), nullable=False),
            sa.Column("instructions", sa.String(20_000), nullable=False),
            *extra,
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _link("assistant_groups", "assistant_id", "assistants")
    _link("form_groups", "form_id", "forms")

    # Power users keep the full Chat they had before milestone 8: every existing user joins.
    op.bulk_insert(
        groups,
        [{
            "id": 1, "name": POWER_USERS, "description": POWER_USERS_DESCRIPTION,
            "builtin": True, "created_at": datetime.now(UTC),
        }],
    )  # fmt: skip
    op.execute("INSERT INTO group_members (group_id, user_id) SELECT 1, id FROM users")


def downgrade() -> None:
    for table in ("form_groups", "assistant_groups", "forms", "assistants", "group_members"):
        op.drop_table(table)
    op.drop_table("groups")
