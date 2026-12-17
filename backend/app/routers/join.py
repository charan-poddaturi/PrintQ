"""Shop owners sign up themselves: details + the onboarding fee paid by UPI. The platform admin checks the
payment and approves; until then the shop is hidden and the owner cannot sign in."""
import io
import re
import secrets
import threading
import unicodedata
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from slugify import slugify
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.alerts import send_admin_alert
from app.auth import hash_password, validate_new_password
from app.config import settings
from app.database import get_db
from app.models import Shop, User
from app.platform_settings import signup_terms
from app.ratelimit import enforce_rate_limit
from app.routers.admin import seed_shop_defaults
from app.textclean import clean_text

router = APIRouter(prefix="/api/join", tags=["join"])

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _phone10(raw) -> str:
    digits = "".join(str(unicodedata.digit(ch, 0)) if not ch.isascii() else ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def _free_slug(db: Session, name: str) -> str:
    base = slugify(name)[:40] or "shop"
    slug, n = base, 1
    while db.query(Shop.id).filter(Shop.slug == slug).first():
        n += 1
        slug = f"{base}-{n}" if n < 50 else f"{base}-{secrets.token_hex(2)}"
    return slug


@router.get("/info")
def join_info(db: Session = Depends(get_db)):
    return signup_terms(db)


@router.get("/qr.svg")
def join_qr(db: Session = Depends(get_db)):
    """UPI QR for the onboarding fee, for owners who open this page on a PC."""
    terms = signup_terms(db)
    if not terms["open"]:
        raise HTTPException(status_code=404, detail="Signups are not open")
    import qrcode
    import qrcode.image.svg
    uri = (f"upi://pay?pa={urllib.parse.quote(terms['upi_id'])}&pn={urllib.parse.quote(terms['payee_name'])}"
           f"&am={float(terms['fee']):.2f}&cu=INR&tn=PrintQ-signup")
    buf = io.BytesIO()
    qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, border=2).save(buf)
    return Response(content=buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


def _tell_admin(shop_id: int, text: str) -> None:
    # In a thread: if Telegram is slow, the owner's screen must not wait for it.
    threading.Thread(
        target=lambda: send_admin_alert(f"signup-{shop_id}", "New shop signup", text, cooldown_sec=0),
        daemon=True,
    ).start()


@router.post("/signup")
def signup(body: dict, request: Request, db: Session = Depends(get_db)):
    enforce_rate_limit(request, "join_ip", settings.RATE_LIMIT_JOIN_PER_HOUR, window_seconds=3600)
    terms = signup_terms(db)
    if not terms["open"]:
        raise HTTPException(status_code=409, detail="Signups are not open yet. Please try again later.")

    name = clean_text(body.get("shop_name") or "", 60)
    owner_name = clean_text(body.get("owner_name") or "", 60)
    email = str(body.get("email") or "").strip().lower()
    phone = _phone10(body.get("phone"))
    password = str(body.get("password") or "")
    utr = re.sub(r"[\s-]", "", str(body.get("utr") or "")).upper()

    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Enter your shop name.")
    if not _EMAIL.match(email) or len(email) > 120:
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    if not phone:
        raise HTTPException(status_code=422, detail="Enter a valid 10-digit phone number.")
    problem = validate_new_password(password, email=email)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    if not re.fullmatch(r"[A-Z0-9]{8,24}", utr):
        raise HTTPException(status_code=422, detail="Enter the payment ID (UTR) shown in your UPI app after paying.")

    if db.query(User.id).filter(func.lower(User.email) == email).first() or \
            db.query(Shop.id).filter(func.lower(Shop.owner_email) == email).first():
        raise HTTPException(status_code=409, detail="That email is already registered. Sign in at /dashboard instead.")
    if db.query(Shop.id).filter(Shop.onboarding_utr == utr).first():
        raise HTTPException(status_code=409, detail="This payment ID was already used. Check the ID in your UPI app.")

    shop = Shop(
        name=name, slug=_free_slug(db, name), owner_email=email, api_key=secrets.token_hex(32),
        commission_pct=float(settings.PLATFORM_COMMISSION_PCT), plan="basic", is_active=False,
        signup_status="pending", owner_name=owner_name or None, owner_phone=phone,
        onboarding_fee=float(terms["fee"]), onboarding_utr=utr,
    )
    db.add(shop)
    db.flush()
    db.add(User(shop_id=shop.id, email=email, hashed_password=hash_password(password), role="owner", is_active=True))
    seed_shop_defaults(db, shop.id)
    db.commit()
    _tell_admin(shop.id, f"{shop.name} ({owner_name or 'owner'}, {phone}) paid Rs.{terms['fee']} - payment ID {utr}. Open /admin to approve.")
    return {"status": "pending", "slug": shop.slug}
