"""
Payments router — Direct pay-at-counter & shop-UPI notification bridge.

PrintQ never processes or holds customer money: customers pay the print shop
directly at the counter or via the shop's own UPI ID/QR. This router keeps only
the optional zero-KYC Android SMS/notification forwarder webhook used in shop
dashboard settings (`/api/upi-webhook/{shop_slug}`).
"""

import hmac
import json
import re
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app import agentkeys
from app.database import get_db
from app.ratelimit import reject_bad_api_key
from app.models import Job, AuditLog, Shop
from app.delivery import amount_due, release_if_paid

upi_router = APIRouter(tags=["payments"])

_RE_AMOUNT = re.compile(r"(?:rs\.?|inr|₹)\s*([0-9]+(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)", re.I)
_RE_TOKEN = re.compile(r"\b([A-Z]-\d{3})\b", re.I)
_RE_UTR = re.compile(r"(?:utr|ref|rrn|txn)[:\s#-]*([A-Za-z0-9]{6,22})\b|\b(\d{12})\b", re.I)
_RE_DEBIT = re.compile(r"\b(debited|debit|sent|paid\s+to|withdrawn|spent|deducted|transferred\s+to|dr)\b", re.I)
_RE_CREDIT = re.compile(r"\b(credited|credit|received|deposited|cr)\b", re.I)


@upi_router.post("/api/upi-webhook/{shop_slug}")
def upi_notification_webhook(
    shop_slug: str,
    body: dict,
    request: Request,
    x_webhook_secret: str = Header(""),
    db: Session = Depends(get_db),
):
    """
    Matches an incoming UPI payment alert (from an Android SMS / notification
    forwarder on the shop owner's phone) against open unpaid orders for that shop.
    Protected by the shop's own webhook secret in X-Webhook-Secret (not the shop PC key) and deduplicated by UTR.
    """
    shop = db.query(Shop).filter(Shop.slug == shop_slug, Shop.is_active == True).first()
    if not shop or not agentkeys.webhook_secret_ok(shop, x_webhook_secret):
        reject_bad_api_key(request)

    raw_text = str(body.get("raw_text") or body.get("message") or "")
    note_text = str(body.get("note") or body.get("token") or "")
    combined_text = f"{note_text} {raw_text}".strip()

    if raw_text.strip():
        if _RE_DEBIT.search(raw_text):
            return {"ok": True, "matched": False, "ignored": "debit_message"}
        if not _RE_CREDIT.search(raw_text):
            return {"ok": True, "matched": False, "ignored": "missing_credit_indicator"}

    # Extract amount
    amount: float | None = None
    if body.get("amount") is not None and str(body.get("amount")).strip() != "":
        try:
            amount = float(str(body["amount"]).replace(",", ""))
        except ValueError:
            amount = None
    if amount is None:
        m_amt = _RE_AMOUNT.search(raw_text)
        if m_amt:
            amount = float(m_amt.group(1).replace(",", ""))
    if amount is not None and amount <= 0:
        return {"ok": True, "matched": False, "ignored": "invalid_amount"}

    # Extract UTR / reference
    utr = str(body.get("utr") or "").strip()[:32]
    if not utr and combined_text:
        m_utr = _RE_UTR.search(combined_text)
        if m_utr:
            utr = (m_utr.group(1) or m_utr.group(2) or "").strip()[:32]

    # Idempotency check by UTR
    if utr:
        existing = (
            db.query(Job)
            .filter(Job.shop_id == shop.id, Job.upi_utr == utr, Job.payment_status == "paid")
            .first()
        )
        if existing:
            return {"ok": True, "matched": True, "already_processed": True, "token": existing.token, "job_id": existing.id}

    # Extract token hint (e.g. A-001)
    token_hint = None
    m_tok = _RE_TOKEN.search(combined_text)
    if m_tok:
        token_hint = m_tok.group(1).upper()

    open_jobs = (
        db.query(Job)
        .filter(
            Job.shop_id == shop.id,
            Job.customer_name != "__upload__",
            Job.status != "cancelled",
            Job.payment_status.in_(["unpaid", "verifying"]),
        )
        .order_by(Job.created_at.desc())
        .limit(100)
        .all()
    )

    matched_job: Job | None = None
    if token_hint:
        for j in open_jobs:
            if j.token.upper() == token_hint and (amount is None or abs(amount_due(j) - amount) <= 0.5):
                matched_job = j
                break

    if matched_job is None and amount is not None:
        amt_matches = [j for j in open_jobs if abs(amount_due(j) - amount) < 0.01]
        if len(amt_matches) == 1:
            matched_job = amt_matches[0]
        elif len(amt_matches) > 1:
            verifying = [j for j in amt_matches if j.payment_status == "verifying"]
            if len(verifying) == 1:
                matched_job = verifying[0]
            else:
                return {"ok": True, "matched": False, "ambiguous": True, "candidates": len(amt_matches)}

    if matched_job is None:
        return {"ok": True, "matched": False}

    matched_job.payment_status = "paid"
    matched_job.payment_method = "upi"
    matched_job.upi_utr = utr or f"WH-{int(datetime.utcnow().timestamp())}"
    matched_job.updated_at = datetime.utcnow()
    # A paid delivery order goes to the printer now (unless its files are already gone: then it stays visible to the owner).
    released = release_if_paid(matched_job, db)
    db.add(AuditLog(
        shop_id=shop.id,
        job_id=matched_job.id,
        action="upi_webhook_paid",
        detail=json.dumps({"amount": amount, "utr": matched_job.upi_utr, "token_hint": token_hint, "released_to_printer": released}),
    ))
    db.commit()
    return {
        "ok": True,
        "matched": True,
        "token": matched_job.token,
        "job_id": matched_job.id,
        "amount": amount_due(matched_job),
        "utr": matched_job.upi_utr,
    }
