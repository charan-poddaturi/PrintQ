"""
Auto-delete cleanup task.
Run periodically (e.g., every hour) to delete files older than AUTO_DELETE_HOURS.
Call cleanup_old_files() from a scheduler or background thread.
"""

import glob
import logging
import os
from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import Job, JobFile, IdempotencyKey
from app.config import settings

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"collected", "cancelled", "failed"}


def _delete_job_file_artifacts(jf: JobFile) -> int:
    deleted = 0
    up_root = os.path.abspath(settings.UPLOAD_DIR)
    for rel_path in [jf.stored_path, jf.pdf_path, jf.thumbnail_path]:
        if not rel_path:
            continue
        abs_path = os.path.join(up_root, rel_path)
        if os.path.exists(abs_path):
            try:
                os.remove(abs_path)
                deleted += 1
            except OSError as e:
                logger.warning(f"Could not delete {abs_path}: {e}")
    if jf.pdf_path:
        abs_pdf = os.path.join(up_root, jf.pdf_path)
        for pattern in (f"{abs_pdf}_nup*.pdf*", f"{abs_pdf}_print_*.pdf*"):
            for sidecar in glob.glob(pattern):
                try:
                    os.remove(sidecar)
                    deleted += 1
                except OSError:
                    pass
    jf.stored_path = ""
    jf.pdf_path = None
    jf.thumbnail_path = None
    return deleted


def cleanup_old_files():
    """Delete uploaded/converted/N-up files for jobs or orphan uploads older than AUTO_DELETE_HOURS."""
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
        db.commit()
        if deleted_files:
            logger.info(f"Cleanup: deleted {deleted_files} files from {len(old_jobs)} old jobs")
    except Exception as e:
        logger.error(f"Cleanup error: {e}", exc_info=True)
        db.rollback()
    finally:
        db.close()
