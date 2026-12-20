"""
Customer files are deleted when an order is finished (collected or cancelled), after a short undo period.
Orders that are not finished keep their files for AUTO_DELETE_HOURS (24 h) so the shop can retry.
"""
import os
import secrets
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_printq_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

from app import cleanup
from app.config import settings
from app.database import Base
from app.models import Job, JobFile, Shop


class _World:
    """A throw-away database and upload folder, with a helper that creates orders that have real files."""

    def __init__(self, Session, up_dir):
        self.Session = Session
        self.up = up_dir
        self.db = Session()
        self.count = 0
        self.shop = self._shop()

    def _shop(self, name="Shop"):
        shop = Shop(
            name=name, slug=f"s-{secrets.token_hex(3)}", owner_email=f"{secrets.token_hex(3)}@x.local",
            api_key=secrets.token_hex(32), is_active=True, commission_pct=5.0,
        )
        self.db.add(shop)
        self.db.commit()
        return shop

    def order(self, status, updated_minutes_ago=60, created_hours_ago=1.0, shop=None):
        """An order in `status` whose last change was `updated_minutes_ago`, with 4 real files on disk."""
        self.count += 1
        shop = shop or self.shop
        now = datetime.utcnow()
        job = Job(
            shop_id=shop.id, token=f"A-{self.count:03d}", customer_name="Ravi", customer_phone="9876543210",
            status=status, created_at=now - timedelta(hours=created_hours_ago),
            updated_at=now - timedelta(minutes=updated_minutes_ago),
        )
        self.db.add(job)
        self.db.flush()
        names = {
            "stored": f"j{self.count}.docx", "pdf": f"j{self.count}.pdf",
            "thumb": f"j{self.count}.png", "nup": f"j{self.count}.pdf_nup2.pdf",
        }
        for n in names.values():
            (self.up / n).write_bytes(b"customer document")
        self.db.add(JobFile(
            job_id=job.id, shop_id=shop.id, original_filename="doc.docx", stored_path=names["stored"],
            pdf_path=names["pdf"], thumbnail_path=names["thumb"], upload_status="ready",
        ))
        self.db.commit()
        return job, [self.up / n for n in names.values()]

    def file_row(self, job):
        self.db.expire_all()
        return self.db.query(JobFile).filter(JobFile.job_id == job.id).one()

    def job_row(self, job):
        self.db.expire_all()
        return self.db.query(Job).filter(Job.id == job.id).one()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'cleanup.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    up = tmp_path / "uploads"
    up.mkdir()
    monkeypatch.setattr(cleanup, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(up))
    monkeypatch.setattr(settings, "FINISHED_DELETE_MINUTES", 10)
    w = _World(sessionmaker(bind=engine), up)
    yield w
    w.db.close()
    engine.dispose()


def test_a_collected_order_loses_its_files_after_the_undo_period(world):
    job, paths = world.order("collected", updated_minutes_ago=11)
    deleted = cleanup.cleanup_finished_files()
    assert deleted == 4
    assert not any(p.exists() for p in paths)
    row = world.file_row(job)
    assert row.stored_path == "" and row.pdf_path is None and row.thumbnail_path is None
    assert world.job_row(job).status == "collected"   # the order itself stays for reports and commission


def test_a_cancelled_order_loses_its_files_too(world):
    job, paths = world.order("cancelled", updated_minutes_ago=11)
    cleanup.cleanup_finished_files()
    assert not any(p.exists() for p in paths)


def test_the_undo_period_keeps_a_just_collected_order_safe_from_a_wrong_tap(world):
    job, paths = world.order("collected", updated_minutes_ago=2)
    assert cleanup.cleanup_finished_files() == 0
    assert all(p.exists() for p in paths)


def test_zero_minutes_means_delete_right_away(world, monkeypatch):
    monkeypatch.setattr(settings, "FINISHED_DELETE_MINUTES", 0)
    job, paths = world.order("collected", updated_minutes_ago=0)
    cleanup.cleanup_finished_files()
    assert not any(p.exists() for p in paths)


@pytest.mark.parametrize("status", ["uploaded", "awaiting_payment", "queued", "printing", "printed", "ready", "failed"])
def test_orders_that_are_not_finished_keep_their_files_for_a_retry(world, status):
    job, paths = world.order(status, updated_minutes_ago=600, created_hours_ago=10)
    assert cleanup.cleanup_finished_files() == 0
    assert all(p.exists() for p in paths)


def test_only_finished_orders_are_touched_and_other_shops_keep_their_own_files(world):
    other = world._shop("Other shop")
    finished, finished_paths = world.order("collected", updated_minutes_ago=30)
    waiting, waiting_paths = world.order("ready", updated_minutes_ago=30)
    theirs, their_paths = world.order("queued", updated_minutes_ago=30, shop=other)
    cleanup.cleanup_finished_files()
    assert not any(p.exists() for p in finished_paths)
    assert all(p.exists() for p in waiting_paths)
    assert all(p.exists() for p in their_paths)


def test_running_the_sweep_twice_is_harmless(world):
    world.order("collected", updated_minutes_ago=30)
    assert cleanup.cleanup_finished_files() == 4
    assert cleanup.cleanup_finished_files() == 0


def test_the_24_hour_backstop_still_clears_orders_that_never_finished(world):
    old, old_paths = world.order("failed", updated_minutes_ago=60 * 26, created_hours_ago=26)
    recent, recent_paths = world.order("failed", updated_minutes_ago=60 * 2, created_hours_ago=2)
    cleanup.cleanup_old_files()
    assert not any(p.exists() for p in old_paths)
    assert all(p.exists() for p in recent_paths)


def test_files_deleted_tells_a_deleted_order_from_one_still_converting(world):
    job, _ = world.order("collected", updated_minutes_ago=30)
    assert cleanup.files_deleted(world.db, job.id) is False
    cleanup.cleanup_finished_files()
    world.db.expire_all()
    assert cleanup.files_deleted(world.db, job.id) is True
    # a file that has not been converted yet still has its stored upload, so it is not "deleted"
    converting, _ = world.order("queued")
    jf = world.file_row(converting)
    jf.pdf_path = None
    jf.thumbnail_path = None
    world.db.commit()
    assert cleanup.files_deleted(world.db, converting.id) is False
    # an order with no files at all is not "deleted" either
    bare = Job(shop_id=world.shop.id, token="Z-001", customer_name="X", customer_phone="9876543210", status="queued")
    world.db.add(bare)
    world.db.commit()
    assert cleanup.files_deleted(world.db, bare.id) is False


def test_the_worker_and_the_api_scheduler_both_run_the_finished_order_sweep():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    assert "cleanup_finished_files" in (root / "worker.py").read_text(encoding="utf-8")
    assert "cleanup_finished_files" in (root / "app" / "main.py").read_text(encoding="utf-8")
