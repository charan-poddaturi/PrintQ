import hashlib
import hmac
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


def pairing_code_for_shop(shop) -> str:
    """Return deterministic, short pairing code for a shop (rotates if api_key changes)."""
    msg = f"pair:{shop.id}:{shop.api_key}".encode()
    tag = hmac.new(settings.SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()[:6].upper()
    return f"PQ-{shop.id}-{tag}"


def verify_pairing_code(code: str, db):
    """Resolve a pairing code (e.g. PQ-1-A1B2C3) to an active Shop, else None."""
    from app.models import Shop

    raw = (code or "").strip().upper()
    parts = raw.split("-")
    if len(parts) != 3 or parts[0] != "PQ" or not parts[1].isdigit():
        return None
    shop = db.query(Shop).filter(Shop.id == int(parts[1]), Shop.is_active == True).first()
    if not shop:
        return None
    expected = pairing_code_for_shop(shop)
    return shop if hmac.compare_digest(expected, raw) else None
