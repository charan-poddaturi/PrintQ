"""Delivery orders: when a shop can take one, what the customer owes, and when a paid order may go to the printer.

A delivery order is paid by UPI BEFORE it prints, so a print is never made for money that has not arrived.
It waits in the status "awaiting_payment", which the shop PC never picks up, until the money is confirmed
(the shop owner taps "Payment received", or the bank SMS forwarder matches it).
"""
import secrets
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models import AgentHeartbeat, DeliveryPlace
from app.safecmp import safe_equal
from app.textclean import clean_text

AGENT_ONLINE_SECONDS = 30          # the same time the owner's dashboard uses to say "shop PC online"
ROOM_MIN, ROOM_MAX = 3, 120

# Shown to customers as they are, so every one of them is translated in frontend/i18n.js.
DELIVERY_OFF_MESSAGE = "Delivery is not available right now. You can still order for pick-up."
PLACE_GONE_MESSAGE = "That delivery place is not available any more. Please choose another place."
ROOM_MESSAGE = "Please tell us your room, block or landmark (3 to 120 characters)."
PHONE_MESSAGE = "Please enter a valid 10-digit phone number so the delivery person can call you."
CASH_REFUSED_MESSAGE = "Delivery orders are paid by UPI before printing."


def amount_due(job) -> float:
    """What the customer pays in total: the print price plus the delivery fee (0 for a pick-up order)."""
    return round(float(getattr(job, "total_price", 0.0) or 0.0) + float(getattr(job, "delivery_fee", 0.0) or 0.0), 2)


def new_handover_code() -> str:
    """Four random digits (leading zeros allowed) the customer tells the delivery person."""
    return f"{secrets.randbelow(10000):04d}"


def code_matches(job, given) -> bool:
    """True when `given` is exactly the order's code. Never true for an order without a code."""
    expected = getattr(job, "delivery_code", None)
    return bool(expected) and isinstance(given, str) and safe_equal(given.strip(), expected)


def clean_room(value) -> str | None:
    """The room, block or landmark with stray control characters and spaces tidied, or None if nobody could find it."""
    if not isinstance(value, str) or len(value) > 1000:
        return None
    room = clean_text(value, 1000)
    return room if ROOM_MIN <= len(room) <= ROOM_MAX else None


def agent_online(db: Session, shop_id: int) -> bool:
    hb = db.query(AgentHeartbeat).filter(AgentHeartbeat.shop_id == shop_id).first()
    return bool(hb and (datetime.utcnow() - hb.last_seen) <= timedelta(seconds=AGENT_ONLINE_SECONDS))


def active_places(db: Session, shop_id: int) -> list[DeliveryPlace]:
    return (
        db.query(DeliveryPlace)
        .filter(DeliveryPlace.shop_id == shop_id, DeliveryPlace.is_active == True)  # noqa: E712
        .order_by(DeliveryPlace.sort_order, DeliveryPlace.id)
        .all()
    )


def delivery_ready(shop, db: Session) -> bool:
    """A shop takes delivery orders only when a customer's money can be asked for and the print can really start:
    approved by Varna, switched on by the owner, open, a UPI id to pay to, a place to deliver to, and the shop PC online."""
    return bool(
        shop.delivery_allowed and shop.delivery_on and shop.open
        and (shop.upi_id or "").strip()
        and agent_online(db, shop.id)
        and active_places(db, shop.id)
    )


def delivery_config(shop, db: Session) -> dict:
    """What the customer page may know: whether delivery is offered, and the places with their fees. Nothing else."""
    if not delivery_ready(shop, db):
        return {"available": False, "places": []}
    return {"available": True,
            "places": [{"id": p.id, "name": p.name, "fee": float(p.fee or 0.0)} for p in active_places(db, shop.id)]}


def release_if_paid(job, db: Session) -> bool:
    """A paid delivery order goes to the printer. Returns True if it was released.

    Not released when its files are already deleted (an unpaid order's files are kept for 24 hours only):
    printing would only fail, so the owner is told instead of the order silently sitting in the queue."""
    from app.cleanup import files_deleted
    if job.is_delivery and job.status == "awaiting_payment" and job.payment_status == "paid" and not files_deleted(db, job.id):
        job.status = "queued"
        return True
    return False
