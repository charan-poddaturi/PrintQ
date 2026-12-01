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
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Job, CommissionLedger, AuditLog, Shop
from app.config import settings

router = APIRouter(prefix="/api/payments", tags=["payments"])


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

    if not settings.RAZORPAY_KEY_ID or settings.RAZORPAY_KEY_ID == "rzp_test_XXXX":
        # Dev/demo mode — return a fake order so the UI can be tested
        return {
            "order_id": f"order_DEMO_{job_id}",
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
    order_id   = body.get("razorpay_order_id", "")
    payment_id = body.get("razorpay_payment_id", "")
    signature  = body.get("razorpay_signature", "")
    job_id     = body.get("job_id")

    # Demo mode pass-through
    if order_id.startswith("order_DEMO_"):
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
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

    # Verify HMAC
    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode(),
        f"{order_id}|{payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=400, detail="Invalid payment signature")

    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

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
