# ruff: noqa: INP001
"""Preserve move history and revoke sessions after password changes."""

import sqlalchemy as sa

from sqlalchemy.dialects import postgresql

from alembic import op

revision = '0002_reschedule_security'
down_revision = '0001_initial_schema'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('auth_version', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('bookings', sa.Column('google_instance_id', sa.String(1024), nullable=True))
    op.add_column('bookings', sa.Column('calendar_sync_ok', sa.Boolean(), nullable=True))
    op.add_column(
        'bookings',
        sa.Column('reschedule_history', postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )


def downgrade() -> None:
    op.drop_column('bookings', 'reschedule_history')
    op.drop_column('bookings', 'calendar_sync_ok')
    op.drop_column('bookings', 'google_instance_id')
    op.drop_column('users', 'auth_version')
