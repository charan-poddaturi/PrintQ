"""Platform admin: approve delivery riders, pay their withdrawals by UPI, correct a wallet, and set the two rider money rules."""
import json
import secrets
import string
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app import riders
from app.auth import hash_password, require_admin
from app.database import get_db
from app.models import AuditLog, Rider, RiderWithdrawal, User
from app.ratelimit import get_client_ip

router = APIRouter(prefix="/api/admin", tags=["admin-riders"])


def _audit(db: Session, admin: User, request: Request, action: str, **detail) -> None:
    db.add(AuditLog(user_id=admin.id, action=action, detail=json.dumps({**detail, "by": admin.email}), ip=get_client_ip(request)))


def _rider(db: Session, rider_id: int) -> Rider:
    rider = db.get(Rider, rider_id)
    if rider is None:
        raise HTTPException(status_code=404, detail="Rider not found")
    return rider


def _iso(dt):
    return dt.isoformat() if dt else None


def _rider_row(db: Session, r: Rider) -> dict:
    return {
        "id": r.id, "name": r.name, "phone": r.phone, "upi_id": r.upi_id, "status": r.status,
        "balance": riders.balance(db, r.id), "waiting_withdrawal": riders.open_withdrawal(db, r.id) is not None,
        "created_at": _iso(r.created_at), "approved_at": _iso(r.approved_at), "last_login_at": _iso(r.last_login_at),
    }


@router.get("/riders")
def list_riders(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.query(Rider).order_by(Rider.id.desc()).all()
    rows.sort(key=lambda r: r.status != "pending")      # people waiting for a decision first, newest first within each group
    return [_rider_row(db, r) for r in rows]


@router.post("/riders/{rider_id}/status")
def set_rider_status(rider_id: int, body: dict, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    new = body.get("status")
    if new not in riders.STATUSES or new == "pending":
        raise HTTPException(status_code=422, detail="Status must be active, rejected or suspended.")
    rider = _rider(db, rider_id)
    if new not in riders.TRANSITIONS.get(rider.status, ()):
        raise HTTPException(status_code=409, detail=f"This rider is {rider.status}; it cannot be changed to {new}.")
    old = rider.status
    rider.status = new
    if new == "active" and rider.approved_at is None:
        rider.approved_at = datetime.utcnow()
    _audit(db, admin, request, "rider_status", rider_id=rider.id, phone=rider.phone, old=old, new=new)
    db.commit()
    return _rider_row(db, rider)


@router.post("/riders/{rider_id}/reset-password")
def reset_rider_password(rider_id: int, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Forgot-password for a rider: a new temporary password, shown once. Anyone signed in with the old one is signed out."""
    rider = _rider(db, rider_id)
    temp = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
    rider.hashed_password = hash_password(temp)
    _audit(db, admin, request, "rider_password_reset", rider_id=rider.id, phone=rider.phone)
    db.commit()
    return {"rider_id": rider.id, "phone": rider.phone, "temp_password": temp}


@router.get("/riders/{rider_id}/wallet")
def rider_wallet(rider_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    rider = _rider(db, rider_id)
    return {**riders.wallet_dict(db, rider, entries=200), "rider": _rider_row(db, rider)}


@router.post("/riders/{rider_id}/adjust")
def adjust_rider_wallet(rider_id: int, body: dict, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    note = " ".join(str(body.get("note") or "").split())[:200]
    if not note:
        raise HTTPException(status_code=422, detail="Write a note saying why. The rider will see it.")
    amount = body.get("amount")
    try:
        riders._clean_amount(amount)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    rider = _rider(db, rider_id)
    try:
        entry = riders.adjust(db, rider.id, amount, note)
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(e))
    except riders.WalletError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    _audit(db, admin, request, "rider_adjustment", rider_id=rider.id, amount=entry.amount, note=note)
    db.commit()
    return {"balance": riders.balance(db, rider.id), "entry": riders.entry_dict(entry)}


# ---------------------------------------------------------------------------
# withdrawals: the admin pays by UPI outside Varna, then records the reference
# ---------------------------------------------------------------------------

def _withdrawal_row(db: Session, w: RiderWithdrawal) -> dict:
    r = db.get(Rider, w.rider_id)
    return {**riders.withdrawal_dict(w), "rider_id": w.rider_id, "rider_name": r.name if r else "", "phone": r.phone if r else ""}


@router.get("/rider-withdrawals")
def list_withdrawals(status: str = "requested", _: User = Depends(require_admin), db: Session = Depends(get_db)):
    if status != "all" and status not in riders.WITHDRAWAL_STATUSES:
        raise HTTPException(status_code=422, detail="Status must be requested, paid, rejected or all.")
    q = db.query(RiderWithdrawal)
    if status != "all":
        q = q.filter(RiderWithdrawal.status == status)
    # the ones waiting are paid oldest first; the history shows newest first
    q = q.order_by(RiderWithdrawal.id.asc() if status == "requested" else RiderWithdrawal.id.desc()).limit(200)
    return [_withdrawal_row(db, w) for w in q.all()]


def _wallet_call(fn, *args):
    try:
        return fn(*args)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except riders.WalletError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/rider-withdrawals/{withdrawal_id}/paid")
def pay_withdrawal(withdrawal_id: int, body: dict, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    w = _wallet_call(riders.mark_paid, db, withdrawal_id, body.get("reference"))
    _audit(db, admin, request, "rider_withdrawal_paid", withdrawal_id=w.id, rider_id=w.rider_id, amount=w.amount, reference=w.reference)
    db.commit()
    return _withdrawal_row(db, w)


@router.post("/rider-withdrawals/{withdrawal_id}/reject")
def reject_withdrawal(withdrawal_id: int, body: dict, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    w = _wallet_call(riders.reject_withdrawal, db, withdrawal_id, body.get("reason"))
    _audit(db, admin, request, "rider_withdrawal_rejected", withdrawal_id=w.id, rider_id=w.rider_id, amount=w.amount, reason=w.note)
    db.commit()
    return _withdrawal_row(db, w)


# ---------------------------------------------------------------------------
# the two money rules
# ---------------------------------------------------------------------------

@router.get("/rider-settings")
def get_rider_settings(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    return riders.settings_dict(db)


@router.put("/rider-settings")
def put_rider_settings(body: dict, request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    try:
        out = riders.save_settings(db, body)
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(e))
    _audit(db, admin, request, "rider_settings", **out)
    db.commit()
    return out
