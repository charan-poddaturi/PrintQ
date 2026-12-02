"""Database-backed Idempotency-Key support for state-changing HTTP routes."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import time
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models import IdempotencyKey


@dataclass
class IdempotencyClaim:
    entry: IdempotencyKey | None = None
    replay: JSONResponse | None = None


def extract_idempotency_key(request: Request | None) -> str | None:
    if request is None:
        return None
    raw = (request.headers.get("idempotency-key") or "").strip()
    if not raw:
        return None
    return raw[:128]


def canonical_request_hash(payload: Any) -> str:
    body_bytes = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(body_bytes).hexdigest()


def _load_or_wait_existing(
    db: Session,
    scope: str,
    key: str,
    req_hash: str,
    wait_sec: float,
) -> JSONResponse | None:
    deadline = time.monotonic() + max(0.0, wait_sec)
    while True:
        row = (
            db.query(IdempotencyKey)
            .filter(IdempotencyKey.scope == scope, IdempotencyKey.key == key)
            .first()
        )
        if row is None:
            return None
        if row.request_hash != req_hash:
            raise HTTPException(
                status_code=409,
                detail="Idempotency-Key reused with a different request payload",
            )
        if row.status_code != 0:
            return JSONResponse(
                status_code=row.status_code,
                content=json.loads(row.response_json),
                headers={"Idempotency-Replayed": "true"},
            )
        if time.monotonic() >= deadline:
            raise HTTPException(
                status_code=409,
                detail="Request with this Idempotency-Key is still in progress",
            )
        db.expire_all()
        time.sleep(0.025)


def claim_idempotent(
    db: Session,
    scope: str,
    key: str | None,
    req_hash: str,
    *,
    wait_sec: float = 5.0,
) -> IdempotencyClaim:
    """
    Atomically claim (scope, key) in the current transaction BEFORE doing work.
    On IntegrityError (unique violation), roll back and return the stored response
    (waiting briefly if another worker has not yet committed).
    """
    if not key:
        return IdempotencyClaim()

    for attempt in range(12):
        entry = IdempotencyKey(
            scope=scope,
            key=key,
            request_hash=req_hash,
            status_code=0,
            response_json="{}",
        )
        db.add(entry)
        try:
            db.flush()
            db.info["_idemp_claimed"] = True
            return IdempotencyClaim(entry=entry)
        except IntegrityError:
            db.info.pop("_idemp_claimed", None)
            db.rollback()
            replay = _load_or_wait_existing(db, scope, key, req_hash, wait_sec)
            if replay is not None:
                return IdempotencyClaim(replay=replay)
            # Concurrent transaction rolled back before completing; retry claiming.
        except OperationalError:
            db.info.pop("_idemp_claimed", None)
            db.rollback()
            replay = _load_or_wait_existing(db, scope, key, req_hash, 0.0)
            if replay is not None:
                return IdempotencyClaim(replay=replay)
            if attempt >= 11:
                raise
            time.sleep(0.025 * (attempt + 1))

    raise HTTPException(status_code=409, detail="Request with this Idempotency-Key is still in progress")


def finish_idempotent(
    claim: IdempotencyClaim | None,
    status_code: int,
    response_payload: Any,
) -> None:
    """Populate the claimed IdempotencyKey row prior to the caller's single db.commit()."""
    if claim is None or claim.entry is None:
        return
    claim.entry.status_code = int(status_code)
    claim.entry.response_json = json.dumps(response_payload, default=str)


def check_idempotent(
    db: Session,
    scope: str,
    key: str | None,
    req_hash: str,
) -> JSONResponse | None:
    if not key:
        return None
    return _load_or_wait_existing(db, scope, key, req_hash, wait_sec=0.0)


def record_idempotent(
    db: Session,
    scope: str,
    key: str | None,
    req_hash: str,
    status_code: int,
    response_payload: Any,
) -> None:
    if not key:
        return
    serialized = json.dumps(response_payload, default=str)
    entry = IdempotencyKey(
        scope=scope,
        key=key,
        request_hash=req_hash,
        status_code=int(status_code),
        response_json=serialized,
    )
    db.add(entry)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
