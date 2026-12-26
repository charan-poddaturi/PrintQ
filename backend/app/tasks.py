import logging
import os
import re
import json
import subprocess
import threading
import gc

from app.database import SessionLocal
from app.models import JobFile, Job, Shop, BindingOption, PricingRule
from app import file_handler
from app.pricing import calculate_job_price
from app.config import settings

logger = logging.getLogger(__name__)

# Serialize heavy document conversions (LibreOffice / ZIP / thumbnails)
# to avoid OOM crashes on 512 MB free-tier containers.
_CONVERSION_SEMAPHORE = threading.Semaphore(1)


TOO_LONG_MESSAGE = "This file took too long to prepare. Save it as a PDF, then upload it again."
COULD_NOT_PREPARE_MESSAGE = "We could not prepare this file. Save it as a PDF, then upload it again."
# A file path in a message: /srv/uploads/x/y.pdf, C:\\Users\\x\\y.pdf
_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/](?:[^\s'\"<>|:*?]+[\\/])+[^\s'\"<>|:*?]*|[A-Za-z]:[\\/][^\s'\"<>|:*?]*")


def customer_message(exc: BaseException) -> str:
    """What the customer reads on his phone when his file could not be prepared.

    The raw exception used to be shown: the whole LibreOffice command line with the server's folders in it, or the converter's own
    error text. The technical reason is logged (see the caller); the customer gets a sentence he can act on. Messages that were
    written for the customer (password-protected, damaged, too many pages) stay, minus any file path."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return TOO_LONG_MESSAGE
    if isinstance(exc, ValueError):
        text = " ".join(_PATH.sub("", str(exc)).split())
        if text:
            return text[:200]
    return COULD_NOT_PREPARE_MESSAGE


def process_job_file(job_file_id: int):
    """
    Background task that processes an uploaded job file.

    Steps:
    1. Load JobFile, set upload_status='processing', commit
    2. Resolve full input path from stored_path
    3. Convert to PDF
    4. Count pages
    5. Generate thumbnail
    6. Update JobFile fields (pdf_path, page_count, thumbnail_path, upload_status='ready')
    7. Reload all JobFiles for the job, load Shop for commission_pct
    8. Load active pricing rules for the shop
    9. Build files list and call calculate_job_price
    10. Update Job totals and status
    11. Commit. On error: upload_status='error', error_message, commit, re-raise.
    """
    db = SessionLocal()
    try:
        # 1. Load JobFile and mark as processing
        job_file = db.query(JobFile).filter(JobFile.id == job_file_id).first()
        if not job_file:
            raise ValueError(f"JobFile {job_file_id} not found")

        from datetime import datetime
        job_file.upload_status = "processing"
        if not job_file.processing_started_at:
            job_file.processing_started_at = datetime.utcnow()
        if not job_file.processing_attempts:
            job_file.processing_attempts = 1
        db.commit()
        db.refresh(job_file)

        # 2. Full input path
        full_input_path = os.path.join(settings.UPLOAD_DIR, job_file.stored_path)

        # 3. Convert to PDF, count pages, and generate thumbnail under bounded concurrency
        with _CONVERSION_SEMAPHORE:
            pdf_abs_path = file_handler.convert_to_pdf(full_input_path, settings.UPLOAD_DIR)
            page_count = file_handler.count_pages(pdf_abs_path)
            if page_count <= 0:
                raise ValueError("Document could not be read, is encrypted, or contains 0 pages")
            if page_count > settings.MAX_PAGES_PER_FILE:
                raise ValueError(
                    f"Document has {page_count} pages, exceeding max allowed ({settings.MAX_PAGES_PER_FILE} pages)"
                )

            import pathlib
            pdf_rel = os.path.relpath(pdf_abs_path, os.path.abspath(settings.UPLOAD_DIR))
            pdf_p = pathlib.Path(pdf_rel)
            thumb_rel = str(pdf_p.parent / (pdf_p.stem + "_thumb.png"))
            thumb_abs = os.path.join(os.path.abspath(settings.UPLOAD_DIR), thumb_rel)

            file_handler.generate_thumbnail(pdf_abs_path, thumb_abs)
            gc.collect()

        # 7. Update JobFile
        job_file.pdf_path = pdf_rel
        job_file.page_count = page_count
        job_file.thumbnail_path = thumb_rel
        job_file.upload_status = "ready"
        db.commit()
        db.refresh(job_file)

        if job_file.job_id is None:
            return

        # 8. Reload all JobFiles for this job and the Shop
        job = db.query(Job).filter(Job.id == job_file.job_id).first()
        if not job:
            raise ValueError(f"Job {job_file.job_id} not found")

        shop = db.query(Shop).filter(Shop.id == job.shop_id).first()
        if not shop:
            raise ValueError(f"Shop {job.shop_id} not found")

        all_files = db.query(JobFile).filter(JobFile.job_id == job.id).all()

        # 9. Load active pricing rules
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

        # 10. Build files list for calculate_job_price
        files_data = []
        for jf in all_files:
            binding_price = 0.0
            if jf.binding_option_id:
                bo = db.query(BindingOption).filter(
                    BindingOption.id == jf.binding_option_id
                ).first()
                if bo:
                    binding_price = bo.price

            files_data.append({
                "filename": jf.original_filename,
                "page_count": jf.page_count,
                "color_mode": jf.color_mode,
                "sides": jf.sides,
                "paper_size": jf.paper_size,
                "copies": jf.copies,
                "pages_per_sheet": jf.pages_per_sheet,
                "page_range": jf.page_range,
                "binding_price": binding_price,
            })

        # Calculate price (skip if no ready files yet or no pricing rules)
        if pricing_rules and files_data:
            try:
                total_price, breakdown = calculate_job_price(
                    files_data, pricing_rules, min_order=shop.min_order or 0.0
                )
                commission_amount = round(total_price * shop.commission_pct / 100, 2)
                total_pages = sum(jf.page_count for jf in all_files)

                # Update individual file prices from breakdown
                for jf, bd in zip(all_files, breakdown):
                    jf.price = bd["subtotal"]

                # 11. Update Job
                job.total_pages = total_pages
                job.total_price = total_price
                job.commission_amount = commission_amount
                if job.status == "uploaded":
                    job.status = "queued"
                from datetime import datetime
                job.updated_at = datetime.utcnow()

                db.commit()
            except ValueError as ve:
                logger.warning(f"Pricing calculation skipped for job {job.id}: {ve}")

    except Exception as e:
        logger.error(f"Error processing job_file {job_file_id}: {e}", exc_info=True)
        try:
            jf = db.query(JobFile).filter(JobFile.id == job_file_id).first()
            if jf:
                jf.upload_status = "error"
                jf.error_message = customer_message(e)
                db.commit()
        except Exception as inner_e:
            logger.error(f"Failed to update error state: {inner_e}")
        raise
    finally:
        db.close()
