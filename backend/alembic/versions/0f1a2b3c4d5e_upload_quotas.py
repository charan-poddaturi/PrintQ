"""upload_quotas: daily upload totals, and lower file-size limits for shops still on the old defaults

Revision ID: 0f1a2b3c4d5e
Revises: c8d9e0f1a2b3
Create Date: 2026-12-21 10:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0f1a2b3c4d5e'
down_revision: Union[str, Sequence[str], None] = 'c8d9e0f1a2b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create upload_usage; move shops that still have the old 500 MB / 1024 MB defaults to 100 MB / 300 MB."""
    op.create_table(
        'upload_usage',
        sa.Column('day', sa.String(length=10), nullable=False),
        sa.Column('scope', sa.String(length=8), nullable=False),
        sa.Column('key', sa.String(), nullable=False),
        sa.Column('bytes_used', sa.BigInteger(), nullable=False, server_default='0'),
        sa.PrimaryKeyConstraint('day', 'scope', 'key'),
    )
    op.execute("UPDATE shops SET max_file_size_mb = 100 WHERE max_file_size_mb IS NULL OR max_file_size_mb = 500")
    op.execute("UPDATE shops SET max_job_size_mb = 300 WHERE max_job_size_mb IS NULL OR max_job_size_mb = 1024")


def downgrade() -> None:
    """Drop upload_usage (shop limits are left as they are)."""
    op.drop_table('upload_usage')
