"""
Auto-delete cleanup task.
Run periodically (e.g., every hour) to delete files older than AUTO_DELETE_HOURS.
Call cleanup_old_files() from a scheduler or background thread.
"""

import logging
import os
from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import Job, JobFile
from app.config import settings

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"collected", "cancelled", "failed"}


def cleanup_old_files():
    """Delete uploaded/converted files for jobs older than AUTO_DELETE_HOURS."""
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
                for rel_path in [jf.stored_path, jf.pdf_path, jf.thumbnail_path]:
                    if not rel_path:
                        continue
                    abs_path = os.path.join(
                        os.path.abspath(settings.UPLOAD_DIR), rel_path
                    )
                    if os.path.exists(abs_path):
                        try:
                            os.remove(abs_path)
                            deleted_files += 1
                        except OSError as e:
                            logger.warning(f"Could not delete {abs_path}: {e}")
                # Clear paths in DB so we don't retry
                jf.stored_path = ""
                jf.pdf_path = None
                jf.thumbnail_path = None

        orphan_files = (
            db.query(JobFile)
            .filter(JobFile.job_id.is_(None), JobFile.created_at < cutoff)
            .all()
        )
        for jf in orphan_files:
            for rel_path in [jf.stored_path, jf.pdf_path, jf.thumbnail_path]:
                if not rel_path:
                    continue
                abs_path = os.path.join(os.path.abspath(settings.UPLOAD_DIR), rel_path)
                if os.path.exists(abs_path):
                    try:
                        os.remove(abs_path)
                        deleted_files += 1
                    except OSError as e:
                        logger.warning(f"Could not delete {abs_path}: {e}")
            jf.stored_path = ""
            jf.pdf_path = None
            jf.thumbnail_path = None
        db.commit()
        if deleted_files:
            logger.info(f"Cleanup: deleted {deleted_files} files from {len(old_jobs)} old jobs")
    except Exception as e:
        logger.error(f"Cleanup error: {e}", exc_info=True)
        db.rollback()
    finally:
        db.close()
