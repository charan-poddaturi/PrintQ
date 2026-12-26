"""delivery_places: the owner's delivery switch, the admin's approval, and the places a shop delivers to

Revision ID: 5e6f7a8b9c0d
Revises: 3c4d5e6f7a8b
Create Date: 2026-12-26 13:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '5e6f7a8b9c0d'
down_revision: Union[str, Sequence[str], None] = '3c4d5e6f7a8b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Every existing shop starts with delivery switched off and not approved."""
    op.add_column('shops', sa.Column('delivery_allowed', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('shops', sa.Column('delivery_on', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        'delivery_places',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('shop_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('fee', sa.Float(), nullable=False, server_default='0'),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('sort_order', sa.Integer(), nullable=False, server_default='0'),
        sa.ForeignKeyConstraint(['shop_id'], ['shops.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_delivery_places_id'), 'delivery_places', ['id'], unique=False)
    op.create_index(op.f('ix_delivery_places_shop_id'), 'delivery_places', ['shop_id'], unique=False)


def downgrade() -> None:
    """Removes the delivery places and the two switches; shops and everything else stay."""
    op.drop_index(op.f('ix_delivery_places_shop_id'), table_name='delivery_places')
    op.drop_index(op.f('ix_delivery_places_id'), table_name='delivery_places')
    op.drop_table('delivery_places')
    with op.batch_alter_table('shops', schema=None) as batch_op:
        batch_op.drop_column('delivery_on')
        batch_op.drop_column('delivery_allowed')
