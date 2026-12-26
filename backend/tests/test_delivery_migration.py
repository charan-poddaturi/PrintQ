"""Delivery stage 1a: the migration adds the two delivery switches to shops (both OFF for every existing shop) and the
delivery_places table, keeps all existing data, and goes back down cleanly. Throw-away SQLite files; no live server."""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
PREVIOUS_HEAD = "3c4d5e6f7a8b"


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=str(BACKEND), env=env, capture_output=True, text=True)


def _ok(db_path: Path, *args: str) -> None:
    r = _alembic(db_path, *args)
    assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}"


def _cols(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _add_shop(conn, sid=1, slug="campus-print"):
    conn.execute(
        "INSERT INTO shops (id, name, slug, api_key_hash, owner_email, commission_pct, is_active, open, created_at, signup_status) "
        "VALUES (?, 'Campus Print', ?, ?, 'owner@campus.in', 5.0, 1, 1, '2026-03-01 09:00:00', 'active')", (sid, slug, f"hash{sid}"))


def test_upgrade_adds_delivery_switched_off_for_every_existing_shop_and_keeps_the_data(tmp_path):
    db = tmp_path / "existing.db"
    _ok(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        _add_shop(conn, 1, "a")
        _add_shop(conn, 2, "b")
        conn.commit()
        assert "delivery_allowed" not in _cols(conn, "shops") and "delivery_places" not in _tables(conn)
    finally:
        conn.close()
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        assert {"delivery_allowed", "delivery_on"} <= _cols(conn, "shops")
        assert conn.execute("SELECT id, slug, delivery_allowed, delivery_on FROM shops ORDER BY id").fetchall() == [(1, "a", 0, 0), (2, "b", 0, 0)], \
            "nobody starts delivering because of an upgrade"
        assert {"id", "shop_id", "name", "fee", "is_active", "sort_order"} <= _cols(conn, "delivery_places")
        assert conn.execute("SELECT count(*) FROM delivery_places").fetchone()[0] == 0
    finally:
        conn.close()
    chk = _alembic(db, "check")
    assert chk.returncode == 0, "models and migrations must agree:\n" + chk.stdout + chk.stderr


def test_downgrade_removes_delivery_and_keeps_the_shops_and_upgrade_works_again(tmp_path):
    db = tmp_path / "round.db"
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        _add_shop(conn)
        conn.execute("UPDATE shops SET delivery_allowed = 1, delivery_on = 1 WHERE id = 1")
        conn.execute("INSERT INTO delivery_places (shop_id, name, fee) VALUES (1, 'Boys Hostel', 20)")
        conn.commit()
    finally:
        conn.close()
    _ok(db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        assert "delivery_places" not in _tables(conn)
        assert "delivery_allowed" not in _cols(conn, "shops") and "delivery_on" not in _cols(conn, "shops")
        assert conn.execute("SELECT id, slug FROM shops").fetchall() == [(1, "campus-print")]
    finally:
        conn.close()
    _ok(db, "upgrade", "head")


def test_a_delivery_place_needs_a_real_shop_and_has_safe_defaults(tmp_path):
    db = tmp_path / "places.db"
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        _add_shop(conn)
        conn.execute("INSERT INTO delivery_places (shop_id, name) VALUES (1, 'Main Gate')")
        assert conn.execute("SELECT fee, is_active, sort_order FROM delivery_places").fetchone() == (0.0, 1, 0), "free, active"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO delivery_places (shop_id, name) VALUES (99, 'Ghost')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO delivery_places (shop_id, name) VALUES (NULL, 'Nobody')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO delivery_places (shop_id, name) VALUES (1, NULL)")
    finally:
        conn.close()
