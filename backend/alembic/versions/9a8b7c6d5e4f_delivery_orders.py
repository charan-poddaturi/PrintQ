"""delivery_orders: an order can be a delivery order (place, room and fee the customer agreed to)

Revision ID: 9a8b7c6d5e4f
Revises: 5e6f7a8b9c0d
Create Date: 2026-12-27 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '9a8b7c6d5e4f'
down_revision: Union[str, Sequence[str], None] = '5e6f7a8b9c0d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Every existing order stays a normal pick-up order with no delivery fee."""
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_delivery', sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.add_column(sa.Column('delivery_place', sa.String(), nullable=True))
        batch_op.add_column(sa.Column('delivery_room', sa.String(), nullable=True))
        batch_op.add_column(sa.Column('delivery_fee', sa.Float(), nullable=False, server_default='0'))


def downgrade() -> None:
    """Removes only the four delivery columns; the orders themselves stay."""
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_column('delivery_fee')
        batch_op.drop_column('delivery_room')
        batch_op.drop_column('delivery_place')
        batch_op.drop_column('is_delivery')
