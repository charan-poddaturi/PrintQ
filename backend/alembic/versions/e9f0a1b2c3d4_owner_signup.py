"""owner self-signup: shops.signup_* / onboarding_* columns and platform_settings

Revision ID: e9f0a1b2c3d4
Revises: d8e9f0a1b2c3
Create Date: 2026-12-15 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e9f0a1b2c3d4'
down_revision: Union[str, Sequence[str], None] = 'd8e9f0a1b2c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('shops', sa.Column('signup_status', sa.String(), nullable=False, server_default='active'))
    op.add_column('shops', sa.Column('signup_note', sa.String(), nullable=True))
    op.add_column('shops', sa.Column('owner_name', sa.String(), nullable=True))
    op.add_column('shops', sa.Column('owner_phone', sa.String(), nullable=True))
    op.add_column('shops', sa.Column('onboarding_fee', sa.Float(), nullable=True))
    op.add_column('shops', sa.Column('onboarding_utr', sa.String(), nullable=True))
    op.create_index(op.f('ix_shops_onboarding_utr'), 'shops', ['onboarding_utr'], unique=False)
    op.create_table(
        'platform_settings',
        sa.Column('key', sa.String(), nullable=False),
        sa.Column('value', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('key'),
    )


def downgrade() -> None:
    op.drop_table('platform_settings')
    op.drop_index(op.f('ix_shops_onboarding_utr'), table_name='shops')
    with op.batch_alter_table('shops') as batch:
        for col in ('onboarding_utr', 'onboarding_fee', 'owner_phone', 'owner_name', 'signup_note', 'signup_status'):
            batch.drop_column(col)
