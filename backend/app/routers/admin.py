import secrets
import string
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func
from sqlalchemy.orm import Session
from slugify import slugify

from app.database import get_db
from app.models import Shop, User, Job, CommissionLedger, PaperOption, BindingOption, PricingRule, Settlement
from app.auth import (
    clear_admin_cookies,
    get_current_user,
    require_admin,
    hash_password,
    verify_password,
    create_access_token,
    password_fingerprint,
    set_admin_cookie,
    validate_new_password,
)
from app.ratelimit import check_login_allowed, record_login_failure, clear_login_failures
from app.schemas import LoginRequest
from app.config import settings
from app import shopdelete
from app.textclean import clean_text, normalize_email, normalize_phone

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.post("/login")
def admin_login(body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    email = body.email.strip().lower()   # phones capitalise the first letter; sign-ups store lower case
    check_login_allowed(request, email)
    user = db.query(User).filter(func.lower(User.email) == email).first()
    if not user or not verify_password(body.password, user.hashed_password):
        record_login_failure(request, email)
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not user.is_active:
        raise HTTPException(status_code=401, detail="Account inactive")
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Platform admin account required")
    clear_login_failures(request, email)

    token = create_access_token({
        "sub": user.email, "role": user.role, "shop_id": None,
        "pwv": password_fingerprint(user.hashed_password),
    })
    set_admin_cookie(response, request, token)
    return {"ok": True, "role": user.role, "email": user.email}


@router.get("/session")
def admin_session(request: Request, db: Session = Depends(get_db)):
    """Quiet 'am I already signed in?' check for the admin page (always 200, so the
    browser console stays clean when nobody is signed in)."""
    try:
        user = get_current_user(request=request, token=None, db=db)
    except HTTPException:
        return {"logged_in": False}
    except Exception:
        return {"logged_in": False}
    return {"logged_in": bool(user and user.role == "admin")}


def _new_temp_password() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(12))


@router.post("/logout")
def admin_logout(response: Response):
    clear_admin_cookies(response)
    return {"ok": True}


# ---------------------------------------------------------------------------
# POST "/shops" — create shop
# ---------------------------------------------------------------------------

def seed_shop_defaults(db: Session, shop_id: int) -> None:
    """Sensible default paper, binding and price rules, so a new shop can take orders on day one."""
    for po in [
        PaperOption(shop_id=shop_id, name="Normal 70gsm", gsm=70, is_glossy=False, sort_order=0),
        PaperOption(shop_id=shop_id, name="Normal 80gsm", gsm=80, is_glossy=False, sort_order=1),
        PaperOption(shop_id=shop_id, name="Glossy 130gsm", gsm=130, is_glossy=True, sort_order=2),
    ]:
        db.add(po)

    for bo in [
        BindingOption(shop_id=shop_id, name="Spiral", price=50.0, sort_order=0),
        BindingOption(shop_id=shop_id, name="Stapling", price=10.0, sort_order=1),
        BindingOption(shop_id=shop_id, name="Comb", price=40.0, sort_order=2),
        BindingOption(shop_id=shop_id, name="Wiro", price=60.0, sort_order=3),
    ]:
        db.add(bo)

    for cm, si, sz, pr in [
        ("bw", "single", "A4", 1.50),
        ("bw", "double", "A4", 2.50),
        ("color", "single", "A4", 8.00),
        ("color", "double", "A4", 15.00),
        ("bw", "single", "A3", 3.00),
        ("color", "single", "A3", 15.00),
        ("bw", "single", "A5", 1.00),
        ("color", "single", "A5", 5.00),
        ("bw", "double", "A5", 1.80),
        ("color", "double", "A5", 9.00),
    ]:
        db.add(PricingRule(shop_id=shop_id, color_mode=cm, sides=si, paper_size=sz, price_per_page=pr))


# ---------------------------------------------------------------------------
# The terms agreed with each owner (checked before anything is saved)
# ---------------------------------------------------------------------------

def _terms_error(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def _valid_commission(value) -> float:
    try:
        pct = float(value)
    except (TypeError, ValueError):
        raise _terms_error("Commission % must be a number.")
    if isinstance(value, bool) or not 0 <= pct <= 50:       # also refuses nan
        raise _terms_error("Commission % must be between 0 and 50.")
    return pct


def _valid_fee(value):
    """Setup fee in rupees. Empty means 'no fee' (None)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        fee = float(value)
    except (TypeError, ValueError):
        raise _terms_error("Setup fee must be a number.")
    if isinstance(value, bool) or not 0 <= fee <= 100000:   # also refuses nan
        raise _terms_error("Setup fee must be between 0 and 100000.")
    return fee


def _valid_phone(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    phone = normalize_phone(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    if not phone:
        raise _terms_error("Enter a valid 10-digit phone number.")
    return phone


def _valid_address(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise _terms_error("Address must be text.")
    return clean_text(value, 200) or None


def _valid_flag(value, label: str) -> bool:
    if not isinstance(value, bool):
        raise _terms_error(f"{label} must be true or false.")
    return value


def _valid_shop_name(value) -> str:
    name = clean_text(value, 60) if isinstance(value, str) else ""
    if not name:
        raise _terms_error("Shop name is required.")
    return name


def _terms_out(shop: Shop) -> dict:
    from app.platform_settings import fee_fields
    return {
        "address": shop.address,
        "phone": shop.owner_phone,
        "owner_name": shop.owner_name,
        "commission_pct": shop.commission_pct,
        "terms_accepted_at": shop.terms_accepted_at.isoformat() if shop.terms_accepted_at else None,
        **fee_fields(shop),
    }



@router.post("/shops")
def create_shop(
    body: dict,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    name = clean_text(body.get("name") or "", 60) if isinstance(body.get("name"), str) else ""
    owner_email = normalize_email(body.get("owner_email"))
    slug = body.get("slug")
    commission_pct = body.get("commission_pct")
    address = _valid_address(body.get("address"))
    phone = _valid_phone(body.get("phone"))
    fee = _valid_fee(body.get("onboarding_fee"))
    paid_now = _valid_flag(body["onboarding_paid"], "onboarding_paid") if "onboarding_paid" in body else False
    plan = body.get("plan")
    plan = clean_text(plan, 30) if isinstance(plan, str) and plan.strip() else "trial"

    if not name or not body.get("owner_email"):
        raise HTTPException(status_code=422, detail="name and owner_email are required")
    if not owner_email:
        raise HTTPException(status_code=422, detail="Enter a valid owner email address.")

    if commission_pct is None:
        commission_pct = settings.PLATFORM_COMMISSION_PCT
    else:
        commission_pct = _valid_commission(commission_pct)

    slug = slugify(str(slug)) if slug else slugify(name)
    if not slug:
        raise HTTPException(status_code=422, detail="Could not make a web address from that name. Use letters or numbers.")
    if db.query(User.id).filter(func.lower(User.email) == owner_email).first():
        raise HTTPException(status_code=409, detail=f"Email '{owner_email}' already exists")

    # Ensure slug uniqueness
    existing = db.query(Shop).filter(Shop.slug == slug).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Slug '{slug}' already exists")

    # Generate a temporary password for the owner
    temp_password = _new_temp_password()

    shop = Shop(
        name=name,
        slug=slug,
        owner_email=owner_email,
        commission_pct=commission_pct,
        plan=plan,
        is_active=True,
        address=address,
        owner_phone=phone,
        onboarding_fee=fee,
        onboarding_paid_at=datetime.utcnow() if paid_now else None,
    )
    db.add(shop)
    db.flush()  # get shop.id

    owner_user = User(
        shop_id=shop.id,
        email=owner_email,
        hashed_password=hash_password(temp_password),
        role="owner",
        is_active=True,
    )
    db.add(owner_user)

    seed_shop_defaults(db, shop.id)

    db.commit()
    db.refresh(shop)

    from app.auth import generate_pairing_code
    p_code, p_exp = generate_pairing_code(shop, db)
    return {
        "id": shop.id,
        "name": shop.name,
        "slug": shop.slug,
        "owner_email": shop.owner_email,
        "plan": shop.plan,
        "is_active": shop.is_active,
        **_terms_out(shop),
        "pairing_code": p_code,
        "pairing_code_expires_at": p_exp.isoformat(),
        "temp_password": temp_password,
        "created_at": shop.created_at.isoformat() if shop.created_at else None,
    }


@router.post("/shops/{shop_id}/reset-owner-password")
def admin_reset_owner_password(
    shop_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Forgot-password for a shop owner: set a new temporary password and show it once.
    Anyone still signed in with the old password is signed out."""
    shop = db.query(Shop).filter(Shop.id == shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    shop_users = db.query(User).filter(User.shop_id == shop_id, User.role != "admin").order_by(User.id)
    owner = shop_users.filter(User.role.in_(("owner", "shop_owner"))).first() or shop_users.first()
    if not owner:
        raise HTTPException(status_code=404, detail="This shop has no owner account")
    temp_password = _new_temp_password()
    owner.hashed_password = hash_password(temp_password)
    db.commit()
    return {"shop_id": shop.id, "owner_email": owner.email, "temp_password": temp_password}


@router.post("/shops/{shop_id}/agent-download")
def admin_shop_pc_app_link(
    shop_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """A 10-minute link that downloads the shop PC app for this shop (for setting up a shop PC in person)."""
    shop = db.query(Shop).filter(Shop.id == shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    from app.agent_bundle import download_link
    return download_link(shop.id)


@router.post("/shops/{shop_id}/pairing-code")
def admin_generate_pairing_code(
    shop_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Generate and show a fresh random 15-minute one-time pairing code for a shop."""
    shop = db.query(Shop).filter(Shop.id == shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    from app.auth import generate_pairing_code
    code, exp = generate_pairing_code(shop, db)
    return {
        "shop_id": shop.id,
        "pairing_code": code,
        "expires_at": exp.isoformat(),
        "ttl_minutes": 15,
    }


@router.post("/shops/{shop_id}/agent-key/reset")
def admin_reset_agent_key(
    shop_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Cut the shop PC off at once: its key stops working until the PC pairs again (for a lost or shared zip or PC)."""
    from app import agentkeys
    from app.models import AuditLog

    shop = db.query(Shop).filter(Shop.id == shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    agentkeys.clear_key(shop)
    db.add(AuditLog(shop_id=shop.id, user_id=admin.id, action="agent_key_reset", detail='{"by": "admin"}'))
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# GET "/shops" — list all shops
# ---------------------------------------------------------------------------

@router.get("/shops")
def list_shops(
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from datetime import datetime
    now = datetime.utcnow()
    shops = db.query(Shop).filter(Shop.signup_status != "pending", Shop.archived_at.is_(None)).order_by(Shop.created_at.desc()).all()
    result = []
    for shop in shops:
        job_count = db.query(Job).filter(Job.shop_id == shop.id).count()
        active = bool(shop.pairing_code_hash and shop.pairing_code_expires_at and shop.pairing_code_expires_at > now)
        result.append({
            "id": shop.id,
            "name": shop.name,
            "slug": shop.slug,
            "owner_email": shop.owner_email,
            "is_active": shop.is_active,
            "signup_status": shop.signup_status,
            "plan": shop.plan,
            "plan_expiry": shop.plan_expiry.isoformat() if shop.plan_expiry else None,
            **_terms_out(shop),
            "delivery_allowed": bool(shop.delivery_allowed),
            "delivery_on": bool(shop.delivery_on),
            "pairing_code_active": active,
            "pairing_code_expires_at": shop.pairing_code_expires_at.isoformat() if active else None,
            "job_count": job_count,
            "created_at": shop.created_at.isoformat() if shop.created_at else None,
        })
    return result


# ---------------------------------------------------------------------------
# PATCH "/shops/{shop_id}" — update shop
# ---------------------------------------------------------------------------

@router.patch("/shops/{shop_id}")
def update_shop(
    shop_id: int,
    body: dict,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    shop = shopdelete.live_shop(db, shop_id)       # a deleted shop can never be switched back on

    # Check every value first, then apply, so a bad value never leaves half the changes saved.
    changes: dict = {}
    if "name" in body:
        changes["name"] = _valid_shop_name(body["name"])
    if "address" in body:
        changes["address"] = _valid_address(body["address"])
    if "phone" in body:
        changes["owner_phone"] = _valid_phone(body["phone"])
    if "commission_pct" in body:
        changes["commission_pct"] = _valid_commission(body["commission_pct"])
    if "onboarding_fee" in body:
        changes["onboarding_fee"] = _valid_fee(body["onboarding_fee"])
    if "delivery_allowed" in body:
        allowed = _valid_flag(body["delivery_allowed"], "delivery_allowed")
        changes["delivery_allowed"] = allowed
        if not allowed:
            changes["delivery_on"] = False         # taking delivery away stops it at once; the shop's places are kept
    if "onboarding_paid" in body:
        paid = _valid_flag(body["onboarding_paid"], "onboarding_paid")
        if not paid:
            changes["onboarding_paid_at"] = None
        elif shop.onboarding_paid_at is None:            # marking an already-paid fee paid again keeps the first date
            changes["onboarding_paid_at"] = datetime.utcnow()
    if "plan_expiry" in body:
        raw = body["plan_expiry"]
        if raw is None:
            changes["plan_expiry"] = None
        else:
            try:
                changes["plan_expiry"] = datetime.fromisoformat(str(raw))
            except ValueError:
                raise HTTPException(status_code=422, detail="Invalid plan_expiry format")

    if "is_active" in body:
        shop.is_active = bool(body["is_active"])
        if shop.is_active and shop.signup_status != "active":
            shop.signup_status = "active"      # enabling a signup by hand counts as approving it
    if "plan" in body:
        shop.plan = body["plan"]
    for field, value in changes.items():
        setattr(shop, field, value)

    db.commit()
    db.refresh(shop)
    return {
        "id": shop.id,
        "name": shop.name,
        "slug": shop.slug,
        "is_active": shop.is_active,
        "plan": shop.plan,
        "plan_expiry": shop.plan_expiry.isoformat() if shop.plan_expiry else None,
        **_terms_out(shop),
        "delivery_allowed": bool(shop.delivery_allowed),
        "delivery_on": bool(shop.delivery_on),
    }


# ---------------------------------------------------------------------------
# Deleting a shop: GET .../delete-check says what is possible, POST .../delete does it (see app/shopdelete.py)
# ---------------------------------------------------------------------------

@router.get("/shops/{shop_id}/delete-check")
def shop_delete_check(
    shop_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return shopdelete.delete_check(db, shopdelete.live_shop(db, shop_id))


@router.post("/shops/{shop_id}/delete")
def delete_shop(
    shop_id: int,
    body: dict,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Archive (default) or erase a shop. The admin must type the shop's name; nothing is deleted while orders are open."""
    shop = shopdelete.live_shop(db, shop_id)
    mode = body.get("mode", "archive")
    if mode not in ("archive", "erase"):
        raise HTTPException(status_code=422, detail="mode must be 'archive' or 'erase'")
    if not shopdelete.names_match(body.get("confirm_name"), shop.name):
        raise HTTPException(status_code=422, detail="Type the shop's name exactly to confirm.")
    check = shopdelete.delete_check(db, shop)
    if not check["can_delete"]:
        raise HTTPException(status_code=409, detail=" ".join(check["blockers"]))
    if mode == "erase" and not check["can_erase"]:
        raise HTTPException(status_code=409, detail=" ".join(check["erase_blockers"]))
    if mode == "archive":
        removed = shopdelete.archive_shop(db, shop, admin)
    else:
        removed = shopdelete.erase_shop(db, shop, admin)
    return {"ok": True, "mode": mode, "files_removed": removed}


# ---------------------------------------------------------------------------
# POST "/shops/{shop_id}/users" — add user to shop
# ---------------------------------------------------------------------------

@router.post("/shops/{shop_id}/users")
def add_user_to_shop(
    shop_id: int,
    body: dict,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    shop = db.query(Shop).filter(Shop.id == shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")

    email = normalize_email(body.get("email"))
    password = body.get("password")
    role = body.get("role", "staff")

    if not email or not isinstance(password, str) or not password:
        raise HTTPException(status_code=422, detail="A valid email and a password are required")
    if role not in ("owner", "staff"):
        raise HTTPException(status_code=422, detail="role must be 'owner' or 'staff'")
    problem = validate_new_password(password, email=email)
    if problem:
        raise HTTPException(status_code=422, detail=problem)

    existing = db.query(User).filter(func.lower(User.email) == email).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Email '{email}' already exists")

    user = User(
        shop_id=shop_id,
        email=email,
        hashed_password=hash_password(password),
        role=role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {
        "id": user.id,
        "email": user.email,
        "role": user.role,
        "shop_id": user.shop_id,
        "is_active": user.is_active,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


# ---------------------------------------------------------------------------
# GET "/commission" — aggregate commission data
# ---------------------------------------------------------------------------

@router.get("/commission")
def get_commission(
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    collected_jobs = db.query(Job).filter(Job.status == "collected").all()
    total_gmv = round(sum(j.total_price for j in collected_jobs), 2)

    shops = db.query(Shop).filter(Shop.signup_status != "pending").all()
    per_shop = []
    total_commission = 0.0
    for shop in shops:
        shop_jobs = [j for j in collected_jobs if j.shop_id == shop.id]
        gmv = round(sum(j.total_price for j in shop_jobs), 2)

        # Ledger entries anchored to collected jobs only (settled rows stay immutable)
        ledger_entries = (
            db.query(CommissionLedger)
            .join(Job, CommissionLedger.job_id == Job.id)
            .filter(CommissionLedger.shop_id == shop.id, Job.status == "collected")
            .all()
        )
        pending = round(
            sum(e.commission_amount for e in ledger_entries if e.status == "pending"), 2
        )
        settled = round(
            sum(e.commission_amount for e in ledger_entries if e.status == "settled"), 2
        )
        commission = round(pending + settled, 2) if ledger_entries else round(
            sum(j.commission_amount for j in shop_jobs), 2
        )
        total_commission += commission

        per_shop.append({
            "shop_id": shop.id,
            "shop_name": shop.name,
            "archived": shop.archived_at is not None,
            "gmv": gmv,
            "commission": commission,
            "pending": pending,
            "settled": settled,
        })

    return {
        "total_gmv": total_gmv,
        "total_commission": round(total_commission, 2),
        "per_shop": per_shop,
    }


@router.post("/shops/{shop_id}/settle-commission")
def settle_shop_commission(
    shop_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Mark all pending collected-job commission entries for a shop as settled."""
    shop = db.query(Shop).filter(Shop.id == shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")

    pending_entries = (
        db.query(CommissionLedger)
        .join(Job, CommissionLedger.job_id == Job.id)
        .filter(
            CommissionLedger.shop_id == shop_id,
            CommissionLedger.status == "pending",
            Job.status == "collected",
        )
        .all()
    )
    if not pending_entries:
        return {"ok": True, "settled_amount": 0.0, "entries_settled": 0}

    now = datetime.utcnow()
    period_start = min(e.created_at for e in pending_entries if e.created_at) or now
    total_settled = round(sum(e.commission_amount for e in pending_entries), 2)

    for e in pending_entries:
        e.status = "settled"

    db.add(Settlement(
        shop_id=shop_id,
        period_start=period_start,
        period_end=now,
        total_commission=total_settled,
        status="paid",
        paid_at=now,
    ))
    db.commit()
    return {
        "ok": True,
        "shop_id": shop_id,
        "settled_amount": total_settled,
        "entries_settled": len(pending_entries),
    }


# ---------------------------------------------------------------------------
# Platform settings (UPI ID that receives the onboarding fee) and pending signups
# ---------------------------------------------------------------------------

@router.get("/platform")
def get_platform(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    from app.platform_settings import signup_terms
    return signup_terms(db)


@router.put("/platform")
def put_platform(body: dict, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    from app.platform_settings import set_setting, signup_terms
    if "upi_id" in body:
        upi = str(body["upi_id"] or "").strip()
        if upi and ("@" not in upi or " " in upi):
            raise HTTPException(status_code=422, detail="Invalid UPI ID (expected something like name@okbank)")
        set_setting(db, "upi_id", upi)
    if "payee_name" in body:
        name = str(body["payee_name"] or "").strip()[:40]
        set_setting(db, "payee_name", name or "Varna")
    if "onboarding_fee" in body:
        try:
            fee = float(body["onboarding_fee"])
        except (TypeError, ValueError):
            fee = 0.0
        if not 1 <= fee <= 100000:
            raise HTTPException(status_code=422, detail="onboarding_fee must be between 1 and 100000")
        set_setting(db, "onboarding_fee", str(fee))
    db.commit()
    return signup_terms(db)


@router.get("/signups")
def list_signups(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Shop owners who signed up and paid by UPI, waiting for you to check the payment."""
    rows = db.query(Shop).filter(Shop.signup_status == "pending").order_by(Shop.created_at.asc()).all()
    return [{
        "id": s.id, "name": s.name, "slug": s.slug, "owner_name": s.owner_name, "owner_email": s.owner_email,
        "phone": s.owner_phone, "fee": s.onboarding_fee, "utr": s.onboarding_utr, "commission_pct": s.commission_pct,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    } for s in rows]


def _pending_signup(shop_id: int, db: Session) -> Shop:
    shop = db.query(Shop).filter(Shop.id == shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Signup not found")
    if shop.signup_status != "pending":
        raise HTTPException(status_code=409, detail="This signup was already decided")
    return shop


@router.post("/signups/{shop_id}/approve")
def approve_signup(shop_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Payment checked: the shop goes live. The result has the one-time code for connecting the shop PC."""
    from app.auth import generate_pairing_code
    shop = _pending_signup(shop_id, db)
    shop.is_active = True
    shop.signup_status = "active"
    shop.signup_note = None
    shop.onboarding_paid_at = datetime.utcnow()      # approving means the admin saw the payment
    db.commit()
    code, expires = generate_pairing_code(shop, db)
    return {
        "id": shop.id, "name": shop.name, "slug": shop.slug, "owner_name": shop.owner_name,
        "owner_email": shop.owner_email, "phone": shop.owner_phone,
        "pairing_code": code, "pairing_code_expires_at": expires.isoformat(),
    }


@router.post("/signups/{shop_id}/reject")
def reject_signup(shop_id: int, body: dict | None = None, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    shop = _pending_signup(shop_id, db)
    shop.signup_status = "rejected"
    shop.signup_note = (str((body or {}).get("reason") or "").strip()[:200]) or None
    shop.is_active = False
    db.commit()
    return {"id": shop.id, "signup_status": shop.signup_status}
