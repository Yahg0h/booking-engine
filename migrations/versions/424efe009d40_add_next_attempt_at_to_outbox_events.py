"""add_next_attempt_at_to_outbox_events

Revision ID: 424efe009d40
Revises: ffc89e0f0b9e
Create Date: 2026-12-29 17:52:01.530969

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '424efe009d40'
down_revision: str | Sequence[str] | None = 'ffc89e0f0b9e'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "outbox_events",
        sa.Column(
            "next_attempt_at",
            sa.TIMESTAMP(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
    )

    # Backfill existing rows so original scheduling timestamps are preserved
    op.execute("UPDATE outbox_events SET next_attempt_at = created_at")

    # Create new composite index BEFORE dropping the old one so sweeper queries never run unindexed
    op.create_index(
        "idx_outbox_status_next_attempt",
        "outbox_events",
        ["status", "next_attempt_at"],
    )
    op.drop_index("idx_outbox_status_created", table_name="outbox_events")

def downgrade() -> None:
    """Downgrade schema."""
    op.create_index("idx_outbox_status_created", "outbox_events", ["status", "created_at"])
    op.drop_index("idx_outbox_status_next_attempt", table_name="outbox_events")
    op.drop_column("outbox_events", "next_attempt_at")
