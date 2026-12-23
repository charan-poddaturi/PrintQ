"""Multi-printer: the shop_printers migration upgrades, downgrades and keeps existing data safe.

Runs real Alembic against throw-away SQLite files; no live server needed.
"""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
PREVIOUS_HEAD = "f4a5b6c7d8e9"


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=str(BACKEND), env=env, capture_output=True, text=True
    )


def _ok(db_path: Path, *args: str) -> None:
    r = _alembic(db_path, *args)
    assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}"


def _cols(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_upgrade_from_scratch_creates_printer_schema(tmp_path):
    db = tmp_path / "fresh.db"
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        assert {"os_name", "display_name", "is_enabled", "supports_color", "supports_bw", "paper_sizes",
                "supports_duplex", "is_default", "is_virtual", "online", "faults", "last_seen_at"} <= _cols(conn, "shop_printers")
        assert {"printer_id", "printed_on"} <= _cols(conn, "job_files")
    finally:
        conn.close()
    # models and migrations must agree (this is what CI's `alembic check` verifies too)
    chk = _alembic(db, "check")
    assert chk.returncode == 0, chk.stdout + chk.stderr


def test_upgrade_keeps_existing_data_and_downgrade_round_trips(tmp_path):
    db = tmp_path / "existing.db"
    _ok(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO shops (id, name, slug, api_key, owner_email, commission_pct, is_active, open, created_at) "
            "VALUES (1, 'Campus Print', 'campus-print', 'key123', 'owner@campus.in', 5.0, 1, 1, '2026-03-01 09:00:00')"
        )
        conn.execute(
            "INSERT INTO jobs (id, shop_id, token, customer_name, customer_phone, status, total_pages, total_price, "
            "commission_amount, payment_method, payment_status, created_at, updated_at) "
            "VALUES (10, 1, 'A-001', 'Asha', '9876543210', 'queued', 4, 8.0, 0.4, 'counter', 'unpaid', "
            "'2026-03-10 09:00:00', '2026-03-10 09:00:00')"
        )
        conn.execute(
            "INSERT INTO job_files (id, job_id, shop_id, original_filename, stored_path, page_count, color_mode, sides, "
            "copies, pages_per_sheet, upload_status, created_at) "
            "VALUES (100, 10, 1, 'asha.pdf', 'a.pdf', 4, 'bw', 'single', 1, 1, 'ready', '2026-03-10 09:00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT id, job_id, original_filename, page_count, printer_id, printed_on FROM job_files").fetchall()
        assert row == [(100, 10, "asha.pdf", 4, None, None)]  # old rows untouched, new columns empty
        assert conn.execute("SELECT count(*) FROM shop_printers").fetchone()[0] == 0
    finally:
        conn.close()

    _ok(db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        assert "shop_printers" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "printer_id" not in _cols(conn, "job_files") and "printed_on" not in _cols(conn, "job_files")
        assert conn.execute("SELECT id, job_id, original_filename, page_count FROM job_files").fetchall() == [(100, 10, "asha.pdf", 4)]
    finally:
        conn.close()

    _ok(db, "upgrade", "head")  # and forward again


def test_unique_printer_name_per_shop_and_defaults(tmp_path):
    db = tmp_path / "unique.db"
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        for sid, slug, key in ((1, "a", "k1"), (2, "b", "k2")):
            conn.execute(
                "INSERT INTO shops (id, name, slug, api_key_hash, owner_email, commission_pct, is_active, open, created_at) "
                "VALUES (?, ?, ?, ?, 'o@x.in', 5.0, 1, 1, '2026-03-01 09:00:00')", (sid, slug, slug, key))
        conn.execute("INSERT INTO shop_printers (shop_id, os_name) VALUES (1, 'HP LaserJet')")
        row = conn.execute(
            "SELECT is_enabled, supports_color, supports_bw, paper_sizes, supports_duplex, is_default, is_virtual, online "
            "FROM shop_printers").fetchone()
        assert row == (1, 0, 1, "A4", 0, 0, 0, 1)  # safe database defaults: enabled, B&W, A4

        # same name in another shop is fine; same name twice in one shop is not
        conn.execute("INSERT INTO shop_printers (shop_id, os_name) VALUES (2, 'HP LaserJet')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO shop_printers (shop_id, os_name) VALUES (1, 'HP LaserJet')")
        # a printer must belong to a real shop
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO shop_printers (shop_id, os_name) VALUES (99, 'Ghost')")
    finally:
        conn.close()


def test_waiting_jobs_column_is_added_and_removed_without_touching_heartbeats(tmp_path):
    db = tmp_path / "waiting.db"
    _ok(db, "upgrade", "a5b6c7d8e9f0")
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO shops (id, name, slug, api_key, owner_email, commission_pct, is_active, open, created_at) "
            "VALUES (1, 'Campus Print', 'campus-print', 'key123', 'owner@campus.in', 5.0, 1, 1, '2026-03-01 09:00:00')")
        conn.execute("INSERT INTO agent_heartbeats (shop_id, last_seen, version, paused) VALUES (1, '2026-12-01 10:00:00', '1.2.0', 0)")
        conn.commit()
        assert "waiting_jobs" not in _cols(conn, "agent_heartbeats")
    finally:
        conn.close()
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT shop_id, version, waiting_jobs FROM agent_heartbeats").fetchall() == [(1, "1.2.0", None)]
    finally:
        conn.close()
    assert _alembic(db, "check").returncode == 0
    _ok(db, "downgrade", "a5b6c7d8e9f0")
    conn = sqlite3.connect(db)
    try:
        assert "waiting_jobs" not in _cols(conn, "agent_heartbeats")
        assert conn.execute("SELECT shop_id, version FROM agent_heartbeats").fetchall() == [(1, "1.2.0")]
    finally:
        conn.close()
