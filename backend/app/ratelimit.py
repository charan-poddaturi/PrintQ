import threading
import time
from collections import defaultdict, deque
from fastapi import HTTPException, Request

from app.config import settings

_LOCK = threading.Lock()
_BUCKETS: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def get_client_ip(request: Request | None) -> str:
    """Resolve client IP without trusting spoofable headers in dev/direct connections."""
    if request is None:
        return "unknown"
    peer = request.client.host if request.client else "unknown"
    if (settings.APP_ENV or "").strip().lower() == "production" and (
        peer.startswith("127.") or peer.startswith("10.") or peer.startswith("172.") or peer == "::1"
    ):
        xff = request.headers.get("x-forwarded-for")
        if xff:
            hop = xff.split(",")[-1].strip()
            if hop:
                return hop
    return peer


def enforce_rate_limit(
    request: Request | None,
    bucket: str,
    limit: int,
    window_seconds: int = 60,
) -> None:
    """Sliding-window per-IP rate limiter raising HTTP 429 when limit is exceeded."""
    if limit <= 0:
        return
    ip = get_client_ip(request)
    key = (bucket, ip)
    now = time.monotonic()
    cutoff = now - window_seconds
    with _LOCK:
        dq = _BUCKETS[key]
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            retry_after = max(1, int(window_seconds - (now - dq[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please wait a moment and try again.",
                headers={"Retry-After": str(retry_after)},
            )
        dq.append(now)
