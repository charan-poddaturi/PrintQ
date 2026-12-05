"""2_pairing_code_fields

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
Create Date: 2026-12-02 20:16:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e3f4a5b6c7d8'
down_revision: Union[str, Sequence[str], None] = 'd2e3f4a5b6c7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add hashed one-time pairing code and lockout columns to shops."""
    op.add_column('shops', sa.Column('pairing_code_hash', sa.String(), nullable=True))
    op.add_column('shops', sa.Column('pairing_code_expires_at', sa.DateTime(), nullable=True))
    op.add_column('shops', sa.Column('pairing_failed_attempts', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('shops', sa.Column('pairing_locked_until', sa.DateTime(), nullable=True))


def downgrade() -> None:
    """Drop pairing code columns from shops."""
    op.drop_column('shops', 'pairing_locked_until')
    op.drop_column('shops', 'pairing_failed_attempts')
    op.drop_column('shops', 'pairing_code_expires_at')
    op.drop_column('shops', 'pairing_code_hash')
