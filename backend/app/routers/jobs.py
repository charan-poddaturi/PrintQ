import hashlib
import json
import os
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Header, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Shop, Job, JobFile, AgentHeartbeat, AuditLog, BindingOption, PaperOption, ShopPrinter
from app import printers as printer_logic
from app import agentkeys
from app import push
from app.schemas import HeartbeatIn
from app.config import settings
from app.auth import verify_and_consume_pairing_code
from app.ratelimit import enforce_rate_limit, get_client_ip, reject_bad_api_key

router = APIRouter(prefix="/api/jobs", tags=["agent"])


def _get_print_ready_pdf(abs_pdf: str, jf: JobFile) -> tuple[str, str, int]:
    """Return (compact_pdf_path, sha256_hex, size_bytes) with disk + sidecar digest caching."""
    from app import file_handler

    pps = int(jf.pages_per_sheet or 1)
    color = (jf.color_mode or "bw").strip().lower()
    range_sig = hashlib.sha256(f"{jf.page_range or ''}|{pps}|{color}".encode()).hexdigest()[:10]
    compact_path = f"{abs_pdf}_print_{pps}_{color}_{range_sig}.pdf"
    sha_path = f"{compact_path}.sha256"

    if not os.path.exists(compact_path):
        file_handler.prepare_compact_pdf(
            abs_pdf,
            compact_path,
            pages_per_sheet=pps,
            page_range=jf.page_range,
            color_mode=color,
        )

    size_bytes = os.path.getsize(compact_path)
    digest = ""
    if os.path.exists(sha_path):
        try:
            raw_meta = open(sha_path, "r", encoding="utf-8").read().strip().split(":")
            if len(raw_meta) == 2 and int(raw_meta[0]) == size_bytes:
                digest = raw_meta[1]
        except Exception:
            digest = ""
    if not digest:
        digest = file_handler.file_sha256(compact_path)
        try:
            with open(sha_path, "w", encoding="utf-8") as sf:
                sf.write(f"{size_bytes}:{digest}")
        except OSError:
            pass
    return compact_path, digest, size_bytes


@router.post("/pair")
def pair_agent(body: dict, request: Request, db: Session = Depends(get_db)):
    """Exchange a random one-time shop pairing code for a new shop PC key.

    The key is made here, handed over once and stored only as a hash. It replaces the shop's earlier key, so the PC that
    pairs last is the shop's PC; a PC still using the earlier key is refused until it pairs again.
    """
    code = str(body.get("pairing_code") or "").strip()
    enforce_rate_limit(request, "pair_ip", settings.RATE_LIMIT_PAIR_PER_MIN, window_seconds=60)
    shop = verify_and_consume_pairing_code(code, db, client_ip=get_client_ip(request))
    if not shop:
        raise HTTPException(status_code=401, detail="Invalid or expired pairing code")
    key = agentkeys.new_key()
    agentkeys.set_key(shop, key)
    db.add(AuditLog(shop_id=shop.id, action="agent_paired", detail=json.dumps({"key_prefix": key[:agentkeys.KEY_PREFIX_LEN]}), ip=get_client_ip(request)))
    db.commit()
    return {
        "ok": True,
        "shop_id": shop.id,
        "shop_name": shop.name,
        "shop_slug": shop.slug,
        "api_key": key,
    }


# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------

def get_shop_by_api_key(
    request: Request,
    x_api_key: str = Header(...),
    db: Session = Depends(get_db),
) -> Shop:
    shop = agentkeys.find_shop(db, x_api_key, active_only=True)
    if not shop:
        reject_bad_api_key(request)
    return shop


# ---------------------------------------------------------------------------
# Job serializer
# ---------------------------------------------------------------------------

def _serialize_jobs_batch(jobs: list[Job], shop_id: int, db: Session) -> list[dict]:
    if not jobs:
        return []
    job_ids = [j.id for j in jobs]
    all_files = db.query(JobFile).filter(JobFile.job_id.in_(job_ids)).all()
    files_by_job: dict[int, list[JobFile]] = {}
    for jf in all_files:
        files_by_job.setdefault(jf.job_id, []).append(jf)

    binding_map = {
        b.id: b.name
        for b in db.query(BindingOption).filter(BindingOption.shop_id == shop_id).all()
    }
    paper_map = {
        p.id: p.name
        for p in db.query(PaperOption).filter(PaperOption.shop_id == shop_id).all()
    }
    override_ids = {jf.printer_id for jf in all_files if jf.printer_id}
    override_map = {
        p.id: p
        for p in db.query(ShopPrinter).filter(ShopPrinter.shop_id == shop_id, ShopPrinter.id.in_(override_ids)).all()
    } if override_ids else {}

    result = []
    for job in jobs:
        files_list = []
        up_root = os.path.abspath(settings.UPLOAD_DIR)
        for jf in files_by_job.get(job.id, []):
            binding_name = binding_map.get(jf.binding_option_id, "") if jf.binding_option_id else ""
            paper_name = paper_map.get(jf.paper_option_id, "") if jf.paper_option_id else ""
            file_sha = None
            compact_bytes = None
            if jf.pdf_path and jf.upload_status == "ready":
                abs_pdf = os.path.join(up_root, jf.pdf_path)
                if os.path.exists(abs_pdf):
                    try:
                        _, file_sha, compact_bytes = _get_print_ready_pdf(abs_pdf, jf)
                    except Exception:
                        pass
            files_list.append({
                "id": jf.id,
                "original_filename": jf.original_filename,
                "page_count": jf.page_count,
                "color_mode": jf.color_mode,
                "sides": jf.sides,
                "paper_size": jf.paper_size,
                "copies": jf.copies,
                "pages_per_sheet": jf.pages_per_sheet,
                "page_range": jf.page_range,
                "upload_status": jf.upload_status,
                "pdf_path": jf.pdf_path,
                "file_sha256": file_sha,
                "compact_size_bytes": compact_bytes,
                "thumbnail_path": jf.thumbnail_path,
                "price": jf.price,
                "notes": jf.notes,
                # Owner chose a specific printer for this file (None = automatic routing)
                "printer_override": (
                    {"id": override_map[jf.printer_id].id, "os_name": override_map[jf.printer_id].os_name}
                    if jf.printer_id in override_map else None
                ),
                "printed_on": jf.printed_on,
                "options": {
                    "color_mode": jf.color_mode,
                    "sides": jf.sides,
                    "paper_size": jf.paper_size,
                    "paper_type": paper_name,
                    "copies": jf.copies,
                    "pages_per_sheet": jf.pages_per_sheet,
                    "nup_applied": bool((jf.pages_per_sheet or 1) > 1),
                    "page_range": jf.page_range,
                    "orientation": jf.orientation,
                    "binding_type": binding_name,
                    "notes": jf.notes,
                },
            })
        result.append({
            "id": job.id,
            "token": job.token,
            "token_number": job.token,
            "customer_name": job.customer_name,
            "customer_phone": job.customer_phone,
            "status": job.status,
            "total_pages": job.total_pages,
            "total_price": job.total_price,
            "commission_amount": job.commission_amount,
            "payment_method": job.payment_method,
            "payment_status": job.payment_status,
            "notes": job.notes,
            "priority": job.priority or 0,
            "print_attempt": job.print_attempt or 1,
            "is_delivery": bool(job.is_delivery),     # so the shop PC app never collects a delivery by itself
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "updated_at": job.updated_at.isoformat() if job.updated_at else None,
            "files": files_list,
        })
    return result


def _job_to_dict(job: Job, db: Session) -> dict:
    return _serialize_jobs_batch([job], job.shop_id, db)[0]


# ---------------------------------------------------------------------------
# GET "" — list jobs (with ETag / 304 Not Modified for efficient polling)
# ---------------------------------------------------------------------------

@router.get("")
def list_jobs(
    request: Request,
    status: str = None,
    agent_poll: bool = False,
    since: str | None = None,
    limit: int = 50,
    offset: int = 0,
    shop: Shop = Depends(get_shop_by_api_key),
    db: Session = Depends(get_db),
):
    query = db.query(Job).filter(Job.shop_id == shop.id, Job.customer_name != "__upload__")
    if status:
        query = query.filter(Job.status == status)
    if agent_poll and not shop.auto_print:
        query = query.filter(Job.manual_print_approved == True)
    if since:
        try:
            since_dt = datetime.fromisoformat(since.replace("Z", "+00:00")).replace(tzinfo=None)
            query = query.filter(Job.updated_at >= since_dt)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid 'since' timestamp")
    order_cols = (
        (func.coalesce(Job.priority, 0).desc(), Job.created_at.asc())
        if (status == "queued" or agent_poll)
        else (func.coalesce(Job.priority, 0).desc(), Job.created_at.desc())
    )
    jobs = query.order_by(*order_cols).offset(offset).limit(limit).all()

    sig_src = "|".join(
        f"{j.id}:{j.status}:{j.priority or 0}:{j.print_attempt}:{j.updated_at.isoformat() if j.updated_at else ''}"
        for j in jobs
    )
    etag = f'"{hashlib.sha256(f"{shop.id}:{status}:{agent_poll}:{since}:{sig_src}".encode()).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})

    payload = _serialize_jobs_batch(jobs, shop.id, db)
    return JSONResponse(content=payload, headers={"ETag": etag})


# ---------------------------------------------------------------------------
# GET "/{job_id}" — job detail
# ---------------------------------------------------------------------------

@router.get("/{job_id}")
def get_job(
    job_id: int,
    shop: Shop = Depends(get_shop_by_api_key),
    db: Session = Depends(get_db),
):
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return _job_to_dict(job, db)


# ---------------------------------------------------------------------------
# PATCH "/{job_id}/status" — update job status
# ---------------------------------------------------------------------------

VALID_STATUSES = {
    "uploaded", "awaiting_payment", "queued",
    "printing", "printed", "ready", "collected",
    "failed", "cancelled",
}


@router.patch("/{job_id}/status")
def update_job_status(
    job_id: int,
    body: dict,
    shop: Shop = Depends(get_shop_by_api_key),
    db: Session = Depends(get_db),
):
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    new_status = body.get("status")
    if not new_status or new_status not in VALID_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid status. Must be one of: {sorted(VALID_STATUSES)}",
        )

    if job.is_delivery and new_status == "collected":
        # Only the shop owner hands a delivery over (with the customer's code). Shop PC apps older than this rule
        # still mark finished orders collected by themselves after a while: answer "fine" and change nothing,
        # so they stop asking and the order stays ready for the delivery.
        return _job_to_dict(job, db)

    from app.commission import sync_job_commission_on_status_change
    sync_job_commission_on_status_change(job, new_status, db)

    old_status = job.status
    job.status = new_status
    job.updated_at = datetime.utcnow()

    error_message = body.get("error_message")
    agent_note    = body.get("agent_note")

    # Newer agents say which printer printed each file: [{file_id, printer}]. Only files that belong
    # to THIS job (and therefore this shop) are updated; anything else is ignored, never an error.
    printed = body.get("files_printed")
    if isinstance(printed, list) and printed:
        job_files = {jf.id: jf for jf in db.query(JobFile).filter(JobFile.job_id == job.id).all()}
        for entry in printed[:50]:
            if not isinstance(entry, dict):
                continue
            fid = entry.get("file_id")
            jf = job_files.get(fid) if isinstance(fid, int) and not isinstance(fid, bool) else None
            name = printer_logic.clean_text(entry.get("printer"), printer_logic.MAX_NAME_LEN)
            if jf is not None and name:
                jf.printed_on = name

    audit = AuditLog(
        shop_id=shop.id,
        job_id=job.id,
        action="status_change",
        detail=json.dumps({
            "from": old_status,
            "to": new_status,
            "error_message": error_message,
            "agent_note": agent_note,
        }),
    )
    db.add(audit)
    db.commit()
    db.refresh(job)
    if not body.get("partial"):      # half-printed: the shop sorts it out before the customer is called
        push.notify_ready(job, shop, old_status)
    return _job_to_dict(job, db)


# ---------------------------------------------------------------------------
# POST "/heartbeat"
# ---------------------------------------------------------------------------

@router.post("/heartbeat")
def heartbeat(
    body: HeartbeatIn,
    shop: Shop = Depends(get_shop_by_api_key),
    db: Session = Depends(get_db),
):
    shop_id = shop.id
    printer_names_str = json.dumps(body.printer_names) if body.printer_names else "[]"
    health_str = json.dumps(body.printer_health) if body.printer_health is not None else None
    waiting_given = isinstance(body.waiting, list)
    waiting_str = json.dumps(printer_logic.clean_waiting(body.waiting)) if waiting_given else None
    if waiting_given and waiting_str == "[]":
        waiting_str = None

    # Two heartbeats of a brand-new shop can arrive together (agent started twice). The second insert
    # hits the unique(shop_id) constraint: roll back and update the row the first one created.
    for attempt in range(3):
        hb = db.query(AgentHeartbeat).filter(AgentHeartbeat.shop_id == shop_id).first()
        if hb:
            hb.last_seen = datetime.utcnow()
            hb.version = body.version
            hb.printer_names = printer_names_str
            hb.paused = bool(body.paused)
            hb.paused_reason = body.paused_reason if body.paused else None
            if health_str is not None:
                hb.printer_health = health_str
            if waiting_given:
                hb.waiting_jobs = waiting_str
        else:
            db.add(AgentHeartbeat(
                shop_id=shop_id,
                last_seen=datetime.utcnow(),
                version=body.version,
                printer_names=printer_names_str,
                paused=bool(body.paused),
                paused_reason=body.paused_reason if body.paused else None,
                printer_health=health_str,
                waiting_jobs=waiting_str,
            ))
        try:
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            if attempt == 2:
                raise

    # Printer list (new agents). Safe by design: never raises, so the heartbeat itself always succeeds.
    printer_logic.upsert_from_heartbeat(db, shop_id, body.printers)

    pending_count = (
        db.query(Job)
        .filter(Job.shop_id == shop_id, Job.status == "queued")
        .count()
    )
    return {
        "ok": True,
        "pending_jobs": pending_count,
        "printers_config": printer_logic.printers_config(db, shop_id),
        "enable_agent_predownload": bool(settings.ENABLE_AGENT_PREDOWNLOAD),
    }


# ---------------------------------------------------------------------------
# GET "/{job_id}/files/{file_id}/pdf" — stream compact PDF with HTTP Range & SHA-256
# ---------------------------------------------------------------------------

def _parse_range_header(range_hdr: str, total_size: int) -> tuple[int, int] | None:
    """Parse single-span HTTP Range header; return (start, end) inclusive or None if invalid."""
    spec = range_hdr.strip()
    if not spec.lower().startswith("bytes="):
        return None
    span = spec[6:].strip()
    if "," in span or "-" not in span:
        return None
    left, right = span.split("-", 1)
    if left == "":
        if not right.isdigit():
            return None
        suffix = int(right)
        if suffix <= 0 or total_size <= 0:
            return None
        start = max(0, total_size - suffix)
        end = total_size - 1
        return (start, end)
    if not left.isdigit():
        return None
    start = int(left)
    if start >= total_size:
        return None
    if right == "":
        end = total_size - 1
    elif right.isdigit():
        end = min(int(right), total_size - 1)
    else:
        return None
    if end < start:
        return None
    return (start, end)


@router.get("/{job_id}/files/{file_id}/pdf")
def stream_pdf(
    job_id: int,
    file_id: str,
    request: Request,
    shop: Shop = Depends(get_shop_by_api_key),
    db: Session = Depends(get_db),
):
    job = db.query(Job).filter(Job.id == job_id, Job.shop_id == shop.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    q = db.query(JobFile).filter(JobFile.job_id == job.id)
    jf = q.filter(JobFile.public_id == file_id).first()
    if not jf and file_id.isdigit():
        jf = q.filter(JobFile.id == int(file_id)).first()
    if not jf:
        raise HTTPException(status_code=404, detail="File not found")

    if not jf.pdf_path:
        raise HTTPException(status_code=404, detail="PDF not yet generated")

    abs_pdf = os.path.join(os.path.abspath(settings.UPLOAD_DIR), jf.pdf_path)
    if not os.path.exists(abs_pdf):
        raise HTTPException(status_code=404, detail="PDF file missing on disk")

    from app import file_handler

    stream_path, file_digest, total_size = _get_print_ready_pdf(abs_pdf, jf)
    common_headers = {
        "Content-Disposition": file_handler.content_disposition_inline(jf.original_filename),
        "Accept-Ranges": "bytes",
        "X-File-SHA256": file_digest,
    }

    range_hdr = request.headers.get("range")
    if range_hdr:
        parsed = _parse_range_header(range_hdr, total_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total_size}", **common_headers},
            )
        start, end = parsed
        length = end - start + 1

        def _iter_range():
            remaining = length
            with open(stream_path, "rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            _iter_range(),
            status_code=206,
            media_type="application/pdf",
            headers={
                **common_headers,
                "Content-Range": f"bytes {start}-{end}/{total_size}",
                "Content-Length": str(length),
            },
        )

    return FileResponse(
        stream_path,
        media_type="application/pdf",
        headers=common_headers,
    )
