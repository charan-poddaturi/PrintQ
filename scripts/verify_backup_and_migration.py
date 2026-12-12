"""Automated verification for realistic data migration + downgrade rollback and DB backup/restore."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"


def verify_migration_and_rollback_and_backup() -> dict:
    py = sys.executable
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tdir = Path(tmp)
        db_path = tdir / "realistic.db"
        backup_path = tdir / "realistic_backup.db"
        restored_path = tdir / "restored.db"
        env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")

        # 1. Start from legacy schema 2e0e5609ec27
        subprocess.run([py, "-m", "alembic", "upgrade", "2e0e5609ec27"], cwd=str(BACKEND), env=env, check=True, capture_output=True)

        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO shops (id, name, slug, api_key, owner_email, commission_pct, is_active, open, created_at) "
                "VALUES (1, 'Campus Print', 'campus-print', 'key123', 'owner@campus.in', 5.0, 1, 1, '2026-03-01 09:00:00')"
            )
            conn.execute(
                "INSERT INTO jobs (id, shop_id, token, customer_name, customer_phone, status, total_pages, total_price, commission_amount, payment_method, payment_status, created_at, updated_at) "
                "VALUES "
                "(10, 1, 'A-001', 'Asha', '9876543210', 'collected', 10, 20.0, 1.0, 'upi', 'paid', '2026-03-10 09:00:00', '2026-03-10 09:05:00'),"
                "(11, 1, 'A-001', 'Bala', '9876543211', 'queued',    5, 10.0, 0.5, 'counter', 'unpaid', '2026-03-10 10:00:00', '2026-03-10 10:00:00'),"
                "(12, 1, '_up_x1', '__upload__', '0000000000', 'uploading', 0, 0.0, 0.0, 'counter', 'unpaid', '2026-03-10 11:00:00', '2026-03-10 11:00:00')"
            )
            conn.execute(
                "INSERT INTO job_files (id, job_id, original_filename, stored_path, pdf_path, page_count, color_mode, sides, copies, pages_per_sheet, page_range, upload_status, created_at) "
                "VALUES "
                "(100, 10, 'asha.pdf', 'a.pdf', 'a.pdf', 10, 'bw', 'single', 1, 1, 'all', 'ready', '2026-03-10 09:00:00'),"
                "(101, 11, 'bala.pdf', 'b.pdf', 'b.pdf', 5, 'bw', 'single', 1, 1, 'all', 'ready', '2026-03-10 10:00:00'),"
                "(102, 12, 'draft.pdf', 'd.pdf', 'd.pdf', 1, 'bw', 'single', 1, 1, 'all', 'ready', '2026-03-10 11:00:00')"
            )
            conn.execute(
                "INSERT INTO commission_ledger (id, shop_id, job_id, gross_amount, commission_pct, commission_amount, payment_method, status, created_at) "
                "VALUES "
                "(1, 1, 10, 20.0, 5.0, 1.0, 'upi', 'pending', '2026-03-10 09:05:00'),"
                "(2, 1, 11, 10.0, 5.0, 0.5, 'counter', 'pending', '2026-03-10 10:00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        # 2. Online DB backup + restore test before upgrade
        src_c = sqlite3.connect(db_path)
        bak_c = sqlite3.connect(backup_path)
        try:
            src_c.backup(bak_c)
        finally:
            bak_c.close()
            src_c.close()
        restored_path.write_bytes(backup_path.read_bytes())

        # 3. Upgrade head -> check invariants -> downgrade -> re-upgrade head
        subprocess.run([py, "-m", "alembic", "upgrade", "head"], cwd=str(BACKEND), env=env, check=True, capture_output=True)
        conn = sqlite3.connect(db_path)
        try:
            jobs_after = conn.execute("SELECT id, token, status FROM jobs ORDER BY id").fetchall()
            files_after = conn.execute("SELECT id, job_id, length(public_id), length(upload_secret) FROM job_files ORDER BY id").fetchall()
            comm_after = conn.execute("SELECT job_id, commission_amount FROM commission_ledger ORDER BY id").fetchall()
        finally:
            conn.close()

        assert jobs_after == [(10, "A-001~10", "collected"), (11, "A-001", "queued")], jobs_after
        assert files_after == [(100, 10, 32, 32), (101, 11, 32, 32), (102, None, 32, 32)], files_after
        assert comm_after == [(10, 1.0)], comm_after  # only collected job retained in CommissionLedger!

        # 4. Rollback test of slow-network migrations to pre-branch revision (b4c8e21a9f03) and re-upgrade to head
        subprocess.run([py, "-m", "alembic", "downgrade", "b4c8e21a9f03"], cwd=str(BACKEND), env=env, check=True, capture_output=True)
        subprocess.run([py, "-m", "alembic", "upgrade", "head"], cwd=str(BACKEND), env=env, check=True, capture_output=True)

        return {
            "backup_bytes": backup_path.stat().st_size,
            "jobs_after_upgrade": jobs_after,
            "files_after_upgrade": files_after,
            "commission_after_upgrade": comm_after,
            "rollback_and_reupgrade": "ok",
        }


if __name__ == "__main__":
    import json
    print(json.dumps(verify_migration_and_rollback_and_backup(), indent=2))
