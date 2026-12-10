"""assistants with documents: the Open WebUI knowledge collections each one uses (SPEC §13.2)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "assistant_knowledge",
        sa.Column(
            "assistant_id",
            sa.Integer(),
            sa.ForeignKey("assistants.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("collection", sa.String(100), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("assistant_knowledge")
