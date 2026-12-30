"""shop archived_at: a deleted (archived) shop is marked instead of being removed, so its accounts are kept

Revision ID: c4d9e2b7a315
Revises: 7b1d4e8a2c60
Create Date: 2026-12-30 18:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c4d9e2b7a315'
down_revision: Union[str, Sequence[str], None] = '7b1d4e8a2c60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Every existing shop simply is not archived (the column stays empty)."""
    with op.batch_alter_table('shops', schema=None) as batch_op:
        batch_op.add_column(sa.Column('archived_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    """Removes only the column; the shops themselves stay (an archived shop would show up again, switched off)."""
    with op.batch_alter_table('shops', schema=None) as batch_op:
        batch_op.drop_column('archived_at')
