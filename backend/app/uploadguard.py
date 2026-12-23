"""Upload guards: keep strangers from filling the one shared disk.

The public upload pages need no login, so three limits protect the disk:
  1. A free-disk floor: when less than MIN_FREE_DISK_MB is free, new uploads are refused with 503.
     Orders that already exist stay readable and printable, because only the upload routes call this.
  2. Daily byte quotas, one per shop and one per client network (UPLOAD_DAILY_MB_PER_SHOP / _PER_IP).
     Over the quota answers 429. The totals live in the database (table upload_usage), so every server
     process shares them and a restart does not reset them.
  3. A file-size limit per shop (shops.max_file_size_mb), never above the server-wide MAX_FILE_SIZE_MB.

Both refusals carry an X-Upload-Limit header ("quota" or "disk") so the web page can show the reason
instead of retrying.
"""
import ipaddress
import logging
import os
import shutil
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import text

from app.config import settings
from app.database import SessionLocal

logger = logging.getLogger("printq.uploadguard")

MiB = 1024 * 1024
DEFAULT_SHOP_FILE_MB = 100


# ---------------------------------------------------------------------------
# File-size limit
# ---------------------------------------------------------------------------

def effective_max_file_mb(shop) -> int:
    """The largest file (MB) this shop accepts: its own limit, capped by the server-wide ceiling."""
    own = int(getattr(shop, "max_file_size_mb", None) or DEFAULT_SHOP_FILE_MB)
    return max(1, min(own, int(settings.MAX_FILE_SIZE_MB)))


# ---------------------------------------------------------------------------
# Free-disk floor
# ---------------------------------------------------------------------------

def require_disk_space(incoming_bytes: int = 0) -> None:
    """Refuse (503) when taking `incoming_bytes` more would leave less than MIN_FREE_DISK_MB free."""
    floor = int(settings.MIN_FREE_DISK_MB) * MiB
    if floor <= 0:
        return
    try:
        os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
        free = shutil.disk_usage(settings.UPLOAD_DIR).free
    except OSError as exc:      # cannot tell: do not block customers on a guess
        logger.warning("Free-disk check skipped: %s", exc)
        return
    if free - max(0, int(incoming_bytes)) >= floor:
        return
    try:
        from app.alerts import send_admin_alert
        send_admin_alert(
            "upload_disk_floor",
            "Uploads are refused: disk almost full",
            f"Only {free // MiB} MB free on the upload disk (floor {settings.MIN_FREE_DISK_MB} MB). "
            "Customers cannot upload until space is freed. Existing orders still print.",
        )
    except Exception:           # an alert problem must never change the answer to the customer
        logger.exception("Could not send the disk-floor alert")
    raise HTTPException(
        status_code=503,
        detail="The shop cannot take new files right now. Please try again in a few minutes, or tell the shop.",
        headers={"Retry-After": "300", "X-Upload-Limit": "disk"},
    )


# ---------------------------------------------------------------------------
# Daily quotas
# ---------------------------------------------------------------------------

def _today() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d")


def _seconds_to_reset() -> int:
    now = datetime.utcnow()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60, int((tomorrow - now).total_seconds()))


def client_network(ip: str) -> str:
    """The quota key for a client: the address itself for IPv4, the whole /64 for IPv6 (one home or phone owns a /64)."""
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return "unknown"
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def _limits(shop_id: int, ip: str) -> list[tuple[str, str, int]]:
    out = []
    if int(settings.UPLOAD_DAILY_MB_PER_SHOP) > 0:
        out.append(("shop", str(shop_id), int(settings.UPLOAD_DAILY_MB_PER_SHOP) * MiB))
    if int(settings.UPLOAD_DAILY_MB_PER_IP) > 0:
        out.append(("ip", client_network(ip), int(settings.UPLOAD_DAILY_MB_PER_IP) * MiB))
    return out


def _quota_error(scope: str) -> HTTPException:
    if scope == "shop":
        detail = "This shop has reached its upload limit for today. Please try again tomorrow, or ask the shop to help."
    else:
        detail = "Too many files have been uploaded from your network today. Please try again tomorrow."
    return HTTPException(
        status_code=429,
        detail=detail,
        headers={"Retry-After": str(_seconds_to_reset()), "X-Upload-Limit": "quota"},
    )


def check_quota(shop_id: int, ip: str, nbytes: int, db=None) -> None:
    """Refuse (429) early when `nbytes` more would not fit in today's quota. Adds nothing.

    Pass the request's own database session as `db` when it already holds a connection: a request must
    never hold two connections at once, or many simultaneous uploads could use up the whole pool and freeze the server.
    """
    limits = _limits(shop_id, ip)
    if not limits or nbytes <= 0:
        return
    day = _today()
    own = db is None
    session = SessionLocal() if own else db
    try:
        for scope, key, limit in limits:
            used = session.execute(
                text("SELECT bytes_used FROM upload_usage WHERE day = :d AND scope = :s AND key = :k"),
                {"d": day, "s": scope, "k": key},
            ).scalar() or 0
            if used + nbytes > limit:
                raise _quota_error(scope)
    finally:
        if own:
            session.close()


def charge(shop_id: int, ip: str, nbytes: int) -> None:
    """Add `nbytes` to today's totals for the shop and the client network, or refuse (429) and add nothing.

    One atomic statement per total ("add only if it still fits"), both in one short transaction on its own
    connection, so two uploads arriving together can never push a total past its limit and a refused upload
    leaves no trace. Call it when the caller holds no database connection of its own.
    """
    limits = _limits(shop_id, ip)
    if not limits or nbytes <= 0:
        return
    for scope, _key, limit in limits:
        if nbytes > limit:                      # can never fit, whatever was used before
            raise _quota_error(scope)
    day = _today()
    with SessionLocal() as db:
        try:
            for scope, key, limit in limits:
                done = db.execute(
                    text("INSERT INTO upload_usage (day, scope, key, bytes_used) VALUES (:d, :s, :k, :n) "
                         "ON CONFLICT (day, scope, key) DO UPDATE SET bytes_used = upload_usage.bytes_used + :n "
                         "WHERE upload_usage.bytes_used + :n <= :limit"),
                    {"d": day, "s": scope, "k": key, "n": int(nbytes), "limit": limit},
                )
                if done.rowcount != 1:          # the row exists and adding would pass the limit
                    db.rollback()
                    raise _quota_error(scope)
            db.commit()
        except HTTPException:
            raise
        except Exception:
            db.rollback()
            raise


def used_today(scope: str, key: str) -> int:
    """Bytes counted today for ("shop", shop id) or ("ip", client network). For tests and support."""
    with SessionLocal() as db:
        return int(db.execute(
            text("SELECT bytes_used FROM upload_usage WHERE day = :d AND scope = :s AND key = :k"),
            {"d": _today(), "s": scope, "k": str(key)},
        ).scalar() or 0)
