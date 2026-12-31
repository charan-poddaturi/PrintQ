"""
Deleting a shop (platform admin only; the routes are in app/routers/admin.py).

ARCHIVE keeps the shop's accounts. The shop disappears, its QR / link / PC key / owner login stop working, its customer files
and the customers' names, phone numbers and delivery details are removed, and its web address and owner email can be used
again. Order amounts, commission and settlement records stay.

ERASE removes every row and file of the shop. It is only allowed for a shop with no money records at all (no commission,
settlement, paid order or received setup fee), because those records are the platform's accounts.

Neither happens while a customer is waiting for an order or the shop owes commission. The database change is saved BEFORE any file
is removed, so a failure in between can never leave an order whose files are gone but which is still open.
"""
import json
import logging
from datetime import datetime
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app import agentkeys
from app.cleanup import _delete_job_file_artifacts
from app.models import (
    AgentHeartbeat, AuditLog, BindingOption, CommissionLedger, DeliveryPlace, Job, JobFile, PaperOption, PricingRule,
    RiderWalletEntry, Settlement, Shop, ShopPrinter, ShopTokenCounter, UploadUsage, User,
)

logger = logging.getLogger(__name__)

# A customer is waiting for these, or has paid and has not got the prints: the shop cannot be deleted yet.
IN_PROGRESS = ("queued", "printing", "printed", "ready", "out_for_delivery")
FINISHED = ("collected", "cancelled", "done")
REMOVED_NAME = "(removed)"
REMOVED_FILE = "deleted file"


def live_shop(db: Session, shop_id: int) -> Shop:
    """The shop, or 404 when there is none or it was already deleted."""
    shop = db.query(Shop).filter(Shop.id == shop_id, Shop.archived_at.is_(None)).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    return shop


def _open_orders(db: Session, shop_id: int) -> int:
    return db.query(Job).filter(
        Job.shop_id == shop_id,
        or_(Job.status.in_(IN_PROGRESS), and_(Job.payment_status == "paid", Job.status.notin_(FINISHED))),
    ).count()


def _unpaid_commission(db: Session, shop_id: int) -> float:
    """The same entries 'Mark Settled' would settle: pending commission of collected orders."""
    total = (
        db.query(func.coalesce(func.sum(CommissionLedger.commission_amount), 0.0))
        .join(Job, CommissionLedger.job_id == Job.id)
        .filter(CommissionLedger.shop_id == shop_id, CommissionLedger.status == "pending", Job.status == "collected")
        .scalar()
    )
    return round(float(total or 0.0), 2)


def _has_money_records(db: Session, shop: Shop) -> bool:
    return bool(
        shop.onboarding_paid_at
        or db.query(CommissionLedger.id).filter(CommissionLedger.shop_id == shop.id).first()
        or db.query(Settlement.id).filter(Settlement.shop_id == shop.id).first()
        or db.query(Job.id).filter(Job.shop_id == shop.id, Job.payment_status == "paid").first()
        or db.query(RiderWalletEntry.id).filter(RiderWalletEntry.shop_id == shop.id).first()      # a rider was paid for this shop's delivery
    )


def delete_check(db: Session, shop: Shop) -> dict:
    """What stops the delete (blockers) and what stops an erase (erase_blockers), in plain words for the admin page."""
    blockers = []
    if shop.signup_status == "pending":
        blockers.append("This sign-up is still waiting for your decision. Approve or reject it first.")
    open_orders = _open_orders(db, shop.id)
    if open_orders:
        blockers.append(
            f"{open_orders} order{'s are' if open_orders != 1 else ' is'} still open: a customer is waiting or has paid. "
            "Let the shop finish or cancel them first."
        )
    owed = _unpaid_commission(db, shop.id)
    if owed > 0:
        blockers.append(f"This shop has not paid ₹{owed:.2f} commission yet. Press Mark Settled in the commission table first.")
    erase_blockers = []
    if _has_money_records(db, shop):
        erase_blockers.append("This shop has money records (commission, a paid order or a received setup fee), so it can only be archived.")
    return {
        "shop_id": shop.id,
        "name": shop.name,
        "orders": db.query(Job).filter(Job.shop_id == shop.id).count(),
        "can_delete": not blockers,
        "can_erase": not blockers and not erase_blockers,
        "blockers": blockers,
        "erase_blockers": erase_blockers,
    }


def names_match(typed, name: str) -> bool:
    """Capitals and stray spaces (phone keyboards) do not matter."""
    if not isinstance(typed, str):
        return False
    squash = lambda s: " ".join(s.split()).casefold()
    return bool(squash(typed)) and squash(typed) == squash(name)


def _audit(db: Session, admin: User, action: str, shop: Shop, keep_shop_id: bool) -> None:
    db.add(AuditLog(
        shop_id=shop.id if keep_shop_id else None,
        user_id=admin.id,
        action=action,
        detail=json.dumps({"name": shop.name, "slug": shop.slug, "owner_email": shop.owner_email, "by": admin.email}),
    ))


def archive_shop(db: Session, shop: Shop, admin: User) -> int:
    """Hide the shop, cut off everything that used it, remove customer files and details. Returns the files removed."""
    _audit(db, admin, "shop_archived", shop, keep_shop_id=True)       # written first: it records the original address
    now = datetime.utcnow()
    shop.archived_at = now
    shop.is_active = False
    shop.open = False
    shop.delivery_on = False
    shop.delivery_allowed = False
    agentkeys.clear_key(shop)
    shop.webhook_secret_hash = None
    shop.webhook_secret_set_at = None
    shop.pairing_code_hash = None
    shop.pairing_code_expires_at = None
    shop.pairing_failed_attempts = 0
    shop.pairing_locked_until = None
    shop.slug = f"archived-{shop.id}-{shop.slug}"                      # frees the web address
    for user in db.query(User).filter(User.shop_id == shop.id).all():  # frees the owner's email; nobody can sign in
        user.is_active = False
        user.email = f"archived-{user.id}-{user.email}"
    db.query(Job).filter(Job.shop_id == shop.id).update(
        {
            Job.customer_name: REMOVED_NAME, Job.customer_phone: "", Job.notes: None, Job.push_subscription: None,
            Job.delivery_room: None, Job.delivery_code: None,
        },
        synchronize_session=False,
    )
    db.commit()                                                          # the shop is gone for everyone from this point

    removed = 0
    job_ids = select(Job.id).where(Job.shop_id == shop.id)
    files = db.query(JobFile).filter(or_(JobFile.shop_id == shop.id, JobFile.job_id.in_(job_ids))).all()
    for jf in files:
        removed += _delete_job_file_artifacts(jf)
        jf.original_filename = REMOVED_FILE
    db.commit()
    return removed


def erase_shop(db: Session, shop: Shop, admin: User) -> int:
    """Remove every row and file of the shop. The caller has already checked that it has no money records."""
    sid = shop.id
    job_ids = select(Job.id).where(Job.shop_id == sid)
    user_ids = select(User.id).where(User.shop_id == sid)
    files = db.query(JobFile).filter(or_(JobFile.shop_id == sid, JobFile.job_id.in_(job_ids))).all()
    doomed = [SimpleNamespace(stored_path=f.stored_path, pdf_path=f.pdf_path, thumbnail_path=f.thumbnail_path) for f in files]
    _audit(db, admin, "shop_erased", shop, keep_shop_id=False)           # the one trace left, with no link to the shop

    # children before parents (PostgreSQL and SQLite with foreign keys both insist on it)
    db.query(AuditLog).filter(
        or_(AuditLog.shop_id == sid, AuditLog.job_id.in_(job_ids), AuditLog.user_id.in_(user_ids))
    ).delete(synchronize_session=False)
    for model in (CommissionLedger, Settlement):                         # none by rule; deleted so a late entry cannot break it
        db.query(model).filter(model.shop_id == sid).delete(synchronize_session=False)
    db.query(JobFile).filter(or_(JobFile.shop_id == sid, JobFile.job_id.in_(job_ids))).delete(synchronize_session=False)
    db.query(Job).filter(Job.shop_id == sid).delete(synchronize_session=False)
    for model in (PricingRule, PaperOption, BindingOption, DeliveryPlace, ShopPrinter, ShopTokenCounter, AgentHeartbeat):
        db.query(model).filter(model.shop_id == sid).delete(synchronize_session=False)
    db.query(UploadUsage).filter(UploadUsage.scope == "shop", UploadUsage.key == str(sid)).delete(synchronize_session=False)
    db.query(User).filter(User.shop_id == sid).delete(synchronize_session=False)
    db.query(Shop).filter(Shop.id == sid).delete(synchronize_session=False)
    db.commit()
    # the audit row was added after the deletes above were queued, so it is part of this same commit

    removed = 0
    for ghost in doomed:
        removed += _delete_job_file_artifacts(ghost)
        for field in ("stored_path", "pdf_path", "thumbnail_path"):
            if getattr(ghost, field):
                logger.warning("Erased shop %s: could not delete %s; remove it by hand", sid, getattr(ghost, field))
    return removed
