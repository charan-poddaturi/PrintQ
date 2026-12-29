"""delivery_code: a delivery order gets a 4-digit handover code the customer tells the delivery person

Revision ID: 7b1d4e8a2c60
Revises: 9a8b7c6d5e4f
Create Date: 2026-12-28 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '7b1d4e8a2c60'
down_revision: Union[str, Sequence[str], None] = '9a8b7c6d5e4f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Every existing order simply has no code (pick-up orders never have one)."""
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('delivery_code', sa.String(), nullable=True))


def downgrade() -> None:
    """Removes only the code column; the orders themselves stay."""
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_column('delivery_code')
