import hashlib
import json
import os
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Header, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Shop, Job, JobFile, AgentHeartbeat, AuditLog, BindingOption, PaperOption
from app.schemas import HeartbeatIn
from app.config import settings

router = APIRouter(prefix="/api/jobs", tags=["agent"])


# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------

def get_shop_by_api_key(
    x_api_key: str = Header(...),
    db: Session = Depends(get_db),
) -> Shop:
    shop = (
        db.query(Shop)
        .filter(Shop.api_key == x_api_key, Shop.is_active == True)
        .first()
    )
    if not shop:
        raise HTTPException(status_code=401, detail="Invalid API key")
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

    result = []
    for job in jobs:
        files_list = []
        for jf in files_by_job.get(job.id, []):
            binding_name = binding_map.get(jf.binding_option_id, "") if jf.binding_option_id else ""
            paper_name = paper_map.get(jf.paper_option_id, "") if jf.paper_option_id else ""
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
                "thumbnail_path": jf.thumbnail_path,
                "price": jf.price,
                "notes": jf.notes,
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
async def list_jobs(
    request: Request,
    status: str = None,
    agent_poll: bool = False,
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
    etag = f'"{hashlib.sha256(f"{shop.id}:{status}:{agent_poll}:{sig_src}".encode()).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})

    payload = _serialize_jobs_batch(jobs, shop.id, db)
    return JSONResponse(content=payload, headers={"ETag": etag})


# ---------------------------------------------------------------------------
# GET "/{job_id}" — job detail
# ---------------------------------------------------------------------------

@router.get("/{job_id}")
async def get_job(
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
async def update_job_status(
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

    old_status = job.status
    job.status = new_status
    job.updated_at = datetime.utcnow()

    error_message = body.get("error_message")
    agent_note    = body.get("agent_note")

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
    return _job_to_dict(job, db)


# ---------------------------------------------------------------------------
# POST "/heartbeat"
# ---------------------------------------------------------------------------

@router.post("/heartbeat")
async def heartbeat(
    body: HeartbeatIn,
    shop: Shop = Depends(get_shop_by_api_key),
    db: Session = Depends(get_db),
):
    hb = db.query(AgentHeartbeat).filter(AgentHeartbeat.shop_id == shop.id).first()
    printer_names_str = json.dumps(body.printer_names) if body.printer_names else "[]"
    health_str = json.dumps(body.printer_health) if body.printer_health is not None else None

    if hb:
        hb.last_seen = datetime.utcnow()
        hb.version = body.version
        hb.printer_names = printer_names_str
        hb.paused = bool(body.paused)
        hb.paused_reason = body.paused_reason if body.paused else None
        if health_str is not None:
            hb.printer_health = health_str
    else:
        hb = AgentHeartbeat(
            shop_id=shop.id,
            last_seen=datetime.utcnow(),
            version=body.version,
            printer_names=printer_names_str,
            paused=bool(body.paused),
            paused_reason=body.paused_reason if body.paused else None,
            printer_health=health_str,
        )
        db.add(hb)

    db.commit()

    pending_count = (
        db.query(Job)
        .filter(Job.shop_id == shop.id, Job.status == "queued")
        .count()
    )
    return {"ok": True, "pending_jobs": pending_count}


# ---------------------------------------------------------------------------
# GET "/{job_id}/files/{file_id}/pdf" — stream PDF
# ---------------------------------------------------------------------------

@router.get("/{job_id}/files/{file_id}/pdf")
async def stream_pdf(
    job_id: int,
    file_id: str,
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

    stream_path = abs_pdf
    pps = int(jf.pages_per_sheet or 1)
    if pps > 1:
        from app import file_handler
        range_sig = hashlib.sha256(str(jf.page_range or "").encode()).hexdigest()[:8]
        nup_path = f"{abs_pdf}_nup{pps}_{range_sig}.pdf"
        if not os.path.exists(nup_path):
            file_handler.impose_nup_pdf(abs_pdf, pps, nup_path, page_range=jf.page_range)
        stream_path = nup_path

    def iter_file():
        with open(stream_path, "rb") as f:
            while chunk := f.read(65536):
                yield chunk

    return StreamingResponse(
        iter_file(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{jf.original_filename}.pdf"'
        },
    )
