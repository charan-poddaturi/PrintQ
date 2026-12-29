"""
Auto-delete cleanup task.
Run periodically (e.g., every hour) to delete files older than AUTO_DELETE_HOURS.
Call cleanup_old_files() from a scheduler or background thread.
"""

import glob
import json
import logging
import os
import shutil
import time
from datetime import datetime, timedelta

from sqlalchemy import or_

from app.database import SessionLocal
from app.models import AuditLog, Job, JobFile, IdempotencyKey, UploadUsage
from app.config import settings

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"collected", "cancelled", "failed"}
# An order is finished when the customer has the prints (collected) or it was called off (cancelled).
# A failed order is not finished: the shop may retry it, so its files stay until the 24-hour sweep.
FINISHED_STATUSES = {"collected", "cancelled"}


def _delete_job_file_artifacts(jf: JobFile) -> int:
    deleted = 0
    up_root = os.path.abspath(settings.UPLOAD_DIR)
    stuck = set()      # files the disk refused to delete: the row keeps pointing at them so the next sweep tries again
    for field in ("stored_path", "pdf_path", "thumbnail_path"):
        rel_path = getattr(jf, field)
        if not rel_path:
            continue
        abs_path = os.path.join(up_root, rel_path)
        if os.path.exists(abs_path):
            try:
                os.remove(abs_path)
                deleted += 1
            except OSError as e:
                logger.warning(f"Could not delete {abs_path}: {e}")
                stuck.add(field)
    if jf.pdf_path:
        abs_pdf = os.path.join(up_root, jf.pdf_path)
        for pattern in (f"{abs_pdf}_nup*.pdf*", f"{abs_pdf}_print_*.pdf*"):
            for sidecar in glob.glob(pattern):
                try:
                    os.remove(sidecar)
                    deleted += 1
                except OSError:
                    pass
    # Forget a file only when it is really gone. Forgetting one that could not be deleted would leave the customer's
    # document on the server for good while the order says "files deleted".
    if "stored_path" not in stuck:
        jf.stored_path = ""
    if "pdf_path" not in stuck:
        jf.pdf_path = None
    if "thumbnail_path" not in stuck:
        jf.thumbnail_path = None
    return deleted


def all_files_deleted(files) -> bool:
    """True when there are files and every one of them has been deleted (nothing left to print)."""
    files = list(files)
    return bool(files) and all(not jf.stored_path and not jf.pdf_path for jf in files)


def files_deleted(db, job_id: int) -> bool:
    """True when the order had files and all of them were deleted. A file still being converted keeps its upload."""
    return all_files_deleted(db.query(JobFile).filter(JobFile.job_id == job_id).all())


def cleanup_finished_files() -> int:
    """Delete the files of collected or cancelled orders once the undo period (FINISHED_DELETE_MINUTES) has passed.

    The order itself stays, so reports and commission are not affected. Returns how many files were deleted.
    Only orders from the last AUTO_DELETE_HOURS are looked at (uses the created_at index): older ones were
    already cleared by cleanup_old_files().
    """
    db = SessionLocal()
    now = datetime.utcnow()
    cutoff = now - timedelta(minutes=settings.FINISHED_DELETE_MINUTES)
    window_start = now - timedelta(hours=settings.AUTO_DELETE_HOURS)
    deleted_files = 0
    try:
        rows = (
            db.query(JobFile)
            .join(Job, Job.id == JobFile.job_id)
            .filter(
                Job.status.in_(FINISHED_STATUSES),
                Job.created_at >= window_start,
                Job.updated_at < cutoff,
                or_(JobFile.stored_path != "", JobFile.pdf_path.isnot(None), JobFile.thumbnail_path.isnot(None)),
            )
            .limit(500)
            .all()
        )
        for jf in rows:
            deleted_files += _delete_job_file_artifacts(jf)
        db.commit()
        if rows:
            logger.info(f"Cleanup: deleted {deleted_files} files of {len(rows)} finished order files")
    except Exception as e:
        logger.error(f"Finished-order cleanup error: {e}", exc_info=True)
        db.rollback()
        deleted_files = 0
    finally:
        db.close()
    return deleted_files


def expire_unpaid_delivery_orders() -> int:
    """Cancel delivery orders that nobody paid for within DELIVERY_UNPAID_EXPIRY_MINUTES.

    A delivery order is paid before it prints, so an abandoned one would otherwise sit in the owner's list (and keep the
    customer's files) for a day. Orders where the customer says they paid ("verifying") are never touched: the owner decides.
    The files of a cancelled order are removed by the normal finished-order sweep. Returns how many orders were cancelled."""
    db = SessionLocal()
    now = datetime.utcnow()
    cutoff = now - timedelta(minutes=settings.DELIVERY_UNPAID_EXPIRY_MINUTES)
    try:
        jobs = (
            db.query(Job)
            .filter(
                Job.is_delivery == True,  # noqa: E712
                Job.status == "awaiting_payment",
                Job.payment_status == "unpaid",
                Job.created_at < cutoff,
            )
            .limit(200)
            .all()
        )
        for job in jobs:
            job.status = "cancelled"
            job.updated_at = now
            db.add(AuditLog(
                shop_id=job.shop_id, job_id=job.id, action="status_change",
                detail=json.dumps({"from": "awaiting_payment", "to": "cancelled", "reason": "not paid in time"}),
            ))
        db.commit()
        if jobs:
            logger.info(f"Cleanup: cancelled {len(jobs)} unpaid delivery orders")
        return len(jobs)
    except Exception as e:
        logger.error(f"Unpaid delivery cleanup error: {e}", exc_info=True)
        db.rollback()
        return 0
    finally:
        db.close()


def purge_delivery_details() -> int:
    """Wipe the room and handover code of delivery orders that ended (delivered, cancelled or failed)
    DELIVERY_DETAILS_KEEP_HOURS ago. The place and fee stay: they are not personal and the shop's books need them.
    An order still on its way keeps its address however old it is. Returns how many orders were wiped."""
    db = SessionLocal()
    cutoff = datetime.utcnow() - timedelta(hours=settings.DELIVERY_DETAILS_KEEP_HOURS)
    try:
        jobs = (
            db.query(Job)
            .filter(
                Job.is_delivery == True,  # noqa: E712
                Job.status.in_(TERMINAL_STATUSES),
                Job.updated_at < cutoff,
                or_(Job.delivery_room.isnot(None), Job.delivery_code.isnot(None)),
            )
            .limit(500)
            .all()
        )
        for job in jobs:
            job.delivery_room = None
            job.delivery_code = None
        db.commit()
        if jobs:
            logger.info(f"Cleanup: wiped the delivery address of {len(jobs)} finished orders")
        return len(jobs)
    except Exception as e:
        logger.error(f"Delivery details cleanup error: {e}", exc_info=True)
        db.rollback()
        return 0
    finally:
        db.close()


def cleanup_abandoned_uploads() -> int:
    """Delete chunked uploads that were started and never finished (nothing written for ABANDONED_UPLOAD_HOURS).

    Their parts sit in uploads/_chunks and belong to no order, so no other sweep would ever find them.
    A phone that is still sending keeps touching its folder, so a live upload is never removed.
    Returns how many upload folders were deleted.
    """
    root = os.path.join(os.path.abspath(settings.UPLOAD_DIR), "_chunks")
    if not os.path.isdir(root):
        return 0
    cutoff = time.time() - settings.ABANDONED_UPLOAD_HOURS * 3600
    removed = 0
    for name in os.listdir(root):
        path = os.path.join(root, name)
        try:
            if not os.path.isdir(path):
                continue
            newest = os.path.getmtime(path)
            with os.scandir(path) as entries:
                for entry in entries:
                    newest = max(newest, entry.stat().st_mtime)
            if newest < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError as e:
            logger.warning(f"Could not check upload folder {path}: {e}")
    if removed:
        logger.info(f"Cleanup: deleted {removed} abandoned chunked uploads")
    return removed


def cleanup_old_files():
    """Delete uploaded/converted/N-up files for jobs or orphan uploads older than AUTO_DELETE_HOURS."""
    cleanup_abandoned_uploads()
    db = SessionLocal()
    cutoff = datetime.utcnow() - timedelta(hours=settings.AUTO_DELETE_HOURS)
    try:
        old_jobs = (
            db.query(Job)
            .filter(Job.created_at < cutoff)
            .all()
        )
        deleted_files = 0
        for job in old_jobs:
            files = db.query(JobFile).filter(JobFile.job_id == job.id).all()
            for jf in files:
                deleted_files += _delete_job_file_artifacts(jf)

        orphan_files = (
            db.query(JobFile)
            .filter(JobFile.job_id.is_(None), JobFile.created_at < cutoff)
            .all()
        )
        for jf in orphan_files:
            deleted_files += _delete_job_file_artifacts(jf)
        db.query(IdempotencyKey).filter(IdempotencyKey.created_at < cutoff).delete()
        # Daily upload totals are only needed for today; keep a week for support questions.
        db.query(UploadUsage).filter(UploadUsage.day < (datetime.utcnow() - timedelta(days=7)).strftime("%Y-%m-%d")).delete()
        db.commit()
        if deleted_files:
            logger.info(f"Cleanup: deleted {deleted_files} files from {len(old_jobs)} old jobs")
    except Exception as e:
        logger.error(f"Cleanup error: {e}", exc_info=True)
        db.rollback()
    finally:
        db.close()
