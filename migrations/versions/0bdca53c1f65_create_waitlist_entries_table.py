"""create waitlist_entries table

Revision ID: 0bdca53c1f65
Revises: 711333721fba
Create Date: 2026-12-14 12:53:57.999716

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = '0bdca53c1f65'
down_revision: str | Sequence[str] | None = '711333721fba'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "waitlist_entries",
        sa.Column('id', mysql.BIGINT(unsigned=True), autoincrement=True, nullable=False),
        sa.Column('org_id', mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column('professional_id', mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column('start_at', sa.DateTime(), nullable=False),
        sa.Column('customer_id', mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column(
            'status',
            sa.Enum('IN_QUEUE', 'OFFERED', 'CONFIRMED', 'CLOSED', 'CANCELLED', name='waitlist_status_enum'),
            server_default='IN_QUEUE',
            nullable=False,
        ),
        sa.Column('joined_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=True),
        sa.Column('viewed_at', sa.DateTime(), nullable=True),
        sa.Column('attempts', mysql.TINYINT(unsigned=True), server_default=sa.text('0'), nullable=False),
        sa.Column('unseen_expirations', mysql.TINYINT(unsigned=True), server_default=sa.text('0'), nullable=False),
        sa.Column('next_offer_at', sa.DateTime(), nullable=True),
        sa.Column('notified_at', sa.DateTime(), nullable=True),
        sa.Column(
            'exit_reason',
            sa.Enum(
                'CONFIRMED',
                'SLOT_BOOKED',
                'SCHEDULE_CANCELLED',
                'REMOVED_BY_ORGANIZATION',
                'MAX_ATTEMPTS_REACHED',
                'MAX_UNVIEWED_REACHED',
                name='waitlist_exit_reason_enum',
            ),
            nullable=True,
        ),
        sa.Column(
            'active_customer_guard',
            mysql.TINYINT(unsigned=True),
            sa.Computed("IF(status IN ('IN_QUEUE', 'OFFERED'), 1, NULL)", persisted=False),
            nullable=True,
        ),
        sa.Column('created_at', sa.TIMESTAMP(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column(
            'updated_at',
            sa.TIMESTAMP(),
            server_default=sa.text('CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.ForeignKeyConstraint(
            ['org_id'], ['organizations.id'],
            name='fk_waitlist_entries_org',
            onupdate='CASCADE',
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['professional_id'], ['professionals.id'],
            name='fk_waitlist_entries_professional',
            onupdate='CASCADE',
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['customer_id'], ['customers.id'],
            name='fk_waitlist_entries_customer',
            onupdate='CASCADE',
            ondelete='RESTRICT',
        ),
        sa.UniqueConstraint(
            'org_id', 'professional_id', 'start_at', 'customer_id', 'active_customer_guard',
            name='uq_waitlist_active_customer_slot',
        ),
        mysql_engine='InnoDB',
    )

    # Indexes for queue, dashboard, and expiration worker lookups
    op.create_index('idx_waitlist_org_status', 'waitlist_entries', ['org_id', 'status'])
    op.create_index('idx_waitlist_slot_queue', 'waitlist_entries', ['org_id', 'professional_id', 'start_at', 'status', 'joined_at'])
    op.create_index('idx_waitlist_status_expires', 'waitlist_entries', ['status', 'expires_at'])
    op.create_index('idx_waitlist_org_notified', 'waitlist_entries', ['org_id', 'status', 'notified_at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("waitlist_entries")
