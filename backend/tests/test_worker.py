"""
T3: the conversion worker.

Uploads are converted to PDF by a separate worker process. Three promises matter to a shop owner:
  1. a file is converted by ONE worker, never two (two would print or price it twice, or fight over the same files);
  2. a file that crashes the converter is retried once and then marked as failed, so one bad document never blocks the rest;
  3. whatever goes wrong around it (a failed clean-up, a database hiccup, a bad file) the worker keeps converting.
"""
import os
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_printq_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

import worker
from app.config import settings
from app.models import JobFile, Shop
from tests.dbfixture import KINDS, make_engine


@pytest.fixture(params=KINDS)
def db(request, tmp_path, monkeypatch):
    engine, cleanup = make_engine(request.param, tmp_path)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(worker, "SessionLocal", Session)
    s = Session()
    shop = Shop(name="W", slug="w-shop", owner_email="w@x.local", api_key="k" * 64, is_active=True)
    s.add(shop)
    s.commit()
    s.shop_id, s.Session = shop.id, Session
    yield s
    s.close()
    cleanup()


def _file(db, status="pending", attempts=0, started_ago=None, created_ago=0, name="d.pdf"):
    """A JobFile in `status`; started_ago / created_ago are seconds."""
    now = datetime.utcnow()
    jf = JobFile(
        shop_id=db.shop_id, original_filename=name, stored_path=f"{name}", upload_status=status, processing_attempts=attempts,
        processing_started_at=None if started_ago is None else now - timedelta(seconds=started_ago), created_at=now - timedelta(seconds=created_ago),
    )
    db.add(jf)
    db.commit()
    return jf.id


def _row(db, file_id):
    db.expire_all()
    return db.query(JobFile).filter(JobFile.id == file_id).one()


# --- claiming: one file, one worker ------------------------------------------------------------------------------------

def test_files_are_handed_out_oldest_first_and_each_only_once(db):
    ids = [_file(db, name=f"{i}.pdf") for i in range(3)]
    assert [worker.claim_next_pending_job_file_id() for _ in range(3)] == ids
    assert worker.claim_next_pending_job_file_id() is None


def test_only_pending_files_are_claimed(db):
    for status in ("ready", "error", "processing", "uploaded"):
        _file(db, status=status)
    assert worker.claim_next_pending_job_file_id() is None
    wanted = _file(db, status="pending")
    assert worker.claim_next_pending_job_file_id() == wanted


def test_a_claim_marks_the_file_as_being_worked_on_and_counts_the_attempt(db):
    fid = _file(db)
    before = datetime.utcnow() - timedelta(seconds=5)
    assert worker.claim_next_pending_job_file_id() == fid
    row = _row(db, fid)
    assert row.upload_status == "processing" and row.processing_attempts == 1
    assert row.processing_started_at is not None and row.processing_started_at >= before


@pytest.mark.parametrize("workers", [8])
def test_workers_racing_for_the_same_files_never_get_the_same_one(db, workers):
    """Several worker processes poll at once. Every file must go to exactly one of them (SKIP LOCKED on PostgreSQL)."""
    ids = {_file(db, name=f"{i}.pdf") for i in range(5)}
    got, errors, start = [], [], threading.Barrier(workers)
    lock = threading.Lock()

    def poll():
        try:
            start.wait()
            for _ in range(6):                      # each worker keeps asking until it gets nothing, like the real loop
                fid = worker.claim_next_pending_job_file_id()
                if fid is not None:
                    with lock:
                        got.append(fid)
        except Exception as exc:                   # a thread must never die silently
            with lock:
                errors.append(repr(exc))

    threads = [threading.Thread(target=poll) for _ in range(workers)]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    assert not errors, errors
    assert len(got) == len(set(got)), f"a file was handed to two workers: {sorted(got)}"
    # SQLite may answer "nothing" to a worker that lost a race even though files remain (it asks again a second later), so
    # drain what is left in this thread: between them, every file is claimed exactly once and none is lost.
    while (fid := worker.claim_next_pending_job_file_id()) is not None:
        got.append(fid)
    assert sorted(got) == sorted(ids)
    assert all(_row(db, i).processing_attempts == 1 for i in ids)


# --- stuck files: retry once, then give up -------------------------------------------------------------------------------

def test_a_file_that_is_still_being_converted_is_left_alone(db):
    fid = _file(db, status="processing", attempts=1, started_ago=20)
    assert worker.reclaim_stale_processing_files(stale_seconds=300) == {"requeued": 0, "failed": 0}
    assert _row(db, fid).upload_status == "processing"


def test_a_stuck_file_gets_a_second_try_and_then_is_marked_failed(db):
    first = _file(db, status="processing", attempts=1, started_ago=600)
    second = _file(db, status="processing", attempts=2, started_ago=600)
    assert worker.reclaim_stale_processing_files(stale_seconds=300, max_attempts=2) == {"requeued": 1, "failed": 1}
    one, two = _row(db, first), _row(db, second)
    assert (one.upload_status, one.processing_started_at) == ("pending", None)
    assert two.upload_status == "error" and "2 attempts" in two.error_message


def test_a_file_with_no_start_time_is_judged_by_its_age(db):
    old = _file(db, status="processing", attempts=1, started_ago=None, created_ago=900)
    young = _file(db, status="processing", attempts=1, started_ago=None, created_ago=30)
    assert worker.reclaim_stale_processing_files(stale_seconds=300) == {"requeued": 1, "failed": 0}
    assert _row(db, old).upload_status == "pending" and _row(db, young).upload_status == "processing"


def test_files_that_are_not_being_converted_are_never_touched_however_old(db):
    ids = {s: _file(db, status=s, attempts=5, started_ago=99999, created_ago=99999) for s in ("pending", "ready", "error", "uploaded")}
    assert worker.reclaim_stale_processing_files() == {"requeued": 0, "failed": 0}
    assert {s: _row(db, i).upload_status for s, i in ids.items()} == {s: s for s in ids}


def test_a_document_that_keeps_crashing_the_converter_is_dropped_after_two_tries(db):
    """The whole life of a poison file: claimed, the converter dies, reclaimed, claimed again, dies again, marked failed."""
    fid = _file(db)
    for attempt in (1, 2):
        assert worker.claim_next_pending_job_file_id() == fid
        assert _row(db, fid).processing_attempts == attempt
        s = db.Session()
        s.query(JobFile).filter(JobFile.id == fid).update({"processing_started_at": datetime.utcnow() - timedelta(seconds=900)})
        s.commit()
        s.close()
        worker.reclaim_stale_processing_files(stale_seconds=300, max_attempts=2)
    final = _row(db, fid)
    assert final.upload_status == "error" and final.error_message
    assert worker.claim_next_pending_job_file_id() is None, "a failed file must never be handed out again"


# --- the loop ----------------------------------------------------------------------------------------------------------

class Loop:
    """Runs worker.run_worker() against stubs on a fake clock, so the schedule can be checked without waiting an hour."""

    def __init__(self, monkeypatch, tmp_path, claims, *, process=None, step=100.0, max_sleeps=40):
        self.clock, self.step, self.max_sleeps = 10_000.0, step, max_sleeps
        self.claims, self.processed = list(claims), []
        self.calls = {"finished": [], "old": [], "reap": []}
        self.process_impl = process
        monkeypatch.setattr(worker, "_STOP", False)
        monkeypatch.setattr(worker.signal, "signal", lambda *a, **k: None)        # never touch pytest's own Ctrl+C handling
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
        monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: self.clock, sleep=self._sleep))
        monkeypatch.setattr(worker, "cleanup_finished_files", lambda: self._record("finished"))
        monkeypatch.setattr(worker, "cleanup_old_files", lambda: self._record("old"))
        monkeypatch.setattr(worker, "reclaim_stale_processing_files", lambda *a, **k: self._record("reap"))
        monkeypatch.setattr(worker, "claim_next_pending_job_file_id", self._claim)
        monkeypatch.setattr(worker, "process_job_file", self._process)
        self.fail = {}

    def _record(self, name):
        self.calls[name].append(self.clock)
        if name in self.fail:
            raise self.fail[name]

    def _sleep(self, seconds):
        self.max_sleeps -= 1
        self.clock += self.step
        if self.max_sleeps <= 0:
            worker._STOP = True

    def _claim(self):
        item = self.claims.pop(0) if self.claims else None
        if isinstance(item, Exception):
            raise item
        return item

    def _process(self, file_id):
        self.processed.append(file_id)
        if self.process_impl:
            self.process_impl(file_id)

    def run(self):
        worker.run_worker()
        return self


def _gaps(times):
    return [b - a for a, b in zip(times, times[1:])]


def test_the_worker_converts_every_file_even_when_one_of_them_fails(monkeypatch, tmp_path):
    def process(file_id):
        if file_id == 12:
            raise RuntimeError("corrupt document")

    loop = Loop(monkeypatch, tmp_path, [11, 12, 13], process=process).run()
    assert loop.processed == [11, 12, 13]


def test_the_worker_keeps_going_after_an_error_while_asking_for_work(monkeypatch, tmp_path):
    loop = Loop(monkeypatch, tmp_path, [RuntimeError("database restarting"), 5]).run()
    assert loop.processed == [5]


def test_the_housekeeping_runs_on_its_schedule_and_not_on_every_turn(monkeypatch, tmp_path):
    loop = Loop(monkeypatch, tmp_path, []).run()
    start = 10_000.0
    assert all(calls[0] == start for calls in loop.calls.values()), "every sweep runs at start-up"
    assert min(_gaps(loop.calls["finished"])) >= 300 and len(loop.calls["finished"]) >= 10     # finished orders: every 5 minutes
    assert min(_gaps(loop.calls["reap"])) >= 30 and len(loop.calls["reap"]) >= 30              # stuck conversions: every 30 seconds
    assert min(_gaps(loop.calls["old"])) >= 3600 and len(loop.calls["old"]) == 2               # the 24-hour backstop: every hour


@pytest.mark.parametrize("failing", ["finished", "old", "reap"])
def test_a_failing_housekeeping_step_never_stops_the_conversions(monkeypatch, tmp_path, failing):
    """If a clean-up sweep keeps failing, uploads must STILL be converted. Otherwise customers' orders hang on 'processing' for ever."""
    loop = Loop(monkeypatch, tmp_path, [7, 8])
    loop.fail[failing] = RuntimeError("sweep is broken")
    loop.run()
    assert loop.processed == [7, 8], f"nothing was converted while the {failing} sweep was failing"
    interval = {"finished": 300, "old": 3600, "reap": 30}[failing]
    assert min(_gaps(loop.calls[failing]) or [interval]) >= interval, "a failing sweep must wait its normal interval, not run on every turn"


def test_a_stop_signal_finishes_the_file_in_hand_and_takes_no_more(monkeypatch, tmp_path):
    loop = Loop(monkeypatch, tmp_path, [1, 2, 3], process=lambda fid: worker._handle_signal(15, None)).run()
    assert loop.processed == [1] and loop.claims == [2, 3]


def test_an_idle_worker_backs_off_and_a_busy_one_does_not(monkeypatch, tmp_path):
    sleeps = []
    loop = Loop(monkeypatch, tmp_path, [1, 2, 3], max_sleeps=4)
    monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: loop.clock, sleep=lambda s: (sleeps.append(s), loop._sleep(s))))
    loop.run()
    assert loop.processed == [1, 2, 3]
    assert sleeps == [1.0, 1.5, 2.25, 3.38], "no sleep while there was work; then 1 s, growing to the 5 s ceiling"
