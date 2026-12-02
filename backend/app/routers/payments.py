"""
Payments router — Razorpay UPI integration + pay-at-counter ledger.

For online payments we create a Razorpay Order, then verify the
signature on the callback. 95% goes to the shop (via Razorpay Route
linked account), 5% stays with the platform.

For counter / cash jobs the CommissionLedger entry is already created
at job-create time; this router exposes the settlement endpoints.
"""

import hashlib
import hmac
import json
import re
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Job, CommissionLedger, AuditLog, Shop
from app.config import settings

router = APIRouter(prefix="/api/payments", tags=["payments"])
upi_router = APIRouter(tags=["payments"])


# ── Razorpay lazy import ──────────────────────────────────────────────────────

def _razorpay_client():
    try:
        import razorpay  # type: ignore
        return razorpay.Client(
            auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
        )
    except ImportError:
        raise HTTPException(
            status_code=503,
            detail="Razorpay SDK not installed. Run: pip install razorpay"
        )
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Razorpay init error: {e}")


# ── POST /api/payments/create-order ──────────────────────────────────────────

@router.post("/create-order")
async def create_razorpay_order(body: dict, db: Session = Depends(get_db)):
    """
    Body: { job_id: int, shop_slug: str }
    Returns Razorpay order object (id, amount, currency).
    Frontend uses this to open the Razorpay checkout modal.
    """
    job_id    = body.get("job_id")
    shop_slug = body.get("shop_slug")

    if not job_id or not shop_slug:
        raise HTTPException(status_code=422, detail="job_id and shop_slug required")

    shop = db.query(Shop).filter(Shop.slug == shop_slug, Shop.is_active == True).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")

    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.payment_status == "paid":
        raise HTTPException(status_code=400, detail="Job already paid")

    # Amount in paise (INR smallest unit)
    amount_paise = int(round(job.total_price * 100))

    if (not settings.RAZORPAY_KEY_ID or settings.RAZORPAY_KEY_ID == "rzp_test_XXXX") and settings.APP_ENV.lower() != "production":
        # Dev/demo mode — record demo order ID on the job so /verify verifies ownership
        demo_order_id = f"order_DEMO_{job_id}"
        job.razorpay_order_id = demo_order_id
        db.commit()
        return {
            "order_id": demo_order_id,
            "amount": amount_paise,
            "currency": "INR",
            "key": settings.RAZORPAY_KEY_ID or "rzp_test_demo",
            "job_id": job_id,
            "demo_mode": True,
        }

    client = _razorpay_client()

    order_data = {
        "amount": amount_paise,
        "currency": "INR",
        "receipt": f"printq_{job.token}",
        "notes": {
            "job_id": str(job_id),
            "shop_slug": shop_slug,
            "token": job.token,
        },
    }

    # Razorpay Route: split 95% to shop linked account
    if shop.razorpay_account_id:
        commission_paise = int(round(job.commission_amount * 100))
        shop_paise       = amount_paise - commission_paise
        order_data["transfers"] = [{
            "account":  shop.razorpay_account_id,
            "amount":   shop_paise,
            "currency": "INR",
            "notes":    {"job_id": str(job_id)},
        }]

    rp_order = client.order.create(data=order_data)

    job.razorpay_order_id = rp_order["id"]
    db.commit()

    return {
        "order_id": rp_order["id"],
        "amount": amount_paise,
        "currency": "INR",
        "key": settings.RAZORPAY_KEY_ID,
        "job_id": job_id,
    }


# ── POST /api/payments/verify ─────────────────────────────────────────────────

@router.post("/verify")
async def verify_payment(body: dict, db: Session = Depends(get_db)):
    """
    Body: { razorpay_order_id, razorpay_payment_id, razorpay_signature, job_id }
    Verifies HMAC signature, marks job as paid + queued.
    """
    order_id   = str(body.get("razorpay_order_id") or "")
    payment_id = str(body.get("razorpay_payment_id") or "")
    signature  = str(body.get("razorpay_signature") or "")
    job_id     = body.get("job_id")

    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    is_demo_allowed = (
        (not settings.RAZORPAY_KEY_ID or settings.RAZORPAY_KEY_ID == "rzp_test_XXXX")
        and settings.APP_ENV.lower() != "production"
    )
    if is_demo_allowed and order_id.startswith("order_DEMO_"):
        if not job.razorpay_order_id or job.razorpay_order_id != order_id or order_id != f"order_DEMO_{job.id}":
            raise HTTPException(status_code=400, detail="Order ID does not match job")
        job.payment_status = "paid"
        job.status = "queued"
        job.razorpay_payment_id = "DEMO"
        ledger = db.query(CommissionLedger).filter(
            CommissionLedger.job_id == job_id
        ).first()
        if ledger:
            ledger.status = "online_paid"
        db.commit()
        return {"ok": True, "demo": True, "token": job.token, "status": job.status}

    if not order_id or not payment_id or not signature:
        raise HTTPException(status_code=400, detail="Missing payment verification fields")

    if not job.razorpay_order_id or job.razorpay_order_id != order_id:
        raise HTTPException(status_code=400, detail="Order ID does not match job")

    # Verify HMAC
    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode(),
        f"{order_id}|{payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=400, detail="Invalid payment signature")

    job.payment_status      = "paid"
    job.status              = "queued"
    job.razorpay_payment_id = payment_id

    ledger = db.query(CommissionLedger).filter(
        CommissionLedger.job_id == job_id
    ).first()
    if ledger:
        ledger.status = "online_paid"

    audit = AuditLog(
        shop_id=job.shop_id,
        job_id=job.id,
        action="payment_verified",
        detail=json.dumps({
            "order_id": order_id,
            "payment_id": payment_id,
        }),
    )
    db.add(audit)
    db.commit()

    return {"ok": True, "token": job.token, "status": job.status}


# ── POST /api/payments/webhook ────────────────────────────────────────────────

@router.post("/webhook")
async def razorpay_webhook(request: Request, db: Session = Depends(get_db)):
    """
    Razorpay webhook for async payment confirmation.
    Set webhook secret in Razorpay dashboard and in .env as RAZORPAY_WEBHOOK_SECRET.
    """
    body_bytes = await request.body()
    sig = request.headers.get("x-razorpay-signature", "")

    if settings.RAZORPAY_WEBHOOK_SECRET:
        expected = hmac.new(
            settings.RAZORPAY_WEBHOOK_SECRET.encode(),
            body_bytes,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise HTTPException(status_code=400, detail="Invalid webhook signature")

    event = json.loads(body_bytes)
    if event.get("event") == "payment.captured":
        payload    = event["payload"]["payment"]["entity"]
        order_id   = payload.get("order_id")
        payment_id = payload.get("id")

        job = db.query(Job).filter(Job.razorpay_order_id == order_id).first()
        if job and job.payment_status != "paid":
            job.payment_status      = "paid"
            job.status              = "queued"
            job.razorpay_payment_id = payment_id
            ledger = db.query(CommissionLedger).filter(
                CommissionLedger.job_id == job.id
            ).first()
            if ledger:
                ledger.status = "online_paid"
            db.commit()

    return {"ok": True}


# ── POST /api/upi-webhook/{shop_slug} (Zero-KYC Android SMS / Notification Bridge) ──

_RE_AMOUNT = re.compile(r"(?:rs\.?|inr|₹)\s*([0-9]+(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)", re.I)
_RE_TOKEN = re.compile(r"\b([A-Z]-\d{3})\b", re.I)
_RE_UTR = re.compile(r"(?:utr|ref|rrn|txn)[:\s#-]*([A-Za-z0-9]{6,22})\b|\b(\d{12})\b", re.I)
_RE_DEBIT = re.compile(r"\b(debited|debit|sent|paid\s+to|withdrawn|spent|deducted|transferred\s+to|dr)\b", re.I)
_RE_CREDIT = re.compile(r"\b(credited|credit|received|deposited|cr)\b", re.I)


@upi_router.post("/api/upi-webhook/{shop_slug}")
async def upi_notification_webhook(
    shop_slug: str,
    body: dict,
    x_api_key: str = Header(...),
    db: Session = Depends(get_db),
):
    """
    Matches an incoming UPI payment alert (from an Android SMS / notification
    forwarder on the shop owner's phone) against open unpaid orders for that shop.
    Protected by X-API-Key (matching Shop.api_key) and deduplicated by UTR.
    """
    shop = db.query(Shop).filter(Shop.slug == shop_slug, Shop.is_active == True).first()
    if not shop or not hmac.compare_digest(shop.api_key or "", x_api_key):
        raise HTTPException(status_code=401, detail="Invalid shop or API key")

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
            if j.token.upper() == token_hint and (amount is None or abs((j.total_price or 0.0) - amount) <= 0.5):
                matched_job = j
                break

    if matched_job is None and amount is not None:
        amt_matches = [j for j in open_jobs if abs((j.total_price or 0.0) - amount) < 0.01]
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
    db.add(AuditLog(
        shop_id=shop.id,
        job_id=matched_job.id,
        action="upi_webhook_paid",
        detail=json.dumps({"amount": amount, "utr": matched_job.upi_utr, "token_hint": token_hint}),
    ))
    db.commit()
    return {
        "ok": True,
        "matched": True,
        "token": matched_job.token,
        "job_id": matched_job.id,
        "amount": matched_job.total_price,
        "utr": matched_job.upi_utr,
    }
