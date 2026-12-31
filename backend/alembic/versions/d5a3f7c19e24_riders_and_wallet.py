"""freelance riders: riders, their wallet ledger and withdrawal requests

Revision ID: d5a3f7c19e24
Revises: c4d9e2b7a315
Create Date: 2026-12-31 05:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd5a3f7c19e24'
down_revision: Union[str, Sequence[str], None] = 'c4d9e2b7a315'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Three new tables, nothing existing is touched."""
    op.create_table(
        'riders',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('phone', sa.String(), nullable=False),
        sa.Column('upi_id', sa.String(), nullable=False),
        sa.Column('hashed_password', sa.String(), nullable=False),
        sa.Column('status', sa.String(), server_default='pending', nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('approved_at', sa.DateTime(), nullable=True),
        sa.Column('last_login_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_riders_id'), 'riders', ['id'], unique=False)
    op.create_index(op.f('ix_riders_phone'), 'riders', ['phone'], unique=True)

    op.create_table(
        'rider_withdrawals',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('rider_id', sa.Integer(), nullable=False),
        sa.Column('amount', sa.Float(), nullable=False),
        sa.Column('upi_id', sa.String(), nullable=False),
        sa.Column('status', sa.String(), server_default='requested', nullable=False),
        sa.Column('requested_at', sa.DateTime(), nullable=True),
        sa.Column('paid_at', sa.DateTime(), nullable=True),
        sa.Column('reference', sa.String(), nullable=True),
        sa.Column('note', sa.String(), nullable=True),
        sa.ForeignKeyConstraint(['rider_id'], ['riders.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_rider_withdrawals_id'), 'rider_withdrawals', ['id'], unique=False)
    op.create_index(op.f('ix_rider_withdrawals_rider_id'), 'rider_withdrawals', ['rider_id'], unique=False)
    # At most one open request per rider; the database refuses a second one even if two taps arrive together.
    op.create_index(
        'uq_rider_one_open_withdrawal', 'rider_withdrawals', ['rider_id'], unique=True,
        sqlite_where=sa.text("status = 'requested'"), postgresql_where=sa.text("status = 'requested'"),
    )

    op.create_table(
        'rider_wallet_entries',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('rider_id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(), nullable=False),
        sa.Column('amount', sa.Float(), nullable=False),
        sa.Column('job_id', sa.Integer(), nullable=True),
        sa.Column('shop_id', sa.Integer(), nullable=True),
        sa.Column('withdrawal_id', sa.Integer(), nullable=True),
        sa.Column('note', sa.String(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['job_id'], ['jobs.id']),
        sa.ForeignKeyConstraint(['rider_id'], ['riders.id']),
        sa.ForeignKeyConstraint(['shop_id'], ['shops.id']),
        sa.ForeignKeyConstraint(['withdrawal_id'], ['rider_withdrawals.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('job_id', 'kind', name='uq_rider_wallet_job_kind'),
    )
    op.create_index(op.f('ix_rider_wallet_entries_id'), 'rider_wallet_entries', ['id'], unique=False)
    op.create_index(op.f('ix_rider_wallet_entries_rider_id'), 'rider_wallet_entries', ['rider_id'], unique=False)
    op.create_index(op.f('ix_rider_wallet_entries_shop_id'), 'rider_wallet_entries', ['shop_id'], unique=False)
    op.create_index('ix_rider_wallet_rider_created', 'rider_wallet_entries', ['rider_id', 'created_at'], unique=False)


def downgrade() -> None:
    """Removes the three tables with everything in them (riders, wallets, withdrawals). Shops and orders are untouched."""
    op.drop_table('rider_wallet_entries')
    op.drop_table('rider_withdrawals')
    op.drop_table('riders')
