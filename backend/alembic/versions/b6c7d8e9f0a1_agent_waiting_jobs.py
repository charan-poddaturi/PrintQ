"""agent_heartbeats.waiting_jobs: why queued orders are waiting (printer fault / no capable printer)

Revision ID: b6c7d8e9f0a1
Revises: a5b6c7d8e9f0
Create Date: 2026-12-08 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b6c7d8e9f0a1'
down_revision: Union[str, Sequence[str], None] = 'a5b6c7d8e9f0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('agent_heartbeats', sa.Column('waiting_jobs', sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('agent_heartbeats') as batch:
        batch.drop_column('waiting_jobs')
