import hashlib
import json
import math
import os
import re
from datetime import datetime, timedelta, date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.config import settings

from app.database import get_db
from app.models import (
    Shop, Job, JobFile, User, AgentHeartbeat, AuditLog,
    PricingRule, PaperOption, BindingOption, ShopPrinter, DeliveryPlace,
)
from app import agent_release
from app import agentkeys
from app import printers as printer_logic
from app import push
from app.cleanup import all_files_deleted
from app import delivery as delivery_rules
from app.delivery import amount_due, release_if_paid
from app.auth import verify_password, create_access_token, get_current_user, password_fingerprint
from app.ratelimit import check_login_allowed, record_login_failure, clear_login_failures, get_client_ip
from app.idempotency import (
    extract_idempotency_key,
    canonical_request_hash,
    claim_idempotent,
    finish_idempotent,
)
from app.schemas import LoginRequest, TokenResponse
from app.textclean import clean_text

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

AGENT_ONLINE_SECONDS = 30


# ---------------------------------------------------------------------------
# POST "/auth/login"
# ---------------------------------------------------------------------------

@router.post("/auth/login", response_model=TokenResponse)
def login(body: LoginRequest, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()   # phones capitalise the first letter; sign-ups store lower case
    check_login_allowed(request, email)
    user = db.query(User).filter(func.lower(User.email) == email).first()
    if not user or not verify_password(body.password, user.hashed_password):
        record_login_failure(request, email)
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not user.is_active:
        raise HTTPException(status_code=401, detail="Account inactive")
    clear_login_failures(request, email)

    if user.shop_id:
        signup = db.query(Shop).filter(Shop.id == user.shop_id).first()
        if signup and signup.signup_status == "pending":
            raise HTTPException(status_code=403, detail="Your shop is waiting for approval. We check your payment first, usually within a few hours.")
        if signup and signup.signup_status == "rejected":
            raise HTTPException(status_code=403, detail=f"Your signup was not approved. {signup.signup_note or 'Please contact PrintQ support.'}")

    shop_name = None
    shop_slug = None
    if user.shop_id:
        shop = db.query(Shop).filter(Shop.id == user.shop_id).first()
        if shop:
            shop_name = shop.name
            shop_slug = shop.slug

    token = create_access_token(
        {"sub": user.email, "role": user.role, "shop_id": user.shop_id,
         "pwv": password_fingerprint(user.hashed_password)}
    )
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        shop_id=user.shop_id,
        shop_name=shop_name,
        shop_slug=shop_slug,
        role=user.role,
    )


# ---------------------------------------------------------------------------
# Job serializer (dashboard view)
# ---------------------------------------------------------------------------

def _delivery_fields(job: Job) -> dict:
    """Where a delivery order goes and what the customer owes in total (the owner sees the room; customers never get it back)."""
    return {
        "is_delivery": bool(job.is_delivery),
        "delivery_place": job.delivery_place,
        "delivery_room": job.delivery_room,
        "delivery_fee": float(job.delivery_fee or 0.0),
        "amount_due": amount_due(job),
    }


def _job_summary(job: Job, db: Session, files_count: int | None = None) -> dict:
    if files_count is None:
        files_count = db.query(JobFile).filter(JobFile.job_id == job.id).count()
    return {
        "id": job.id,
        "token": job.token,
        "customer_name": job.customer_name,
        "customer_phone": job.customer_phone,
        "status": job.status,
        "total_pages": job.total_pages,
        "total_price": job.total_price,
        "payment_method": job.payment_method,
        "payment_status": job.payment_status,
        "upi_utr": job.upi_utr,
        "priority": job.priority or 0,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "files_count": files_count,
        **_delivery_fields(job),
    }


# ---------------------------------------------------------------------------
# GET "/queue"
# ---------------------------------------------------------------------------

@router.get("/queue")
def get_queue(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    is_active = case((Job.status.in_(["queued", "printing", "uploaded", "awaiting_payment"]), 0), else_=1)
    raw_jobs = (
        db.query(Job)
        .filter(Job.shop_id == shop.id, Job.customer_name != "__upload__")
        .order_by(is_active.asc(), func.coalesce(Job.priority, 0).desc(), Job.created_at.desc())
        .limit(100)
        .all()
    )
    active_statuses = {"queued", "printing", "uploaded", "awaiting_payment"}
    active_jobs = sorted(
        (j for j in raw_jobs if j.status in active_statuses),
        key=lambda j: (-(j.priority or 0), j.created_at or datetime.min),
    )
    other_jobs = [j for j in raw_jobs if j.status not in active_statuses]
    jobs = active_jobs + other_jobs

    # Agent online check + shop auto_print + printers
    agent_online = False
    agent_paused = False
    paused_reason = None
    printer_names = []
    auto_print = bool(shop.auto_print)
    hb = (
        db.query(AgentHeartbeat)
        .filter(AgentHeartbeat.shop_id == shop.id)
        .first()
    )
    if hb:
        delta = datetime.utcnow() - hb.last_seen
        agent_online = delta.total_seconds() <= AGENT_ONLINE_SECONDS
        agent_paused = bool(hb.paused) if agent_online else False
        paused_reason = hb.paused_reason if (agent_online and hb.paused) else None
        try:
            printer_names = json.loads(hb.printer_names or "[]")
        except Exception:
            printer_names = []

    # Batch file counts in a single GROUP BY query (avoids N+1)
    job_ids = [j.id for j in jobs]
    file_counts: dict[int, int] = {}
    if job_ids:
        rows = (
            db.query(JobFile.job_id, func.count(JobFile.id))
            .filter(JobFile.job_id.in_(job_ids))
            .group_by(JobFile.job_id)
            .all()
        )
        file_counts = {jid: cnt for jid, cnt in rows}

    stalled_cutoff = datetime.utcnow() - timedelta(minutes=10)
    stalled_jobs = [
        {
            "id": j.id,
            "token": j.token,
            "customer_name": j.customer_name,
            "minutes_stuck": max(10, int((datetime.utcnow() - (j.updated_at or j.created_at)).total_seconds() // 60)),
        }
        for j in jobs
        if j.status == "printing" and (j.updated_at or j.created_at) and (j.updated_at or j.created_at) < stalled_cutoff
    ]

    job_sig = "|".join(
        f"{j.id}:{j.status}:{j.priority or 0}:{j.payment_status}:{j.payment_method}:{j.updated_at.isoformat() if j.updated_at else ''}"
        for j in jobs
    )
    now_utc = datetime.utcnow()
    waiting_by_job = printer_logic.waiting_reasons(hb, now_utc) if agent_online else {}
    printer_rows = printer_logic.shop_printers(db, shop.id)
    printers_out = [printer_logic.printer_dict(p, now_utc) for p in printer_rows]
    printers_enabled = sum(1 for p in printers_out if p["is_enabled"])
    printers_summary = printer_logic.summary_text(printer_rows, now_utc)
    printer_sig = ";".join(
        f"{p['id']}:{p['name']}:{int(p['is_enabled'])}:{int(p['is_default'])}:{p['status']}:{'/'.join(p['faults'])}"
        for p in printers_out
    )
    agent_update = agent_release.update_for(hb.version if hb else None)     # None unless the shop PC runs an older app (audit H6)
    etag_src = f"{shop.id}|{agent_online}|{hb is not None}|{agent_paused}|{paused_reason}|{auto_print}|{len(stalled_jobs)}|{','.join(printer_names)}|{printer_sig}|{sorted(waiting_by_job.items())}|{job_sig}|{agent_update}"
    etag = f'"{hashlib.sha256(etag_src.encode()).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, no-store"})

    payload = {
        "agent_online": agent_online,
        "agent_ever_connected": hb is not None,
        "agent_paused": agent_paused,
        "agent_update": agent_update,
        "paused_reason": paused_reason,
        "stalled_jobs": stalled_jobs,
        "auto_print": auto_print,
        "enable_offline_queue": bool(settings.ENABLE_OFFLINE_QUEUE),
        "printer_names": printer_names,
        "printers": printers_out,
        "printers_enabled": printers_enabled,
        "printers_summary": printers_summary,
        "shop_name": shop.name,
        "shop_slug": shop.slug,
        "jobs": [
            {**_job_summary(j, db, file_counts.get(j.id, 0)),
             "waiting_reason": waiting_by_job.get(j.id) if j.status == "queued" else None}
            for j in jobs
        ],
    }
    return JSONResponse(content=payload, headers={"ETag": etag, "Cache-Control": "private, no-store"})


# ---------------------------------------------------------------------------
# PATCH "/jobs/{job_id}/status"
# ---------------------------------------------------------------------------

FILES_DELETED_MESSAGE = (
    "The files of this order were deleted after it finished. Ask the customer to send it again."
)


def _refuse_if_files_deleted(db: Session, job: Job) -> None:
    """A finished order's files are gone (privacy), so printing it again would only fail. Say so clearly."""
    from app.cleanup import files_deleted
    if files_deleted(db, job.id):
        db.rollback()
        raise HTTPException(status_code=409, detail=FILES_DELETED_MESSAGE)


VALID_STATUSES = {
    "uploaded", "awaiting_payment", "queued", "printing", "printed",
    "ready", "out_for_delivery", "collected", "failed", "cancelled", "done", "error",
}


@router.patch("/jobs/{job_id}/status")
def update_job_status(
    job_id: int,
    body: dict,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"job_id": job_id, **body})
    claim = claim_idempotent(db, f"dash_status:{shop.id}:{job_id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        db.rollback()
        raise HTTPException(status_code=404, detail="Job not found")

    new_status = body.get("status")
    if not new_status or new_status not in VALID_STATUSES:
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail=f"Invalid status. Must be one of: {sorted(VALID_STATUSES)}",
        )

    if new_status == "queued":
        _refuse_if_files_deleted(db, job)
    old_status = job.status
    from app.commission import sync_job_commission_on_status_change
    sync_job_commission_on_status_change(job, new_status, db)
    job.status = new_status
    job.updated_at = datetime.utcnow()

    audit = AuditLog(
        shop_id=job.shop_id,
        user_id=current_user.id,
        job_id=job.id,
        action="status_change",
        detail=json.dumps({"from": old_status, "to": new_status}),
    )
    db.add(audit)
    db.flush()
    out = _job_summary(job, db)
    finish_idempotent(claim, 200, out)
    db.commit()
    push.notify_ready(job, shop, old_status)
    return out


# ---------------------------------------------------------------------------
# PATCH "/jobs/{job_id}/delivery" — take a printed delivery out, and hand it over with the customer's code
# ---------------------------------------------------------------------------

DELIVERY_NOT_ONE_MESSAGE = "This is not a delivery order."
DELIVERY_PRINT_FIRST_MESSAGE = "Print it first, then take it out for delivery."
DELIVERY_WAITING_MESSAGE = "This order is still waiting for the customer's payment."
DELIVERY_UNPAID_MESSAGE = "Mark the payment received first. Delivery orders are paid before they are handed over."
DELIVERY_CODE_MESSAGE = (
    "That code is not right. Ask the customer for the 4-digit handover code on their phone, "
    "or choose \"Customer has no code\"."
)


@router.patch("/jobs/{job_id}/delivery")
def update_delivery(
    job_id: int,
    body: dict,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """action "out": the printed order leaves the shop (the customer gets a buzz).
    action "delivered": handed over. The owner types the 4-digit code the customer says (or says the customer has none);
    the code itself is never sent to the owner. Commission is earned now, on the print amount only."""
    shop = _require_shop(current_user, db)
    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"job_id": job_id, **body})
    claim = claim_idempotent(db, f"dash_delivery:{shop.id}:{job_id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        db.rollback()
        raise HTTPException(status_code=404, detail="Job not found")

    def refuse(code: int, message: str):
        db.rollback()
        raise HTTPException(status_code=code, detail=message)

    action = body.get("action")
    if action not in ("out", "delivered"):
        refuse(422, 'action must be "out" or "delivered"')
    if not job.is_delivery:
        refuse(409, DELIVERY_NOT_ONE_MESSAGE)
    old_status = job.status
    if job.status in ("cancelled", "failed"):
        refuse(409, f"This order is {job.status}.")

    handover = None
    if action == "out":
        if job.status != "out_for_delivery":
            if job.status == "awaiting_payment":
                refuse(409, DELIVERY_WAITING_MESSAGE)
            if job.status not in ("printed", "ready"):
                refuse(409, DELIVERY_PRINT_FIRST_MESSAGE if job.status != "collected" else "This order is already delivered.")
            new_status = "out_for_delivery"
        else:
            new_status = None                      # tapped twice: nothing to change
    else:
        if job.status != "collected":
            if job.status == "awaiting_payment":
                refuse(409, DELIVERY_WAITING_MESSAGE)
            if job.status not in ("printed", "ready", "out_for_delivery"):
                refuse(409, DELIVERY_PRINT_FIRST_MESSAGE)
            if job.payment_status != "paid":
                refuse(409, DELIVERY_UNPAID_MESSAGE)
            if job.delivery_code and body.get("skip_code") is not True:
                if not delivery_rules.code_matches(job, body.get("code")):
                    refuse(422, DELIVERY_CODE_MESSAGE)
                handover = "code"
            else:
                handover = "skipped"
            new_status = "collected"
        else:
            new_status = None                      # already delivered: nothing to change

    if new_status is not None:
        from app.commission import sync_job_commission_on_status_change
        sync_job_commission_on_status_change(job, new_status, db)
        job.status = new_status
        job.updated_at = datetime.utcnow()
        detail = {"from": old_status, "to": new_status, "delivery": True}
        if handover:
            detail["handover"] = handover
        db.add(AuditLog(shop_id=job.shop_id, user_id=current_user.id, job_id=job.id, action="status_change", detail=json.dumps(detail)))
        db.flush()
    out = _job_summary(job, db)
    finish_idempotent(claim, 200, out)
    db.commit()
    if new_status is not None:
        push.notify_ready(job, shop, old_status)
    return out


# ---------------------------------------------------------------------------
# PATCH "/jobs/{job_id}/priority"
# ---------------------------------------------------------------------------

PRIORITY_ALIASES = {"normal": 0, "medium": 1, "urgent": 2, "top": 2}


@router.patch("/jobs/{job_id}/priority")
def update_job_priority(
    job_id: int,
    body: dict,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Set order print priority: 0 = Normal, 1 = Medium, 2 = Urgent (Top)."""
    shop = _require_shop(current_user, db)
    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"job_id": job_id, **body})
    claim = claim_idempotent(db, f"dash_prio:{shop.id}:{job_id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        db.rollback()
        raise HTTPException(status_code=404, detail="Job not found")

    raw_prio = body.get("priority")
    if isinstance(raw_prio, str) and raw_prio.strip().lower() in PRIORITY_ALIASES:
        new_prio = PRIORITY_ALIASES[raw_prio.strip().lower()]
    else:
        try:
            new_prio = int(raw_prio)
        except (TypeError, ValueError):
            new_prio = -1

    if new_prio not in (0, 1, 2):
        db.rollback()
        raise HTTPException(status_code=422, detail="Priority must be 0 (Normal), 1 (Medium), or 2 (Urgent)")

    old_prio = job.priority or 0
    job.priority = new_prio
    job.updated_at = datetime.utcnow()

    audit = AuditLog(
        shop_id=job.shop_id,
        user_id=current_user.id,
        job_id=job.id,
        action="priority_change",
        detail=json.dumps({"from": old_prio, "to": new_prio}),
    )
    db.add(audit)
    db.flush()
    out = _job_summary(job, db)
    finish_idempotent(claim, 200, out)
    db.commit()
    return out


# ---------------------------------------------------------------------------
# PATCH "/jobs/{job_id}/payment"
# ---------------------------------------------------------------------------

VALID_PAYMENT_STATUSES = {"unpaid", "verifying", "paid"}
VALID_PAYMENT_METHODS = {"counter", "cash", "upi"}


@router.patch("/jobs/{job_id}/payment")
def update_job_payment(
    job_id: int,
    body: dict,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Shop owner marks an order Paid (Cash / UPI) or Unpaid manually."""
    shop = _require_shop(current_user, db)
    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"job_id": job_id, **body})
    claim = claim_idempotent(db, f"dash_pay:{shop.id}:{job_id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        db.rollback()
        raise HTTPException(status_code=404, detail="Job not found")

    new_status = str(body.get("payment_status") or "").strip().lower()
    if new_status not in VALID_PAYMENT_STATUSES:
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail=f"Invalid payment_status. Must be one of: {sorted(VALID_PAYMENT_STATUSES)}",
        )

    if new_status == "paid" and job.is_delivery and job.status == "awaiting_payment":
        _refuse_if_files_deleted(db, job)      # the money cannot start a print whose files are gone: say so in plain words

    old_status = job.payment_status
    job.payment_status = new_status
    if "payment_method" in body and body["payment_method"]:
        method = str(body["payment_method"]).strip().lower()
        if method not in VALID_PAYMENT_METHODS:
            db.rollback()
            raise HTTPException(status_code=422, detail="Invalid payment_method")
        job.payment_method = method
    elif new_status == "unpaid":
        job.payment_method = "counter"

    if "upi_utr" in body and body["upi_utr"]:
        job.upi_utr = str(body["upi_utr"]).strip()[:32]
    job.updated_at = datetime.utcnow()

    # A delivery order is paid FIRST: "money received" is what sends it to the printer.
    release_if_paid(job, db)

    # Customers pay when they receive the print, so "money received" on a ready order also closes it.
    if new_status == "paid" and job.status == "ready":
        from app.commission import sync_job_commission_on_status_change
        sync_job_commission_on_status_change(job, "collected", db)
        job.status = "collected"
        db.flush()

    from app.models import CommissionLedger
    ledger = db.query(CommissionLedger).filter(CommissionLedger.job_id == job.id).first()
    if ledger is not None and ledger.status != "settled":
        ledger.payment_method = job.payment_method

    audit = AuditLog(
        shop_id=job.shop_id,
        user_id=current_user.id,
        job_id=job.id,
        action="payment_change",
        detail=json.dumps({
            "from": old_status,
            "to": new_status,
            "method": job.payment_method,
            "utr": job.upi_utr,
        }),
    )
    db.add(audit)
    db.flush()
    out = _job_summary(job, db)
    finish_idempotent(claim, 200, out)
    db.commit()
    return out


# ---------------------------------------------------------------------------
# Money reports. A "day" is the Indian day, not the server's UTC day.
# ---------------------------------------------------------------------------

IST = timedelta(hours=5, minutes=30)


def _ist_day(moment: datetime) -> date:
    return (moment + IST).date()


def _money(jobs: list) -> dict:
    """What customers really paid (or still owe): the print price plus any delivery fee."""
    return {"count": len(jobs), "amount": round(sum(amount_due(j) for j in jobs), 2)}


def _delivery_fees(jobs: list) -> dict:
    fees = [j for j in jobs if j.is_delivery]
    return {"count": len(fees), "amount": round(sum(float(j.delivery_fee or 0.0) for j in fees), 2)}


def _is_owed(job: Job) -> bool:
    return job.payment_status != "paid" and job.status not in ("cancelled", "failed")


@router.get("/reports/today")
def today_report(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Closing-time summary: money received today (cash / UPI) and what is still owed."""
    shop = _require_shop(current_user, db)
    today = _ist_day(datetime.utcnow())
    start = datetime.combine(today, datetime.min.time()) - IST
    mine = db.query(Job).filter(Job.shop_id == shop.id, Job.customer_name != "__upload__")

    received = [
        j for j in mine.filter(Job.payment_status == "paid", func.coalesce(Job.paid_at, Job.created_at) >= start)
        if j.status != "cancelled"
    ]
    owed = [j for j in mine.filter(Job.created_at >= start).order_by(Job.created_at) if _is_owed(j)]
    earlier = [
        j for j in mine.filter(Job.payment_status != "paid", Job.created_at < start, Job.created_at >= start - timedelta(days=30))
        if _is_owed(j)
    ]
    return {
        "date": today.isoformat(),
        "cash": _money([j for j in received if j.payment_method == "cash"]),
        "upi": _money([j for j in received if j.payment_method == "upi"]),
        "other": _money([j for j in received if j.payment_method not in ("cash", "upi")]),
        "delivery_fees": _delivery_fees(received),
        "unpaid": {
            **_money(owed),
            "orders": [
                {"id": j.id, "token": j.token, "customer_name": j.customer_name, "total_price": j.total_price,
                 "amount_due": amount_due(j), "is_delivery": bool(j.is_delivery), "status": j.status, "payment_status": j.payment_status}
                for j in owed
            ],
        },
        "earlier_unpaid": _money(earlier),
    }


# ---------------------------------------------------------------------------
# GET "/reports/daily"
# ---------------------------------------------------------------------------

@router.get("/reports/daily")
def daily_report(
    days: int = 30,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_owner(current_user, db)
    since = datetime.utcnow() - timedelta(days=days)

    jobs = (
        db.query(Job)
        .filter(
            Job.shop_id == shop.id,
            Job.customer_name != "__upload__",
            Job.created_at >= since,
        )
        .all()
    )

    # Aggregate by date
    daily: dict[str, dict] = {}

    def row(day: date) -> dict:
        return daily.setdefault(day.isoformat(), {
            "date": day.isoformat(), "jobs_count": 0, "pages_count": 0, "revenue": 0.0,
            "cash": 0.0, "upi": 0.0, "unpaid": 0.0, "delivery_fees": 0.0, "jobs_by_status": {},
        })

    for job in jobs:
        d = row(_ist_day(job.created_at))
        d["jobs_count"] += 1
        d["pages_count"] += job.total_pages
        d["revenue"] = round(d["revenue"] + amount_due(job), 2)
        d["jobs_by_status"][job.status] = d["jobs_by_status"].get(job.status, 0) + 1
        if _is_owed(job):
            d["unpaid"] = round(d["unpaid"] + amount_due(job), 2)
        elif job.payment_status == "paid" and job.status != "cancelled" and job.payment_method in ("cash", "upi"):
            paid = row(_ist_day(job.paid_at or job.created_at))     # money counts on the day it arrived
            paid[job.payment_method] = round(paid[job.payment_method] + amount_due(job), 2)
            paid["delivery_fees"] = round(paid["delivery_fees"] + float(job.delivery_fee or 0.0), 2)

    return sorted(daily.values(), key=lambda x: x["date"])


# ---------------------------------------------------------------------------
# GET "/shop/settings"
# ---------------------------------------------------------------------------

@router.get("/shop/settings")
def get_shop_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user.shop_id:
        raise HTTPException(status_code=403, detail="No shop associated with this user")
    shop = db.query(Shop).filter(Shop.id == current_user.shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    now = datetime.utcnow()
    pair_active = bool(shop.pairing_code_hash and shop.pairing_code_expires_at and shop.pairing_code_expires_at > now)
    settings_out = {
        "id": shop.id,
        "name": shop.name,
        "shop_name": shop.name,
        "slug": shop.slug,
        "logo_url": shop.logo_url,
        "open": shop.open,
        "is_open": shop.open,
        "auto_print": bool(shop.auto_print),
        "min_order": shop.min_order or 0.0,
        "upi_id": shop.upi_id,
        "accepted_file_types": shop.accepted_file_types,
        "max_file_size_mb": shop.max_file_size_mb,
        "max_job_size_mb": shop.max_job_size_mb,
        "max_files_per_job": shop.max_files_per_job,
        "owner_email": shop.owner_email,
    }
    if _is_owner(current_user):
        # the shop's secret key, pairing and billing details are for the owner only
        settings_out.update({
            "agent_key": {
                "set": bool(shop.api_key_hash),
                "prefix": shop.api_key_prefix if shop.api_key_hash else None,
                "set_at": shop.api_key_set_at.isoformat() if shop.api_key_hash and shop.api_key_set_at else None,
            },
            "webhook_secret_set": bool(shop.webhook_secret_hash),
            "pairing_code_active": pair_active,
            "pairing_code_expires_at": shop.pairing_code_expires_at.isoformat() if pair_active else None,
            "plan": shop.plan,
            "plan_expiry": shop.plan_expiry.isoformat() if shop.plan_expiry else None,
            "commission_pct": shop.commission_pct,
        })
    return settings_out


# Counter staff may open/close the shop and switch auto-print; everything else is the owner's.
_STAFF_SETTINGS = {"open", "is_open", "auto_print"}
_UPI_ID = re.compile(r"^[A-Za-z0-9._-]{2,64}@[A-Za-z][A-Za-z0-9.-]{1,31}$")


def _bad(detail: str):
    return HTTPException(status_code=422, detail=detail)


def _valid_shop_name(value) -> str:
    if not isinstance(value, str):
        raise _bad("Shop name must be text.")
    if len(value) > 200 or not 1 <= len(clean_text(value, 200)) <= 60:
        raise _bad("Shop name must be 1 to 60 characters.")
    return clean_text(value, 60)


def _valid_logo_url(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 300:
        raise _bad("Logo link must be text of at most 300 characters.")
    url = value.strip()
    if re.search(r"[\s\x00-\x1f<>\"']", url):
        raise _bad("Logo link has characters that are not allowed.")
    if url.startswith("https://") or (url.startswith("/") and not url.startswith("//")):
        return url
    raise _bad("Logo link must start with https:// (or be a path on this site).")


def _valid_flag(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise _bad(f"{name} must be true or false.")
    return value


def _valid_min_order(value) -> float:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise _bad("min_order must be a number.")
    if isinstance(value, bool) or not math.isfinite(amount) or not 0 <= amount <= 100000:
        raise _bad("min_order must be between 0 and 100000.")
    return amount


def _valid_upi_id(value):
    raw = str(value or "").strip() if not isinstance(value, (dict, list)) else "?"
    if raw and not _UPI_ID.match(raw):
        raise _bad("Invalid UPI ID format (expected e.g. shop@okicici)")
    return raw or None


# ---------------------------------------------------------------------------
# PATCH "/shop/settings"
# ---------------------------------------------------------------------------

@router.patch("/shop/settings")
def update_shop_settings(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user.shop_id:
        raise HTTPException(status_code=403, detail="No shop associated with this user")
    shop = db.query(Shop).filter(Shop.id == current_user.shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")

    if not _is_owner(current_user) and set(body) - _STAFF_SETTINGS:
        raise HTTPException(status_code=403, detail="Only the shop owner can do this.")

    # Check every value first, then apply, so a bad value never leaves half the settings changed.
    changes: dict = {}
    for key in ("name", "shop_name"):
        if key in body:
            changes["name"] = _valid_shop_name(body[key])
    if "logo_url" in body:
        changes["logo_url"] = _valid_logo_url(body["logo_url"])
    for key in ("open", "is_open"):
        if key in body:
            changes["open"] = _valid_flag(body[key], key)
    if "auto_print" in body:
        changes["auto_print"] = _valid_flag(body["auto_print"], "auto_print")
    if "min_order" in body:
        changes["min_order"] = _valid_min_order(body["min_order"])
    if "upi_id" in body:
        changes["upi_id"] = _valid_upi_id(body["upi_id"])
    for field, value in changes.items():
        setattr(shop, field, value)

    db.commit()
    db.refresh(shop)
    return {
        "id": shop.id,
        "name": shop.name,
        "shop_name": shop.name,
        "logo_url": shop.logo_url,
        "open": shop.open,
        "is_open": shop.open,
        "auto_print": bool(shop.auto_print),
        "min_order": shop.min_order or 0.0,
        "upi_id": shop.upi_id,
    }


# ---------------------------------------------------------------------------
# GET "/shop/qr-data"
# ---------------------------------------------------------------------------

@router.get("/shop/qr-data")
def get_qr_data(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user.shop_id:
        raise HTTPException(status_code=403, detail="No shop associated with this user")
    shop = db.query(Shop).filter(Shop.id == current_user.shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")

    from app.network import get_effective_base_url
    base = get_effective_base_url(request)
    shop_url = f"{base.rstrip('/')}/s/{shop.slug}"
    now = datetime.utcnow()
    pair_active = bool(shop.pairing_code_hash and shop.pairing_code_expires_at and shop.pairing_code_expires_at > now)
    return {
        "url": shop_url,
        "shop_url": shop_url,
        "qr_image_url": f"/api/shop/{shop.slug}/qr.png",
        "pairing_code_active": pair_active,
        "pairing_code_expires_at": shop.pairing_code_expires_at.isoformat() if pair_active else None,
    }


@router.post("/shop/agent-download")
def dashboard_shop_pc_app_link(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """A 10-minute link that downloads the shop PC app with this shop's settings already inside."""
    shop = _require_owner(current_user, db)
    from app.agent_bundle import download_link
    return download_link(shop.id)


@router.post("/shop/pairing-code")
def dashboard_generate_pairing_code(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mint and show a fresh random 15-minute one-time pairing code on demand."""
    shop = _require_owner(current_user, db)
    from app.auth import generate_pairing_code
    code, exp = generate_pairing_code(shop, db)
    return {
        "pairing_code": code,
        "expires_at": exp.isoformat(),
        "ttl_minutes": 15,
    }


@router.post("/shop/agent-key/reset")
def dashboard_reset_agent_key(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Cut the shop PC off at once. Its key stops working; pairing again (Connect card) brings it back."""
    shop = _require_owner(current_user, db)
    agentkeys.clear_key(shop)
    db.add(AuditLog(shop_id=shop.id, user_id=current_user.id, action="agent_key_reset", detail=json.dumps({"by": "owner"}), ip=get_client_ip(request)))
    db.commit()
    return {"ok": True}


@router.post("/shop/webhook-secret")
def dashboard_make_webhook_secret(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Make the secret for the payment-SMS forwarder on the owner's phone. Shown once; a new one replaces the old."""
    shop = _require_owner(current_user, db)
    secret = agentkeys.new_webhook_secret()
    agentkeys.set_webhook_secret(shop, secret)
    db.add(AuditLog(shop_id=shop.id, user_id=current_user.id, action="webhook_secret_made", ip=get_client_ip(request)))
    db.commit()
    return {"secret": secret}


# ---------------------------------------------------------------------------
# Helper — resolve shop_id for the current user
# ---------------------------------------------------------------------------

def _require_shop(user: User, db: Session) -> Shop:
    if not user.shop_id:
        raise HTTPException(status_code=403, detail="No shop associated with this user")
    shop = db.query(Shop).filter(Shop.id == user.shop_id).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    return shop


# Counter staff run the queue; only the owner (or a platform admin opened as a shop) may change prices,
# payment details, the shop's secret key or see earnings history.
OWNER_ROLES = ("owner", "shop_owner", "admin")


def _is_owner(user: User) -> bool:
    return (user.role or "") in OWNER_ROLES


def _require_owner(user: User, db: Session) -> Shop:
    shop = _require_shop(user, db)
    if not _is_owner(user):
        raise HTTPException(status_code=403, detail="Only the shop owner can do this.")
    return shop


# ===========================================================================
# PRICING RULES  —  GET / POST / PUT / DELETE
# ===========================================================================

@router.get("/pricing/rules")
def list_pricing_rules(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all pricing rules for the user's shop."""
    shop = _require_shop(current_user, db)
    rules = (
        db.query(PricingRule)
        .filter(PricingRule.shop_id == shop.id)
        .order_by(PricingRule.paper_size, PricingRule.color_mode, PricingRule.sides)
        .all()
    )
    return [
        {
            "id": r.id,
            "color_mode": r.color_mode,
            "sides": r.sides,
            "paper_size": r.paper_size,
            "price_per_page": r.price_per_page,
            "is_active": r.is_active,
        }
        for r in rules
    ]


@router.post("/pricing/rules")
def create_pricing_rule(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new pricing rule for the shop."""
    shop = _require_owner(current_user, db)
    color_mode = body.get("color_mode", "bw").lower()
    sides = body.get("sides", "single").lower()
    paper_size = body.get("paper_size", "A4").upper()
    price = float(body.get("price_per_page", 0))

    if price < 0:
        raise HTTPException(status_code=422, detail="Price cannot be negative")

    # Prevent duplicate rule (same color+sides+paper for this shop)
    existing = db.query(PricingRule).filter(
        PricingRule.shop_id == shop.id,
        PricingRule.color_mode == color_mode,
        PricingRule.sides == sides,
        PricingRule.paper_size == paper_size,
    ).first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Rule already exists for {color_mode}/{sides}/{paper_size}. Use PUT to update it."
        )

    rule = PricingRule(
        shop_id=shop.id,
        color_mode=color_mode,
        sides=sides,
        paper_size=paper_size,
        price_per_page=price,
        is_active=body.get("is_active", True),
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return {"id": rule.id, "color_mode": rule.color_mode, "sides": rule.sides,
            "paper_size": rule.paper_size, "price_per_page": rule.price_per_page,
            "is_active": rule.is_active}


@router.put("/pricing/rules/{rule_id}")
def update_pricing_rule(
    rule_id: int,
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update price or active state for a rule (must belong to user's shop)."""
    shop = _require_owner(current_user, db)
    rule = db.query(PricingRule).filter(
        PricingRule.id == rule_id,
        PricingRule.shop_id == shop.id,
    ).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Pricing rule not found")

    if "price_per_page" in body:
        price = float(body["price_per_page"])
        if price < 0:
            raise HTTPException(status_code=422, detail="Price cannot be negative")
        rule.price_per_page = price
    if "is_active" in body:
        rule.is_active = bool(body["is_active"])

    db.commit()
    db.refresh(rule)
    return {"id": rule.id, "color_mode": rule.color_mode, "sides": rule.sides,
            "paper_size": rule.paper_size, "price_per_page": rule.price_per_page,
            "is_active": rule.is_active}


@router.delete("/pricing/rules/{rule_id}")
def delete_pricing_rule(
    rule_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a pricing rule."""
    shop = _require_owner(current_user, db)
    rule = db.query(PricingRule).filter(
        PricingRule.id == rule_id,
        PricingRule.shop_id == shop.id,
    ).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Pricing rule not found")
    db.delete(rule)
    db.commit()
    return {"deleted": rule_id}


# ===========================================================================
# BINDING OPTIONS  —  GET / POST / PUT / DELETE
# ===========================================================================

@router.get("/pricing/binding")
def list_binding_options(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    opts = (
        db.query(BindingOption)
        .filter(BindingOption.shop_id == shop.id)
        .order_by(BindingOption.sort_order)
        .all()
    )
    return [{"id": o.id, "name": o.name, "price": o.price, "is_active": o.is_active} for o in opts]


@router.post("/pricing/binding")
def create_binding_option(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_owner(current_user, db)
    name = body.get("name", "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name is required")
    opt = BindingOption(
        shop_id=shop.id,
        name=name,
        price=float(body.get("price", 0)),
        is_active=body.get("is_active", True),
    )
    db.add(opt)
    db.commit()
    db.refresh(opt)
    return {"id": opt.id, "name": opt.name, "price": opt.price, "is_active": opt.is_active}


@router.put("/pricing/binding/{opt_id}")
def update_binding_option(
    opt_id: int,
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_owner(current_user, db)
    opt = db.query(BindingOption).filter(
        BindingOption.id == opt_id, BindingOption.shop_id == shop.id
    ).first()
    if not opt:
        raise HTTPException(status_code=404, detail="Binding option not found")
    if "name" in body:
        opt.name = body["name"].strip()
    if "price" in body:
        opt.price = float(body["price"])
    if "is_active" in body:
        opt.is_active = bool(body["is_active"])
    db.commit()
    db.refresh(opt)
    return {"id": opt.id, "name": opt.name, "price": opt.price, "is_active": opt.is_active}


@router.delete("/pricing/binding/{opt_id}")
def delete_binding_option(
    opt_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_owner(current_user, db)
    opt = db.query(BindingOption).filter(
        BindingOption.id == opt_id, BindingOption.shop_id == shop.id
    ).first()
    if not opt:
        raise HTTPException(status_code=404, detail="Not found")
    db.delete(opt)
    db.commit()
    return {"deleted": opt_id}


# ===========================================================================
# PAPER OPTIONS  —  GET / POST / PUT / DELETE
# ===========================================================================

@router.get("/pricing/paper")
def list_paper_options(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    opts = (
        db.query(PaperOption)
        .filter(PaperOption.shop_id == shop.id)
        .order_by(PaperOption.sort_order)
        .all()
    )
    return [{"id": o.id, "name": o.name, "gsm": o.gsm,
             "is_glossy": o.is_glossy, "is_active": o.is_active} for o in opts]


@router.post("/pricing/paper")
def create_paper_option(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_owner(current_user, db)
    name = body.get("name", "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name is required")
    opt = PaperOption(
        shop_id=shop.id,
        name=name,
        gsm=body.get("gsm"),
        is_glossy=body.get("is_glossy", False),
        is_active=body.get("is_active", True),
    )
    db.add(opt)
    db.commit()
    db.refresh(opt)
    return {"id": opt.id, "name": opt.name, "gsm": opt.gsm,
            "is_glossy": opt.is_glossy, "is_active": opt.is_active}


@router.put("/pricing/paper/{opt_id}")
def update_paper_option(
    opt_id: int,
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_owner(current_user, db)
    opt = db.query(PaperOption).filter(
        PaperOption.id == opt_id, PaperOption.shop_id == shop.id
    ).first()
    if not opt:
        raise HTTPException(status_code=404, detail="Paper option not found")
    if "name" in body:
        opt.name = body["name"].strip()
    if "gsm" in body:
        opt.gsm = body["gsm"]
    if "is_glossy" in body:
        opt.is_glossy = bool(body["is_glossy"])
    if "is_active" in body:
        opt.is_active = bool(body["is_active"])
    db.commit()
    db.refresh(opt)
    return {"id": opt.id, "name": opt.name, "gsm": opt.gsm,
            "is_glossy": opt.is_glossy, "is_active": opt.is_active}


@router.delete("/pricing/paper/{opt_id}")
def delete_paper_option(
    opt_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_owner(current_user, db)
    opt = db.query(PaperOption).filter(
        PaperOption.id == opt_id, PaperOption.shop_id == shop.id
    ).first()
    if not opt:
        raise HTTPException(status_code=404, detail="Not found")
    db.delete(opt)
    db.commit()
    return {"deleted": opt_id}


# ===========================================================================
# DELIVERY  —  the owner's switch and the places he delivers to
# The platform admin approves delivery per shop (shop.delivery_allowed); the owner then switches it on and off.
# ===========================================================================

MAX_DELIVERY_PLACES = 30
MAX_DELIVERY_FEE = 500.0


def _place_out(p: DeliveryPlace) -> dict:
    return {"id": p.id, "name": p.name, "fee": float(p.fee or 0.0), "is_active": bool(p.is_active)}


def _places_of(shop: Shop, db: Session) -> list[DeliveryPlace]:
    return db.query(DeliveryPlace).filter(DeliveryPlace.shop_id == shop.id).order_by(DeliveryPlace.sort_order, DeliveryPlace.id).all()


def _valid_place_name(value) -> str:
    if not isinstance(value, str):
        raise _bad("Place name must be text.")
    if len(value) > 200 or not 1 <= len(clean_text(value, 200)) <= 60:
        raise _bad("Place name must be 1 to 60 characters.")
    return clean_text(value, 60)


def _valid_place_fee(value) -> float:
    if isinstance(value, bool) or value is None:
        raise _bad("Fee must be a number of rupees (0 is free).")
    try:
        fee = float(value)
    except (TypeError, ValueError):
        raise _bad("Fee must be a number of rupees (0 is free).")
    if not math.isfinite(fee) or not 0 <= fee <= MAX_DELIVERY_FEE:
        raise _bad(f"Fee must be between 0 and {int(MAX_DELIVERY_FEE)} rupees.")
    return round(fee, 2)


def _same_name_exists(places: list[DeliveryPlace], name: str, except_id: int | None = None) -> bool:
    return any(p.id != except_id and p.name.casefold() == name.casefold() for p in places)


def _switch_off_if_no_active_place(shop: Shop, db: Session) -> None:
    """A shop must never be left offering delivery to nowhere."""
    if shop.delivery_on and not any(p.is_active for p in _places_of(shop, db)):
        shop.delivery_on = False


@router.get("/delivery")
def get_delivery(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    shop = _require_shop(current_user, db)
    return {"allowed": bool(shop.delivery_allowed), "on": bool(shop.delivery_on),
            "places": [_place_out(p) for p in _places_of(shop, db)]}


@router.patch("/delivery")
def set_delivery(body: dict, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    shop = _require_owner(current_user, db)
    if "on" not in body:
        raise _bad("Say whether delivery should be on or off.")
    on = _valid_flag(body["on"], "on")
    if on:
        if not shop.delivery_allowed:
            raise HTTPException(status_code=403, detail="Delivery is not switched on for your shop yet. Ask Varna to switch delivery on.")
        if not any(p.is_active for p in _places_of(shop, db)):
            raise _bad("Add at least one place you deliver to first.")
    shop.delivery_on = on
    db.commit()
    return {"allowed": bool(shop.delivery_allowed), "on": bool(shop.delivery_on)}


@router.post("/delivery/places")
def add_delivery_place(body: dict, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    shop = _require_owner(current_user, db)
    name = _valid_place_name(body.get("name"))
    fee = _valid_place_fee(body.get("fee"))
    is_active = _valid_flag(body["is_active"], "is_active") if "is_active" in body else True
    places = _places_of(shop, db)
    if len(places) >= MAX_DELIVERY_PLACES:
        raise _bad(f"A shop can have at most {MAX_DELIVERY_PLACES} delivery places.")
    if _same_name_exists(places, name):
        raise HTTPException(status_code=409, detail=f"You already have a place called {name}.")
    place = DeliveryPlace(shop_id=shop.id, name=name, fee=fee, is_active=is_active, sort_order=len(places))
    db.add(place)
    db.commit()
    db.refresh(place)
    return _place_out(place)


@router.put("/delivery/places/{place_id}")
def change_delivery_place(place_id: int, body: dict, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    shop = _require_owner(current_user, db)
    place = db.query(DeliveryPlace).filter(DeliveryPlace.id == place_id, DeliveryPlace.shop_id == shop.id).first()
    if not place:
        raise HTTPException(status_code=404, detail="Place not found.")
    # Check every value first, then apply, so a bad value never leaves half the changes saved.
    changes: dict = {}
    if "name" in body:
        changes["name"] = _valid_place_name(body["name"])
        if _same_name_exists(_places_of(shop, db), changes["name"], except_id=place.id):
            raise HTTPException(status_code=409, detail=f"You already have a place called {changes['name']}.")
    if "fee" in body:
        changes["fee"] = _valid_place_fee(body["fee"])
    if "is_active" in body:
        changes["is_active"] = _valid_flag(body["is_active"], "is_active")
    for field, value in changes.items():
        setattr(place, field, value)
    db.flush()
    _switch_off_if_no_active_place(shop, db)
    db.commit()
    return {**_place_out(place), "delivery_on": bool(shop.delivery_on)}


@router.delete("/delivery/places/{place_id}")
def delete_delivery_place(place_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    shop = _require_owner(current_user, db)
    place = db.query(DeliveryPlace).filter(DeliveryPlace.id == place_id, DeliveryPlace.shop_id == shop.id).first()
    if not place:
        raise HTTPException(status_code=404, detail="Place not found.")
    db.delete(place)
    db.flush()
    _switch_off_if_no_active_place(shop, db)
    db.commit()
    return {"deleted": place_id, "delivery_on": bool(shop.delivery_on)}


# ---------------------------------------------------------------------------
# GET "/agent/status" — is the shop agent online?
# ---------------------------------------------------------------------------

@router.get("/agent/status")
def agent_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    hb = db.query(AgentHeartbeat).filter(AgentHeartbeat.shop_id == shop.id).first()
    if not hb:
        return {"online": False, "last_seen": None, "version": None, "printer_names": []}
    cutoff = datetime.utcnow() - timedelta(seconds=AGENT_ONLINE_SECONDS * 3)
    online = hb.last_seen > cutoff
    return {
        "online": online,
        "paused": bool(hb.paused) if online else False,
        "paused_reason": hb.paused_reason if (online and hb.paused) else None,
        "last_seen": hb.last_seen.isoformat(),
        "version": hb.version,
        "printer_names": json.loads(hb.printer_names or "[]"),
    }


# ---------------------------------------------------------------------------
# GET "/commission" — commission ledger for shop
# ---------------------------------------------------------------------------

from app.models import CommissionLedger  # noqa: E402


@router.get("/commission")
def commission_summary(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_owner(current_user, db)
    entries = (
        db.query(CommissionLedger)
        .join(Job, CommissionLedger.job_id == Job.id)
        .filter(CommissionLedger.shop_id == shop.id, Job.status == "collected")
        .order_by(CommissionLedger.created_at.desc(), CommissionLedger.id.desc())
        .all()
    )
    total_gross = round(sum(e.gross_amount for e in entries), 2)
    total_commission = round(sum(e.commission_amount for e in entries), 2)
    total_pending = round(sum(e.commission_amount for e in entries if e.status == "pending"), 2)
    total_online_paid = round(sum(e.commission_amount for e in entries if e.status in ("online_paid", "settled")), 2)
    return {
        "total_gross": total_gross,
        "total_commission": total_commission,
        "net_payout": round(total_gross - total_commission, 2),
        "total_commission_pending": total_pending,
        "total_online_paid": total_online_paid,
        "commission_pct": shop.commission_pct,
        "entries": [
            {
                "id": e.id,
                "job_id": e.job_id,
                "gross_amount": e.gross_amount,
                "commission_pct": e.commission_pct,
                "commission_amount": e.commission_amount,
                "payment_method": e.payment_method,
                "status": e.status,
                "created_at": e.created_at.isoformat(),
            }
            for e in entries[:100]
        ],
    }


# ---------------------------------------------------------------------------
# GET "/billing" — what this shop agreed with PrintQ: fixed commission, setup fee (while unpaid), where to pay
# ---------------------------------------------------------------------------

@router.get("/billing")
def billing_terms(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.platform_settings import fee_fields, payment_details
    shop = _require_owner(current_user, db)
    return {"commission_pct": shop.commission_pct, "terms_accepted": shop.terms_accepted_at is not None,
            **fee_fields(shop), **payment_details(db)}


@router.post("/terms/accept")
def accept_terms(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The owner taps "I agree" under the Terms and Conditions. The first time is kept; later taps change nothing."""
    shop = _require_owner(current_user, db)
    if shop.terms_accepted_at is None:
        shop.terms_accepted_at = datetime.utcnow()
        db.commit()
    return {"accepted": True}


@router.get("/billing/qr.svg")
def billing_pay_qr(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """UPI QR for the setup fee, for owners who read the dashboard on a PC. Only while a fee is due."""
    import io
    import urllib.parse
    from app.platform_settings import fee_fields, payment_details
    shop = _require_owner(current_user, db)
    due, pay = fee_fields(shop)["fee_due"], payment_details(db)
    if not due or not pay["upi_id"]:
        raise HTTPException(status_code=404, detail="Nothing to pay")
    import qrcode
    import qrcode.image.svg
    uri = (f"upi://pay?pa={urllib.parse.quote(pay['upi_id'])}&pn={urllib.parse.quote(pay['payee_name'])}"
           f"&am={float(due):.2f}&cu=INR&tn=PrintQ-setup")
    buf = io.BytesIO()
    qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, border=2).save(buf)
    return Response(content=buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# POST "/jobs/{job_id}/print" & POST "/jobs/{job_id}/reprint"
# ---------------------------------------------------------------------------

@router.post("/jobs/{job_id}/print")
def trigger_manual_print(
    job_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"job_id": job_id, "action": "print"})
    claim = claim_idempotent(db, f"dash_print:{shop.id}:{job_id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        db.rollback()
        raise HTTPException(status_code=404, detail="Job not found")
    _refuse_if_files_deleted(db, job)
    job.manual_print_approved = True
    job.status = "queued"
    job.updated_at = datetime.utcnow()
    db.add(AuditLog(
        shop_id=shop.id, user_id=current_user.id, job_id=job.id,
        action="manual_print", detail=json.dumps({"print_attempt": job.print_attempt or 1}),
    ))
    out = {"id": job.id, "token": job.token, "status": job.status, "print_attempt": job.print_attempt}
    finish_idempotent(claim, 200, out)
    db.commit()
    return out


@router.post("/jobs/{job_id}/reprint")
def trigger_reprint(
    job_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"job_id": job_id, "action": "reprint"})
    claim = claim_idempotent(db, f"dash_reprint:{shop.id}:{job_id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        db.rollback()
        raise HTTPException(status_code=404, detail="Job not found")
    _refuse_if_files_deleted(db, job)
    from app.commission import sync_job_commission_on_status_change
    sync_job_commission_on_status_change(job, "queued", db)
    job.print_attempt = (job.print_attempt or 1) + 1
    job.manual_print_approved = True
    job.status = "queued"
    job.updated_at = datetime.utcnow()
    db.add(AuditLog(
        shop_id=shop.id, user_id=current_user.id, job_id=job.id,
        action="reprint", detail=json.dumps({"print_attempt": job.print_attempt}),
    ))
    out = {"id": job.id, "token": job.token, "status": job.status, "print_attempt": job.print_attempt}
    finish_idempotent(claim, 200, out)
    db.commit()
    return out


# ---------------------------------------------------------------------------
# GET "/jobs/{job_id}/files/{file_id}/pdf" — authenticated PDF view/download
# ---------------------------------------------------------------------------

@router.get("/jobs/{job_id}/files/{file_id}/pdf")
def dashboard_download_pdf(
    job_id: int,
    file_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    q = db.query(JobFile).filter(JobFile.job_id == job.id)
    jf = q.filter(JobFile.public_id == file_id).first()
    if not jf and file_id.isdigit():
        jf = q.filter(JobFile.id == int(file_id)).first()
    if not jf or not jf.pdf_path:
        raise HTTPException(status_code=404, detail="PDF not available")
    abs_pdf = os.path.join(os.path.abspath(settings.UPLOAD_DIR), jf.pdf_path)
    if not os.path.exists(abs_pdf):
        raise HTTPException(status_code=404, detail="PDF file missing on disk")

    from app import file_handler
    return FileResponse(
        abs_pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": file_handler.content_disposition_inline(jf.original_filename)},
    )


# ---------------------------------------------------------------------------
# PATCH "/queue/{job_id}/status" — dashboard status update (staff)
# ---------------------------------------------------------------------------

DASHBOARD_VALID_STATUSES = {
    "queued", "printing", "printed", "ready", "out_for_delivery", "collected", "cancelled", "failed"
}


@router.patch("/queue/{job_id}/status")
def dashboard_update_job_status(
    job_id: int,
    body: dict,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"job_id": job_id, **body})
    claim = claim_idempotent(db, f"dash_q_status:{shop.id}:{job_id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        db.rollback()
        raise HTTPException(status_code=404, detail="Job not found")
    new_status = body.get("status")
    if not new_status or new_status not in DASHBOARD_VALID_STATUSES:
        db.rollback()
        raise HTTPException(status_code=422, detail=f"Invalid status: {new_status}")
    if new_status == "queued":
        _refuse_if_files_deleted(db, job)
    from app.commission import sync_job_commission_on_status_change
    sync_job_commission_on_status_change(job, new_status, db)
    old_status = job.status
    job.status = new_status
    job.updated_at = datetime.utcnow()
    out = {"id": job.id, "token": job.token, "status": job.status}
    finish_idempotent(claim, 200, out)
    db.commit()
    push.notify_ready(job, shop, old_status)
    return out


# ---------------------------------------------------------------------------
# GET "/queue/{job_id}" — job detail (files + options)
# ---------------------------------------------------------------------------

@router.get("/queue/{job_id}")
def dashboard_job_detail(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    files = db.query(JobFile).filter(JobFile.job_id == job.id).all()
    printers_by_id = {p.id: p for p in printer_logic.shop_printers(db, shop.id)}
    file_items = []
    for jf in files:
        binding_name = None
        if jf.binding_option_id:
            bo = db.query(BindingOption).filter(BindingOption.id == jf.binding_option_id).first()
            binding_name = bo.name if bo else None
        paper_name = None
        if jf.paper_option_id:
            po = db.query(PaperOption).filter(PaperOption.id == jf.paper_option_id).first()
            paper_name = po.name if po else None
        file_items.append({
            "id": jf.id,
            "original_filename": jf.original_filename,
            "page_count": jf.page_count,
            "color_mode": jf.color_mode,
            "sides": jf.sides,
            "paper_size": jf.paper_size,
            "paper_name": paper_name,
            "copies": jf.copies,
            "pages_per_sheet": jf.pages_per_sheet,
            "page_range": jf.page_range,
            "orientation": jf.orientation,
            "binding_option_id": jf.binding_option_id,
            "binding_name": binding_name,
            "notes": jf.notes,
            "price": jf.price,
            "has_pdf": bool(jf.pdf_path),
            "upload_status": jf.upload_status,
            "printer_id": jf.printer_id,
            "printer_name": printer_logic.display_name(printers_by_id[jf.printer_id]) if jf.printer_id in printers_by_id else None,
            "printed_on": jf.printed_on,
        })
    return {
        "id": job.id,
        "token": job.token,
        "customer_name": job.customer_name,
        "customer_phone": job.customer_phone,
        "status": job.status,
        "total_pages": job.total_pages,
        "total_price": job.total_price,
        "commission_amount": job.commission_amount,
        "payment_method": job.payment_method,
        "payment_status": job.payment_status,
        "upi_utr": job.upi_utr,
        "priority": job.priority or 0,
        "notes": job.notes,
        **_delivery_fields(job),
        "print_attempt": job.print_attempt or 1,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "files_deleted": all_files_deleted(files),
        "files": file_items,
    }


# ===========================================================================
# PRINTERS  —  the owner sees every printer on the shop PC and can rename / switch off / retarget
# ===========================================================================

def _printers_payload(db: Session, shop_id: int) -> dict:
    rows = printer_logic.shop_printers(db, shop_id)
    now = datetime.utcnow()
    return {
        "printers": [printer_logic.printer_dict(p, now) for p in rows],
        "printers_enabled": sum(1 for p in rows if p.is_enabled),
        "printers_summary": printer_logic.summary_text(rows, now),
    }


@router.get("/printers")
def list_printers(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    return JSONResponse(content=_printers_payload(db, shop.id), headers={"Cache-Control": "private, no-store"})


@router.patch("/printers/{printer_id}")
def update_printer(
    printer_id: int,
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    shop = _require_shop(current_user, db)
    p = db.query(ShopPrinter).filter(ShopPrinter.id == printer_id, ShopPrinter.shop_id == shop.id).first()
    if not p:
        raise HTTPException(status_code=404, detail="Printer not found")
    try:
        changes = printer_logic.apply_owner_edit(db, shop.id, p, body)
    except printer_logic.PrinterEditError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))
    if changes:
        db.add(AuditLog(
            shop_id=shop.id, user_id=current_user.id, job_id=None,
            action="printer_update", detail=json.dumps({"printer": p.os_name, **changes}),
        ))
    db.commit()
    return _printers_payload(db, shop.id)


@router.patch("/jobs/{job_id}/files/{file_id}/printer")
def set_file_printer(
    job_id: int,
    file_id: int,
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Send one file of an order to a specific printer (or back to automatic with printer_id = null)."""
    shop = _require_shop(current_user, db)
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    jf = db.query(JobFile).filter(JobFile.id == file_id, JobFile.job_id == job.id).first()
    if not jf:
        raise HTTPException(status_code=404, detail="File not found")
    if "printer_id" not in body:
        raise HTTPException(status_code=422, detail="Choose a printer.")
    raw = body["printer_id"]
    printer = None
    if raw is not None:
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise HTTPException(status_code=422, detail="Choose a printer.")
        printer = db.query(ShopPrinter).filter(ShopPrinter.id == raw, ShopPrinter.shop_id == shop.id).first()
        if not printer:
            raise HTTPException(status_code=404, detail="Printer not found")
        if not printer.is_enabled:
            raise HTTPException(status_code=422, detail="That printer is switched off.")
    if job.status == "printing":
        raise HTTPException(status_code=409, detail="This order is printing right now. Try again when it finishes.")

    new_id = printer.id if printer else None
    if jf.printer_id != new_id:
        old_id = jf.printer_id
        jf.printer_id = new_id
        job.updated_at = datetime.utcnow()      # changes the queue ETag so every open dashboard refreshes
        db.add(AuditLog(
            shop_id=shop.id, user_id=current_user.id, job_id=job.id,
            action="file_printer_change",
            detail=json.dumps({"file_id": jf.id, "from": old_id, "to": new_id}),
        ))
        db.commit()
    return {
        "file_id": jf.id,
        "printer_id": new_id,
        "printer_name": printer_logic.display_name(printer) if printer else None,
        "warning": printer_logic.override_warning(jf.color_mode, jf.paper_size, printer) if printer else None,
    }
