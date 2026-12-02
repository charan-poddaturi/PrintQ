"""Database-backed Idempotency-Key support for state-changing HTTP routes."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import IdempotencyKey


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


def check_idempotent(
    db: Session,
    scope: str,
    key: str | None,
    req_hash: str,
) -> JSONResponse | None:
    if not key:
        return None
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
    return JSONResponse(
        status_code=row.status_code,
        content=json.loads(row.response_json),
        headers={"Idempotency-Replayed": "true"},
    )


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
