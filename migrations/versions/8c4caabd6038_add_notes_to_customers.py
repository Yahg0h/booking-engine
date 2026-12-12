"""add notes to customers

Revision ID: 8c4caabd6038
Revises: 3781fed77168
Create Date: 2026-12-11 18:41:51.828190

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '8c4caabd6038'
down_revision: str | Sequence[str] | None = '3781fed77168'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "customers",
        sa.Column("notes", sa.String(500), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    pass
