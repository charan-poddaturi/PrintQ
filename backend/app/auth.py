import hashlib
import hmac
import re
import secrets
import time
import bcrypt as _bcrypt
import jwt
from jwt import PyJWTError
from datetime import datetime, timedelta, timezone
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from app.database import get_db
from app.config import settings
from app.safecmp import safe_equal

ADMIN_COOKIE_NAME = "varna_admin_session"
# Before the rename the session cookie and the CSRF header carried the old product name. A browser that is still
# signed in (the session lasts 24 h) or a tab opened before the upgrade keeps working; after a day the two legacy
# names can simply be deleted. Nothing new is ever written under them.
LEGACY_ADMIN_COOKIE_NAME = "printq_admin_session"
CSRF_HEADER_VALUES = ("Varna", "PrintQ")


def admin_cookie_token(request: Request) -> str | None:
    return request.cookies.get(ADMIN_COOKIE_NAME) or request.cookies.get(LEGACY_ADMIN_COOKIE_NAME)


def clear_admin_cookies(response) -> None:
    for name in (ADMIN_COOKIE_NAME, LEGACY_ADMIN_COOKIE_NAME):
        response.delete_cookie(key=name, path="/")


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/dashboard/auth/login", auto_error=False)
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 24


def hash_password(password: str) -> str:
    return _bcrypt.hashpw(password.encode(), _bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return _bcrypt.checkpw(plain.encode(), hashed.encode())
    except Exception:
        return False


MIN_PASSWORD_LEN = 8
MAX_PASSWORD_BYTES = 72  # bcrypt only uses the first 72 bytes


def password_fingerprint(hashed_password: str) -> str:
    """Short, non-reversible tag of the current password. It is stored in every sign-in token,
    so changing or resetting a password signs out every other device that still holds the old one."""
    return hashlib.sha256((hashed_password or "").encode()).hexdigest()[:16]


def validate_new_password(new_password: str, current_password: str | None = None, email: str | None = None) -> str | None:
    """Return a plain-language problem with the new password, or None when it is fine."""
    pw = new_password or ""
    if len(pw) < MIN_PASSWORD_LEN:
        return f"The new password must be at least {MIN_PASSWORD_LEN} characters."
    if len(pw.encode("utf-8")) > MAX_PASSWORD_BYTES:
        return f"The new password is too long (at most {MAX_PASSWORD_BYTES} characters)."
    if not pw.strip():
        return "The new password cannot be only spaces."
    if current_password is not None and pw == current_password:
        return "The new password must be different from the current one."
    if email and pw.strip().lower() == email.strip().lower():
        return "The password cannot be your email address."
    return None


def set_admin_cookie(response, request: Request, token: str) -> None:
    is_https = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() == "https"
    )
    response.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=24 * 3600,
        path="/",
    )
    response.delete_cookie(key=LEGACY_ADMIN_COOKIE_NAME, path="/")


def create_access_token(data: dict, hours: int | None = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(hours=hours or ACCESS_TOKEN_EXPIRE_HOURS)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]}
        )
        return payload
    except PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


def get_current_user(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    from app.models import User

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    used_cookie = False
    if not token:
        token = admin_cookie_token(request)
        used_cookie = bool(token)
    if not token:
        raise credentials_exception
    if used_cookie and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if request.headers.get("x-requested-with") not in CSRF_HEADER_VALUES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing CSRF protection header",
            )
    payload = decode_access_token(token)
    if payload.get("typ") == "rider":
        # A delivery rider's token opens the rider page and nothing else (see app/riders.py).
        raise credentials_exception
    email: str = payload.get("sub")
    if email is None:
        raise credentials_exception

    user = db.query(User).filter(User.email == email).first()
    if user is None:
        raise credentials_exception
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Inactive user",
        )
    claim = payload.get("pwv")
    # Tokens made before this check existed carry no claim and stay valid until they expire (24 h).
    if claim is not None and not safe_equal(str(claim), password_fingerprint(user.hashed_password)):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your password was changed. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def require_admin(user=Depends(get_current_user)):
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return user


def sign_file_token(file_id: int, expires_seconds: int = 3600) -> tuple[str, int]:
    """Generate an HMAC signature and expiry timestamp for short-lived thumbnail access."""
    exp = int(time.time()) + expires_seconds
    msg = f"{file_id}:{exp}".encode()
    sig = hmac.new(settings.SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()
    return sig, exp


def verify_file_token(file_id: int, sig: str, exp: int) -> bool:
    """Verify short-lived HMAC signature for thumbnail access."""
    if not sig or exp < int(time.time()):
        return False
    expected = hmac.new(
        settings.SECRET_KEY.encode(), f"{file_id}:{exp}".encode(), hashlib.sha256
    ).hexdigest()
    return safe_equal(expected, sig)


def sign_agent_download(shop_id: int, expires_seconds: int = 600) -> tuple[str, int]:
    """Signature for the short-lived link that downloads one shop's PC app (the zip has the shop's key inside)."""
    exp = int(time.time()) + expires_seconds
    sig = hmac.new(settings.SECRET_KEY.encode(), f"agentdl:{shop_id}:{exp}".encode(), hashlib.sha256).hexdigest()
    return sig, exp


def verify_agent_download(shop_id: int, sig: str, exp: int) -> bool:
    if not sig or exp < int(time.time()):
        return False
    expected = hmac.new(settings.SECRET_KEY.encode(), f"agentdl:{shop_id}:{exp}".encode(), hashlib.sha256).hexdigest()
    return safe_equal(expected, sig)


PAIRING_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # excludes 0, O, 1, I, L
PAIRING_SECRET_LEN = 8
PAIRING_TTL_MINUTES = 15
PAIRING_MAX_FAILURES = 5
PAIRING_LOCKOUT_MINUTES = 15


def _hash_pairing_secret(shop_id: int, secret_norm: str) -> str:
    msg = f"pair:{shop_id}:{secret_norm}".encode("utf-8")
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def parse_pairing_code(code: str) -> tuple[int, str] | None:
    """Parse PQ-<shop_id>-<secret> in any form (lowercase, spaces, or no dashes) strictly as ASCII."""
    raw = str(code or "").strip()
    if not raw or not raw.isascii():
        return None
    up = raw.upper()
    m = re.match(r"^PQ[-\s]*(\d+)[-\s]+([A-Z0-9\s-]+)$", up)
    if m:
        secret_norm = re.sub(r"[\s-]+", "", m.group(2))
        if len(secret_norm) != PAIRING_SECRET_LEN or not secret_norm.isalnum():
            return None
        return int(m.group(1)), secret_norm

    compact = re.sub(r"[\s-]+", "", up)
    if not compact.startswith("PQ") or len(compact) < 2 + 1 + PAIRING_SECRET_LEN:
        return None
    rest = compact[2:]
    if not rest.isalnum():
        return None
    shop_part = rest[:-PAIRING_SECRET_LEN]
    secret_norm = rest[-PAIRING_SECRET_LEN:]
    if not shop_part.isdigit():
        return None
    return int(shop_part), secret_norm


def parse_pairing_shop_id(code: str) -> int | None:
    """Extract numeric shop_id prefix for diagnostics/routing, or None."""
    parsed = parse_pairing_code(code)
    return parsed[0] if parsed is not None else None


def generate_pairing_code(shop, db, ttl_minutes: int = PAIRING_TTL_MINUTES) -> tuple[str, datetime]:
    """Mint a random 8-char one-time pairing code (no look-alikes), store hashed. 15 minutes unless told otherwise."""
    secret = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(PAIRING_SECRET_LEN))
    expires_at = datetime.utcnow() + timedelta(minutes=ttl_minutes)
    shop.pairing_code_hash = _hash_pairing_secret(shop.id, secret)
    shop.pairing_code_expires_at = expires_at
    shop.pairing_failed_attempts = 0
    shop.pairing_locked_until = None
    db.commit()
    return f"PQ-{shop.id}-{secret[:4]}-{secret[4:]}", expires_at


def _record_pairing_ip_failure(db: Session, ip_key: str, now: datetime) -> None:
    """Increment per-IP failed attempt counter and lock only that IP on >= 5 bad code guesses."""
    from app.models import PairingLockout

    lock_row = db.query(PairingLockout).filter(PairingLockout.ip == ip_key).first()
    if lock_row is None:
        lock_row = PairingLockout(ip=ip_key, failed_attempts=1, updated_at=now)
        db.add(lock_row)
    else:
        if lock_row.locked_until and lock_row.locked_until <= now:
            lock_row.failed_attempts = 0
            lock_row.locked_until = None
        lock_row.failed_attempts = (lock_row.failed_attempts or 0) + 1
        lock_row.updated_at = now
    if lock_row.failed_attempts >= PAIRING_MAX_FAILURES:
        lock_row.locked_until = now + timedelta(minutes=PAIRING_LOCKOUT_MINUTES)
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed pairing attempts from this IP. Try again in 15 minutes.",
            headers={"Retry-After": str(PAIRING_LOCKOUT_MINUTES * 60)},
        )
    db.commit()


def verify_and_consume_pairing_code(code: str, db: Session, client_ip: str = "unknown"):
    """
    Validate a one-time pairing code cleanly against stored hash & 15m TTL, burn on first use,
    and enforce per-IP 5-failure lockout (never locking out the shop itself). Formatting mistakes
    and non-ASCII inputs return None cleanly (401) without counting toward lockout.
    """
    from app.models import PairingLockout, Shop

    ip_key = str(client_ip or "unknown").strip()[:64] or "unknown"
    now = datetime.utcnow()

    lock_row = db.query(PairingLockout).filter(PairingLockout.ip == ip_key).first()
    if lock_row and lock_row.locked_until and lock_row.locked_until > now:
        retry_sec = max(1, int((lock_row.locked_until - now).total_seconds()) + 1)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed pairing attempts from this IP. Try again in 15 minutes.",
            headers={"Retry-After": str(retry_sec)},
        )

    parsed = parse_pairing_code(code)
    if parsed is None:
        # Formatting mistake: reject with 401 without counting toward lockout.
        return None
    shop_id, secret_norm = parsed
    shop = db.query(Shop).filter(Shop.id == shop_id, Shop.is_active == True).first()
    if not shop:
        _record_pairing_ip_failure(db, ip_key, now)
        return None

    candidate_hash = _hash_pairing_secret(shop.id, secret_norm)
    matches = bool(
        shop.pairing_code_hash
        and shop.pairing_code_expires_at
        and shop.pairing_code_expires_at > now
        and hmac.compare_digest(shop.pairing_code_hash.encode("ascii"), candidate_hash.encode("ascii"))
    )

    if not matches:
        _record_pairing_ip_failure(db, ip_key, now)
        return None

    # Atomic single-use burn (safe under --workers 2 / concurrent Postgres)
    updated = (
        db.query(Shop)
        .filter(
            Shop.id == shop.id,
            Shop.is_active == True,
            Shop.pairing_code_hash == candidate_hash,
            Shop.pairing_code_expires_at > now,
        )
        .update(
            {
                Shop.pairing_code_hash: None,
                Shop.pairing_code_expires_at: None,
                Shop.pairing_failed_attempts: 0,
                Shop.pairing_locked_until: None,
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.commit()
        _record_pairing_ip_failure(db, ip_key, now)
        return None
    if lock_row:
        lock_row.failed_attempts = 0
        lock_row.locked_until = None
        lock_row.updated_at = now
    db.commit()
    db.refresh(shop)
    return shop
