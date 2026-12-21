"""Upload guards (audit H3): daily quotas, free-disk floor, file-size limits, and the sweep of abandoned uploads.

These run against throw-away SQLite files and folders; no live server is needed.
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_printq_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

from app import cleanup, uploadguard
from app.config import settings
from app.database import Base
from app.models import UploadUsage

MiB = 1024 * 1024
BACKEND = Path(__file__).resolve().parent.parent


@pytest.fixture()
def guard(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'guard.db'}", connect_args={"check_same_thread": False, "timeout": 30}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    up = tmp_path / "uploads"
    up.mkdir()
    monkeypatch.setattr(uploadguard, "SessionLocal", Session)
    monkeypatch.setattr(cleanup, "SessionLocal", Session)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(up))
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_SHOP", 10)
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_IP", 10)
    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 0)
    yield SimpleNamespace(Session=Session, up=up)
    engine.dispose()


def _refused(fn, *args):
    with pytest.raises(HTTPException) as err:
        fn(*args)
    return err.value


# ---------------------------------------------------------------------------
# Daily quotas
# ---------------------------------------------------------------------------

def test_a_shop_cannot_receive_more_than_its_daily_quota(guard, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_IP", 0)
    uploadguard.charge(1, "203.0.113.5", 6 * MiB)
    uploadguard.charge(1, "203.0.113.5", 4 * MiB)             # exactly the limit still fits
    err = _refused(uploadguard.charge, 1, "203.0.113.5", 1)    # one more byte does not
    assert err.status_code == 429
    assert err.headers["X-Upload-Limit"] == "quota" and int(err.headers["Retry-After"]) >= 60
    assert "shop" in err.detail.lower()
    assert uploadguard.used_today("shop", 1) == 10 * MiB


def test_quotas_are_per_shop(guard, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_IP", 0)
    uploadguard.charge(1, "203.0.113.5", 10 * MiB)
    uploadguard.charge(2, "203.0.113.5", 10 * MiB)             # another shop is not affected
    assert _refused(uploadguard.charge, 1, "203.0.113.5", MiB).status_code == 429


def test_one_network_is_limited_across_all_shops(guard, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_SHOP", 100)
    uploadguard.charge(1, "203.0.113.5", 6 * MiB)
    uploadguard.charge(2, "203.0.113.5", 4 * MiB)
    err = _refused(uploadguard.charge, 3, "203.0.113.5", MiB)
    assert err.status_code == 429 and "network" in err.detail.lower()
    uploadguard.charge(3, "198.51.100.9", MiB)                 # a different network is fine


def test_a_refused_upload_leaves_no_trace_in_either_total(guard, monkeypatch):
    uploadguard.charge(1, "203.0.113.5", 9 * MiB)
    uploadguard.charge(2, "198.51.100.9", 4 * MiB)
    # shop 2 has room (4 of 10) but the network of the first client is nearly full (9 of 10)
    _refused(uploadguard.charge, 2, "203.0.113.5", 2 * MiB)
    assert uploadguard.used_today("shop", 2) == 4 * MiB
    assert uploadguard.used_today("ip", "203.0.113.5") == 9 * MiB


def test_check_quota_only_looks_and_never_adds(guard):
    uploadguard.charge(1, "203.0.113.5", 8 * MiB)
    uploadguard.check_quota(1, "203.0.113.5", 2 * MiB)         # fits
    assert uploadguard.used_today("shop", 1) == 8 * MiB
    assert _refused(uploadguard.check_quota, 1, "203.0.113.5", 3 * MiB).status_code == 429


def test_the_quota_starts_again_on_a_new_day(guard, monkeypatch):
    monkeypatch.setattr(uploadguard, "_today", lambda: "2026-12-21")
    uploadguard.charge(1, "203.0.113.5", 10 * MiB)
    assert _refused(uploadguard.charge, 1, "203.0.113.5", 1).status_code == 429
    monkeypatch.setattr(uploadguard, "_today", lambda: "2026-12-22")
    uploadguard.charge(1, "203.0.113.5", 10 * MiB)


def test_zero_switches_a_quota_off(guard, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_SHOP", 0)
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_IP", 0)
    uploadguard.charge(1, "203.0.113.5", 10 ** 12)
    assert uploadguard.used_today("shop", 1) == 0


def test_ipv6_clients_are_counted_per_64_and_mapped_v4_as_v4():
    a = uploadguard.client_network("2001:db8:1:2:aaaa:bbbb:cccc:dddd")
    b = uploadguard.client_network("2001:db8:1:2:1111:2222:3333:4444")
    c = uploadguard.client_network("2001:db8:1:3::1")
    assert a == b == "2001:db8:1:2::/64" and c != a
    assert uploadguard.client_network("::ffff:203.0.113.5") == "203.0.113.5"
    assert uploadguard.client_network("203.0.113.5") == "203.0.113.5"
    assert uploadguard.client_network("unknown") == "unknown" and uploadguard.client_network("") == "unknown"


def test_uploads_arriving_together_can_never_pass_the_limit(guard, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_IP", 0)
    monkeypatch.setattr(settings, "UPLOAD_DAILY_MB_PER_SHOP", 5)
    results, lock = [], threading.Lock()

    def one():
        try:
            uploadguard.charge(1, "203.0.113.5", MiB)
            outcome = "ok"
        except HTTPException as e:
            outcome = e.status_code
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=one) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 5 and results.count(429) == 15, results
    assert uploadguard.used_today("shop", 1) == 5 * MiB


# ---------------------------------------------------------------------------
# Free-disk floor
# ---------------------------------------------------------------------------

_Usage = namedtuple("_Usage", "total used free")


def _free(monkeypatch, free_mb):
    monkeypatch.setattr(uploadguard.shutil, "disk_usage", lambda path: _Usage(50_000 * MiB, 0, free_mb * MiB))


def test_uploads_are_refused_with_503_when_the_disk_is_nearly_full(guard, monkeypatch):
    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 2048)
    alerts = []
    import app.alerts
    monkeypatch.setattr(app.alerts, "send_admin_alert", lambda *a, **k: alerts.append(a[0]))
    _free(monkeypatch, 1000)
    err = _refused(uploadguard.require_disk_space, 0)
    assert err.status_code == 503 and err.headers["X-Upload-Limit"] == "disk" and err.headers["Retry-After"]
    assert alerts == ["upload_disk_floor"]                      # the admin is told on the phone


def test_the_incoming_file_counts_against_the_floor(guard, monkeypatch):
    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 2048)
    _free(monkeypatch, 2100)
    uploadguard.require_disk_space(10 * MiB)                    # 2090 MB would remain: fine
    assert _refused(uploadguard.require_disk_space, 100 * MiB).status_code == 503


def test_enough_free_disk_lets_everything_through_and_zero_switches_it_off(guard, monkeypatch):
    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 2048)
    _free(monkeypatch, 40_000)
    uploadguard.require_disk_space(500 * MiB)
    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 0)
    _free(monkeypatch, 1)
    uploadguard.require_disk_space(10 ** 9)


def test_a_disk_check_that_cannot_run_never_blocks_customers(guard, monkeypatch):
    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 2048)

    def broken(path):
        raise OSError("no such device")
    monkeypatch.setattr(uploadguard.shutil, "disk_usage", broken)
    uploadguard.require_disk_space(MiB)


def test_a_failing_alert_does_not_change_the_503(guard, monkeypatch):
    monkeypatch.setattr(settings, "MIN_FREE_DISK_MB", 2048)
    import app.alerts

    def boom(*a, **k):
        raise RuntimeError("telegram is down")
    monkeypatch.setattr(app.alerts, "send_admin_alert", boom)
    _free(monkeypatch, 10)
    assert _refused(uploadguard.require_disk_space, 0).status_code == 503


# ---------------------------------------------------------------------------
# File-size limit
# ---------------------------------------------------------------------------

def test_a_shop_limit_can_be_lower_but_never_above_the_server_ceiling(monkeypatch):
    monkeypatch.setattr(settings, "MAX_FILE_SIZE_MB", 500)
    assert uploadguard.effective_max_file_mb(SimpleNamespace(max_file_size_mb=100)) == 100
    assert uploadguard.effective_max_file_mb(SimpleNamespace(max_file_size_mb=250)) == 250    # a per-shop override
    assert uploadguard.effective_max_file_mb(SimpleNamespace(max_file_size_mb=900)) == 500    # capped by the ceiling
    assert uploadguard.effective_max_file_mb(SimpleNamespace(max_file_size_mb=1)) == 1
    assert uploadguard.effective_max_file_mb(SimpleNamespace(max_file_size_mb=None)) == 100   # unset: the default
    monkeypatch.setattr(settings, "MAX_FILE_SIZE_MB", 50)
    assert uploadguard.effective_max_file_mb(SimpleNamespace(max_file_size_mb=100)) == 50


def test_a_new_shop_starts_with_100_mb_per_file_and_300_mb_per_order():
    from app.models import Shop
    assert Shop.__table__.c.max_file_size_mb.default.arg == 100
    assert Shop.__table__.c.max_job_size_mb.default.arg == 300


# ---------------------------------------------------------------------------
# Sweep of abandoned uploads
# ---------------------------------------------------------------------------

def _chunk_folder(up, name, age_hours, with_part_age_hours=None):
    d = up / "_chunks" / name
    d.mkdir(parents=True)
    (d / "meta.json").write_text("{}")
    part = d / "part_000000"
    part.write_bytes(b"x" * 1000)
    for p, age in ((part, with_part_age_hours if with_part_age_hours is not None else age_hours), (d / "meta.json", age_hours)):
        t = time.time() - age * 3600
        os.utime(p, (t, t))
    t = time.time() - age_hours * 3600
    os.utime(d, (t, t))
    return d


def test_abandoned_chunked_uploads_are_deleted_and_live_ones_are_kept(guard, monkeypatch):
    monkeypatch.setattr(settings, "ABANDONED_UPLOAD_HOURS", 6)
    old = _chunk_folder(guard.up, "a" * 32, age_hours=30)
    fresh = _chunk_folder(guard.up, "b" * 32, age_hours=1)
    # started long ago but a chunk arrived a minute ago: a slow phone, still sending
    live = _chunk_folder(guard.up, "c" * 32, age_hours=30, with_part_age_hours=0.02)
    assert cleanup.cleanup_abandoned_uploads() == 1
    assert not old.exists() and fresh.exists() and live.exists()
    assert cleanup.cleanup_abandoned_uploads() == 0            # running it again is harmless


def test_the_sweep_copes_with_no_chunk_folder_and_stray_files(guard):
    assert cleanup.cleanup_abandoned_uploads() == 0
    (guard.up / "_chunks").mkdir()
    (guard.up / "_chunks" / "stray.txt").write_text("x")
    assert cleanup.cleanup_abandoned_uploads() == 0


def test_the_hourly_sweep_also_clears_abandoned_uploads_and_old_daily_totals(guard, monkeypatch):
    monkeypatch.setattr(settings, "ABANDONED_UPLOAD_HOURS", 6)
    old = _chunk_folder(guard.up, "d" * 32, age_hours=48)
    db = guard.Session()
    today = datetime.utcnow()
    for days_ago, key in ((20, "old"), (8, "week"), (0, "today")):
        db.add(UploadUsage(day=(today - timedelta(days=days_ago)).strftime("%Y-%m-%d"), scope="shop", key=key, bytes_used=5))
    db.commit()
    cleanup.cleanup_old_files()
    assert not old.exists()
    db.expire_all()
    assert sorted(r.key for r in db.query(UploadUsage).all()) == ["today"]
    db.close()


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------

PREVIOUS_HEAD = "c8d9e0f1a2b3"


def _alembic(db_path, *args):
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=str(BACKEND), env=env, capture_output=True, text=True)
    assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}"


def test_migration_creates_the_totals_table_and_lowers_only_the_old_defaults():
    db = Path(tempfile.mkdtemp()) / "quota.db"
    _alembic(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        ins = ("INSERT INTO shops (id, name, slug, api_key, owner_email, commission_pct, is_active, open, created_at, "
               "signup_status, max_file_size_mb, max_job_size_mb) VALUES (?, ?, ?, ?, ?, 5.0, 1, 1, '2026-12-01 10:00:00', 'active', ?, ?)")
        conn.execute(ins, (1, "Old default", "old", "k1", "a@x.in", 500, 1024))
        conn.execute(ins, (2, "Chosen by hand", "hand", "k2", "b@x.in", 50, 200))
        conn.execute(ins, (3, "Unset", "unset", "k3", "c@x.in", None, None))
        conn.commit()
    finally:
        conn.close()
    _alembic(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(upload_usage)")}
        assert cols == {"day", "scope", "key", "bytes_used"}
        limits = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, max_file_size_mb, max_job_size_mb FROM shops")}
        assert limits[1] == (100, 300)          # still on the old defaults: lowered
        assert limits[2] == (50, 200)           # a value somebody chose is left alone
        assert limits[3] == (100, 300)
    finally:
        conn.close()
    _alembic(db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'upload_usage'").fetchone() is None
    finally:
        conn.close()
