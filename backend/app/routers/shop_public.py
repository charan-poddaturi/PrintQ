import hashlib
import hmac
import unicodedata
import secrets
import json
import math
import os
import pathlib
import re
import shutil
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, date

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Header, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
from sqlalchemy import and_, func, or_, text as sa_text
from sqlalchemy.orm import Session

from app.database import get_db, SessionLocal
from app.models import (
    Shop, Job, JobFile, PricingRule, BindingOption, PaperOption,
    CommissionLedger, AuditLog
)
from app.schemas import (
    ShopPublicOut, ShopConfigOut, PaperOptionOut, BindingOptionOut,
    JobCreate, PriceCalcRequest, PriceCalcResponse, PriceLineItem, JobStatusOut
)
from app.auth import sign_file_token, verify_file_token
from app.safecmp import safe_equal
from app.pricing import calculate_job_price, parse_page_range
from app.tasks import process_job_file
from app.config import settings
from app.ratelimit import enforce_rate_limit, get_client_ip
from app import uploadguard
from app.textclean import clean_text
from app import push
from app.idempotency import (
    extract_idempotency_key,
    canonical_request_hash,
    claim_idempotent,
    finish_idempotent,
)
from app import file_handler
from app import delivery as delivery_rules
from app.models import DeliveryPlace

router = APIRouter(prefix="/s/{shop_slug}", tags=["public"])

PAPER_SIZES = ["A4", "A3", "A5", "Legal"]


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def get_shop_or_404(shop_slug: str, db: Session) -> Shop:
    shop = db.query(Shop).filter(
        Shop.slug == shop_slug,
        Shop.is_active == True,
    ).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    return shop


def _build_shop_config(shop: Shop, db: Session) -> dict:
    paper_options = (
        db.query(PaperOption)
        .filter(PaperOption.shop_id == shop.id, PaperOption.is_active == True)
        .order_by(PaperOption.sort_order)
        .all()
    )
    binding_options_orm = (
        db.query(BindingOption)
        .filter(BindingOption.shop_id == shop.id, BindingOption.is_active == True)
        .order_by(BindingOption.sort_order)
        .all()
    )

    # None option always first
    binding_options = [BindingOptionOut(id=None, name="None", price=0.0)]
    for bo in binding_options_orm:
        binding_options.append(BindingOptionOut.model_validate(bo))

    accepted_types = [
        f".{t.strip()}" for t in shop.accepted_file_types.split(",") if t.strip()
    ]

    return ShopConfigOut(
        name=shop.name,
        logo_url=shop.logo_url,
        accepted_file_types=shop.accepted_file_types,
        max_file_size_mb=uploadguard.effective_max_file_mb(shop),
        max_job_size_mb=shop.max_job_size_mb,
        max_files_per_job=shop.max_files_per_job,
        min_order=shop.min_order or 0.0,
        upi_id=shop.upi_id,
        open=shop.open,
        shop_slug=shop.slug,
        paper_sizes=PAPER_SIZES,
        paper_options=[PaperOptionOut.model_validate(p) for p in paper_options],
        binding_options=binding_options,
        enable_chunked_upload=bool(settings.ENABLE_CHUNKED_UPLOAD),
        enable_offline_queue=bool(settings.ENABLE_OFFLINE_QUEUE),
        delivery=delivery_rules.delivery_config(shop, db),
    )


def _shop_config_json(shop: Shop, db: Session) -> dict:
    cfg = _build_shop_config(shop, db)
    return cfg.model_dump()


# ---------------------------------------------------------------------------
# GET "" / "/"
# ---------------------------------------------------------------------------

def _json_for_script(data) -> str:
    """JSON that is safe inside <script>: no raw <, > or & (so no </script> or <!-- from a shop name) and no U+2028/9."""
    return (
        json.dumps(data)
        .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    )


def _inject_shop_config(html: str, script_tag: str) -> str:
    """Put this shop's config BEFORE the page's own scripts.

    The page reads window.SHOP_CONFIG as soon as its main script runs, so a tag added at the
    end of <body> arrives too late: every shop would then show (and send orders to) the
    built-in fallback shop. The fallback block only fills in when nothing was set before it.
    """
    marker = "<!-- ───── SHOP_CONFIG FALLBACK ───── -->"
    if marker in html:
        return html.replace(marker, f"{script_tag}\n{marker}", 1)
    i = html.find("<script")
    if i != -1:
        return html[:i] + script_tag + "\n" + html[i:]
    return html.replace("</body>", f"{script_tag}\n</body>", 1)


@router.get("", include_in_schema=False)
@router.get("/", include_in_schema=False)
def shop_home(shop_slug: str, request: Request, db: Session = Depends(get_db)):
    shop = get_shop_or_404(shop_slug, db)
    accept = request.headers.get("accept", "")

    if "text/html" in accept:
        frontend_dir = pathlib.Path(__file__).parent.parent.parent.parent / "frontend"
        index_path = frontend_dir / "index.html"
        if index_path.exists():
            html = index_path.read_text(encoding="utf-8")
            config_json = _json_for_script(_shop_config_json(shop, db))
            script_tag = f"<script>window.SHOP_CONFIG={config_json};</script>"
            html = _inject_shop_config(html, script_tag)
            return HTMLResponse(content=html, headers={"Cache-Control": "no-cache"})

    return JSONResponse(content=_shop_config_json(shop, db))


# ---------------------------------------------------------------------------
# GET "/config"
# ---------------------------------------------------------------------------

@router.get("/config")
def shop_config(shop_slug: str, db: Session = Depends(get_db)):
    shop = get_shop_or_404(shop_slug, db)
    return _shop_config_json(shop, db)


# ---------------------------------------------------------------------------
# POST "/upload-file"
# ---------------------------------------------------------------------------

def _require_open_shop(shop: Shop) -> None:
    if not shop.open:
        raise HTTPException(
            status_code=403,
            detail="Shop is currently closed and not accepting orders",
        )


def _validate_upload_ext_and_size(shop: Shop, filename: str, size_bytes: int | None = None) -> None:
    ext = pathlib.Path(filename).suffix.lower()
    accepted_exts = {f".{t.strip().lower()}" for t in shop.accepted_file_types.split(",") if t.strip()}
    if ext not in accepted_exts:
        raise HTTPException(
            status_code=400,
            detail=f"File type '{ext}' not accepted. Accepted: {shop.accepted_file_types}",
        )
    if size_bytes is not None:
        max_mb = uploadguard.effective_max_file_mb(shop)
        if size_bytes > max_mb * 1024 * 1024:
            raise HTTPException(
                status_code=400,
                detail=f"File exceeds max size of {max_mb} MB",
            )


def _insert_uploaded_file(
    db: Session,
    shop: Shop,
    filename: str,
    stored_path: str,
    pub_id: str | None = None,
) -> tuple[dict, JobFile]:
    pub_id = pub_id or uuid.uuid4().hex
    up_secret = secrets.token_urlsafe(24)
    job_file = JobFile(
        job_id=None,
        shop_id=shop.id,
        public_id=pub_id,
        upload_secret=up_secret,
        original_filename=filename,
        stored_path=stored_path,
        upload_status="pending",
    )
    db.add(job_file)
    db.flush()
    return {
        "job_file_id": job_file.public_id,
        "upload_secret": job_file.upload_secret,
        "original_filename": filename,
        "upload_status": "processing",
    }, job_file


def _finalize_uploaded_file(
    db: Session,
    shop: Shop,
    filename: str,
    stored_path: str,
    background_tasks: BackgroundTasks,
    pub_id: str | None = None,
) -> dict:
    out_data, job_file = _insert_uploaded_file(db, shop, filename, stored_path, pub_id=pub_id)
    db.commit()
    db.refresh(job_file)
    if settings.CONVERSION_MODE != "worker":
        background_tasks.add_task(process_job_file, job_file.id)
    return out_data


def _resolve_uploaded_file(
    db: Session,
    shop_id: int,
    file_ref: int | str,
    upload_secret: str | None,
) -> JobFile:
    """Resolve an uploaded file by unguessable public_id and verify per-upload secret."""
    ref_str = str(file_ref or "").strip()
    if not ref_str:
        raise HTTPException(status_code=404, detail="Uploaded file not found")
    jf = (
        db.query(JobFile)
        .outerjoin(Job, JobFile.job_id == Job.id)
        .filter(
            JobFile.public_id == ref_str,
            or_(JobFile.shop_id == shop_id, Job.shop_id == shop_id),
        )
        .first()
    )
    if not jf:
        raise HTTPException(status_code=404, detail="Uploaded file not found")
    if not upload_secret or not jf.upload_secret or not safe_equal(jf.upload_secret, upload_secret):
        raise HTTPException(status_code=403, detail="Invalid or missing upload secret")
    return jf


MAX_CHUNKS = 20000   # far more than any real file needs (2000 chunks of 256 KB = 500 MB)


def _safe_filename(raw) -> str:
    """A file name that is safe to store: no folders, no control or Windows-reserved characters, at most 120 long."""
    name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = clean_text(name, 5000)
    name = re.sub(r'[<>:"|?*]', "_", name).strip(" .")
    if len(name) > 120:
        ext = pathlib.PurePath(name).suffix[:10]
        name = name[: 120 - len(ext)] + ext
    return name or "upload"


def _int_field(body: dict, key: str, default: int = 0) -> int:
    """A whole number from a JSON body: missing -> default; anything else that is not a number -> clean 400."""
    value = body.get(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise HTTPException(status_code=400, detail=f"{key} must be a whole number")
    try:
        number = int(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{key} must be a whole number")
    if abs(number) > 10 ** 12:
        raise HTTPException(status_code=400, detail=f"{key} is out of range")
    return number


@router.post("/upload-file")
async def upload_file(
    shop_slug: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    enforce_rate_limit(request, "upload_file", settings.RATE_LIMIT_UPLOAD_PER_MIN, subject_key=f"upload:{shop_slug}")
    ip = get_client_ip(request)
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    # Refuse a file that is too big, a full disk or a used-up quota BEFORE the body is received (own short
    # database session, closed before we wait for a slow phone).
    await run_in_threadpool(_precheck_upload, shop_slug, declared, ip)
    # Receive the body first: no database connection may be held while we wait for a slow phone.
    form = await request.form(max_files=3, max_fields=10)
    upload = form.get("file")
    if not upload:
        raise HTTPException(status_code=422, detail="No file field in form data")
    if not isinstance(upload, StarletteUploadFile):
        raise HTTPException(status_code=422, detail="The file field must be a file")
    # The database and disk work runs in a worker thread so it never blocks other requests.
    return await run_in_threadpool(_store_uploaded_file, shop_slug, upload, db, background_tasks, ip)


def _precheck_upload(shop_slug: str, declared_bytes: int, ip: str) -> None:
    """Cheap refusals before a single-file upload body is read: shop closed, file too big, disk full, quota used up."""
    with SessionLocal() as db:
        shop = get_shop_or_404(shop_slug, db)
        _require_open_shop(shop)
        max_mb = uploadguard.effective_max_file_mb(shop)
        # the form body is a little bigger than the file itself (boundaries, headers)
        if declared_bytes > max_mb * 1024 * 1024 + 1024 * 1024:
            raise HTTPException(status_code=400, detail=f"File exceeds max size of {max_mb} MB")
        uploadguard.require_disk_space(declared_bytes)
        uploadguard.check_quota(shop.id, ip, declared_bytes, db=db)


def _store_uploaded_file(shop_slug, upload, db: Session, background_tasks: BackgroundTasks, ip: str = "unknown"):
    shop = get_shop_or_404(shop_slug, db)
    _require_open_shop(shop)

    filename = _safe_filename(upload.filename)
    _validate_upload_ext_and_size(shop, filename)

    pub_id = uuid.uuid4().hex
    rel_dir = os.path.join(f"shop_{shop.id}", "pending", pub_id)
    abs_dir = os.path.join(os.path.abspath(settings.UPLOAD_DIR), rel_dir)
    os.makedirs(abs_dir, exist_ok=True)
    abs_path = os.path.join(abs_dir, filename)

    max_mb = uploadguard.effective_max_file_mb(shop)
    max_bytes = max_mb * 1024 * 1024
    shop_id = shop.id
    # Give the connection back while the file is written to disk (and before the quota is counted on its own
    # short connection): a request must never hold two connections, or many uploads at once could freeze the server.
    db.rollback()
    total_bytes = 0
    with open(abs_path, "wb") as out:
        while chunk := upload.file.read(1024 * 1024):
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                out.close()
                shutil.rmtree(abs_dir, ignore_errors=True)
                raise HTTPException(
                    status_code=400,
                    detail=f"File exceeds max size of {max_mb} MB",
                )
            out.write(chunk)

    # Count what was really received (the declared size can be wrong). Over the daily quota: delete it again.
    try:
        uploadguard.charge(shop_id, ip, total_bytes)
    except HTTPException:
        shutil.rmtree(abs_dir, ignore_errors=True)
        raise

    stored_path = os.path.join(rel_dir, filename)
    return _finalize_uploaded_file(db, shop, filename, stored_path, background_tasks, pub_id=pub_id)


# ---------------------------------------------------------------------------
# Resumable Chunked Upload (/upload-chunk/init, PUT /{id}/{idx}, POST /{id}/complete)
# ---------------------------------------------------------------------------

CHUNK_SIZE_BYTES = 2 * 1024 * 1024  # upper bound; adaptive client sends 256 KB – 1 MB


@router.post("/upload-chunk/init")
def chunk_upload_init(
    shop_slug: str,
    body: dict,
    request: Request,
    db: Session = Depends(get_db),
):
    enforce_rate_limit(request, "upload_chunk_init", settings.RATE_LIMIT_UPLOAD_PER_MIN, subject_key=f"init:{shop_slug}")
    shop = get_shop_or_404(shop_slug, db)
    _require_open_shop(shop)

    if not isinstance(body.get("filename") or "upload", str):
        raise HTTPException(status_code=400, detail="filename must be text")
    filename = _safe_filename(body.get("filename"))
    total_size = _int_field(body, "total_size")
    _validate_upload_ext_and_size(shop, filename, total_size)
    # Say no now, before the phone sends anything: disk nearly full, or today's quota cannot hold this file.
    uploadguard.require_disk_space(total_size)
    uploadguard.check_quota(shop.id, get_client_ip(request), total_size, db=db)

    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"shop": shop.id, "filename": filename, "total_size": total_size, "sha": body.get("file_sha256")})
    claim = claim_idempotent(db, f"chunk_init:{shop.id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay

    preferred = _int_field(body, "chunk_size", 262144) or 262144
    preferred = max(262144, min(preferred, 1024 * 1024))
    upload_id = secrets.token_hex(16)
    chunk_dir = os.path.join(os.path.abspath(settings.UPLOAD_DIR), "_chunks", upload_id)
    os.makedirs(chunk_dir, exist_ok=True)
    meta = {
        "shop_id": shop.id,
        "filename": filename,
        "total_size": total_size,
        "chunk_size": preferred,
        "file_sha256": (str(body.get("file_sha256") or "").strip().lower() or None),
        "max_bytes": uploadguard.effective_max_file_mb(shop) * 1024 * 1024,
    }
    with open(os.path.join(chunk_dir, "meta.json"), "w", encoding="utf-8") as mf:
        json.dump(meta, mf)

    resp_payload = {"upload_id": upload_id, "chunk_size": preferred}
    finish_idempotent(claim, 200, resp_payload)
    db.commit()
    return resp_payload


@router.get("/upload-chunk/{upload_id}/status")
def chunk_upload_status(
    shop_slug: str,
    upload_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    enforce_rate_limit(request, "upload_chunk", settings.RATE_LIMIT_CHUNKS_PER_MIN, subject_key=f"session:{upload_id}")
    shop = get_shop_or_404(shop_slug, db)
    if not upload_id.isalnum():
        raise HTTPException(status_code=400, detail="Invalid upload_id")
    chunk_dir = os.path.join(os.path.abspath(settings.UPLOAD_DIR), "_chunks", upload_id)
    meta_path = os.path.join(chunk_dir, "meta.json")
    if not os.path.exists(meta_path):
        raise HTTPException(status_code=404, detail="Upload session not found")
    with open(meta_path, "r", encoding="utf-8") as mf:
        meta = json.load(mf)
    if meta.get("shop_id") != shop.id:
        raise HTTPException(status_code=403, detail="Forbidden")
    uploaded = []
    for name in os.listdir(chunk_dir):
        if name.startswith("part_") and name[5:].isdigit():
            uploaded.append(int(name[5:]))
    uploaded.sort()
    return {
        "upload_id": upload_id,
        "filename": meta.get("filename"),
        "total_size": meta.get("total_size"),
        "chunk_size": meta.get("chunk_size", 262144),
        "uploaded_chunks": uploaded,
    }


@router.put("/upload-chunk/{upload_id}/{chunk_index}")
async def chunk_upload_part(
    shop_slug: str,
    upload_id: str,
    chunk_index: int,
    request: Request,
    db: Session = Depends(get_db),
):
    enforce_rate_limit(request, "upload_chunk", settings.RATE_LIMIT_CHUNKS_PER_MIN, subject_key=f"session:{upload_id}")
    if not upload_id.isalnum() or not 0 <= chunk_index < MAX_CHUNKS:
        raise HTTPException(status_code=400, detail="Invalid upload_id or chunk_index")
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > CHUNK_SIZE_BYTES * 2:
        raise HTTPException(status_code=400, detail="Chunk too large")
    # Receive the body first: no database connection may be held while we wait for a slow phone.
    data = await request.body()
    if len(data) > CHUNK_SIZE_BYTES * 2:
        raise HTTPException(status_code=400, detail="Chunk too large")
    chunk_sha = (request.headers.get("x-chunk-sha256") or "").strip().lower()
    # Disk floor and daily quota first, on their own short connection: the request's own connection is only
    # taken afterwards, so a chunk request never holds two connections at once.
    await run_in_threadpool(_guard_chunk, shop_slug, upload_id, chunk_index, data, chunk_sha, get_client_ip(request))
    return await run_in_threadpool(_save_chunk, shop_slug, upload_id, chunk_index, data, chunk_sha, db)


def _guard_chunk(shop_slug: str, upload_id: str, chunk_index: int, data: bytes, expected_chunk_sha: str, ip: str) -> None:
    """Refuse a chunk (503 disk nearly full, 429 daily quota) before anything is written. Counts only new bytes."""
    chunk_dir = os.path.join(os.path.abspath(settings.UPLOAD_DIR), "_chunks", upload_id)
    meta_path = os.path.join(chunk_dir, "meta.json")
    if not os.path.exists(meta_path):
        raise HTTPException(status_code=404, detail="Upload session not found")
    with open(meta_path, "r", encoding="utf-8") as mf:
        meta = json.load(mf)
    # The shop in the address must own this upload BEFORE anybody is charged for it: otherwise a chunk sent
    # through another shop's address (or a made-up one) would use up the owner's daily quota. A short look-up
    # on its own connection, closed before charge() opens its own, so a chunk request still never holds two.
    with SessionLocal() as lookup:
        shop_id = get_shop_or_404(shop_slug, lookup).id
    if meta.get("shop_id") != shop_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    if expected_chunk_sha and not safe_equal(hashlib.sha256(data).hexdigest(), expected_chunk_sha):
        raise HTTPException(status_code=400, detail="Chunk checksum mismatch")     # a damaged chunk is not counted
    part_path = os.path.join(chunk_dir, f"part_{chunk_index:06d}")
    already = os.path.getsize(part_path) if os.path.exists(part_path) else 0      # a chunk sent again replaces the old one
    uploadguard.require_disk_space(len(data))
    uploadguard.charge(int(meta.get("shop_id") or 0), ip, max(0, len(data) - already))


def _save_chunk(shop_slug: str, upload_id: str, chunk_index: int, data: bytes, expected_chunk_sha: str, db: Session):
    shop = get_shop_or_404(shop_slug, db)
    chunk_dir = os.path.join(os.path.abspath(settings.UPLOAD_DIR), "_chunks", upload_id)
    meta_path = os.path.join(chunk_dir, "meta.json")
    if not os.path.exists(meta_path):
        raise HTTPException(status_code=404, detail="Upload session not found")

    with open(meta_path, "r", encoding="utf-8") as mf:
        meta = json.load(mf)
    if meta.get("shop_id") != shop.id:
        raise HTTPException(status_code=403, detail="Forbidden")

    if expected_chunk_sha:
        actual_chunk_sha = hashlib.sha256(data).hexdigest()
        if not safe_equal(actual_chunk_sha, expected_chunk_sha):
            raise HTTPException(status_code=400, detail="Chunk checksum mismatch")

    part_path = os.path.join(chunk_dir, f"part_{chunk_index:06d}")
    tmp_part = f"{part_path}.tmp"
    with open(tmp_part, "wb") as pf:
        pf.write(data)
    os.replace(tmp_part, part_path)
    # One upload session may never hold more than the file-size limit (else strangers could fill the disk).
    kept = os.path.getsize(part_path)
    stored = sum(
        os.path.getsize(os.path.join(chunk_dir, f)) for f in os.listdir(chunk_dir) if f.startswith("part_") and not f.endswith(".tmp")
    )
    if stored > int(meta.get("max_bytes") or 0):
        os.remove(part_path)
        raise HTTPException(status_code=400, detail="Upload is larger than the allowed file size")
    return {"ok": True, "chunk_index": chunk_index, "bytes": kept}


@router.post("/upload-chunk/{upload_id}/complete")
def chunk_upload_complete(
    shop_slug: str,
    upload_id: str,
    body: dict,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    enforce_rate_limit(request, "upload_chunk", settings.RATE_LIMIT_CHUNKS_PER_MIN, subject_key=f"session:{upload_id}")
    shop = get_shop_or_404(shop_slug, db)
    if not upload_id.isalnum():
        raise HTTPException(status_code=400, detail="Invalid upload_id")

    idem_key = extract_idempotency_key(request)
    total_chunks = _int_field(body, "total_chunks")
    if not 0 < total_chunks <= MAX_CHUNKS:
        raise HTTPException(status_code=400, detail="total_chunks must be between 1 and %d" % MAX_CHUNKS)
    req_hash = canonical_request_hash({"upload_id": upload_id, "total_chunks": total_chunks})
    claim = claim_idempotent(db, f"chunk_done:{shop.id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay

    chunk_dir = os.path.join(os.path.abspath(settings.UPLOAD_DIR), "_chunks", upload_id)
    meta_path = os.path.join(chunk_dir, "meta.json")
    if not os.path.exists(meta_path):
        db.rollback()
        raise HTTPException(status_code=404, detail="Upload session not found")
    with open(meta_path, "r", encoding="utf-8") as mf:
        meta = json.load(mf)
    if meta.get("shop_id") != shop.id:
        db.rollback()
        raise HTTPException(status_code=403, detail="Forbidden")

    filename = meta["filename"]
    max_bytes = meta["max_bytes"]

    missing_chunks = [
        idx
        for idx in range(total_chunks)
        if not os.path.exists(os.path.join(chunk_dir, f"part_{idx:06d}"))
    ]
    if missing_chunks:
        db.rollback()
        return JSONResponse(
            status_code=400,
            content={
                "detail": f"Missing chunks: {', '.join(str(i) for i in missing_chunks[:20])}",
                "missing_chunks": missing_chunks,
            },
        )

    # Putting the parts together writes a second copy of the file while the parts still exist.
    # If the disk cannot take it, answer 503 and keep the parts, so the phone can simply try again later.
    try:
        uploadguard.require_disk_space(
            sum(os.path.getsize(os.path.join(chunk_dir, f"part_{idx:06d}")) for idx in range(total_chunks))
        )
    except HTTPException:
        db.rollback()
        raise

    pub_id = uuid.uuid4().hex
    rel_dir = os.path.join(f"shop_{shop.id}", "pending", pub_id)
    abs_dir = os.path.join(os.path.abspath(settings.UPLOAD_DIR), rel_dir)
    os.makedirs(abs_dir, exist_ok=True)
    abs_path = os.path.join(abs_dir, filename)

    assembled_bytes = 0
    cleanup_chunks = True
    file_hasher = hashlib.sha256()
    expected_file_sha = (str(body.get("file_sha256") or meta.get("file_sha256") or "").strip().lower() or None)
    try:
        with open(abs_path, "wb") as out:
            for idx in range(total_chunks):
                part_path = os.path.join(chunk_dir, f"part_{idx:06d}")
                with open(part_path, "rb") as pf:
                    while buf := pf.read(1024 * 1024):
                        assembled_bytes += len(buf)
                        if assembled_bytes > max_bytes:
                            raise HTTPException(
                                status_code=400,
                                detail=f"File exceeds max size of {uploadguard.effective_max_file_mb(shop)} MB",
                            )
                        file_hasher.update(buf)
                        out.write(buf)
        if expected_file_sha and not safe_equal(file_hasher.hexdigest(), expected_file_sha):
            raise HTTPException(status_code=400, detail="Assembled file checksum mismatch. Please retry.")
    except OSError:
        cleanup_chunks = False
        if os.path.exists(abs_path):
            os.remove(abs_path)
        db.rollback()
        raise
    except Exception:
        if os.path.exists(abs_path):
            os.remove(abs_path)
        db.rollback()
        raise
    finally:
        if cleanup_chunks:
            shutil.rmtree(chunk_dir, ignore_errors=True)

    stored_path = os.path.join(rel_dir, filename)
    out_data, job_file = _insert_uploaded_file(db, shop, filename, stored_path, pub_id=pub_id)
    finish_idempotent(claim, 200, out_data)
    db.commit()
    db.refresh(job_file)
    if settings.CONVERSION_MODE != "worker":
        background_tasks.add_task(process_job_file, job_file.id)
    return out_data


# ---------------------------------------------------------------------------
# GET "/files/{job_file_id}" — poll conversion / page count
# ---------------------------------------------------------------------------

@router.get("/files/{job_file_id}")
def get_uploaded_file_status(
    shop_slug: str,
    job_file_id: str,
    secret: str | None = Query(default=None),
    x_upload_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    shop = get_shop_or_404(shop_slug, db)
    jf = _resolve_uploaded_file(db, shop.id, job_file_id, secret or x_upload_secret)

    thumb_url = None
    if jf.thumbnail_path:
        sig, exp = sign_file_token(jf.id)
        ref = jf.public_id or str(jf.id)
        thumb_url = f"/s/{shop_slug}/files/{ref}/thumbnail?sig={sig}&exp={exp}"
    return {
        "job_file_id": jf.public_id or jf.id,
        "original_filename": jf.original_filename,
        "upload_status": jf.upload_status,
        "page_count": jf.page_count,
        "error_message": jf.error_message,
        "thumbnail_url": thumb_url,
    }


@router.get("/files/{job_file_id}/thumbnail")
def get_signed_thumbnail(
    shop_slug: str,
    job_file_id: str,
    sig: str,
    exp: int,
    db: Session = Depends(get_db),
):
    shop = get_shop_or_404(shop_slug, db)
    q = (
        db.query(JobFile)
        .outerjoin(Job, JobFile.job_id == Job.id)
        .filter(or_(JobFile.shop_id == shop.id, Job.shop_id == shop.id))
    )
    jf = q.filter(JobFile.public_id == job_file_id).first()
    if not jf and job_file_id.isdigit():
        jf = q.filter(JobFile.id == int(job_file_id)).first()
    if not jf or not verify_file_token(jf.id, sig, exp):
        raise HTTPException(status_code=403, detail="Invalid or expired thumbnail signature")
    if not jf.thumbnail_path:
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    abs_thumb = os.path.join(os.path.abspath(settings.UPLOAD_DIR), jf.thumbnail_path)
    if not os.path.exists(abs_thumb):
        raise HTTPException(status_code=404, detail="Thumbnail file missing")
    return FileResponse(abs_thumb, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


# ---------------------------------------------------------------------------
# POST "/price-preview"
# ---------------------------------------------------------------------------

@router.post("/price-preview", response_model=PriceCalcResponse)
def price_preview(
    shop_slug: str,
    body: PriceCalcRequest,
    db: Session = Depends(get_db),
):
    shop = get_shop_or_404(shop_slug, db)

    pricing_rules_orm = (
        db.query(PricingRule)
        .filter(PricingRule.shop_id == shop.id, PricingRule.is_active == True)
        .all()
    )
    pricing_rules = [
        {
            "color_mode": r.color_mode,
            "sides": r.sides,
            "paper_size": r.paper_size,
            "price_per_page": r.price_per_page,
        }
        for r in pricing_rules_orm
    ]

    binding_prices: dict[int, float] = {}
    binding_options_orm = (
        db.query(BindingOption)
        .filter(BindingOption.shop_id == shop.id)
        .all()
    )
    for bo in binding_options_orm:
        binding_prices[bo.id] = bo.price

    files_data = []
    for i, f in enumerate(body.files):
        jf_rec = None
        fname = f"file_{i + 1}"
        detected_pages = 0
        if f.job_file_id:
            jf_rec = _resolve_uploaded_file(db, shop.id, f.job_file_id, f.upload_secret)
            fname = jf_rec.original_filename
            detected_pages = jf_rec.page_count or 0

        if jf_rec is not None:
            page_count = detected_pages
            if page_count <= 0:
                raise HTTPException(
                    status_code=422,
                    detail=f"File '{fname}' is not ready yet or has 0 pages",
                )
        else:
            page_count = f.page_count if f.page_count > 0 else 1
        if page_count > settings.MAX_PAGES_PER_FILE:
            raise HTTPException(
                status_code=422,
                detail=f"File '{fname}' has {page_count} pages, exceeding max allowed ({settings.MAX_PAGES_PER_FILE} pages)",
            )
        binding_price = 0.0
        if f.binding_option_id and f.binding_option_id in binding_prices:
            binding_price = binding_prices[f.binding_option_id]

        files_data.append({
            "filename": fname,
            "page_count": page_count,
            "color_mode": f.color_mode,
            "sides": f.sides,
            "paper_size": f.paper_size,
            "copies": f.copies,
            "pages_per_sheet": f.pages_per_sheet,
            "page_range": f.page_range,
            "binding_price": binding_price,
        })

    try:
        total_price, breakdown = calculate_job_price(
            files_data, pricing_rules, min_order=shop.min_order or 0.0
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    line_items = [PriceLineItem(**bd) for bd in breakdown]
    return PriceCalcResponse(total_price=total_price, breakdown=line_items)


# ---------------------------------------------------------------------------
# Token generation helper
# ---------------------------------------------------------------------------

_SQLITE_TOKEN_LOCK = threading.Lock()


def _generate_token(shop_id: int, db: Session) -> str:
    today = date.today()
    today_str = today.isoformat()
    day_of_year = today.timetuple().tm_yday
    base_letter_idx = day_of_year % 26

    engine = db.get_bind()
    stmt = sa_text(
        "INSERT INTO shop_token_counters (shop_id, token_date, seq) "
        "VALUES (:sid, :td, 1) "
        "ON CONFLICT (shop_id, token_date) DO UPDATE SET seq = shop_token_counters.seq + 1 "
        "RETURNING seq"
    )
    is_sqlite = engine.dialect.name == "sqlite"

    def _next_seq() -> int:
        if is_sqlite and db.info.get("_idemp_claimed"):
            # Current session already holds SQLite's single writer lock via claim_idempotent.
            return int(db.execute(stmt, {"sid": shop_id, "td": today_str}).scalar_one())
        for attempt in range(8):
            try:
                if is_sqlite:
                    with _SQLITE_TOKEN_LOCK:
                        with engine.begin() as conn:
                            return int(conn.execute(stmt, {"sid": shop_id, "td": today_str}).scalar_one())
                else:
                    with engine.begin() as conn:
                        return int(conn.execute(stmt, {"sid": shop_id, "td": today_str}).scalar_one())
            except Exception:
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))
        raise RuntimeError("Failed to allocate sequence token")

    while True:
        seq = _next_seq()
        block = (seq - 1) // 999
        num = ((seq - 1) % 999) + 1
        letter = chr(ord("A") + ((base_letter_idx + block) % 26))
        tok = f"{letter}-{num:03d}"
        exists = (
            db.query(Job.id)
            .filter(Job.shop_id == shop_id, Job.token_date == today_str, Job.token == tok)
            .first()
        )
        if not exists:
            return tok


def _count_queue_ahead(db: Session, shop_id: int, job: Job) -> int:
    """Count queued/printing jobs scheduled ahead of `job` (priority desc, FIFO within priority)."""
    prio = job.priority or 0
    prio_col = func.coalesce(Job.priority, 0)
    return (
        db.query(Job)
        .filter(
            Job.shop_id == shop_id,
            Job.id != job.id,
            Job.status.in_(["queued", "printing"]),
            or_(
                prio_col > prio,
                and_(prio_col == prio, Job.created_at < job.created_at),
            ),
        )
        .count()
    )


def _tracking_numbers(db: Session, shop_id: int, job: Job) -> dict:
    """What the customer's tracker card shows. Numbers only: the status link works with the token alone."""
    ahead = _count_queue_ahead(db, shop_id, job)
    return {
        "queue_position": ahead,
        "estimated_minutes": ahead * 5,
        "total_pages": int(job.total_pages or 0),
        "files_count": db.query(JobFile).filter(JobFile.job_id == job.id).count(),
    }


# ---------------------------------------------------------------------------
# POST "/jobs"
# ---------------------------------------------------------------------------

@router.post("/jobs")
def create_job(
    shop_slug: str,
    body: JobCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    phone_subj = _norm_phone10(body.customer_phone) or "anon"
    enforce_rate_limit(request, "create_job", settings.RATE_LIMIT_JOBS_PER_MIN, subject_key=f"phone:{shop_slug}:{phone_subj}")
    shop = get_shop_or_404(shop_slug, db)
    _require_open_shop(shop)

    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash(body.model_dump())
    claim = claim_idempotent(db, f"create_job:{shop.id}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay

    if not body.files:
        db.rollback()
        raise HTTPException(status_code=422, detail="At least one uploaded file is required")

    max_files = min(shop.max_files_per_job or settings.MAX_FILES_PER_JOB, settings.MAX_FILES_PER_JOB)
    if len(body.files) > max_files:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail=f"Too many files. Max {max_files} allowed.",
        )

    # Delivery: everything is checked before any uploaded file is attached, so a refused order leaves the files free to retry.
    place = None
    room = None
    if body.delivery is not None:
        if not delivery_rules.delivery_ready(shop, db):
            db.rollback()
            raise HTTPException(status_code=409, detail=delivery_rules.DELIVERY_OFF_MESSAGE)
        pid = body.delivery.place_id
        if not isinstance(pid, int) or isinstance(pid, bool):
            db.rollback()
            raise HTTPException(status_code=422, detail=delivery_rules.PLACE_GONE_MESSAGE)
        place = (
            db.query(DeliveryPlace)
            .filter(DeliveryPlace.id == pid, DeliveryPlace.shop_id == shop.id, DeliveryPlace.is_active == True)  # noqa: E712
            .first()
        )
        if place is None:
            db.rollback()
            raise HTTPException(status_code=422, detail=delivery_rules.PLACE_GONE_MESSAGE)
        room = delivery_rules.clean_room(body.delivery.room)
        if room is None:
            db.rollback()
            raise HTTPException(status_code=422, detail=delivery_rules.ROOM_MESSAGE)
        if not _norm_phone10(body.customer_phone):
            db.rollback()
            raise HTTPException(status_code=422, detail=delivery_rules.PHONE_MESSAGE)

    # Load pricing rules
    pricing_rules_orm = (
        db.query(PricingRule)
        .filter(PricingRule.shop_id == shop.id, PricingRule.is_active == True)
        .all()
    )
    pricing_rules = [
        {
            "color_mode": r.color_mode,
            "sides": r.sides,
            "paper_size": r.paper_size,
            "price_per_page": r.price_per_page,
        }
        for r in pricing_rules_orm
    ]

    # Load binding prices
    binding_prices: dict[int, float] = {}
    for bo in db.query(BindingOption).filter(BindingOption.shop_id == shop.id).all():
        binding_prices[bo.id] = bo.price

    # Build files data for pricing and resolve uploaded JobFiles (page counts from server only)
    files_data = []
    resolved_jfs = []
    for i, f in enumerate(body.files):
        if not f.job_file_id:
            db.rollback()
            raise HTTPException(
                status_code=422,
                detail="Each order item must reference an uploaded file (job_file_id)",
            )
        jf_rec = _resolve_uploaded_file(db, shop.id, f.job_file_id, f.upload_secret)
        old_job = db.query(Job).filter(Job.id == jf_rec.job_id).first() if jf_rec.job_id else None
        if jf_rec.attached_at is not None or (old_job is not None):
            db.rollback()
            raise HTTPException(status_code=409, detail="Uploaded file already attached to an order")
        if jf_rec.upload_status != "ready":
            db.rollback()
            raise HTTPException(
                status_code=422,
                detail=jf_rec.error_message or f"File '{jf_rec.original_filename}' is {jf_rec.upload_status}. Please wait until it finishes preparing.",
            )
        fname = jf_rec.original_filename
        page_count = jf_rec.page_count or 0
        resolved_jfs.append(jf_rec)

        if page_count <= 0:
            db.rollback()
            raise HTTPException(
                status_code=422,
                detail=f"File '{fname}' is not ready yet or has 0 pages",
            )
        if page_count > settings.MAX_PAGES_PER_FILE:
            db.rollback()
            raise HTTPException(
                status_code=422,
                detail=f"File '{fname}' has {page_count} pages, exceeding max allowed ({settings.MAX_PAGES_PER_FILE} pages)",
            )
        binding_price = 0.0
        if f.binding_option_id and f.binding_option_id in binding_prices:
            binding_price = binding_prices[f.binding_option_id]

        files_data.append({
            "filename": fname,
            "page_count": page_count,
            "color_mode": f.color_mode,
            "sides": f.sides,
            "paper_size": f.paper_size,
            "copies": f.copies,
            "pages_per_sheet": f.pages_per_sheet,
            "page_range": f.page_range,
            "binding_price": binding_price,
        })

    try:
        total_price, breakdown = calculate_job_price(
            files_data, pricing_rules, min_order=shop.min_order or 0.0
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    commission_amount = round(total_price * shop.commission_pct / 100, 2)
    total_pages = sum(f.get("page_count", 0) for f in files_data)

    # Pick-up orders queue directly for printing and are paid at the counter. A delivery order is paid by UPI FIRST:
    # it waits (the shop PC never sees it) until the money is confirmed, then it is queued.
    status_val = "awaiting_payment" if place is not None else "queued"

    # Generate token
    token = _generate_token(shop.id, db)

    # Create Job
    job = Job(
        shop_id=shop.id,
        token=token,
        token_date=date.today().isoformat(),
        customer_name=body.customer_name,
        customer_phone=body.customer_phone,
        status=status_val,
        total_pages=total_pages,
        total_price=total_price,
        commission_amount=commission_amount,
        payment_method="upi" if place is not None else body.payment_method,
        payment_status="unpaid",
        notes=body.notes,
        is_delivery=place is not None,
        delivery_place=place.name if place is not None else None,
        delivery_room=room,
        delivery_fee=round(float(place.fee or 0.0), 2) if place is not None else 0.0,
        delivery_code=delivery_rules.new_handover_code() if place is not None else None,
    )
    db.add(job)
    db.flush()

    # Attach uploaded JobFiles or create JobFile rows
    for idx, f_opt in enumerate(body.files):
        jf_rec = resolved_jfs[idx]
        file_price = breakdown[idx]["subtotal"] if idx < len(breakdown) else 0.0
        eff_page_count = files_data[idx]["page_count"]
        if jf_rec is not None:
            jf_rec.job_id = job.id
            jf_rec.shop_id = shop.id
            jf_rec.attached_at = datetime.utcnow()
            jf_rec.color_mode = f_opt.color_mode
            jf_rec.sides = f_opt.sides
            jf_rec.paper_size = f_opt.paper_size
            jf_rec.paper_option_id = f_opt.paper_option_id
            jf_rec.pages_per_sheet = f_opt.pages_per_sheet
            jf_rec.page_range = f_opt.page_range
            jf_rec.copies = f_opt.copies
            jf_rec.orientation = f_opt.orientation
            jf_rec.binding_option_id = f_opt.binding_option_id
            jf_rec.cover = f_opt.cover
            jf_rec.notes = f_opt.notes
            jf_rec.page_count = eff_page_count
            jf_rec.price = file_price
        else:
            jf = JobFile(
                job_id=job.id,
                shop_id=shop.id,
                original_filename=f"file_{idx + 1}",
                stored_path="",
                color_mode=f_opt.color_mode,
                sides=f_opt.sides,
                paper_size=f_opt.paper_size,
                paper_option_id=f_opt.paper_option_id,
                pages_per_sheet=f_opt.pages_per_sheet,
                page_range=f_opt.page_range,
                copies=f_opt.copies,
                orientation=f_opt.orientation,
                binding_option_id=f_opt.binding_option_id,
                cover=f_opt.cover,
                notes=f_opt.notes,
                page_count=eff_page_count,
                price=file_price,
                upload_status="ready",
            )
            db.add(jf)

    # CommissionLedger is created idempotently when the job transitions to 'collected'.

    # Create AuditLog entry
    client_ip = request.client.host if request.client else None
    audit = AuditLog(
        shop_id=shop.id,
        job_id=job.id,
        action="job_created",
        detail=json.dumps({
            "token": token,
            "customer_name": body.customer_name,
            "total_price": total_price,
            "delivery_place": job.delivery_place,
        }),
        ip=client_ip,
    )
    db.add(audit)
    db.flush()
    db.refresh(job)

    # Queue position computed inside the same atomic commit transaction
    resp_data = {
        "token": token,
        "job_id": job.id,
        "total_price": total_price,
        "status": status_val,
        "payment_status": job.payment_status,
        "is_delivery": bool(job.is_delivery),
        "delivery_place": job.delivery_place,
        "delivery_fee": float(job.delivery_fee or 0.0),
        "amount_due": delivery_rules.amount_due(job),
        **_tracking_numbers(db, shop.id, job),
    }
    finish_idempotent(claim, 200, resp_data)
    db.commit()
    return resp_data


# ---------------------------------------------------------------------------
# GET "/jobs/{token}/status"
# ---------------------------------------------------------------------------

@router.get("/jobs/{token}/status", response_model=JobStatusOut)
def job_status(shop_slug: str, token: str, request: Request, db: Session = Depends(get_db)):
    enforce_rate_limit(request, "job_status", settings.RATE_LIMIT_STATUS_PER_MIN, subject_key=f"{shop_slug}:{token.upper()}")
    shop = get_shop_or_404(shop_slug, db)
    job = (
        db.query(Job)
        .filter(Job.shop_id == shop.id, Job.token == token)
        .order_by(Job.created_at.desc(), Job.id.desc())
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    out = JobStatusOut(
        token=job.token,
        status=job.status,
        priority=job.priority or 0,
        payment_status=job.payment_status or "unpaid",
        payment_method=job.payment_method,
        total_price=float(job.total_price or 0.0),
        created_at=job.created_at,
        is_delivery=bool(job.is_delivery),
        delivery_place=job.delivery_place,
        delivery_fee=float(job.delivery_fee or 0.0),
        amount_due=delivery_rules.amount_due(job),
        **_tracking_numbers(db, shop.id, job),
    )
    etag_src = (
        f"{job.id}:{job.status}:{job.priority or 0}:{job.payment_status}:{job.payment_method}:{out.total_price:.2f}:{out.amount_due:.2f}"
        f":{out.queue_position}:{out.total_pages}:{out.files_count}"
    )
    etag = f'"{hashlib.sha256(etag_src.encode()).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, no-store"})
    return JSONResponse(content=out.model_dump(mode="json"), headers={"ETag": etag, "Cache-Control": "private, no-store"})


def job_upi_uri(shop, job) -> str:
    """The UPI payment link for one order: the shop's UPI id, the FULL amount (print price + delivery fee) and the order number."""
    return (
        f"upi://pay?pa={urllib.parse.quote(shop.upi_id)}"
        f"&pn={urllib.parse.quote(shop.name or 'PrintQ Shop')}"
        f"&am={delivery_rules.amount_due(job):.2f}&cu=INR"
        f"&tn={urllib.parse.quote(f'PrintQ-{job.token}')}"
    )


@router.get("/jobs/{token}/upi-qr.svg")
def job_upi_qr_svg(shop_slug: str, token: str, request: Request, db: Session = Depends(get_db)):
    """Tiny (~1.5 KB) inline SVG UPI QR pre-filled with exact ₹ amount + Token."""
    enforce_rate_limit(request, "job_status", settings.RATE_LIMIT_STATUS_PER_MIN, subject_key=f"{shop_slug}:{token.upper()}")
    shop = get_shop_or_404(shop_slug, db)
    if not shop.upi_id:
        raise HTTPException(status_code=400, detail="Shop UPI ID not configured")
    job = (
        db.query(Job)
        .filter(Job.shop_id == shop.id, Job.token == token.upper())
        .order_by(Job.created_at.desc(), Job.id.desc())
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    import io
    import qrcode
    import qrcode.image.svg

    upi_uri = job_upi_uri(shop, job)
    img = qrcode.make(upi_uri, image_factory=qrcode.image.svg.SvgPathImage, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return Response(
        content=buf.getvalue(),
        media_type="image/svg+xml",
        headers={"Cache-Control": "private, max-age=60"},
    )


def _norm_phone10(raw) -> str:
    # Native-script digits (Telugu, Hindi, Arabic-Indic ...) are read as the same digits.
    digits = "".join(str(unicodedata.digit(ch, 0)) if not ch.isascii() else ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


@router.get("/push-key")
def push_key(shop_slug: str, db: Session = Depends(get_db)):
    get_shop_or_404(shop_slug, db)
    return {"key": push.public_key()}


@router.post("/jobs/{token}/notify-me")
def notify_me(shop_slug: str, token: str, body: dict, request: Request, db: Session = Depends(get_db)):
    """Customer asks to be buzzed when this order is ready. Same token + phone check as paying."""
    enforce_rate_limit(request, "notify_me", settings.RATE_LIMIT_PAY_INTENT_PER_MIN, subject_key=f"token:{shop_slug}:{token.upper()}")
    shop = get_shop_or_404(shop_slug, db)
    job = (
        db.query(Job)
        .filter(Job.shop_id == shop.id, Job.token == token.upper())
        .order_by(Job.created_at.desc(), Job.id.desc())
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    phone = _norm_phone10(body.get("phone"))
    job_phone = _norm_phone10(job.customer_phone)
    if not phone or not job_phone or not safe_equal(phone, job_phone):
        raise HTTPException(status_code=403, detail="Phone does not match this order")
    subscription = push.clean_subscription(body.get("subscription"))
    if not subscription:
        raise HTTPException(status_code=422, detail="This browser cannot receive the notification")
    lang = body.get("lang")
    subscription["lang"] = lang if lang in ("te", "hi") else "en"
    job.push_subscription = json.dumps(subscription)
    db.commit()
    return {"ok": True}


@router.post("/jobs/{token}/pay-intent")
def customer_pay_intent(
    shop_slug: str,
    token: str,
    body: dict,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Customer declares counter payment choice (cash vs UPI claimed).
    Security: Never marks an order 'paid' directly; UPI intent transitions to
    'verifying' so the owner confirms or the SMS/notification webhook matches it.
    """
    enforce_rate_limit(request, "pay_intent", settings.RATE_LIMIT_PAY_INTENT_PER_MIN, subject_key=f"token:{shop_slug}:{token.upper()}")
    shop = get_shop_or_404(shop_slug, db)
    idem_key = extract_idempotency_key(request)
    req_hash = canonical_request_hash({"token": token.upper(), **body})
    claim = claim_idempotent(db, f"pay_intent:{shop.id}:{token.upper()}", idem_key, req_hash)
    if claim.replay is not None:
        return claim.replay
    job = (
        db.query(Job)
        .filter(Job.shop_id == shop.id, Job.token == token.upper())
        .order_by(Job.created_at.desc(), Job.id.desc())
        .first()
    )
    if not job:
        db.rollback()
        raise HTTPException(status_code=404, detail="Job not found")

    phone = _norm_phone10(body.get("phone"))
    job_phone = _norm_phone10(job.customer_phone)
    if not phone or not job_phone or not safe_equal(phone, job_phone):
        db.rollback()
        raise HTTPException(status_code=403, detail="Phone does not match this order")

    if job.payment_status == "paid":
        paid_out = {"ok": True, "payment_status": "paid", "payment_method": job.payment_method}
        finish_idempotent(claim, 200, paid_out)
        db.commit()
        return paid_out

    method = str(body.get("method") or "").strip().lower()
    if method not in ("cash", "upi"):
        db.rollback()
        raise HTTPException(status_code=422, detail="method must be 'cash' or 'upi'")

    if job.is_delivery and method == "cash":
        db.rollback()
        raise HTTPException(status_code=409, detail=delivery_rules.CASH_REFUSED_MESSAGE)

    utr = str(body.get("utr") or "").strip()[:32]
    if method == "upi":
        job.payment_method = "upi"
        job.payment_status = "verifying"
        if utr and not job.upi_utr:
            job.upi_utr = utr
    else:
        job.payment_method = "cash"
        job.payment_status = "unpaid"

    job.updated_at = datetime.utcnow()
    db.add(AuditLog(
        shop_id=shop.id,
        job_id=job.id,
        action="customer_pay_intent",
        detail=json.dumps({"method": method, "utr": utr or None}),
    ))
    resp_pi = {
        "ok": True,
        "token": job.token,
        "payment_status": job.payment_status,
        "payment_method": job.payment_method,
        "upi_utr": job.upi_utr,
    }
    finish_idempotent(claim, 200, resp_pi)
    db.commit()
    return resp_pi


@router.post("/my-orders")
def get_consumer_orders(
    shop_slug: str,
    body: dict,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Consumer-isolated order tracker.
    Requires both token AND matching customer_phone per order so a consumer can only
    track their own orders and cannot enumerate other customers' orders.
    Body: { "orders": [ {"token": "A-001", "phone": "9876543210"} ] }
    """
    enforce_rate_limit(request, "my_orders", settings.RATE_LIMIT_MY_ORDERS_PER_MIN)
    shop = get_shop_or_404(shop_slug, db)
    items = body.get("orders")
    items = items if isinstance(items, list) else []
    results = []
    seen = set()

    for item in items[:25]:
        if not isinstance(item, dict) or not isinstance(item.get("token"), str):
            continue
        token = item["token"].strip().upper()
        phone = _norm_phone10(item.get("phone"))
        if not token or not phone or token in seen:
            continue
        job = (
            db.query(Job)
            .filter(
                Job.shop_id == shop.id,
                Job.token == token,
                Job.customer_name != "__upload__",
            )
            .order_by(Job.created_at.desc(), Job.id.desc())
            .first()
        )
        if not job:
            continue
        job_phone = _norm_phone10(job.customer_phone)
        if not job_phone or not safe_equal(phone, job_phone):
            continue
        seen.add(token)

        q_pos = _count_queue_ahead(db, shop.id, job)
        files_count = db.query(JobFile).filter(JobFile.job_id == job.id).count()
        results.append({
            "token": job.token,
            "customer_name": job.customer_name,
            "status": job.status,
            "priority": job.priority or 0,
            "total_pages": job.total_pages,
            "total_price": job.total_price,
            "payment_method": job.payment_method,
            "payment_status": job.payment_status,
            "is_delivery": bool(job.is_delivery),
            "delivery_place": job.delivery_place,
            "delivery_fee": float(job.delivery_fee or 0.0),
            "amount_due": delivery_rules.amount_due(job),
            # only here, where the customer proved the phone number of the order: the public tracker never shows it
            "delivery_code": job.delivery_code if job.is_delivery else None,
            "files_count": files_count,
            "queue_position": q_pos,
            "estimated_minutes": q_pos * 5,
            "created_at": job.created_at.isoformat() if job.created_at else None,
        })

    return {"orders": results}
