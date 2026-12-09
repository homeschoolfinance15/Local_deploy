"""boxes.assign_code: verification code for assigning generic-USB machines

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("boxes", sa.Column("assign_code", sa.String(length=16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("boxes") as batch:  # SQLite can't DROP COLUMN in place
        batch.drop_column("assign_code")
