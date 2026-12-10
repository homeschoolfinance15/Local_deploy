"""model settings per assistant and form (SPEC §13.2)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("assistants", "forms"):
        op.add_column(
            table, sa.Column("model_settings", sa.JSON(), nullable=False, server_default="{}")
        )


def downgrade() -> None:
    for table in ("assistants", "forms"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("model_settings")
