"""add_active_slot_rescheduled_from_and_outbox

Revision ID: ffc89e0f0b9e
Revises: 0bdca53c1f65
Create Date: 2026-12-28 14:13:03.346182

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = 'ffc89e0f0b9e'
down_revision: str | Sequence[str] | None = '0bdca53c1f65'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # Add generated STORED column active_slot and self-referencing rescheduled_from_id
    op.add_column(
        "appointments",
        sa.Column(
            "active_slot",
            sa.DateTime(),
            sa.Computed(
                "CASE WHEN status IN ('SCHEDULED', 'COMPLETED') THEN start_at ELSE NULL END",
                persisted=True,
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "appointments",
        sa.Column(
            "rescheduled_from_id",
            mysql.BIGINT(unsigned=True),
            nullable=True,
        ),
    )

    # Add UNIQUE constraint on (professional_id, active_slot) and FK on rescheduled_from_id
    op.create_unique_constraint(
        "uq_prof_active_slot",
        "appointments",
        ["professional_id", "active_slot"],
    )
    op.create_foreign_key(
        "fk_appointments_rescheduled_from",
        "appointments",
        "appointments",
        ["rescheduled_from_id"],
        ["id"],
        onupdate="CASCADE",
        ondelete="RESTRICT",
    )

    # Create outbox_events table with composite indexes for sweeper queries
    op.create_table(
        "outbox_events",
        sa.Column("id", mysql.BIGINT(unsigned=True), autoincrement=True, nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("aggregate_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column(
            "status",
            sa.Enum("PENDING", "PROCESSING", "PROCESSED", "FAILED", name="outbox_status_enum"),
            server_default="PENDING",
            nullable=False,
        ),
        sa.Column("retry_count", mysql.INTEGER(unsigned=True), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(),
            server_default=sa.text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.TIMESTAMP(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        mysql_engine="InnoDB",
    )
    op.create_index("idx_outbox_status_created", "outbox_events", ["status", "created_at"])
    op.create_index("idx_outbox_status_updated", "outbox_events", ["status", "updated_at"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("idx_outbox_status_updated", table_name="outbox_events")
    op.drop_index("idx_outbox_status_created", table_name="outbox_events")
    op.drop_table("outbox_events")

    op.drop_constraint("fk_appointments_rescheduled_from", "appointments", type_="foreignkey")
    op.drop_constraint("uq_prof_active_slot", "appointments", type_="unique")
    op.drop_column("appointments", "rescheduled_from_id")
    op.drop_column("appointments", "active_slot")
