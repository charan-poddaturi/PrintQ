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


# ===========================================================================
# T3: the 24-hour backstop and the odd cases. A sweep that deletes too much loses an order; one that deletes too little
# keeps a customer's document for good. So: only the right rows, no crash on bad data, and a failed delete is not forgotten.
# ===========================================================================

def _orphan(world, hours_old, shop=None):
    """An uploaded file nobody turned into an order (the customer left the page), with real files on disk."""
    world.count += 1
    shop = shop or world.shop
    names = [f"o{world.count}.pdf", f"o{world.count}_conv.pdf", f"o{world.count}_conv.pdf_thumb.png"]
    for n in names:
        (world.up / n).write_bytes(b"customer document")
    world.db.add(JobFile(
        job_id=None, shop_id=shop.id, original_filename="lost.pdf", stored_path=names[0], pdf_path=names[1],
        thumbnail_path=names[2], upload_status="ready", created_at=datetime.utcnow() - timedelta(hours=hours_old),
    ))
    world.db.commit()
    return [world.up / n for n in names]


def _alive(paths):
    return [p.exists() for p in paths]


def test_the_backstop_deletes_the_files_of_every_old_order_and_only_old_ones(world):
    other = world._shop("Other shop")
    old = {s: world.order(s, created_hours_ago=30) for s in ("queued", "printing", "printed", "ready", "failed", "collected")}
    young = {s: world.order(s, created_hours_ago=20) for s in ("queued", "printing", "failed", "uploaded")}
    other_old, other_young = world.order("queued", created_hours_ago=30, shop=other), world.order("queued", created_hours_ago=2, shop=other)

    cleanup.cleanup_old_files()

    for status, (job, paths) in old.items():
        assert not any(_alive(paths)), f"an old {status} order should have lost its files"
        assert world.file_row(job).stored_path == "" and world.job_row(job).status == status      # the order itself stays
    for status, (job, paths) in young.items():
        assert all(_alive(paths)), f"a {status} order younger than 24 hours must keep its files"
        assert world.file_row(job).stored_path
    assert not any(_alive(other_old[1])) and all(_alive(other_young[1]))                          # the sweep covers every shop, by age only


def test_the_backstop_clears_uploads_that_never_became_an_order_but_only_old_ones(world):
    old, young = _orphan(world, hours_old=26), _orphan(world, hours_old=3)
    cleanup.cleanup_old_files()
    assert not any(_alive(old)) and all(_alive(young))
    world.db.expire_all()
    assert world.db.query(JobFile).filter(JobFile.job_id.is_(None)).count() == 2      # the rows stay, only the files go


def test_the_print_copies_beside_a_pdf_go_with_it_and_a_neighbours_do_not(world):
    gone, gone_paths = world.order("queued", created_hours_ago=30)
    keep, keep_paths = world.order("queued", created_hours_ago=1)
    extras_gone = [world.up / "j1.pdf_nup4.pdf", world.up / "j1.pdf_print_ab12.pdf", world.up / "j1.pdf_print_ab12.pdf.tmp"]
    extras_keep = [world.up / "j2.pdf_nup4.pdf", world.up / "j2.pdf_print_ab12.pdf"]
    for p in extras_gone + extras_keep:
        p.write_bytes(b"x")
    cleanup.cleanup_old_files()
    assert not any(_alive(gone_paths + extras_gone))
    assert all(_alive(keep_paths + extras_keep))


def test_old_duplicate_request_records_go_and_recent_ones_stay(world):
    from app.models import IdempotencyKey
    now = datetime.utcnow()
    for key, hours in (("old", 30), ("recent", 2)):
        world.db.add(IdempotencyKey(scope="create_job:1", key=key, request_hash="h", status_code=200, response_json="{}", created_at=now - timedelta(hours=hours)))
    world.db.commit()
    cleanup.cleanup_old_files()
    world.db.expire_all()
    assert [k.key for k in world.db.query(IdempotencyKey).all()] == ["recent"]


def test_a_file_that_is_already_gone_from_the_disk_does_not_stop_either_sweep(world):
    finished, f_paths = world.order("collected", updated_minutes_ago=30)
    ancient, a_paths = world.order("queued", created_hours_ago=30)
    f_paths[0].unlink()
    a_paths[1].unlink()
    assert cleanup.cleanup_finished_files() == 3          # the other three of the four files
    cleanup.cleanup_old_files()
    for job, paths in ((finished, f_paths), (ancient, a_paths)):
        assert not any(_alive(paths))
        row = world.file_row(job)
        assert (row.stored_path, row.pdf_path, row.thumbnail_path) == ("", None, None)


@pytest.mark.parametrize("sweep", ["finished", "backstop"])
def test_a_file_that_could_not_be_deleted_is_not_forgotten(world, monkeypatch, sweep):
    """If the disk refuses (locked, read-only), the order must still point at the file so the NEXT sweep tries again.
    Forgetting it would leave the customer's document on the server for ever while everything claims it is gone."""
    if sweep == "finished":
        job, paths = world.order("collected", updated_minutes_ago=30)
        run = cleanup.cleanup_finished_files
    else:
        job, paths = world.order("queued", created_hours_ago=30)
        run = cleanup.cleanup_old_files
    stuck = paths[0]
    real_remove, disk = os.remove, {"locked": True}

    def refuse(path, *a, **k):
        if disk["locked"] and str(path) == str(stuck):
            raise PermissionError("locked by another program")
        return real_remove(path, *a, **k)

    monkeypatch.setattr(cleanup.os, "remove", refuse)
    run()
    assert stuck.exists() and not any(_alive(paths[1:]))                   # everything else went
    row = world.file_row(job)
    assert row.stored_path == stuck.name, "the sweep forgot a file it could not delete"
    assert not cleanup.files_deleted(world.db, job.id), "an order with a file still on disk is not 'files deleted'"
    disk["locked"] = False                                                 # the disk lets go again
    run()
    assert not stuck.exists()
    assert world.file_row(job).stored_path == "" and cleanup.files_deleted(world.db, job.id)


def test_a_big_backlog_of_finished_orders_is_cleared_over_successive_sweeps(world):
    """500 orders per sweep (so one sweep never runs long); the rest follow on the next one. Nothing is skipped for good."""
    now = datetime.utcnow()
    jobs = [Job(shop_id=world.shop.id, token=f"B-{i:04d}", customer_name="Ravi", customer_phone="9876543210", status="collected",
                created_at=now - timedelta(hours=1), updated_at=now - timedelta(minutes=30)) for i in range(520)]
    world.db.add_all(jobs)
    world.db.flush()
    world.db.add_all(JobFile(job_id=j.id, shop_id=world.shop.id, original_filename="d.pdf", stored_path=f"gone-{j.id}.pdf", upload_status="ready") for j in jobs)
    world.db.commit()

    def pending():
        world.db.expire_all()
        return world.db.query(JobFile).filter(JobFile.stored_path != "").count()

    cleanup.cleanup_finished_files()
    assert pending() == 20
    cleanup.cleanup_finished_files()
    assert pending() == 0


def test_a_failing_sweep_logs_and_leaves_the_orders_alone(world, monkeypatch, caplog):
    finished, _ = world.order("collected", updated_minutes_ago=30)
    ancient, _ = world.order("queued", created_hours_ago=30)

    def boom(jf):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(cleanup, "_delete_job_file_artifacts", boom)
    assert cleanup.cleanup_finished_files() == 0                          # never raises into the worker loop
    cleanup.cleanup_old_files()
    assert "Finished-order cleanup error" in caplog.text and "Cleanup error" in caplog.text
    assert world.job_row(finished).status == "collected" and world.job_row(ancient).status == "queued"


def test_an_upload_folder_that_cannot_be_read_does_not_stop_the_abandoned_upload_sweep(world, monkeypatch):
    root = world.up / "_chunks"
    for name in ("old-a", "bad", "old-b", "live"):
        (root / name).mkdir(parents=True)
        (root / name / "part_000000").write_bytes(b"x")
    long_ago = datetime.utcnow().timestamp() - (settings.ABANDONED_UPLOAD_HOURS + 5) * 3600
    for name in ("old-a", "bad", "old-b"):
        for p in (root / name / "part_000000", root / name):
            os.utime(p, (long_ago, long_ago))
    real_scandir = os.scandir

    def scandir(path):
        if str(path).endswith("bad"):
            raise PermissionError("cannot read this folder")
        return real_scandir(path)

    monkeypatch.setattr(cleanup.os, "scandir", scandir)
    assert cleanup.cleanup_abandoned_uploads() == 2
    assert not (root / "old-a").exists() and not (root / "old-b").exists()
    assert (root / "bad").exists() and (root / "live").exists()          # unreadable: left for next time; still being written: left alone
