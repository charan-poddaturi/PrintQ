"""Shop keys (audit H2): only a hash of each key is stored, the migration keeps every shop PC that is already running,
and the key can be taken away again. Throw-away SQLite files; the live-server tests for the routes are in test_api.py.
"""
import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_printq_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

BACKEND = Path(__file__).resolve().parents[1]
PREVIOUS_HEAD = "0f1a2b3c4d5e"
KEYS = {1: "a" * 64, 2: "b" * 64, 3: "short-legacy-key"}


def _alembic(db_path, *args, check=True):
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=str(BACKEND), env=env, capture_output=True, text=True)
    if check:
        assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}"
    return r


def _cols(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


@pytest.fixture()
def old_db():
    """A database at the revision before this change, holding three shops with plain-text keys."""
    db = Path(tempfile.mkdtemp()) / "keys.db"
    _alembic(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    try:
        for i, key in KEYS.items():
            conn.execute(
                "INSERT INTO shops (id, name, slug, api_key, owner_email, commission_pct, is_active, open, created_at, signup_status) "
                "VALUES (?, ?, ?, ?, ?, 5.0, 1, 1, '2026-12-01 10:00:00', 'active')",
                (i, f"Shop {i}", f"shop-{i}", key, f"o{i}@x.in"),
            )
        conn.commit()
    finally:
        conn.close()
    return db


def test_upgrade_hashes_every_existing_key_and_removes_the_plain_text(old_db):
    _alembic(old_db, "upgrade", "head")
    conn = sqlite3.connect(old_db)
    try:
        cols = _cols(conn, "shops")
        assert "api_key" not in cols
        assert {"api_key_hash", "api_key_prefix", "api_key_set_at", "webhook_secret_hash", "webhook_secret_set_at"} <= cols
        rows = {r[0]: r[1:] for r in conn.execute("SELECT id, api_key_hash, api_key_prefix, webhook_secret_hash FROM shops")}
        for i, key in KEYS.items():
            assert rows[i][0] == hashlib.sha256(key.encode()).hexdigest(), "a PC that is already running must keep working"
            assert rows[i][1] == key[:8]
            assert rows[i][2] is None, "the webhook starts with no secret: the old shared key is not carried over"
        dump = "\n".join(conn.iterdump())
        for key in KEYS.values():
            assert key not in dump, "the plain key must not survive anywhere in the database"
        idx = {r[1]: r[2] for r in conn.execute("PRAGMA index_list(shops)")}
        assert idx.get("ix_shops_api_key_hash") == 1, "the hash must be unique and indexed"
        assert "ix_shops_api_key" not in idx
        assert conn.execute("SELECT count(*) FROM shops").fetchone() == (3,)
    finally:
        conn.close()


def test_a_key_that_worked_before_the_upgrade_is_found_after_it(old_db):
    _alembic(old_db, "upgrade", "head")
    from app import agentkeys
    from app.models import Shop
    Session = sessionmaker(bind=create_engine(f"sqlite:///{old_db.as_posix()}"))
    db = Session()
    try:
        for i, key in KEYS.items():
            assert agentkeys.find_shop(db, key).id == i
        assert agentkeys.find_shop(db, "c" * 64) is None
        assert agentkeys.find_shop(db, "") is None
        assert db.query(Shop).count() == 3
    finally:
        db.close()


def test_downgrade_brings_the_column_back_with_new_keys_and_says_so(old_db):
    _alembic(old_db, "upgrade", "head")
    _alembic(old_db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(old_db)
    try:
        assert {"api_key"} <= _cols(conn, "shops") and "api_key_hash" not in _cols(conn, "shops")
        got = [r[0] for r in conn.execute("SELECT api_key FROM shops ORDER BY id")]
        assert len(set(got)) == 3 and all(len(k) == 64 for k in got) and not set(got) & set(KEYS.values())
    finally:
        conn.close()
    text = (BACKEND / "alembic" / "versions").glob("*hashed_shop_keys*.py")
    src = next(text).read_text(encoding="utf-8")
    assert "shop PC" in src.split("def downgrade", 1)[1].split('"""', 2)[1], "the downgrade must say that every shop PC has to pair again"
    _alembic(old_db, "upgrade", "head")        # and it can go forward again


def test_models_and_migrations_agree(old_db):
    _alembic(old_db, "upgrade", "head")
    r = _alembic(old_db, "check", check=False)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.fixture()
def session():
    from app.database import Base
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def _shop(db, slug="s", **kw):
    from app.models import Shop
    shop = Shop(name=slug, slug=slug, owner_email=f"{slug}@x.in", is_active=True, **kw)
    db.add(shop)
    db.commit()
    return shop


def test_setting_a_key_stores_its_hash_and_start_only(session):
    from app import agentkeys
    key = agentkeys.new_key()
    assert len(key) == 64 and key != agentkeys.new_key()
    shop = _shop(session, api_key=key)
    assert shop.api_key_hash == hashlib.sha256(key.encode()).hexdigest() == agentkeys.hash_key(key)
    assert shop.api_key_prefix == key[:8] and shop.api_key_set_at is not None
    assert agentkeys.find_shop(session, key).id == shop.id


def test_the_key_cannot_be_read_back(session):
    shop = _shop(session, api_key="k" * 64)
    with pytest.raises(AttributeError, match="hash"):
        shop.api_key


def test_a_shop_can_exist_without_a_key_and_nothing_matches_it(session):
    from app import agentkeys
    shop = _shop(session)
    assert shop.api_key_hash is None
    assert agentkeys.find_shop(session, "") is None and agentkeys.find_shop(session, "None") is None


def test_clearing_a_key_makes_it_useless(session):
    from app import agentkeys
    shop = _shop(session, api_key="z" * 64)
    agentkeys.clear_key(shop)
    session.commit()
    assert agentkeys.find_shop(session, "z" * 64) is None
    assert shop.api_key_hash is None and shop.api_key_prefix is None and shop.api_key_set_at is None


def test_two_shops_cannot_share_a_key(session):
    from sqlalchemy.exc import IntegrityError
    _shop(session, "one", api_key="q" * 64)
    with pytest.raises(IntegrityError):
        _shop(session, "two", api_key="q" * 64)


def test_a_deactivated_shop_does_not_match(session):
    from app import agentkeys
    shop = _shop(session, api_key="w" * 64)
    shop.is_active = False
    session.commit()
    assert agentkeys.find_shop(session, "w" * 64, active_only=True) is None
    assert agentkeys.find_shop(session, "w" * 64).id == shop.id


def test_the_webhook_secret_is_separate_and_checked_in_constant_time_form(session):
    from app import agentkeys
    shop = _shop(session, api_key="p" * 64)
    assert agentkeys.webhook_secret_ok(shop, "p" * 64) is False and agentkeys.webhook_secret_ok(shop, "") is False
    secret = agentkeys.new_webhook_secret()
    assert len(secret) >= 32 and secret != "p" * 64
    agentkeys.set_webhook_secret(shop, secret)
    session.commit()
    assert agentkeys.webhook_secret_ok(shop, secret) is True
    assert agentkeys.webhook_secret_ok(shop, "p" * 64) is False
    assert agentkeys.find_shop(session, secret) is None, "the webhook secret must not open agent routes"
    assert shop.webhook_secret_hash == hashlib.sha256(secret.encode()).hexdigest()


def test_the_owner_dashboard_can_disconnect_the_shop_pc_and_make_a_webhook_secret():
    html = (BACKEND.parent / "frontend" / "dashboard.html").read_text(encoding="utf-8")
    for needle in ('id="cp-advanced"', 'id="cp-key-info"', 'id="cp-reset"', 'id="cp-secret"', 'id="cp-secret-out"',
                   "/api/dashboard/shop/agent-key/reset", "/api/dashboard/shop/webhook-secret", "cpShowKey(data)"):
        assert needle in html, needle
    reset_handler = html.split("async function cpReset", 1)[1].split("async function", 1)[0]
    assert "confirm(" in reset_handler, "cutting the PC off must be confirmed first"
    # staff never see it: the block stays hidden unless the settings answer carries the owner-only key info
    assert "data.agent_key" in html.split("function cpShowKey", 1)[1].split("}", 1)[0]
    # the key itself is never written into the page by script: only its start
    assert "api_key" not in html.split("function cpShowKey", 1)[1].split("async function cpReset", 1)[0]


def test_the_admin_page_can_disconnect_a_shop_pc_after_asking():
    js = (BACKEND.parent / "frontend" / "admin.js").read_text(encoding="utf-8")
    assert 'data-action="pc-reset"' in js and "if (btn.dataset.action === 'pc-reset')" in js
    fn = js.split("async function resetPcKey", 1)[1].split("\nasync function", 1)[0]
    assert "confirm(" in fn and "/agent-key/reset" in fn
