"""Shop terms: the migration adds address and the fee-paid mark, and treats already-approved signups as paid.

Runs real Alembic against throw-away SQLite files; no live server needed.
"""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
PREVIOUS_HEAD = "e9f0a1b2c3d4"


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=str(BACKEND), env=env, capture_output=True, text=True)


def _ok(db_path: Path, *args: str) -> None:
    r = _alembic(db_path, *args)
    assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}"


def _cols(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_upgrade_marks_approved_signups_paid_and_keeps_everything_else():
    import tempfile
    db = Path(tempfile.mkdtemp()) / "terms.db"
    _ok(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        ins = ("INSERT INTO shops (id, name, slug, api_key, owner_email, commission_pct, is_active, open, created_at, "
               "signup_status, onboarding_fee, onboarding_utr) VALUES (?, ?, ?, ?, ?, 5.0, 1, 1, ?, ?, ?, ?)")
        conn.execute(ins, (1, "Approved Signup", "approved", "k1", "a@x.in", "2026-12-15 10:00:00", "active", 2000.0, "UTR00000001"))
        conn.execute(ins, (2, "Made By Admin", "by-admin", "k2", "b@x.in", "2026-12-16 10:00:00", "active", None, None))
        conn.execute(ins, (3, "Still Pending", "pending", "k3", "c@x.in", "2026-12-17 10:00:00", "pending", 2000.0, "UTR00000002"))
        conn.commit()
    finally:
        conn.close()
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        assert {"address", "onboarding_paid_at"} <= _cols(conn, "shops")
        rows = dict(conn.execute("SELECT id, onboarding_paid_at FROM shops").fetchall())
        assert rows[1] == "2026-12-15 10:00:00", "an approved signup was paid before it was approved"
        assert rows[2] is None and rows[3] is None
        assert conn.execute("SELECT name, onboarding_fee FROM shops WHERE id = 1").fetchone() == ("Approved Signup", 2000.0)
    finally:
        conn.close()
    assert _alembic(db, "check").returncode == 0           # models and migrations agree (CI runs the same check)
    _ok(db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        assert not ({"address", "onboarding_paid_at"} & _cols(conn, "shops"))
        assert conn.execute("SELECT COUNT(*) FROM shops").fetchone()[0] == 3
    finally:
        conn.close()


def test_terms_accepted_column_is_added_empty_and_removed_again():
    import tempfile
    db = Path(tempfile.mkdtemp()) / "terms2.db"
    _ok(db, "upgrade", "b7c8d9e0f1a2")
    conn = sqlite3.connect(db)
    try:
        conn.execute("INSERT INTO shops (id, name, slug, api_key, owner_email, commission_pct, is_active, open, created_at, signup_status) "
                     "VALUES (1, 'Old Shop', 'old', 'k', 'o@x.in', 5.0, 1, 1, '2026-12-01 10:00:00', 'active')")
        conn.commit()
    finally:
        conn.close()
    _ok(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        assert "terms_accepted_at" in _cols(conn, "shops")
        assert conn.execute("SELECT terms_accepted_at FROM shops WHERE id = 1").fetchone() == (None,), "nobody agreed yet"
    finally:
        conn.close()
    assert _alembic(db, "check").returncode == 0
    _ok(db, "downgrade", "b7c8d9e0f1a2")
    conn = sqlite3.connect(db)
    try:
        assert "terms_accepted_at" not in _cols(conn, "shops")
        assert conn.execute("SELECT COUNT(*) FROM shops").fetchone()[0] == 1
    finally:
        conn.close()
