"""Multi-printer support: everything about a shop's printers that is not an HTTP endpoint.

The shop PC agent reports the printers it can see in every heartbeat. We store them in
``shop_printers``. The owner then edits name / on-off / capabilities in the dashboard; heartbeats
only ever refresh ``online`` / ``faults`` / ``last_seen_at`` so those edits are never overwritten.

Everything coming from the agent is treated as untrusted text: control characters are removed,
lengths are capped and malformed entries are skipped instead of failing the whole heartbeat.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import ShopPrinter

logger = logging.getLogger("printq.printers")

MAX_PRINTERS = 20            # printers accepted per heartbeat
MAX_NAME_LEN = 200           # os_name
MAX_DISPLAY_LEN = 60         # friendly name chosen by the owner
MAX_FAULTS = 5
MAX_FAULT_LEN = 100
MAX_PAPER_SIZES = 8
NOT_CONNECTED_AFTER = timedelta(minutes=10)

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
_PAPER_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,11}$")
_KNOWN_PAPER = {"a3": "A3", "a4": "A4", "a5": "A5", "legal": "Legal", "letter": "Letter"}

# Printers that only create files (testing / office tools). Inserted disabled so a real order
# never "prints" into a PDF by accident. The owner can still switch one on for testing.
_VIRTUAL_HINTS = (
    "microsoft print to pdf", "print to pdf", "onenote", "xps document writer", "fax",
    "adobe pdf", "cutepdf", "dopdf", "pdf24", "pdfcreator", "bullzip", "send to ",
)


# ---------------------------------------------------------------------------
# Small helpers (pure)
# ---------------------------------------------------------------------------

def clean_text(value: Any, max_len: int) -> str:
    """Strip control characters, collapse whitespace, cap length. Non-strings become ''."""
    if not isinstance(value, str):
        return ""
    return " ".join(_CONTROL_CHARS.sub(" ", value).split())[:max_len]


def looks_virtual(name: str) -> bool:
    low = (name or "").lower()
    return any(h in low for h in _VIRTUAL_HINTS)


def clean_paper_sizes(value: Any) -> str:
    """Return a canonical comma list such as "A4,A3". Accepts a list or a comma-separated string.
    Unknown/odd tokens are dropped; an empty result falls back to "A4"."""
    if isinstance(value, str):
        parts: Iterable[Any] = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = value
    else:
        parts = []
    out: list[str] = []
    for raw in parts:
        if not isinstance(raw, str):
            continue
        token = " ".join(raw.split())
        if not _PAPER_TOKEN.match(token):
            continue
        token = _KNOWN_PAPER.get(token.lower(), token)
        if token.lower() not in (t.lower() for t in out):
            out.append(token)
        if len(out) >= MAX_PAPER_SIZES:
            break
    return ",".join(out) if out else "A4"


def paper_size_list(csv: Optional[str]) -> list[str]:
    return [p for p in (csv or "").split(",") if p] or ["A4"]


def clean_faults(faults: Any, ok: Any = True) -> list[str]:
    out: list[str] = []
    if isinstance(faults, (list, tuple)):
        for f in faults:
            t = clean_text(f, MAX_FAULT_LEN)
            if t and t not in out:
                out.append(t)
            if len(out) >= MAX_FAULTS:
                break
    if not out and ok is False:
        out.append("Printer problem")
    return out


def load_faults(p: ShopPrinter) -> list[str]:
    try:
        v = json.loads(p.faults) if p.faults else []
        return [str(x) for x in v] if isinstance(v, list) else []
    except (ValueError, TypeError):
        return []


def printer_status(p: ShopPrinter, now: Optional[datetime] = None) -> str:
    """'not_connected' | 'problem' | 'ready' (what the owner sees as the coloured dot)."""
    now = now or datetime.utcnow()
    if not p.online or not p.last_seen_at or now - p.last_seen_at > NOT_CONNECTED_AFTER:
        return "not_connected"
    return "problem" if load_faults(p) else "ready"


def display_name(p: ShopPrinter) -> str:
    return p.display_name or p.os_name


# ---------------------------------------------------------------------------
# Defaults: a shop with enabled printers always has exactly one "main" printer
# ---------------------------------------------------------------------------

def normalize_defaults(db: Session, shop_id: int) -> None:
    rows = db.query(ShopPrinter).filter(ShopPrinter.shop_id == shop_id).order_by(ShopPrinter.id).all()
    good = [p for p in rows if p.is_default and p.is_enabled]
    keep = good[0] if good else None
    for p in rows:
        if p.is_default and p is not keep:
            p.is_default = False
    if keep is None:
        candidates = [p for p in rows if p.is_enabled and not p.is_virtual] or [p for p in rows if p.is_enabled]
        if candidates:
            candidates[0].is_default = True


# ---------------------------------------------------------------------------
# Heartbeat -> database
# ---------------------------------------------------------------------------

def lock_shop_printers(db: Session, shop_id: int) -> list[ShopPrinter]:
    """Load (and on Postgres row-lock) all printers of a shop in a fixed order.

    Heartbeats and owner edits both start with this, so two of them can never wait on each other in
    opposite order (that is a deadlock). The second one simply waits a few milliseconds and then sees
    the first one's result. SQLite ignores FOR UPDATE; it already serialises writers."""
    return (
        db.query(ShopPrinter)
        .filter(ShopPrinter.shop_id == shop_id)
        .order_by(ShopPrinter.id)
        .populate_existing()
        .with_for_update()
        .all()
    )


def _upsert_once(db: Session, shop_id: int, reports: list[Any], now: datetime) -> None:
    existing = {p.os_name: p for p in lock_shop_printers(db, shop_id)}
    seen: set[str] = set()
    for raw in reports[:MAX_PRINTERS]:
        if not isinstance(raw, dict):
            continue
        name = clean_text(raw.get("name"), MAX_NAME_LEN)
        if not name or name in seen:
            continue
        seen.add(name)
        faults = clean_faults(raw.get("faults"), raw.get("ok", True))
        p = existing.get(name)
        if p is None:
            virtual = raw.get("virtual") is True or looks_virtual(name)
            p = ShopPrinter(
                shop_id=shop_id,
                os_name=name,
                is_enabled=not virtual,
                supports_color=raw.get("color") is True,
                supports_bw=True,
                paper_sizes="A4,A3" if raw.get("a3") is True else "A4",
                supports_duplex=raw.get("duplex") is True,
                is_default=False,
                is_virtual=virtual,
                online=True,
                faults=json.dumps(faults) if faults else None,
                last_seen_at=now,
                created_at=now,
            )
            db.add(p)
            existing[name] = p
        else:
            # Owner edits (name, on/off, capabilities, main printer) are never touched here.
            p.online = True
            p.faults = json.dumps(faults) if faults else None
            p.last_seen_at = now
    for name, p in existing.items():
        if name not in seen and p.online:
            p.online = False          # no longer installed on the shop PC
    db.flush()
    normalize_defaults(db, shop_id)


def upsert_from_heartbeat(db: Session, shop_id: int, reports: Optional[list[Any]], now: Optional[datetime] = None) -> None:
    """Apply the agent's printer list. ``None`` (old agent) changes nothing.

    Never raises: a printer problem must not break the heartbeat that proves the agent is alive.
    Two heartbeats racing to create the same printer are handled by retrying (the second attempt
    simply finds the row the first one created)."""
    if not isinstance(reports, list):
        return
    now = now or datetime.utcnow()
    for attempt in range(3):
        try:
            _upsert_once(db, shop_id, reports, now)
            db.commit()
            return
        except IntegrityError:
            db.rollback()
        except Exception:  # noqa: BLE001 - heartbeat must survive anything printer related
            db.rollback()
            logger.exception("printer upsert failed for shop %s", shop_id)
            return
    logger.warning("printer upsert gave up after retries for shop %s", shop_id)


# ---------------------------------------------------------------------------
# What the agent / dashboard get back
# ---------------------------------------------------------------------------

def printers_config(db: Session, shop_id: int) -> list[dict]:
    """Enabled printers with capabilities - the agent routes every file with this list."""
    rows = (
        db.query(ShopPrinter)
        .filter(ShopPrinter.shop_id == shop_id, ShopPrinter.is_enabled.is_(True))
        .order_by(ShopPrinter.id)
        .all()
    )
    return [
        {
            "id": p.id,
            "os_name": p.os_name,
            "display_name": display_name(p),
            "color": bool(p.supports_color),
            "bw": bool(p.supports_bw),
            "paper_sizes": paper_size_list(p.paper_sizes),
            "duplex": bool(p.supports_duplex),
            "default": bool(p.is_default),
        }
        for p in rows
    ]


# ---------------------------------------------------------------------------
# Orders the agent cannot start yet (shown on the queue as "Waiting: ...")
# ---------------------------------------------------------------------------

MAX_WAITING = 20
MAX_REASON_LEN = 120
WAITING_FRESH_FOR = timedelta(minutes=2)     # older than this the agent is probably gone: show nothing


def clean_waiting(value: Any) -> list[dict]:
    out: list[dict] = []
    if not isinstance(value, list):
        return out
    for raw in value[:MAX_WAITING]:
        if not isinstance(raw, dict):
            continue
        jid = raw.get("job_id")
        reason = clean_text(raw.get("reason"), MAX_REASON_LEN)
        if isinstance(jid, int) and not isinstance(jid, bool) and reason:
            out.append({"job_id": jid, "reason": reason})
    return out


def waiting_reasons(hb: Any, now: Optional[datetime] = None) -> dict[int, str]:
    """{job_id: reason} from the last heartbeat, empty when it is too old to trust."""
    now = now or datetime.utcnow()
    if hb is None or not getattr(hb, "waiting_jobs", None) or not hb.last_seen or now - hb.last_seen > WAITING_FRESH_FOR:
        return {}
    try:
        return {w["job_id"]: w["reason"] for w in clean_waiting(json.loads(hb.waiting_jobs))}
    except (ValueError, TypeError, KeyError):
        return {}


# ---------------------------------------------------------------------------
# Dashboard: what the owner sees and edits
# ---------------------------------------------------------------------------

class PrinterEditError(ValueError):
    """Owner sent something that cannot be applied. The message is shown to the owner as is."""


def printer_dict(p: ShopPrinter, now: Optional[datetime] = None) -> dict:
    now = now or datetime.utcnow()
    return {
        "id": p.id,
        "os_name": p.os_name,
        "display_name": p.display_name,
        "name": display_name(p),
        "is_enabled": bool(p.is_enabled),
        "is_default": bool(p.is_default),
        "is_virtual": bool(p.is_virtual),
        "supports_color": bool(p.supports_color),
        "supports_bw": bool(p.supports_bw),
        "supports_duplex": bool(p.supports_duplex),
        "paper_sizes": paper_size_list(p.paper_sizes),
        "status": printer_status(p, now),
        "faults": load_faults(p),
        "last_seen_at": p.last_seen_at.isoformat() if p.last_seen_at else None,
    }


def shop_printers(db: Session, shop_id: int) -> list[ShopPrinter]:
    return db.query(ShopPrinter).filter(ShopPrinter.shop_id == shop_id).order_by(ShopPrinter.id).all()


def summary_text(rows: Iterable[ShopPrinter], now: Optional[datetime] = None) -> str:
    """One short line for the top of the dashboard. '' when the owner has no enabled printer
    (the dashboard then keeps its old single-printer behaviour)."""
    now = now or datetime.utcnow()
    enabled = [p for p in rows if p.is_enabled]
    if not enabled:
        return ""
    bad: list[str] = []
    for p in enabled:
        st = printer_status(p, now)
        if st == "not_connected":
            bad.append(f"{display_name(p)} not connected")
        elif st == "problem":
            bad.append(f"{display_name(p)}: {load_faults(p)[0]}")
    if bad:
        return "; ".join(bad)
    return "Printer ready" if len(enabled) == 1 else f"All {len(enabled)} printers ready"


def _need_bool(body: dict, key: str) -> Optional[bool]:
    if key not in body:
        return None
    v = body[key]
    if not isinstance(v, bool):
        raise PrinterEditError("Please try again.")
    return v


def apply_owner_edit(db: Session, shop_id: int, p: ShopPrinter, body: Any) -> dict:
    """Apply the owner's edit to one printer. Returns {field: new_value} for the audit log.
    Raises PrinterEditError (nothing is changed) when the edit would leave the shop without a
    usable printer. The caller commits."""
    if not isinstance(body, dict):
        raise PrinterEditError("Please try again.")
    rows = lock_shop_printers(db, shop_id)      # same lock order as heartbeats -> no deadlocks
    if p not in rows:
        raise PrinterEditError("Printer not found.")
    changes: dict[str, Any] = {}

    if "display_name" in body:
        raw = body["display_name"]
        if raw is not None and not isinstance(raw, str):
            raise PrinterEditError("Printer name must be text.")
        new = clean_text(raw, MAX_DISPLAY_LEN) or None
        if new == p.os_name:
            new = None
        if new != p.display_name:
            changes["display_name"] = new

    enabled = _need_bool(body, "is_enabled")
    color = _need_bool(body, "supports_color")
    bw = _need_bool(body, "supports_bw")
    duplex = _need_bool(body, "supports_duplex")
    make_default = _need_bool(body, "is_default")

    if "paper_sizes" in body:
        sizes = clean_paper_sizes(body["paper_sizes"])
        if sizes != p.paper_sizes:
            changes["paper_sizes"] = sizes

    for key, val in (("supports_color", color), ("supports_bw", bw), ("supports_duplex", duplex)):
        if val is not None and val != bool(getattr(p, key)):
            changes[key] = val

    if make_default is False:
        raise PrinterEditError("Choose another printer as the main printer instead.")
    if make_default is True and enabled is False:
        raise PrinterEditError("The main printer must be switched on.")
    if make_default is True:
        if not p.is_enabled:
            changes["is_enabled"] = True
        if not p.is_default:
            changes["is_default"] = True
    if enabled is not None and enabled != bool(p.is_enabled) and make_default is not True:
        changes["is_enabled"] = enabled

    new_color = changes.get("supports_color", bool(p.supports_color))
    new_bw = changes.get("supports_bw", bool(p.supports_bw))
    if not new_color and not new_bw:
        raise PrinterEditError("A printer must do black & white or colour (or both).")

    if changes.get("is_enabled") is False:
        if not any(o.is_enabled for o in rows if o is not p):
            raise PrinterEditError("Keep at least one printer switched on.")

    for key, val in changes.items():
        if key == "is_default":
            for o in rows:
                if o is not p and o.is_default:
                    o.is_default = False
        setattr(p, key, val)
    if changes:
        db.flush()
        normalize_defaults(db, shop_id)
    return changes


def override_warning(color_mode: Optional[str], paper_size: Optional[str], p: ShopPrinter) -> Optional[str]:
    """Soft warning when the owner picks a printer that does not list what the file needs.
    The owner's choice is still honoured."""
    if (color_mode or "").lower() in ("color", "colour") and not p.supports_color:
        return f"{display_name(p)} is set up for black & white only."
    size = (paper_size or "").strip().lower()
    if size and size not in (s.lower() for s in paper_size_list(p.paper_sizes)):
        return f"{display_name(p)} is not set up for {paper_size} paper."
    return None
