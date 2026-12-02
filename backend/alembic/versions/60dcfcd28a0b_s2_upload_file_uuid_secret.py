"""s2_upload_file_uuid_secret

Revision ID: 60dcfcd28a0b
Revises: 2e0e5609ec27
Create Date: 2026-12-02 08:26:13.587307

"""
from typing import Sequence, Union
import secrets
import uuid

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '60dcfcd28a0b'
down_revision: Union[str, Sequence[str], None] = '2e0e5609ec27'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema and backfill public_id / upload_secret on existing rows."""
    with op.batch_alter_table('job_files', schema=None) as batch_op:
        batch_op.add_column(sa.Column('public_id', sa.String(), nullable=True))
        batch_op.add_column(sa.Column('upload_secret', sa.String(), nullable=True))
        batch_op.add_column(sa.Column('attached_at', sa.DateTime(), nullable=True))
        batch_op.create_index(batch_op.f('ix_job_files_public_id'), ['public_id'], unique=True)

    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, job_id FROM job_files WHERE public_id IS NULL OR upload_secret IS NULL")).fetchall()
    for jf_id, job_id in rows:
        bind.execute(
            sa.text(
                "UPDATE job_files SET public_id = :pid, upload_secret = :sec, "
                "attached_at = COALESCE(attached_at, CASE WHEN :jid IS NOT NULL THEN CURRENT_TIMESTAMP ELSE NULL END) "
                "WHERE id = :id"
            ),
            {"pid": uuid.uuid4().hex, "sec": secrets.token_urlsafe(24), "jid": job_id, "id": jf_id},
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('job_files', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_job_files_public_id'))
        batch_op.drop_column('attached_at')
        batch_op.drop_column('upload_secret')
        batch_op.drop_column('public_id')
