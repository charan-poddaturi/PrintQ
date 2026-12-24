"""
PrintQ Dedicated Document Conversion & Cleanup Worker
=====================================================
Runs outside the FastAPI web server so heavy LibreOffice headless
conversions (.docx, .pptx, .xlsx, .zip) never block API requests or
spike RAM inside the HTTP workers.

Start locally (when CONVERSION_MODE=worker):
    python worker.py
"""
import logging
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

from datetime import datetime, timedelta
from sqlalchemy import text

from app.cleanup import cleanup_finished_files, cleanup_old_files
from app.config import settings
from app.database import SessionLocal
from app.models import JobFile
from app.tasks import process_job_file

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [worker] [%(levelname)s] %(message)s",
)
logger = logging.getLogger("printq-worker")

_STOP = False


def _handle_signal(signum, _frame):
    global _STOP
    logger.info("Received signal %s — shutting down worker gracefully.", signum)
    _STOP = True


def claim_next_pending_job_file_id() -> int | None:
    """
    Atomically claim one 'pending' JobFile for processing.
    Uses SELECT ... FOR UPDATE SKIP LOCKED on PostgreSQL and atomic
    conditional UPDATE on SQLite so multiple worker instances never overlap.
    """
    db = SessionLocal()
    try:
        dialect = db.bind.dialect.name if db.bind else "sqlite"
        if dialect == "postgresql":
            row = db.execute(
                text(
                    "SELECT id FROM job_files "
                    "WHERE upload_status = 'pending' "
                    "ORDER BY id ASC "
                    "FOR UPDATE SKIP LOCKED LIMIT 1"
                )
            ).first()
            if not row:
                return None
            jf_id = int(row[0])
            db.execute(
                text(
                    "UPDATE job_files "
                    "SET upload_status = 'processing', "
                    "    processing_attempts = COALESCE(processing_attempts, 0) + 1, "
                    "    processing_started_at = NOW() AT TIME ZONE 'UTC' "
                    "WHERE id = :id"
                ),
                {"id": jf_id},
            )
            db.commit()
            return jf_id

        # SQLite / generic fallback: atomic compare-and-set update
        candidate = (
            db.query(JobFile.id)
            .filter(JobFile.upload_status == "pending")
            .order_by(JobFile.id.asc())
            .first()
        )
        if not candidate:
            return None
        jf_id = int(candidate[0])
        now = datetime.utcnow()
        updated = (
            db.query(JobFile)
            .filter(JobFile.id == jf_id, JobFile.upload_status == "pending")
            .update(
                {
                    "upload_status": "processing",
                    "processing_attempts": (JobFile.processing_attempts or 0) + 1,
                    "processing_started_at": now,
                },
                synchronize_session=False,
            )
        )
        db.commit()
        return jf_id if updated == 1 else None
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def reclaim_stale_processing_files(stale_seconds: int = 300, max_attempts: int = 2) -> dict:
    """
    Reclaim JobFiles stuck in 'processing' >5 minutes (e.g. LibreOffice crash/OOM).
    Retries once; marks permanently 'error' after 2 failed attempts so bad files
    never clog the conversion worker.
    """
    db = SessionLocal()
    requeued = 0
    failed = 0
    try:
        cutoff = datetime.utcnow() - timedelta(seconds=stale_seconds)
        stuck = (
            db.query(JobFile)
            .filter(
                JobFile.upload_status == "processing",
                (JobFile.processing_started_at < cutoff)
                | (
                    JobFile.processing_started_at.is_(None)
                    & (JobFile.created_at < cutoff)
                ),
            )
            .all()
        )
        for jf in stuck:
            attempts = int(jf.processing_attempts or 1)
            if attempts < max_attempts:
                jf.upload_status = "pending"
                jf.processing_started_at = None
                requeued += 1
                logger.warning("Reclaimed stale JobFile id=%d for retry (attempt %d)", jf.id, attempts + 1)
            else:
                jf.upload_status = "error"
                jf.error_message = f"Conversion timed out after {attempts} attempts"
                failed += 1
                logger.error("Marked stale JobFile id=%d as error after %d attempts", jf.id, attempts)
        if stuck:
            db.commit()
        return {"requeued": requeued, "failed": failed}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def next_idle_sleep(
    current_sleep: float,
    had_work: bool,
    min_seconds: float = 1.0,
    max_seconds: float = 5.0,
) -> float:
    """Exponential idle backoff (1s -> 5s) when queue is empty; reset when work arrives."""
    if had_work:
        return min_seconds
    return min(max_seconds, max(min_seconds, round(current_sleep * 1.5, 2)))


def _housekeeping(name: str, step) -> None:
    """A clean-up that fails is logged and tried again on its normal schedule (the caller stamps the time first).
    It must never stop the conversions: otherwise one broken sweep would leave every customer's upload on 'processing'."""
    try:
        step()
    except Exception as exc:
        logger.error("%s failed: %s", name, exc, exc_info=True)


def run_worker(poll_seconds: float = 1.0, max_poll_seconds: float = 5.0):
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    logger.info("PrintQ Worker started (upload_dir=%s)", settings.UPLOAD_DIR)

    last_cleanup = 0.0
    last_finished_cleanup = 0.0
    last_reap = 0.0
    idle_sleep = poll_seconds
    while not _STOP:
        try:
            now = time.time()
            if now - last_finished_cleanup >= 300:
                last_finished_cleanup = now
                _housekeeping("Finished-order cleanup", cleanup_finished_files)
            if now - last_cleanup >= 3600:
                last_cleanup = now
                _housekeeping("24-hour cleanup", cleanup_old_files)
            if now - last_reap >= 30:
                last_reap = now
                _housekeeping("Stuck-conversion check", reclaim_stale_processing_files)

            jf_id = claim_next_pending_job_file_id()
            if jf_id is not None:
                idle_sleep = next_idle_sleep(idle_sleep, had_work=True, min_seconds=poll_seconds, max_seconds=max_poll_seconds)
                logger.info("Converting JobFile id=%d", jf_id)
                try:
                    process_job_file(jf_id)
                except Exception as exc:
                    logger.error("JobFile id=%d failed: %s", jf_id, exc)
                continue
        except Exception as exc:
            logger.error("Worker loop error: %s", exc, exc_info=True)

        time.sleep(idle_sleep)
        idle_sleep = next_idle_sleep(idle_sleep, had_work=False, min_seconds=poll_seconds, max_seconds=max_poll_seconds)


if __name__ == "__main__":
    run_worker()
