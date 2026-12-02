"""p1_hot_query_indexes

Revision ID: b4c8e21a9f03
Revises: 9a1f3c8d4e21
Create Date: 2026-12-02 09:24:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b4c8e21a9f03'
down_revision: Union[str, Sequence[str], None] = '9a1f3c8d4e21'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index('ix_jobs_shop_token_created', 'jobs', ['shop_id', 'token', 'created_at', 'id'], unique=False)
    op.create_index(op.f('ix_jobs_created_at'), 'jobs', ['created_at'], unique=False)
    op.create_index(op.f('ix_job_files_upload_status'), 'job_files', ['upload_status'], unique=False)
    op.create_index('ix_commission_shop_status', 'commission_ledger', ['shop_id', 'status'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_commission_shop_status', table_name='commission_ledger')
    op.drop_index(op.f('ix_job_files_upload_status'), table_name='job_files')
    op.drop_index(op.f('ix_jobs_created_at'), table_name='jobs')
    op.drop_index('ix_jobs_shop_token_created', table_name='jobs')
