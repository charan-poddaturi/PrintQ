"""The delivery rider's own API: sign up, sign in, wallet, withdraw. Used by the /rider page in the rider's phone browser."""
import threading
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import riders
from app.alerts import send_admin_alert
from app.auth import hash_password, validate_new_password, verify_password
from app.config import settings
from app.database import get_db
from app.models import Rider
from app.ratelimit import check_login_allowed, clear_login_failures, enforce_rate_limit, record_login_failure
from app.textclean import clean_text, normalize_phone

router = APIRouter(prefix="/api/rider", tags=["rider"])

_WRONG = "Wrong phone number or password."
_dummy_hash: str | None = None


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def _valid_name(value) -> str:
    name = clean_text(value or "", 60) if isinstance(value, str) else ""
    if len(name) < 2:
        raise _bad("Enter your name.")
    return name


def _valid_upi(value) -> str:
    upi = value.strip() if isinstance(value, str) else ""
    if not riders.UPI_ID.match(upi):
        raise _bad("Enter a valid UPI ID, like yourname@okbank. Your earnings are paid to it.")
    return upi


def _tell_admin(rider_id: int, text: str) -> None:
    # In a thread: if Telegram is slow, the rider's screen must not wait for it.
    threading.Thread(
        target=lambda: send_admin_alert(f"rider-signup-{rider_id}", "New delivery rider", text, cooldown_sec=0),
        daemon=True,
    ).start()


@router.post("/signup")
def signup(body: dict, request: Request, db: Session = Depends(get_db)):
    enforce_rate_limit(request, "rider_signup_ip", settings.RATE_LIMIT_RIDER_SIGNUP_PER_HOUR, window_seconds=3600)
    name = _valid_name(body.get("name"))
    phone = normalize_phone(body.get("phone"))
    if not phone:
        raise _bad("Enter a valid 10-digit phone number.")
    upi = _valid_upi(body.get("upi_id"))
    password = body.get("password") if isinstance(body.get("password"), str) else ""
    problem = validate_new_password(password)
    if problem:
        raise _bad(problem)
    taken = HTTPException(status_code=409, detail="This phone number is already registered. Sign in instead.")
    if db.query(Rider.id).filter(Rider.phone == phone).first():
        raise taken
    rider = Rider(name=name, phone=phone, upi_id=upi, hashed_password=hash_password(password), status="pending")
    db.add(rider)
    try:
        db.commit()
    except IntegrityError:           # the same number signed up a moment ago from another phone
        db.rollback()
        raise taken
    _tell_admin(rider.id, f"{name} ({phone}) wants to deliver. Open /admin to approve.")
    return {"status": "pending"}


@router.post("/login")
def login(body: dict, request: Request, db: Session = Depends(get_db)):
    global _dummy_hash
    phone = normalize_phone(body.get("phone"))
    password = body.get("password") if isinstance(body.get("password"), str) else ""
    account = f"rider:{phone or 'invalid'}"
    check_login_allowed(request, account)
    rider = db.query(Rider).filter(Rider.phone == phone).first() if phone else None
    if rider is None:
        if _dummy_hash is None:
            _dummy_hash = hash_password("not-a-real-password")
        verify_password(password, _dummy_hash)          # same time as a real check: no hint about which phones exist
        record_login_failure(request, account)
        raise HTTPException(status_code=401, detail=_WRONG)
    if not verify_password(password, rider.hashed_password):
        record_login_failure(request, account)
        raise HTTPException(status_code=401, detail=_WRONG)
    # The password is right, so it is safe to say where the rider stands.
    if rider.status == "pending":
        raise HTTPException(status_code=403, detail="Your sign-up is waiting for approval. Please try again later.")
    if rider.status == "rejected":
        raise HTTPException(status_code=403, detail="Your sign-up was not approved.")
    if rider.status != "active":
        raise HTTPException(status_code=403, detail="Your account is suspended. Please contact Varna.")
    clear_login_failures(request, account)
    rider.last_login_at = datetime.utcnow()
    db.commit()
    return {"access_token": riders.make_rider_token(rider), "token_type": "bearer", "name": rider.name}


@router.get("/me")
def me(rider: Rider = Depends(riders.get_current_rider), db: Session = Depends(get_db)):
    return riders.me_dict(db, rider)


def _check_password(request: Request, rider: Rider, password) -> None:
    """For changes that could redirect the money or lock the rider out: the current password again, with the same
    wrong-password limit as signing in, so a phone left open (or a stolen token) cannot be used to guess it."""
    account = f"rider:{rider.phone}"
    check_login_allowed(request, account)
    if not isinstance(password, str) or not verify_password(password, rider.hashed_password):
        record_login_failure(request, account)
        raise HTTPException(status_code=403, detail="Type your current password to change this.")
    clear_login_failures(request, account)


@router.patch("/me")
def update_me(body: dict, request: Request, rider: Rider = Depends(riders.get_current_rider), db: Session = Depends(get_db)):
    if "name" in body:
        rider.name = _valid_name(body["name"])
    if "upi_id" in body:
        upi = _valid_upi(body["upi_id"])
        if upi != rider.upi_id:
            _check_password(request, rider, body.get("password"))
            rider.upi_id = upi             # a withdrawal that is already waiting keeps the UPI ID it was made with
    db.commit()
    return riders.me_dict(db, rider)


@router.post("/password")
def change_password(body: dict, request: Request, rider: Rider = Depends(riders.get_current_rider), db: Session = Depends(get_db)):
    current = body.get("current_password")
    _check_password(request, rider, current)
    new = body.get("new_password") if isinstance(body.get("new_password"), str) else ""
    problem = validate_new_password(new, current_password=current)
    if problem:
        raise _bad(problem)
    rider.hashed_password = hash_password(new)
    db.commit()
    # every session that still holds the old password stops working, this one included: the page signs in again
    return {"ok": True, "access_token": riders.make_rider_token(rider), "token_type": "bearer"}


@router.get("/wallet")
def wallet(rider: Rider = Depends(riders.get_current_rider), db: Session = Depends(get_db)):
    return riders.wallet_dict(db, rider)


@router.post("/withdraw")
def withdraw(rider: Rider = Depends(riders.get_current_rider), db: Session = Depends(get_db)):
    try:
        w = riders.request_withdrawal(db, rider)
    except riders.WalletError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"withdrawal": riders.withdrawal_dict(w), "balance": riders.balance(db, rider.id)}
