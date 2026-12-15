"""Small key/value settings the platform admin edits from the admin page."""
from sqlalchemy.orm import Session

from app.models import PlatformSetting

DEFAULT_FEE = 2000.0


def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(PlatformSetting, key)
    return default if row is None or row.value is None else row.value


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(PlatformSetting, key)
    if row is None:
        db.add(PlatformSetting(key=key, value=value))
    else:
        row.value = value


def _money(x: float):
    return int(x) if float(x).is_integer() else round(float(x), 2)


def signup_terms(db: Session) -> dict:
    """What a new shop owner sees on the join page. Signups are open only once a UPI ID is set."""
    from app.config import settings
    try:
        fee = float(get_setting(db, "onboarding_fee", str(DEFAULT_FEE)))
    except ValueError:
        fee = DEFAULT_FEE
    upi = get_setting(db, "upi_id").strip()
    return {
        "open": bool(upi),
        "fee": _money(fee),
        "commission_pct": float(settings.PLATFORM_COMMISSION_PCT),
        "upi_id": upi,
        "payee_name": get_setting(db, "payee_name", "PrintQ").strip() or "PrintQ",
    }
