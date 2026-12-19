"""shop terms: address, and when the onboarding fee was received

Revision ID: b7c8d9e0f1a2
Revises: e9f0a1b2c3d4
Create Date: 2026-12-19 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b7c8d9e0f1a2'
down_revision: Union[str, Sequence[str], None] = 'e9f0a1b2c3d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('shops', sa.Column('address', sa.String(), nullable=True))
    op.add_column('shops', sa.Column('onboarding_paid_at', sa.DateTime(), nullable=True))
    # A signup is only approved after the admin has seen the payment, so those fees were already received.
    op.execute("UPDATE shops SET onboarding_paid_at = created_at "
               "WHERE onboarding_fee IS NOT NULL AND signup_status = 'active'")


def downgrade() -> None:
    with op.batch_alter_table('shops') as batch:
        batch.drop_column('onboarding_paid_at')
        batch.drop_column('address')
