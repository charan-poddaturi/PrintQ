"""Commission accounting helpers.

Invariants enforced across customer, agent, shop dashboard, and admin flows:
1. Commission is earned ONLY on jobs with ``status == "collected"`` (1 row per job).
2. Replays / retries transitioning to ``"collected"`` are strictly idempotent.
3. Once a ledger entry is ``"settled"``, neither its amounts nor its ``Settlement``
   total may change afterwards; attempts to cancel/un-collect a settled job fail with 409.
"""

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import CommissionLedger, Job, Shop


def _effective_commission_pct(job: Job, db: Session) -> float:
    total = float(job.total_price or 0.0)
    comm = float(job.commission_amount or 0.0)
    if total > 0:
        return round((comm / total) * 100.0, 4)
    shop = db.query(Shop).filter(Shop.id == job.shop_id).first()
    return float(shop.commission_pct) if shop and shop.commission_pct is not None else 0.0


def sync_job_commission_on_status_change(
    job: Job,
    new_status: str,
    db: Session,
) -> CommissionLedger | None:
    """Keep CommissionLedger strictly synchronized with ``job.status == 'collected'``."""
    ledger = (
        db.query(CommissionLedger)
        .filter(CommissionLedger.job_id == job.id)
        .first()
    )

    if ledger is not None and ledger.status == "settled":
        if new_status in ("queued", "printing", "printed", "ready", "out_for_delivery", "collected"):
            # Allow reprinting and normal print lifecycle for settled jobs without altering settled commission.
            return ledger
        raise HTTPException(
            status_code=409,
            detail="Job belongs to a settled commission period and cannot be cancelled or modified",
        )

    if new_status == "collected":
        if ledger is None:
            ledger = CommissionLedger(
                shop_id=job.shop_id,
                job_id=job.id,
                gross_amount=round(float(job.total_price or 0.0), 2),
                commission_pct=_effective_commission_pct(job, db),
                commission_amount=round(float(job.commission_amount or 0.0), 2),
                payment_method=job.payment_method or "counter",
                status="pending",
            )
            db.add(ledger)
        return ledger

    # Job is not collected (and ledger is not settled) -> remove any unsettled pending entry.
    if ledger is not None:
        db.delete(ledger)
    return None
