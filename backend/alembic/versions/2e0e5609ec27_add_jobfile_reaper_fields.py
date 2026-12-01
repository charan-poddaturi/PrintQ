"""add_jobfile_reaper_fields

Revision ID: 2e0e5609ec27
Revises: fd346ed2e1da
Create Date: 2026-12-01 20:57:35.545142

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2e0e5609ec27'
down_revision: Union[str, Sequence[str], None] = 'fd346ed2e1da'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('job_files', schema=None) as batch_op:
        batch_op.add_column(sa.Column('processing_attempts', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('processing_started_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('job_files', schema=None) as batch_op:
        batch_op.drop_column('processing_started_at')
        batch_op.drop_column('processing_attempts')
