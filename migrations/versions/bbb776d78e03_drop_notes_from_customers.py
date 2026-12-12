"""drop notes from customers

Revision ID: bbb776d78e03
Revises: 8c4caabd6038
Create Date: 2026-12-11 19:09:33.699857

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'bbb776d78e03'
down_revision: str | Sequence[str] | None = '8c4caabd6038'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_column("customers", "notes")


def downgrade() -> None:
    """Downgrade schema."""
    pass
