"""0c_exact_collected_commission

Revision ID: c1d2e3f4a5b6
Revises: b4c8e21a9f03
Create Date: 2026-12-02 14:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c1d2e3f4a5b6'
down_revision: Union[str, Sequence[str], None] = 'b4c8e21a9f03'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Align existing commission_ledger rows to collected-only jobs and enforce 1 row per job."""
    bind = op.get_bind()

    # 1. Drop unsettled commission_ledger rows whose jobs are NOT collected
    bind.execute(sa.text(
        "DELETE FROM commission_ledger "
        "WHERE status != 'settled' "
        "AND job_id IN (SELECT id FROM jobs WHERE status != 'collected')"
    ))

    # 2. Deduplicate any duplicate commission_ledger rows per job_id (prefer settled, lowest id)
    rows = bind.execute(sa.text(
        "SELECT id, job_id, status FROM commission_ledger "
        "ORDER BY CASE WHEN status = 'settled' THEN 0 ELSE 1 END, id ASC"
    )).fetchall()
    seen_jobs: set[int] = set()
    for cid, jid, _status in rows:
        if jid in seen_jobs:
            bind.execute(sa.text("DELETE FROM commission_ledger WHERE id = :id"), {"id": cid})
        else:
            seen_jobs.add(jid)

    # 3. Backfill ledger rows for already-collected jobs missing a CommissionLedger row
    missing = bind.execute(sa.text(
        "SELECT j.id, j.shop_id, COALESCE(j.total_price, 0.0), "
        "COALESCE(j.commission_amount, 0.0), COALESCE(j.payment_method, 'counter'), "
        "COALESCE(s.commission_pct, 5.0), j.created_at "
        "FROM jobs j "
        "LEFT JOIN shops s ON s.id = j.shop_id "
        "LEFT JOIN commission_ledger c ON c.job_id = j.id "
        "WHERE j.status = 'collected' AND c.id IS NULL"
    )).fetchall()
    for jid, sid, gross, comm, pm, pct, created_at in missing:
        eff_pct = round((float(comm) / float(gross)) * 100.0, 4) if gross and float(gross) > 0 else float(pct)
        bind.execute(
            sa.text(
                "INSERT INTO commission_ledger "
                "(shop_id, job_id, gross_amount, commission_pct, commission_amount, payment_method, status, created_at) "
                "VALUES (:sid, :jid, :gross, :pct, :comm, :pm, 'pending', :created_at)"
            ),
            {
                "sid": sid,
                "jid": jid,
                "gross": round(float(gross), 2),
                "pct": eff_pct,
                "comm": round(float(comm), 2),
                "pm": pm,
                "created_at": created_at,
            },
        )

    with op.batch_alter_table('commission_ledger', schema=None) as batch_op:
        batch_op.create_unique_constraint('uq_commission_ledger_job_id', ['job_id'])


def downgrade() -> None:
    """Drop uq_commission_ledger_job_id constraint."""
    with op.batch_alter_table('commission_ledger', schema=None) as batch_op:
        batch_op.drop_constraint('uq_commission_ledger_job_id', type_='unique')
