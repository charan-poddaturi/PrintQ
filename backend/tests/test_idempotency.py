"""
T3: the duplicate-request protection (Idempotency-Key).

A phone on a weak connection sends "place my order" again when it hears nothing back. With the same key that must give the SAME
answer and never a second order; with the same key but a different request it must be refused; and two requests arriving at
the same moment must produce exactly one result. (The live-server tests in test_api.py prove this through the real routes;
these pin the rules of the helper itself, including the rare branches: a request still in progress, a claim that was rolled
back, a locked database.)
"""
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_printq_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

from app import idempotency as idem
from app.models import IdempotencyKey
from tests.dbfixture import KINDS, make_engine


@pytest.fixture(params=KINDS)
def Session(request, tmp_path):
    engine, cleanup = make_engine(request.param, tmp_path)
    yield sessionmaker(bind=engine)
    cleanup()


def _rows(Session) -> int:
    db = Session()
    try:
        return db.query(func.count(IdempotencyKey.id)).scalar()
    finally:
        db.close()


def _claim_and_finish(Session, scope="create_job:1", key="k1", payload=None, status=200, response=None):
    """What a route does: claim, do the work, record the answer, commit once."""
    db = Session()
    try:
        claim = idem.claim_idempotent(db, scope, key, idem.canonical_request_hash(payload or {"a": 1}))
        assert claim.replay is None and claim.entry is not None
        idem.finish_idempotent(claim, status, response or {"job_id": 7, "token": "A-007"})
        db.commit()
    finally:
        db.close()


def _req(value):
    return SimpleNamespace(headers={"idempotency-key": value} if value is not None else {})


# --- reading the key and fingerprinting the request ------------------------------------------------------------------

def test_the_key_comes_from_the_header_trimmed_and_capped():
    assert idem.extract_idempotency_key(None) is None
    assert idem.extract_idempotency_key(_req(None)) is None
    assert idem.extract_idempotency_key(_req("")) is None
    assert idem.extract_idempotency_key(_req("   ")) is None
    assert idem.extract_idempotency_key(_req("  abc-123  ")) == "abc-123"
    assert idem.extract_idempotency_key(_req("x" * 500)) == "x" * 128


def test_the_request_fingerprint_ignores_key_order_but_not_content():
    a = idem.canonical_request_hash({"token": "A-001", "phone": "9876543210", "files": [{"id": 1, "copies": 2}]})
    b = idem.canonical_request_hash({"files": [{"copies": 2, "id": 1}], "phone": "9876543210", "token": "A-001"})
    assert a == b
    assert a != idem.canonical_request_hash({"token": "A-001", "phone": "9876543210", "files": [{"id": 1, "copies": 3}]})
    assert a != idem.canonical_request_hash({"token": "A-002", "phone": "9876543210", "files": [{"id": 1, "copies": 2}]})
    # a date or other non-JSON value in the payload must not crash the request
    from datetime import datetime
    assert len(idem.canonical_request_hash({"when": datetime(2026, 1, 1)})) == 64


# --- the normal cycle ------------------------------------------------------------------------------------------------

def test_a_retry_with_the_same_key_gets_the_same_answer_and_nothing_new_is_stored(Session):
    _claim_and_finish(Session, status=200, response={"job_id": 7, "token": "A-007", "total_price": 12.5})
    assert _rows(Session) == 1
    db = Session()
    try:
        again = idem.claim_idempotent(db, "create_job:1", "k1", idem.canonical_request_hash({"a": 1}))
        assert again.entry is None and again.replay is not None, "the second request must NOT do the work again"
        assert again.replay.status_code == 200
        assert json.loads(again.replay.body) == {"job_id": 7, "token": "A-007", "total_price": 12.5}
        assert again.replay.headers["Idempotency-Replayed"] == "true"
    finally:
        db.close()
    assert _rows(Session) == 1


def test_an_error_answer_is_replayed_too(Session):
    _claim_and_finish(Session, status=422, response={"detail": "Invalid status"})
    db = Session()
    try:
        again = idem.claim_idempotent(db, "create_job:1", "k1", idem.canonical_request_hash({"a": 1}))
        assert again.replay.status_code == 422 and json.loads(again.replay.body) == {"detail": "Invalid status"}
    finally:
        db.close()


def test_the_same_key_with_a_different_request_is_refused_not_replayed(Session):
    _claim_and_finish(Session, payload={"copies": 1})
    db = Session()
    try:
        with pytest.raises(HTTPException) as err:
            idem.claim_idempotent(db, "create_job:1", "k1", idem.canonical_request_hash({"copies": 50}))
        assert err.value.status_code == 409 and "different request" in err.value.detail
    finally:
        db.close()
    assert _rows(Session) == 1


def test_the_same_key_in_another_scope_or_another_shop_is_a_separate_request(Session):
    _claim_and_finish(Session, scope="create_job:1", key="same")
    _claim_and_finish(Session, scope="create_job:2", key="same", response={"job_id": 99})      # another shop
    _claim_and_finish(Session, scope="dash_pay:1:5", key="same", response={"ok": True})          # another kind of request
    assert _rows(Session) == 3
    db = Session()
    try:
        mine = idem.claim_idempotent(db, "create_job:2", "same", idem.canonical_request_hash({"a": 1}))
        assert json.loads(mine.replay.body) == {"job_id": 99}
    finally:
        db.close()


def test_without_a_key_nothing_is_claimed_or_stored(Session):
    db = Session()
    try:
        for key in (None, ""):
            claim = idem.claim_idempotent(db, "create_job:1", key, "h")
            assert claim.entry is None and claim.replay is None
        idem.finish_idempotent(claim, 200, {"x": 1})        # no claim: harmless
        idem.finish_idempotent(None, 200, {"x": 1})
        assert idem.check_idempotent(db, "create_job:1", None, "h") is None
        idem.record_idempotent(db, "create_job:1", None, "h", 200, {"x": 1})
    finally:
        db.close()
    assert _rows(Session) == 0


# --- a request that is still running, a claim that was given up, a locked database -----------------------------------

def test_a_request_still_in_progress_is_told_to_wait_not_run_twice(Session):
    db = Session()
    db.add(IdempotencyKey(scope="create_job:1", key="busy", request_hash="h", status_code=0, response_json="{}"))
    db.commit()
    db.close()
    other = Session()
    try:
        started = time.monotonic()
        with pytest.raises(HTTPException) as err:
            idem.claim_idempotent(other, "create_job:1", "busy", "h", wait_sec=0.0)
        assert err.value.status_code == 409 and "still in progress" in err.value.detail
        assert time.monotonic() - started < 2
    finally:
        other.close()


def test_a_second_request_waits_for_the_first_and_then_gets_its_answer(Session):
    db = Session()
    db.add(IdempotencyKey(scope="create_job:1", key="slow", request_hash="h", status_code=0, response_json="{}"))
    db.commit()
    db.close()

    def finish_later():
        time.sleep(0.3)
        d = Session()
        row = d.query(IdempotencyKey).filter_by(key="slow").one()
        row.status_code, row.response_json = 200, json.dumps({"job_id": 41})
        d.commit()
        d.close()

    threading.Thread(target=finish_later).start()
    other = Session()
    try:
        claim = idem.claim_idempotent(other, "create_job:1", "slow", "h", wait_sec=5.0)
        assert claim.entry is None and json.loads(claim.replay.body) == {"job_id": 41}
    finally:
        other.close()


def test_a_claim_that_was_rolled_back_by_the_other_request_can_be_taken_over(Session, monkeypatch):
    """Request 1 claimed the key and then failed (rolled back); request 2 saw the clash but the row is gone: it must run, not give up."""
    db = Session()
    db.add(IdempotencyKey(scope="create_job:1", key="gone", request_hash="h", status_code=0, response_json="{}"))
    db.commit()
    db.close()
    real = idem._load_or_wait_existing
    calls = []

    def row_vanishes(db_, scope, key, req_hash, wait_sec):
        calls.append(1)
        if len(calls) == 1:
            d = Session()
            d.query(IdempotencyKey).filter_by(key="gone").delete()
            d.commit()
            d.close()
            return None
        return real(db_, scope, key, req_hash, wait_sec)

    monkeypatch.setattr(idem, "_load_or_wait_existing", row_vanishes)
    other = Session()
    try:
        claim = idem.claim_idempotent(other, "create_job:1", "gone", "h")
        assert claim.entry is not None and claim.replay is None
        other.commit()
    finally:
        other.close()
    assert len(calls) == 1 and _rows(Session) == 1


def test_a_locked_database_is_retried_instead_of_failing_the_request(Session):
    db = Session()
    real_flush, state = db.flush, {"locked": 0}

    def flaky_flush(*a, **k):
        if state["locked"] == 0:
            state["locked"] += 1
            raise OperationalError("INSERT", {}, Exception("database is locked"))
        return real_flush(*a, **k)

    db.flush = flaky_flush
    try:
        claim = idem.claim_idempotent(db, "create_job:1", "locked-once", "h")
        assert state["locked"] == 1, "the first attempt should have hit the lock"
        assert claim.entry is not None and claim.replay is None
        db.commit()
    finally:
        db.close()
    assert _rows(Session) == 1


def test_a_database_that_stays_locked_gives_up_with_the_error(Session):
    db = Session()

    def always_locked(*a, **k):
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    db.flush = always_locked
    try:
        with pytest.raises(OperationalError):
            idem.claim_idempotent(db, "create_job:1", "stuck", "h")
    finally:
        db.close()


# --- the older record/check pair --------------------------------------------------------------------------------------

def test_record_then_check_replays_and_recording_twice_is_harmless(Session):
    db = Session()
    try:
        h = idem.canonical_request_hash({"x": 1})
        assert idem.check_idempotent(db, "s", "k", h) is None
        idem.record_idempotent(db, "s", "k", h, 201, {"id": 5})
        idem.record_idempotent(db, "s", "k", h, 201, {"id": 6})      # a racing duplicate: swallowed, the first answer stays
        replay = idem.check_idempotent(db, "s", "k", h)
        assert replay.status_code == 201 and json.loads(replay.body) == {"id": 5}
        with pytest.raises(HTTPException) as err:
            idem.check_idempotent(db, "s", "k", idem.canonical_request_hash({"x": 2}))
        assert err.value.status_code == 409
    finally:
        db.close()
    assert _rows(Session) == 1


# --- the guarantee that matters: at the same moment, exactly one winner -----------------------------------------------

def test_twenty_requests_at_the_same_moment_do_the_work_exactly_once(Session):
    """Each thread behaves like a route: claim, 'create the order' (a counter), finish, commit. SQLite serialises writers; the
    claim row is what decides who works, and everybody else must get the winner's answer."""
    work_done, answers, lock = [], [], threading.Lock()
    start = threading.Barrier(20)
    errors = []

    def request():
        db = Session()
        try:
            start.wait()
            claim = idem.claim_idempotent(db, "create_job:1", "double-tap", idem.canonical_request_hash({"files": [1]}), wait_sec=10.0)
            if claim.replay is not None:
                with lock:
                    answers.append(json.loads(claim.replay.body))
                return
            with lock:
                work_done.append(1)
                order = {"job_id": len(work_done), "token": f"A-{len(work_done):03d}"}
            idem.finish_idempotent(claim, 200, order)
            db.commit()
            with lock:
                answers.append(order)
        except Exception as exc:      # a thread must never die silently
            with lock:
                errors.append(repr(exc))
        finally:
            db.close()

    threads = [threading.Thread(target=request) for _ in range(20)]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    assert not errors, errors
    assert len(work_done) == 1, f"the order was created {len(work_done)} times"
    assert len(answers) == 20 and all(a == {"job_id": 1, "token": "A-001"} for a in answers)
    assert _rows(Session) == 1
