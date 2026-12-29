"""Delivery stage 1c: orders get a handover code column. Every existing order stays as it is, nothing is lost,
and the change goes back down cleanly. Throw-away SQLite files; no live server."""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
PREVIOUS_HEAD = "9a8b7c6d5e4f"


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=str(BACKEND), env=env, capture_output=True, text=True)


def _ok(db_path: Path, *args: str) -> None:
    r = _alembic(db_path, *args)
    assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}"


def _cols(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _seed(conn):
    conn.execute(
        "INSERT INTO shops (id, name, slug, api_key_hash, owner_email, commission_pct, is_active, open, created_at, signup_status) "
        "VALUES (1, 'Campus Print', 'campus', 'h1', 'o@campus.in', 5.0, 1, 1, '2026-03-01 09:00:00', 'active')")
    conn.execute(
        "INSERT INTO jobs (id, shop_id, token, customer_name, customer_phone, status, total_price, is_delivery, delivery_place, delivery_room, delivery_fee) "
        "VALUES (1, 1, 'A-001', 'Old Customer', '9876543210', 'collected', 12.5, 1, 'Gate', 'B 12', 15)")


def test_upgrade_keeps_every_existing_order_and_gives_it_no_code(tmp_path):
    db = tmp_path / "existing.db"
    _ok(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        _seed(conn)
        conn.commit()
        assert "delivery_code" not in _cols(conn, "jobs")
    finally:
        conn.close()
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        assert "delivery_code" in _cols(conn, "jobs")
        assert conn.execute("SELECT token, status, total_price, delivery_place, delivery_room, delivery_fee, delivery_code FROM jobs").fetchall() == [
            ("A-001", "collected", 12.5, "Gate", "B 12", 15.0, None)]
    finally:
        conn.close()
    chk = _alembic(db, "check")
    assert chk.returncode == 0, "models and migrations must agree:\n" + chk.stdout + chk.stderr


def test_downgrade_removes_only_the_code_column_and_upgrade_works_again(tmp_path):
    db = tmp_path / "round.db"
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        _seed(conn)
        conn.execute("UPDATE jobs SET delivery_code = '4821' WHERE id = 1")
        conn.commit()
    finally:
        conn.close()
    _ok(db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        assert "delivery_code" not in _cols(conn, "jobs")
        assert conn.execute("SELECT token, delivery_place, delivery_room, delivery_fee FROM jobs").fetchall() == [("A-001", "Gate", "B 12", 15.0)], "stage 1b must stay"
    finally:
        conn.close()
    _ok(db, "upgrade", "head")
