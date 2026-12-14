"""r3_atomic_tokens_nullable_jobfile

Revision ID: 9a1f3c8d4e21
Revises: 60dcfcd28a0b
Create Date: 2026-12-02 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9a1f3c8d4e21'
down_revision: Union[str, Sequence[str], None] = '60dcfcd28a0b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema and safely migrate legacy placeholder jobs & duplicate tokens."""
    op.create_table(
        'shop_token_counters',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('shop_id', sa.Integer(), nullable=False),
        sa.Column('token_date', sa.String(), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False, server_default='0'),
        sa.ForeignKeyConstraint(['shop_id'], ['shops.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('shop_id', 'token_date', name='uq_token_counter_shop_date'),
    )
    op.create_index(op.f('ix_shop_token_counters_id'), 'shop_token_counters', ['id'], unique=False)
    op.create_index(op.f('ix_shop_token_counters_shop_id'), 'shop_token_counters', ['shop_id'], unique=False)
    op.create_index(op.f('ix_shop_token_counters_token_date'), 'shop_token_counters', ['token_date'], unique=False)

    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('token_date', sa.String(), nullable=True))
        batch_op.create_index(batch_op.f('ix_jobs_token_date'), ['token_date'], unique=False)

    with op.batch_alter_table('job_files', schema=None) as batch_op:
        batch_op.alter_column('job_id', existing_type=sa.Integer(), nullable=True)
        batch_op.add_column(sa.Column('shop_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_job_files_shop_id'), ['shop_id'], unique=False)
        batch_op.create_foreign_key('fk_job_files_shop_id_shops', 'shops', ['shop_id'], ['id'])

    bind = op.get_bind()

    # 1. Backfill JobFile.shop_id from owning Job and unlink legacy __upload__ placeholder jobs cleanly
    bind.execute(sa.text(
        "UPDATE job_files SET shop_id = (SELECT shop_id FROM jobs WHERE jobs.id = job_files.job_id) "
        "WHERE shop_id IS NULL AND job_id IS NOT NULL"
    ))
    placeholder_rows = bind.execute(sa.text("SELECT id FROM jobs WHERE customer_name = '__upload__'")).fetchall()
    placeholder_ids = [r[0] for r in placeholder_rows]
    if placeholder_ids:
        for pid in placeholder_ids:
            bind.execute(sa.text("UPDATE job_files SET job_id = NULL, attached_at = NULL WHERE job_id = :pid"), {"pid": pid})
            bind.execute(sa.text("DELETE FROM audit_log WHERE job_id = :pid"), {"pid": pid})
            bind.execute(sa.text("DELETE FROM commission_ledger WHERE job_id = :pid"), {"pid": pid})
            bind.execute(sa.text("DELETE FROM jobs WHERE id = :pid"), {"pid": pid})

    # 2. Backfill token_date and deterministically deduplicate any legacy same-day duplicate tokens (keeping newest row)
    job_rows = bind.execute(sa.text(
        "SELECT id, shop_id, token, created_at FROM jobs ORDER BY created_at DESC, id DESC"
    )).fetchall()
    seen_tokens: set[tuple[int, str, str]] = set()
    for jid, sid, tok, created_at in job_rows:
        t_date = str(created_at)[:10] if created_at else "1970-01-01"
        new_tok = tok
        if (sid, t_date, new_tok) in seen_tokens:
            new_tok = f"{tok}~{jid}"
        seen_tokens.add((sid, t_date, new_tok))
        bind.execute(
            sa.text("UPDATE jobs SET token_date = :td, token = :tok WHERE id = :id"),
            {"td": t_date, "tok": new_tok, "id": jid},
        )

    # 3. Now safe to apply unique constraint (shop_id, token_date, token)
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.create_unique_constraint('uq_jobs_shop_token_date', ['shop_id', 'token_date', 'token'])


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('job_files', schema=None) as batch_op:
        batch_op.drop_constraint('fk_job_files_shop_id_shops', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_job_files_shop_id'))
        batch_op.drop_column('shop_id')
        batch_op.alter_column('job_id', existing_type=sa.Integer(), nullable=False)

    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_constraint('uq_jobs_shop_token_date', type_='unique')
        batch_op.drop_index(batch_op.f('ix_jobs_token_date'))
        batch_op.drop_column('token_date')

    op.drop_index(op.f('ix_shop_token_counters_token_date'), table_name='shop_token_counters')
    op.drop_index(op.f('ix_shop_token_counters_shop_id'), table_name='shop_token_counters')
    op.drop_index(op.f('ix_shop_token_counters_id'), table_name='shop_token_counters')
    op.drop_table('shop_token_counters')
