"""
Deleting a shop (platform admin only).

Two ways, chosen by what the shop has:
  * ARCHIVE (always possible once nothing is open): the shop disappears, its QR, link, PC key and owner login stop working,
    its customer files and customers' names and phone numbers are removed, and its name, address and owner email can be used
    again. The order amounts and commission records stay, because they are the platform's accounts.
  * ERASE (only a shop with no money records at all): every row and file of the shop is removed.
Nothing is deleted while an order is open or commission is unpaid, and the admin must type the shop's name.

Everything here runs on a throw-away database and upload folder through the real routes (no live server needed).
SQLite foreign keys are switched on, so a wrong deletion order fails the test the way it would fail on PostgreSQL.
"""
import itertools
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, func
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_varna_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

from app.auth import hash_password
from app.config import settings
from app.database import Base, get_db
from app.models import (
    AgentHeartbeat, AuditLog, CommissionLedger, DeliveryPlace, Job, JobFile, Settlement, Shop, ShopPrinter,
    ShopTokenCounter, UploadUsage, User,
)

BACKEND = Path(__file__).resolve().parents[1]
FRONT = BACKEND.parent / "frontend"
PREVIOUS_HEAD = "7b1d4e8a2c60"
ADMIN_EMAIL, ADMIN_PASSWORD = "admin@varna.test", "Admin-pass-123"
CSRF = {"X-Requested-With": "Varna"}


class World:
    """A throw-away database + upload folder, a signed-in admin, and helpers that build shops, orders and files."""

    def __init__(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        from app.main import app

        engine = create_engine(f"sqlite:///{(tmp_path / 'shops.db').as_posix()}", connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _fk(dbapi_conn, _record):
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(engine)
        self.engine = engine
        self.Session = sessionmaker(bind=engine, autoflush=False)
        self.up = tmp_path / "uploads"
        self.up.mkdir()
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(self.up))

        def _db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        self.app = app
        app.dependency_overrides[get_db] = _db
        with self.Session() as db:
            db.add(User(email=ADMIN_EMAIL, hashed_password=hash_password(ADMIN_PASSWORD), role="admin", is_active=True))
            db.commit()
        self.admin = TestClient(app)
        r = self.admin.post("/api/admin/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, headers=CSRF)
        assert r.status_code == 200, r.text
        self.admin.headers.update(CSRF)
        self.public = TestClient(app)        # nobody signed in
        self._n = itertools.count(1)

    def close(self):
        self.app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()

    # -- builders ---------------------------------------------------------------------------------------------------
    def shop(self, name="Alpha Prints", slug=None, owner_email=None, **extra):
        body = {"name": name, "owner_email": owner_email or f"owner{next(self._n)}@x.in", **({"slug": slug} if slug else {}), **extra}
        r = self.admin.post("/api/admin/shops", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    def order(self, shop_id, status="collected", payment_status="unpaid", amount=24.0, files=2, phone="9876543210", name="Ravi"):
        """An order with real files on disk. Returns (job_id, [absolute paths of its files])."""
        n = next(self._n)
        paths = []
        with self.Session() as db:
            job = Job(
                shop_id=shop_id, token=f"A-{n:03d}", token_date="2026-12-30", customer_name=name, customer_phone=phone,
                status=status, payment_status=payment_status, total_price=amount, commission_amount=round(amount * 0.05, 2),
                notes="please staple it", push_subscription='{"endpoint":"https://push.example/abc"}',
                delivery_room="Block C room 12", delivery_code="4821",
            )
            db.add(job)
            db.flush()
            for i in range(files):
                rels = {}
                for kind, ext in (("stored_path", "pdf"), ("pdf_path", "pdf"), ("thumbnail_path", "png")):
                    rel = f"{shop_id}/{job.id}_{i}_{kind}.{ext}"
                    (self.up / str(shop_id)).mkdir(exist_ok=True)
                    (self.up / rel).write_bytes(b"customer document")
                    paths.append(self.up / rel)
                    rels[kind] = rel
                db.add(JobFile(job_id=job.id, shop_id=shop_id, original_filename=f"{name}_resume_{i}.pdf", **rels))
            db.commit()
            return job.id, paths

    def ledger(self, shop_id, job_id, status="pending", amount=1.2):
        with self.Session() as db:
            db.add(CommissionLedger(shop_id=shop_id, job_id=job_id, gross_amount=24.0, commission_pct=5.0,
                                    commission_amount=amount, payment_method="cash", status=status))
            db.commit()

    def fill_everything(self, shop_id):
        """One row in every table a shop can have (besides what creating a shop already seeds), plus an unattached upload."""
        job_id, paths = self.order(shop_id, status="collected", amount=50)
        with self.Session() as db:
            printer = ShopPrinter(shop_id=shop_id, os_name="HP LaserJet")
            db.add_all([
                printer,
                ShopTokenCounter(shop_id=shop_id, token_date="2026-12-30", seq=3),
                AgentHeartbeat(shop_id=shop_id, last_seen=datetime.utcnow(), version="1.4.1"),
                DeliveryPlace(shop_id=shop_id, name="Hostel gate", fee=10),
                UploadUsage(day="2026-12-30", scope="shop", key=str(shop_id), bytes_used=1234),
                AuditLog(shop_id=shop_id, job_id=job_id, action="job_collected"),
            ])
            db.flush()
            owner = db.query(User).filter(User.shop_id == shop_id).first()
            db.add(AuditLog(shop_id=shop_id, user_id=owner.id, action="login"))
            db.add(JobFile(job_id=None, shop_id=shop_id, original_filename="orphan.pdf", stored_path=f"{shop_id}/orphan.pdf", printer_id=printer.id))
            (self.up / str(shop_id)).mkdir(exist_ok=True)
            (self.up / f"{shop_id}/orphan.pdf").write_bytes(b"unattached upload")
            paths.append(self.up / f"{shop_id}/orphan.pdf")
            db.commit()
        return paths

    def set_pc_key(self, shop_id, key):
        with self.Session() as db:
            db.get(Shop, shop_id).api_key = key
            db.commit()

    def owner_token(self, shop):
        r = self.public.post("/api/dashboard/auth/login", json={"email": shop["owner_email"], "password": shop["temp_password"]})
        return r

    # -- actions ----------------------------------------------------------------------------------------------------
    def check(self, shop_id):
        return self.admin.get(f"/api/admin/shops/{shop_id}/delete-check")

    def delete(self, shop_id, name, mode="archive"):
        return self.admin.post(f"/api/admin/shops/{shop_id}/delete", json={"confirm_name": name, "mode": mode})

    def shop_row(self, shop_id):
        with self.Session() as db:
            return db.get(Shop, shop_id)

    def count_where_shop(self, shop_id):
        """Rows that still belong to a shop, in every table that has a shop_id (a table added later is covered too)."""
        out = {}
        with self.engine.connect() as c:
            for table in Base.metadata.tables.values():
                if "shop_id" in table.c:
                    n = c.execute(table.select().with_only_columns(func.count()).where(table.c.shop_id == shop_id)).scalar()
                    if n:
                        out[table.name] = n
        return out


@pytest.fixture()
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    yield w
    w.close()


def exists(paths):
    return [p.exists() for p in paths]


# ---------------------------------------------------------------------------------------------------------------------
# who may delete, and the name check
# ---------------------------------------------------------------------------------------------------------------------

def test_only_the_platform_admin_can_delete_a_shop(world):
    shop = world.shop()
    owner = world.owner_token(shop)
    assert owner.status_code == 200
    owner_auth = {"Authorization": f"Bearer {owner.json()['access_token']}"}
    for method, path, body in (("get", f"/api/admin/shops/{shop['id']}/delete-check", None),
                               ("post", f"/api/admin/shops/{shop['id']}/delete", {"confirm_name": shop["name"], "mode": "archive"})):
        nobody = getattr(world.public, method)(path, **({"json": body} if body else {}))
        assert nobody.status_code == 401, (path, nobody.text)
        as_owner = getattr(world.public, method)(path, headers=owner_auth, **({"json": body} if body else {}))
        assert as_owner.status_code == 403, (path, "a shop owner must not delete shops, not even their own")
    assert world.shop_row(shop["id"]).archived_at is None and world.shop_row(shop["id"]).is_active


def test_the_shops_name_must_be_typed_to_confirm(world):
    shop = world.shop(name="Sri Sai Xerox")
    for wrong in ("", "Sri Sai", "sri sai xerox shop", None):
        r = world.delete(shop["id"], wrong)
        assert r.status_code == 422 and "name" in r.json()["detail"].lower(), (wrong, r.text)
    assert world.shop_row(shop["id"]).archived_at is None
    ok = world.delete(shop["id"], "  sri SAI xerox  ")          # capitals and stray spaces on a phone keyboard do not matter
    assert ok.status_code == 200, ok.text


def test_an_unknown_or_already_deleted_shop_is_not_found_and_the_mode_must_be_known(world):
    shop = world.shop()
    assert world.check(99999).status_code == 404
    assert world.delete(99999, "x").status_code == 404
    assert world.delete(shop["id"], shop["name"], mode="burn").status_code == 422
    assert world.delete(shop["id"], shop["name"]).status_code == 200
    assert world.check(shop["id"]).status_code == 404
    assert world.delete(shop["id"], shop["name"]).status_code == 404


def test_a_signup_still_waiting_for_a_decision_cannot_be_deleted(world):
    shop = world.shop()
    with world.Session() as db:
        db.get(Shop, shop["id"]).signup_status = "pending"
        db.commit()
    check = world.check(shop["id"]).json()
    assert check["can_delete"] is False and any("sign-up" in b.lower() for b in check["blockers"])
    assert world.delete(shop["id"], shop["name"]).status_code == 409


# ---------------------------------------------------------------------------------------------------------------------
# nothing is deleted while something is open
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status,payment", [
    ("queued", "unpaid"), ("printing", "unpaid"), ("printed", "unpaid"), ("ready", "paid"), ("out_for_delivery", "paid"),
    ("awaiting_payment", "paid"), ("failed", "paid"),       # money taken and the customer has not got the prints
])
def test_an_order_a_customer_is_waiting_for_blocks_the_delete(world, status, payment):
    shop = world.shop()
    _job, files = world.order(shop["id"], status=status, payment_status=payment)
    check = world.check(shop["id"]).json()
    assert check["can_delete"] is False and check["can_erase"] is False
    assert any("open" in b.lower() for b in check["blockers"]), check
    for mode in ("archive", "erase"):
        r = world.delete(shop["id"], shop["name"], mode=mode)
        assert r.status_code == 409 and "open" in r.json()["detail"].lower(), r.text
    assert all(exists(files)), "customer files must be untouched when the delete is refused"
    assert world.shop_row(shop["id"]).archived_at is None and world.shop_row(shop["id"]).is_active


def test_finished_unpaid_leftovers_do_not_block(world):
    """An abandoned upload or an unpaid failed order is nobody's money and nobody is waiting for it."""
    shop = world.shop()
    for status in ("uploaded", "awaiting_payment", "failed", "cancelled", "collected"):
        world.order(shop["id"], status=status, payment_status="unpaid")
    assert world.check(shop["id"]).json()["can_delete"] is True


def test_unpaid_commission_blocks_the_delete_and_says_how_much(world):
    shop = world.shop()
    job, files = world.order(shop["id"], status="collected", payment_status="paid")
    world.ledger(shop["id"], job, status="pending", amount=12.5)
    check = world.check(shop["id"]).json()
    assert check["can_delete"] is False and any("12.50" in b for b in check["blockers"]), check
    assert world.delete(shop["id"], shop["name"]).status_code == 409
    assert all(exists(files))
    # once the admin has settled it, the shop can go
    assert world.admin.post(f"/api/admin/shops/{shop['id']}/settle-commission").status_code == 200
    assert world.check(shop["id"]).json()["can_delete"] is True


# ---------------------------------------------------------------------------------------------------------------------
# archive
# ---------------------------------------------------------------------------------------------------------------------

def test_archive_stops_everything_that_used_the_shop_and_removes_customer_data_but_keeps_the_accounts(world):
    shop = world.shop(name="Alpha Prints", slug="alpha-prints", owner_email="owner@alpha.in")
    world.set_pc_key(shop["id"], "k" * 64)
    world.admin.patch(f"/api/admin/shops/{shop['id']}", json={"delivery_allowed": True})
    job, files = world.order(shop["id"], status="collected", payment_status="paid", amount=24.0, phone="9876543210", name="Ravi")
    world.ledger(shop["id"], job, status="settled", amount=1.2)
    with world.Session() as db:
        db.add(Settlement(shop_id=shop["id"], period_start=datetime.utcnow(), period_end=datetime.utcnow(), total_commission=1.2, status="paid"))
        db.commit()

    # before: everything works (so the "after" below proves something)
    login = world.owner_token(shop)
    assert login.status_code == 200
    owner_auth = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert world.public.get("/s/alpha-prints/config").status_code == 200
    assert world.public.get("/api/shop/alpha-prints/qr.png").status_code == 200
    assert world.public.get("/api/dashboard/queue", headers=owner_auth).status_code == 200
    assert world.public.get("/api/jobs", headers={"X-API-Key": "k" * 64}).status_code == 200
    assert all(exists(files))

    check = world.check(shop["id"]).json()
    assert check["can_delete"] is True and check["can_erase"] is False and check["erase_blockers"], check

    r = world.delete(shop["id"], "Alpha Prints")
    assert r.status_code == 200 and r.json()["mode"] == "archive" and r.json()["files_removed"] == len(files), r.text

    # after: gone from the admin list, link, QR, owner login, old login token and shop PC
    assert shop["id"] not in [s["id"] for s in world.admin.get("/api/admin/shops").json()]
    assert world.public.get("/s/alpha-prints/config").status_code == 404
    assert world.public.get("/api/shop/alpha-prints/qr.png").status_code == 404
    assert world.owner_token(shop).status_code == 401
    assert world.public.get("/api/dashboard/queue", headers=owner_auth).status_code == 401
    assert world.public.get("/api/jobs", headers={"X-API-Key": "k" * 64}).status_code == 401
    assert world.public.post("/api/jobs/pair", json={"code": shop["pairing_code"]}).status_code in (400, 401, 403, 404, 422)

    row = world.shop_row(shop["id"])
    assert row.archived_at is not None and row.is_active is False and row.open is False
    assert row.delivery_on is False and row.delivery_allowed is False
    assert row.api_key_hash is None and row.webhook_secret_hash is None and row.pairing_code_hash is None
    assert row.name == "Alpha Prints" and row.owner_email == "owner@alpha.in", "the record of who the shop was is kept"

    # customer files and personal details are gone; the accounts are not
    assert not any(exists(files))
    with world.Session() as db:
        j = db.get(Job, job)
        assert (j.status, j.total_price, j.payment_status, j.token) == ("collected", 24.0, "paid", j.token)
        assert (j.customer_name, j.customer_phone) != ("Ravi", "9876543210")
        assert not j.notes and not j.push_subscription and not j.delivery_room and not j.delivery_code
        assert all("resume" not in (f.original_filename or "") and not f.stored_path and not f.pdf_path and not f.thumbnail_path
                   for f in db.query(JobFile).filter(JobFile.job_id == job))
        assert db.query(CommissionLedger).filter(CommissionLedger.shop_id == shop["id"]).count() == 1
        assert db.query(Settlement).filter(Settlement.shop_id == shop["id"]).count() == 1
        audit = db.query(AuditLog).filter(AuditLog.action == "shop_archived").one()
        assert json.loads(audit.detail)["slug"] == "alpha-prints" and audit.shop_id == shop["id"]

    # the commission table still shows what was earned, marked as archived
    entry = [s for s in world.admin.get("/api/admin/commission").json()["per_shop"] if s["shop_id"] == shop["id"]]
    assert entry and entry[0]["archived"] is True and entry[0]["settled"] == 1.2


def test_after_archiving_the_same_name_address_and_owner_email_can_be_used_again(world):
    shop = world.shop(name="Alpha Prints", slug="alpha-prints", owner_email="owner@alpha.in")
    assert world.delete(shop["id"], "Alpha Prints").status_code == 200
    again = world.shop(name="Alpha Prints", slug="alpha-prints", owner_email="owner@alpha.in")
    assert again["slug"] == "alpha-prints" and again["id"] != shop["id"]
    assert world.owner_token(again).status_code == 200
    # a new owner signing up by themselves with the old email is not turned away either
    world.admin.put("/api/admin/platform", json={"upi_id": "varna@okbank"})
    r = world.public.post("/api/join/signup", json={
        "shop_name": "Beta Prints", "owner_name": "Sai", "email": "old.owner@beta.in", "phone": "9876500099",
        "password": "Strong-pass-77", "utr": "123456789012", "accepted_terms": True,
    })
    assert r.status_code == 200, r.text
    second = world.shop(name="Gamma Prints", owner_email="gone@gamma.in")
    assert world.delete(second["id"], "Gamma Prints").status_code == 200
    r = world.public.post("/api/join/signup", json={
        "shop_name": "Gamma Two", "owner_name": "Sai", "email": "gone@gamma.in", "phone": "9876500098",
        "password": "Strong-pass-77", "utr": "123456789013", "accepted_terms": True,
    })
    assert r.status_code == 200, f"an archived shop's owner email must be free again: {r.text}"


def test_archive_leaves_other_shops_completely_alone(world):
    a, b = world.shop(name="Alpha Prints"), world.shop(name="Bravo Prints")
    _ja, a_files = world.order(a["id"], status="collected")
    jb, b_files = world.order(b["id"], status="collected")
    world.set_pc_key(b["id"], "b" * 64)
    before = world.count_where_shop(b["id"])
    assert world.delete(a["id"], "Alpha Prints").status_code == 200
    assert world.count_where_shop(b["id"]) == before
    assert all(exists(b_files)) and not any(exists(a_files))
    assert world.public.get("/api/jobs", headers={"X-API-Key": "b" * 64}).status_code == 200
    assert world.owner_token(b).status_code == 200
    with world.Session() as db:
        assert db.get(Job, jb).customer_phone == "9876543210"


# ---------------------------------------------------------------------------------------------------------------------
# erase
# ---------------------------------------------------------------------------------------------------------------------

def test_erase_removes_every_row_and_file_of_the_shop_and_nothing_of_another(world):
    a, b = world.shop(name="Alpha Prints"), world.shop(name="Bravo Prints")
    a_files, b_files = world.fill_everything(a["id"]), world.fill_everything(b["id"])
    before_b = world.count_where_shop(b["id"])
    covered = {"users", "delivery_places", "paper_options", "binding_options", "pricing_rules", "jobs", "job_files",
               "shop_token_counters", "agent_heartbeats", "shop_printers", "audit_log"}
    assert covered <= set(before_b), f"the test must fill every kind of row, it only filled {before_b}"
    assert world.check(a["id"]).json()["can_erase"] is True

    r = world.delete(a["id"], "Alpha Prints", mode="erase")
    assert r.status_code == 200 and r.json()["mode"] == "erase", r.text

    assert world.count_where_shop(a["id"]) == {}, "every table must be empty of this shop"
    with world.Session() as db:
        assert db.get(Shop, a["id"]) is None
        assert db.query(User).filter(User.email == a["owner_email"]).count() == 0
        assert db.query(UploadUsage).filter(UploadUsage.scope == "shop", UploadUsage.key == str(a["id"])).count() == 0
        note = db.query(AuditLog).filter(AuditLog.action == "shop_erased").one()
        assert note.shop_id is None and json.loads(note.detail)["name"] == "Alpha Prints"
    assert not any(exists(a_files))
    assert world.count_where_shop(b["id"]) == before_b and all(exists(b_files))
    assert world.public.get(f"/s/{a['slug']}/config").status_code == 404
    again = world.shop(name="Alpha Prints", slug=a["slug"], owner_email=a["owner_email"])
    assert again["slug"] == a["slug"]


@pytest.mark.parametrize("reason", ["ledger", "settlement", "paid_order", "setup_fee"])
def test_a_shop_with_money_records_can_only_be_archived(world, reason):
    shop = world.shop(name="Alpha Prints", **({"onboarding_fee": 2000, "onboarding_paid": True} if reason == "setup_fee" else {}))
    job, files = world.order(shop["id"], status="collected", payment_status="paid" if reason == "paid_order" else "unpaid")
    if reason == "ledger":
        world.ledger(shop["id"], job, status="settled")
    if reason == "settlement":
        with world.Session() as db:
            db.add(Settlement(shop_id=shop["id"], period_start=datetime.utcnow(), period_end=datetime.utcnow(), total_commission=3, status="paid"))
            db.commit()
    check = world.check(shop["id"]).json()
    assert check["can_delete"] is True and check["can_erase"] is False and check["erase_blockers"], check
    r = world.delete(shop["id"], "Alpha Prints", mode="erase")
    assert r.status_code == 409 and "archive" in r.json()["detail"].lower(), r.text
    assert world.shop_row(shop["id"]) is not None and all(exists(files)), "a refused erase must delete nothing"
    assert world.delete(shop["id"], "Alpha Prints", mode="archive").status_code == 200


def test_a_failed_database_change_deletes_no_file(world, monkeypatch):
    """Files are removed only after the database change is saved: a crash in between must not leave orders pointing at nothing."""
    shop = world.shop(name="Alpha Prints")
    _job, files = world.order(shop["id"], status="collected")
    from app.routers import admin as admin_router
    from sqlalchemy.orm import Session

    def boom(self, *a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(Session, "commit", boom)
    from fastapi.testclient import TestClient
    quiet = TestClient(world.app, raise_server_exceptions=False)
    quiet.cookies.update(world.admin.cookies)
    r = quiet.post(f"/api/admin/shops/{shop['id']}/delete", json={"confirm_name": "Alpha Prints", "mode": "archive"}, headers=CSRF)
    assert r.status_code == 500
    monkeypatch.undo()
    assert all(exists(files))
    assert world.shop_row(shop["id"]).archived_at is None


# ---------------------------------------------------------------------------------------------------------------------
# the database change
# ---------------------------------------------------------------------------------------------------------------------

def _alembic(db_path, *args):
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db_path.as_posix()}")
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=str(BACKEND), env=env, capture_output=True, text=True)
    assert r.returncode == 0, f"alembic {' '.join(args)} failed:\n{r.stdout}\n{r.stderr}"
    return r.stdout


def test_the_migration_adds_archived_at_keeps_every_shop_and_can_be_undone():
    db = Path(tempfile.mkdtemp()) / "m.db"
    _alembic(db, "upgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO shops (id, name, slug, owner_email, commission_pct, is_active, open, created_at, signup_status) "
                 "VALUES (1, 'Old Shop', 'old-shop', 'o@x.in', 5.0, 1, 1, '2026-12-01 10:00:00', 'active')")
    conn.commit()
    conn.close()
    _alembic(db, "upgrade", "head")
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(shops)")}
    assert "archived_at" in cols
    assert conn.execute("SELECT name, archived_at FROM shops WHERE id = 1").fetchone() == ("Old Shop", None)
    conn.close()
    _alembic(db, "downgrade", PREVIOUS_HEAD)
    conn = sqlite3.connect(db)
    assert "archived_at" not in {r[1] for r in conn.execute("PRAGMA table_info(shops)")}
    assert conn.execute("SELECT name FROM shops WHERE id = 1").fetchone() == ("Old Shop",)
    conn.close()
    assert _alembic(db, "heads").count("(head)") == 1, "there must be exactly one migration head"


# ---------------------------------------------------------------------------------------------------------------------
# the admin page
# ---------------------------------------------------------------------------------------------------------------------

def test_the_admin_page_has_a_delete_button_that_checks_first_and_asks_for_the_name():
    js = (FRONT / "admin.js").read_text(encoding="utf-8")
    for needle in (
        'data-action="delete-shop"', 'data-action="delete-go"', 'data-action="delete-cancel"',
        "/delete-check", "/delete`", "confirm_name", "can_erase", "blockers", "erase_blockers",
        "(archived)",
    ):
        assert needle in js, needle
    # the red button stays off until the name is typed (the server checks it again)
    assert "disabled" in js and "toLowerCase()" in js
