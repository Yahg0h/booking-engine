"""add waitlist settings to organization_settings

Revision ID: 711333721fba
Revises: bbb776d78e03
Create Date: 2026-12-14 10:31:57.196809

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '711333721fba'
down_revision: str | Sequence[str] | None = 'bbb776d78e03'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "organization_settings",
        sa.Column("waitlist_max_attempts", sa.Integer(), server_default=sa.text("3"), nullable=False)
    )
    op.add_column(
        "organization_settings",
        sa.Column("waitlist_offer_minutes", sa.Integer(), server_default=sa.text("13"), nullable=False)
    )
    op.add_column(
        "organization_settings",
        sa.Column("waitlist_cooldown_minutes", sa.Integer(), server_default=sa.text("2"), nullable=False)
    )


def downgrade() -> None:
    """Downgrade schema."""
    pass
