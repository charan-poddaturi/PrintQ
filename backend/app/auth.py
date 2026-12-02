import hashlib
import hmac
import secrets
import time
import bcrypt as _bcrypt
from jose import JWTError, jwt
from datetime import datetime, timedelta
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from app.database import get_db
from app.config import settings

ADMIN_COOKIE_NAME = "printq_admin_session"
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


def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def get_current_user(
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
        token = request.cookies.get(ADMIN_COOKIE_NAME)
        used_cookie = bool(token)
    if not token:
        raise credentials_exception
    if used_cookie and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if request.headers.get("x-requested-with") != "PrintQ":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing CSRF protection header",
            )
    payload = decode_access_token(token)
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
    return hmac.compare_digest(expected, sig)


PAIRING_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # excludes 0, O, 1, I, L
PAIRING_SECRET_LEN = 8
PAIRING_TTL_MINUTES = 15
PAIRING_MAX_FAILURES = 5
PAIRING_LOCKOUT_MINUTES = 15


def _hash_pairing_secret(shop_id: int, secret_norm: str) -> str:
    msg = f"pair:{shop_id}:{secret_norm}".encode("utf-8")
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def parse_pairing_code(code: str) -> tuple[int, str] | None:
    """Parse PQ-<shop_id>-<secret> strictly as ASCII without raising on non-ASCII."""
    raw = str(code or "").strip()
    if not raw or not raw.isascii():
        return None
    parts = raw.upper().split("-")
    if len(parts) < 3 or parts[0] != "PQ" or not parts[1].isdigit():
        return None
    secret_norm = "".join(parts[2:])
    if len(secret_norm) < PAIRING_SECRET_LEN:
        return None
    return int(parts[1]), secret_norm


def parse_pairing_shop_id(code: str) -> int | None:
    """Extract numeric shop_id prefix for per-shop rate limiting, or None."""
    raw = str(code or "").strip()
    if not raw or not raw.isascii():
        return None
    parts = raw.upper().split("-")
    if len(parts) >= 2 and parts[0] == "PQ" and parts[1].isdigit():
        return int(parts[1])
    return None


def generate_pairing_code(shop, db) -> tuple[str, datetime]:
    """Mint a random 8-char one-time pairing code (no look-alikes), store hashed with 15m expiry."""
    secret = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(PAIRING_SECRET_LEN))
    expires_at = datetime.utcnow() + timedelta(minutes=PAIRING_TTL_MINUTES)
    shop.pairing_code_hash = _hash_pairing_secret(shop.id, secret)
    shop.pairing_code_expires_at = expires_at
    shop.pairing_failed_attempts = 0
    shop.pairing_locked_until = None
    db.commit()
    return f"PQ-{shop.id}-{secret[:4]}-{secret[4:]}", expires_at


def verify_and_consume_pairing_code(code: str, db):
    """
    Validate a one-time pairing code cleanly against stored hash & 15m TTL, burn on first use,
    and enforce per-shop 5-failure lockout. Non-ASCII inputs return None cleanly (never 500).
    """
    from app.models import Shop

    parsed = parse_pairing_code(code)
    if parsed is None:
        return None
    shop_id, secret_norm = parsed
    shop = db.query(Shop).filter(Shop.id == shop_id, Shop.is_active == True).first()
    if not shop:
        return None

    now = datetime.utcnow()
    if shop.pairing_locked_until and shop.pairing_locked_until > now:
        retry_sec = max(1, int((shop.pairing_locked_until - now).total_seconds()) + 1)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed pairing attempts. Wait 15 minutes or generate a fresh code.",
            headers={"Retry-After": str(retry_sec)},
        )

    candidate_hash = _hash_pairing_secret(shop.id, secret_norm)
    matches = bool(
        shop.pairing_code_hash
        and shop.pairing_code_expires_at
        and shop.pairing_code_expires_at > now
        and hmac.compare_digest(shop.pairing_code_hash.encode("ascii"), candidate_hash.encode("ascii"))
    )

    if not matches:
        fails = (shop.pairing_failed_attempts or 0) + 1
        shop.pairing_failed_attempts = fails
        if fails >= PAIRING_MAX_FAILURES:
            shop.pairing_locked_until = now + timedelta(minutes=PAIRING_LOCKOUT_MINUTES)
            shop.pairing_code_hash = None
            shop.pairing_code_expires_at = None
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed pairing attempts. Shop pairing locked for 15 minutes.",
                headers={"Retry-After": str(PAIRING_LOCKOUT_MINUTES * 60)},
            )
        db.commit()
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
    db.commit()
    if updated != 1:
        return None
    db.refresh(shop)
    return shop
