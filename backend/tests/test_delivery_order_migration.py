"""Delivery stage 1b: orders get four delivery columns. Every existing order stays a normal pick-up order, nothing is lost,
and the change goes back down cleanly. Throw-away SQLite files; no live server."""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
PREVIOUS_HEAD = "5e6f7a8b9c0d"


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
        "INSERT INTO jobs (id, shop_id, token, customer_name, customer_phone, status, total_price) "
        "VALUES (1, 1, 'A-001', 'Old Customer', '9876543210', 'collected', 12.5)")


def test_upgrade_keeps_every_existing_order_as_a_normal_pickup_order(tmp_path):
    db = tmp_path / "existing.db"
    _ok(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        _seed(conn)
        conn.commit()
        assert "is_delivery" not in _cols(conn, "jobs")
    finally:
        conn.close()
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        assert {"is_delivery", "delivery_place", "delivery_room", "delivery_fee"} <= _cols(conn, "jobs")
        row = conn.execute("SELECT token, customer_name, total_price, status, is_delivery, delivery_place, delivery_room, delivery_fee FROM jobs").fetchall()
        assert row == [("A-001", "Old Customer", 12.5, "collected", 0, None, None, 0.0)]
    finally:
        conn.close()
    chk = _alembic(db, "check")
    assert chk.returncode == 0, "models and migrations must agree:\n" + chk.stdout + chk.stderr


def test_new_orders_default_to_pickup_and_the_flag_and_fee_can_never_be_empty(tmp_path):
    db = tmp_path / "defaults.db"
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        _seed(conn)
        conn.execute("INSERT INTO jobs (shop_id, token, customer_name, customer_phone) VALUES (1, 'A-002', 'New', '9000000000')")
        assert conn.execute("SELECT is_delivery, delivery_fee FROM jobs WHERE token='A-002'").fetchone() == (0, 0.0)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE jobs SET is_delivery = NULL WHERE token='A-002'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE jobs SET delivery_fee = NULL WHERE token='A-002'")
    finally:
        conn.close()


def test_downgrade_removes_only_the_delivery_columns_and_upgrade_works_again(tmp_path):
    db = tmp_path / "round.db"
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        _seed(conn)
        conn.execute("UPDATE jobs SET is_delivery = 1, delivery_place = 'Gate', delivery_room = 'B 12', delivery_fee = 15 WHERE id = 1")
        conn.commit()
    finally:
        conn.close()
    _ok(db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        assert not ({"is_delivery", "delivery_place", "delivery_room", "delivery_fee"} & _cols(conn, "jobs"))
        assert conn.execute("SELECT token, customer_name, total_price FROM jobs").fetchall() == [("A-001", "Old Customer", 12.5)]
        assert "delivery_allowed" in _cols(conn, "shops"), "stage 1a must stay"
    finally:
        conn.close()
    _ok(db, "upgrade", "head")
