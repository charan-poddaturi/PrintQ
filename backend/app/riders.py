"""
Freelance delivery riders: their wallet, withdrawals and sign-in.

The wallet is a LEDGER of what Varna owes the rider (one line per earning, withdrawal or correction; the balance is the sum).
No money is held or moved inside Varna: a withdrawal is a request, the admin pays it by UPI outside the app and records the
UPI reference. Rules that must never break:
  * an order pays its rider at most once (unique job + kind in the database);
  * a rider has at most one open withdrawal (partial unique index, so two taps at once cannot both succeed);
  * a wallet never goes below zero;
  * a rider token opens the rider routes and nothing else, and no other token opens them.
"""
import math
import re
from datetime import datetime

from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import decode_access_token, password_fingerprint
from app.database import get_db
from app.models import Rider, RiderWalletEntry, RiderWithdrawal
from app.platform_settings import get_setting, set_setting
from app.safecmp import safe_equal

KEY_MIN = "rider_min_withdrawal"
KEY_SHARE = "rider_fee_share_pct"
DEFAULT_MIN = 100.0
DEFAULT_SHARE = 80.0
MAX_MIN_WITHDRAWAL = 100000.0
MAX_ADJUSTMENT = 100000.0
RIDER_TOKEN_HOURS = 24 * 7            # a rider opens the page now and then on his own phone; a week, then sign in again

STATUSES = ("pending", "active", "suspended", "rejected")
# what the admin may change a rider to, from what
TRANSITIONS = {
    "pending": ("active", "rejected"),
    "active": ("suspended",),
    "suspended": ("active",),
    "rejected": ("active",),
}
WITHDRAWAL_STATUSES = ("requested", "paid", "rejected")

UPI_ID = re.compile(r"^[A-Za-z0-9._-]{2,64}@[A-Za-z][A-Za-z0-9.-]{1,31}$")
REFERENCE = re.compile(r"^[A-Za-z0-9]{6,30}$")


class WalletError(Exception):
    """A refusal that can be shown to the person as it is (the routes turn it into a 409)."""


def money(x) -> float | int:
    """Rupees rounded to paise; whole rupees come out as integers so the page shows 100, not 100.0."""
    v = round(float(x) + 0.0, 2)
    return int(v) if v.is_integer() else v


def _rupees(x) -> str:
    return f"₹{money(x)}"


# ---------------------------------------------------------------------------------------------------------------------
# the two settings the admin sets (kept with the other platform settings)
# ---------------------------------------------------------------------------------------------------------------------

def _setting_number(db: Session, key: str, default: float) -> float:
    try:
        v = float(get_setting(db, key, str(default)))
    except ValueError:
        return default
    return v if math.isfinite(v) else default


def min_withdrawal(db: Session) -> float:
    return _setting_number(db, KEY_MIN, DEFAULT_MIN)


def fee_share_pct(db: Session) -> float:
    """The part of a delivery fee that goes to the rider (patch B uses it when an order is delivered)."""
    return _setting_number(db, KEY_SHARE, DEFAULT_SHARE)


def settings_dict(db: Session) -> dict:
    return {"min_withdrawal": money(min_withdrawal(db)), "fee_share_pct": money(fee_share_pct(db))}


def _number(value, label: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a number.")
    if not low <= value <= high:
        raise ValueError(f"{label} must be between {money(low)} and {money(high)}.")
    return float(value)


def save_settings(db: Session, body: dict) -> dict:
    """Validate and store whichever of the two settings were sent. Raises ValueError with a plain-language message."""
    if not isinstance(body, dict) or not ({"min_withdrawal", "fee_share_pct"} & set(body)):
        raise ValueError("Nothing to change.")
    new_min = new_share = None
    if "min_withdrawal" in body:
        new_min = _number(body["min_withdrawal"], "The lowest amount a rider can withdraw", 1, MAX_MIN_WITHDRAWAL)
    if "fee_share_pct" in body:
        new_share = _number(body["fee_share_pct"], "The rider's share of the delivery fee (percent)", 0, 100)
    if new_min is not None:
        set_setting(db, KEY_MIN, str(round(new_min, 2)))
    if new_share is not None:
        set_setting(db, KEY_SHARE, str(round(new_share, 2)))
    return {"min_withdrawal": money(new_min if new_min is not None else min_withdrawal(db)),
            "fee_share_pct": money(new_share if new_share is not None else fee_share_pct(db))}


# ---------------------------------------------------------------------------------------------------------------------
# the wallet
# ---------------------------------------------------------------------------------------------------------------------

def balance(db: Session, rider_id: int) -> float | int:
    total = db.query(func.coalesce(func.sum(RiderWalletEntry.amount), 0.0)).filter(RiderWalletEntry.rider_id == rider_id).scalar()
    return money(total)


def open_withdrawal(db: Session, rider_id: int):
    return db.query(RiderWithdrawal).filter(RiderWithdrawal.rider_id == rider_id, RiderWithdrawal.status == "requested").first()


def can_withdraw(db: Session, rider: Rider) -> bool:
    return rider.status == "active" and balance(db, rider.id) >= min_withdrawal(db) and open_withdrawal(db, rider.id) is None


def _lock_rider(db: Session, rider_id: int):
    """On PostgreSQL this makes money changes for one rider take turns; SQLite already lets one writer at a time."""
    return db.query(Rider).filter(Rider.id == rider_id).with_for_update().first()


def _clean_amount(amount) -> float:
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount):
        raise ValueError("The amount must be a number.")
    return round(float(amount), 2)


def credit_earning(db: Session, rider_id: int, job_id: int, shop_id: int, amount) -> RiderWalletEntry | None:
    """Add a delivery's earning to the wallet. Returns the new line, or None when this order already paid its rider.
    The caller commits (patch B does it together with marking the order delivered)."""
    amount = _clean_amount(amount)
    if amount <= 0:
        raise ValueError("An earning must be more than zero.")
    already = db.query(RiderWalletEntry.id).filter(RiderWalletEntry.job_id == job_id, RiderWalletEntry.kind == "earning").first()
    if already:
        return None
    entry = RiderWalletEntry(rider_id=rider_id, kind="earning", amount=amount, job_id=job_id, shop_id=shop_id)
    db.add(entry)
    db.flush()          # the unique index is the last guard if two deliveries of one order ever raced
    return entry


def adjust(db: Session, rider_id: int, amount, note: str) -> RiderWalletEntry:
    """The admin's correction (a bonus, or taking back a mistake). Never takes the wallet below zero."""
    amount = _clean_amount(amount)
    if amount == 0 or abs(amount) > MAX_ADJUSTMENT:
        raise ValueError(f"The amount must be more than 0 and at most {_rupees(MAX_ADJUSTMENT)}.")
    _lock_rider(db, rider_id)
    current = balance(db, rider_id)
    if current + amount < 0:
        raise WalletError(f"That would take the wallet below ₹0 (it has {_rupees(current)}).")
    entry = RiderWalletEntry(rider_id=rider_id, kind="adjustment", amount=amount, note=note)
    db.add(entry)
    db.flush()
    return entry


def request_withdrawal(db: Session, rider: Rider) -> RiderWithdrawal:
    """Ask for the whole wallet to be paid out. The withdrawal row goes in first: the database lets only one open request
    exist per rider, so of two taps at the same moment exactly one gets through."""
    _lock_rider(db, rider.id)
    if open_withdrawal(db, rider.id):
        raise WalletError("Your last withdrawal is still waiting to be paid. You can ask again after it is paid.")
    need = min_withdrawal(db)
    have = balance(db, rider.id)
    if have < need:
        raise WalletError(f"You can withdraw once your wallet has {_rupees(need)}. It has {_rupees(have)} now.")
    w = RiderWithdrawal(rider_id=rider.id, amount=have, upi_id=rider.upi_id, status="requested")
    db.add(w)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise WalletError("Your last withdrawal is still waiting to be paid. You can ask again after it is paid.")
    db.add(RiderWalletEntry(rider_id=rider.id, kind="withdrawal", amount=-have, withdrawal_id=w.id))
    db.commit()
    db.refresh(w)
    return w


def clean_reference(raw) -> str:
    """The UPI payment reference as the admin typed it (spaces and dashes dropped). Raises ValueError when it is missing or odd."""
    ref = re.sub(r"[\s-]", "", str(raw or ""))
    if not REFERENCE.match(ref):
        raise ValueError("Enter the UPI reference (UTR) of the payment, 6 to 30 letters or digits. It is kept for the accounts.")
    return ref


def mark_paid(db: Session, withdrawal_id: int, reference: str) -> RiderWithdrawal:
    """requested -> paid, once. The change is made by one UPDATE that only matches a still-open request, so a double tap
    or two admin tabs can never record two payments."""
    ref = clean_reference(reference)
    done = db.query(RiderWithdrawal).filter(RiderWithdrawal.id == withdrawal_id, RiderWithdrawal.status == "requested").update(
        {"status": "paid", "paid_at": datetime.utcnow(), "reference": ref}, synchronize_session=False)
    if done != 1:
        db.rollback()
        _missing_or_closed(db, withdrawal_id)
    return db.get(RiderWithdrawal, withdrawal_id)          # the caller commits, together with the audit line


def reject_withdrawal(db: Session, withdrawal_id: int, reason: str) -> RiderWithdrawal:
    """requested -> rejected, once, and the money goes back into the wallet with the reason."""
    reason = " ".join(str(reason or "").split())[:200]
    if not reason:
        raise ValueError("Write the reason. The rider will see it.")
    done = db.query(RiderWithdrawal).filter(RiderWithdrawal.id == withdrawal_id, RiderWithdrawal.status == "requested").update(
        {"status": "rejected", "note": reason}, synchronize_session=False)
    if done != 1:
        db.rollback()
        _missing_or_closed(db, withdrawal_id)
    w = db.get(RiderWithdrawal, withdrawal_id)
    db.add(RiderWalletEntry(rider_id=w.rider_id, kind="withdrawal_reversed", amount=w.amount, withdrawal_id=w.id, note=reason))
    return w                                                # the caller commits, together with the audit line


def _missing_or_closed(db: Session, withdrawal_id: int):
    w = db.get(RiderWithdrawal, withdrawal_id)
    if w is None:
        raise HTTPException(status_code=404, detail="Withdrawal not found")
    raise WalletError(f"This withdrawal was already {w.status}.")


# ---------------------------------------------------------------------------------------------------------------------
# what the pages are shown
# ---------------------------------------------------------------------------------------------------------------------

def _iso(dt):
    return dt.isoformat() if dt else None


def entry_dict(e: RiderWalletEntry) -> dict:
    return {"id": e.id, "kind": e.kind, "amount": money(e.amount), "note": e.note, "job_id": e.job_id, "created_at": _iso(e.created_at)}


def withdrawal_dict(w: RiderWithdrawal) -> dict:
    return {"id": w.id, "amount": money(w.amount), "upi_id": w.upi_id, "status": w.status, "requested_at": _iso(w.requested_at),
            "paid_at": _iso(w.paid_at), "reference": w.reference, "note": w.note}


def wallet_dict(db: Session, rider: Rider, entries: int = 100, withdrawals: int = 20) -> dict:
    bal = balance(db, rider.id)
    need = min_withdrawal(db)
    rows = db.query(RiderWalletEntry).filter(RiderWalletEntry.rider_id == rider.id).order_by(RiderWalletEntry.id.desc()).limit(entries).all()
    wds = db.query(RiderWithdrawal).filter(RiderWithdrawal.rider_id == rider.id).order_by(RiderWithdrawal.id.desc()).limit(withdrawals).all()
    return {
        "balance": bal, "min_withdrawal": money(need), "can_withdraw": can_withdraw(db, rider),
        "entries": [entry_dict(e) for e in rows], "withdrawals": [withdrawal_dict(w) for w in wds],
    }


def me_dict(db: Session, rider: Rider) -> dict:
    return {"id": rider.id, "name": rider.name, "phone": rider.phone, "upi_id": rider.upi_id, "status": rider.status,
            "balance": balance(db, rider.id), "min_withdrawal": money(min_withdrawal(db)), "can_withdraw": can_withdraw(db, rider)}


# ---------------------------------------------------------------------------------------------------------------------
# who is calling
# ---------------------------------------------------------------------------------------------------------------------

_rider_bearer = OAuth2PasswordBearer(tokenUrl="/api/rider/login", auto_error=False)


def make_rider_token(rider: Rider) -> str:
    from app.auth import create_access_token
    return create_access_token({"sub": str(rider.id), "typ": "rider", "pwv": password_fingerprint(rider.hashed_password)}, hours=RIDER_TOKEN_HOURS)


def get_current_rider(token: str | None = Depends(_rider_bearer), db: Session = Depends(get_db)) -> Rider:
    """Only a rider token from the Authorization header (never a cookie, so no cross-site request can use it).
    A suspended rider, or one whose password changed, is refused at once."""
    nope = HTTPException(status_code=401, detail="Please sign in again.", headers={"WWW-Authenticate": "Bearer"})
    if not token:
        raise nope
    payload = decode_access_token(token)
    if payload.get("typ") != "rider":
        raise nope
    try:
        rider = db.get(Rider, int(payload.get("sub")))
    except (TypeError, ValueError):
        raise nope
    if rider is None or rider.status != "active":
        raise nope
    claim = payload.get("pwv")
    if not claim or not safe_equal(str(claim), password_fingerprint(rider.hashed_password)):
        raise nope
    return rider
