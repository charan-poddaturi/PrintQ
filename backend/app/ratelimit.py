"""Per-worker sliding-window rate limiter.

Architecture note:
  ``_BUCKETS`` lives in-memory per Uvicorn worker process (no DB write contention on
  high-frequency upload chunks or NAT bursts). Under ``--workers N`` (e.g. N=2 in Docker
  Compose), the effective cluster-wide sliding-window ceiling is ``N * limit``.
  Security-critical pairing brute-force lockouts (5 failures -> 15 min lock) are persisted
  per IP in the shared SQL database (`pairing_lockouts` table).
"""

import ipaddress
import threading
import time
from collections import defaultdict, deque
from fastapi import HTTPException, Request

from app.config import settings

_LOCK = threading.Lock()
_BUCKETS: dict[tuple[str, str], deque[float]] = defaultdict(deque)
# Every new session id / token / phone / IP creates a table entry. Without cleanup, a stranger
# making up endless names could slowly eat the server's memory, so old entries are swept away.
_SWEEP_ABOVE = 20000        # start sweeping when the table holds more entries than this ...
_SWEEP_EVERY = 60.0         # ... at most once a minute ...
_KEEP_SECONDS = 3600.0      # ... dropping entries that have been quiet for longer than any window (1 hour)
_last_sweep = 0.0


def _sweep_if_big(now: float) -> None:
    """Caller holds _LOCK."""
    global _last_sweep
    if len(_BUCKETS) <= _SWEEP_ABOVE or now - _last_sweep < _SWEEP_EVERY:
        return
    _last_sweep = now
    stale = [k for k, dq in _BUCKETS.items() if not dq or dq[-1] <= now - _KEEP_SECONDS]
    for k in stale:
        del _BUCKETS[k]
_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_trusted_proxy_ip(ip_str: str) -> bool:
    """Return True only if the immediate TCP peer is loopback, RFC1918 private, or RFC6598 CGNAT."""
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    return any(addr in net for net in _TRUSTED_PROXY_NETS if net.version == addr.version)


def get_client_ip(request: Request | None) -> str:
    """
    Resolve client IP safely behind Caddy / Render without allowing external X-Forwarded-For spoofing.
    - When APP_ENV != 'production' or immediate TCP peer is public/untrusted: always use TCP peer IP.
    - When behind a trusted private/loopback reverse proxy in production: use the rightmost X-Forwarded-For
      address appended by that proxy (or X-Real-IP if absent), ignoring any client-supplied left hops.
    """
    if request is None:
        return "unknown"
    peer = (request.client.host if request.client else "") or "unknown"
    is_prod = (settings.APP_ENV or "").strip().lower() == "production"
    if is_prod and settings.TRUST_PROXY_HEADERS and _is_trusted_proxy_ip(peer):
        xff = request.headers.get("x-forwarded-for")
        if xff:
            hop = xff.split(",")[-1].strip()
            try:
                ipaddress.ip_address(hop)
                return hop
            except ValueError:
                pass
        xri = (request.headers.get("x-real-ip") or "").strip()
        if xri:
            try:
                ipaddress.ip_address(xri)
                return xri
            except ValueError:
                pass
    return peer


def enforce_rate_limit(
    request: Request | None,
    bucket: str,
    limit: int,
    window_seconds: int = 60,
    subject_key: str | None = None,
) -> None:
    """Sliding-window rate limiter.

    When ``subject_key`` (e.g., upload session, token, or phone) is supplied:
      - Enforce ``limit`` per subject so abusive single sessions/tokens are stopped.
      - Enforce a generous carrier-NAT IP ceiling ``max(limit * 10, 600)`` so 50+ mobile
        users sharing a carrier CGNAT IP are never blocked with 429.
    When ``subject_key`` is omitted: enforce ``limit`` per resolved client IP.
    Always attaches ``Retry-After`` on 429 responses.
    """
    if limit <= 0:
        return
    ip = get_client_ip(request)
    now = time.monotonic()
    cutoff = now - window_seconds
    with _LOCK:
        _sweep_if_big(now)
        if subject_key:
            subj_bucket = (f"{bucket}:subj", str(subject_key))
            dq_s = _BUCKETS[subj_bucket]
            while dq_s and dq_s[0] <= cutoff:
                dq_s.popleft()
            if len(dq_s) >= limit:
                retry_after = max(1, int(window_seconds - (now - dq_s[0])) + 1)
                raise HTTPException(
                    status_code=429,
                    detail="Too many requests for this session. Please wait a moment and try again.",
                    headers={"Retry-After": str(retry_after)},
                )
            ip_limit = max(limit * 10, 600)
        else:
            dq_s = None
            ip_limit = limit

        key = (bucket, ip)
        dq = _BUCKETS[key]
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= ip_limit:
            retry_after = max(1, int(window_seconds - (now - dq[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please wait a moment and try again.",
                headers={"Retry-After": str(retry_after)},
            )
        dq.append(now)
        if dq_s is not None:
            dq_s.append(now)


# ---------------------------------------------------------------------------
# Failed sign-in limiter (only FAILURES are counted; a good password never trips it)
# ---------------------------------------------------------------------------
LOGIN_FAIL_LIMIT = 8            # wrong passwords per (IP, account) ...
LOGIN_FAIL_IP_LIMIT = 40        # ... and per IP across all accounts ...
LOGIN_FAIL_WINDOW = 15 * 60     # ... within 15 minutes


def _login_keys(request: Request | None, account: str):
    ip = get_client_ip(request)
    return ("login_fail", f"{ip}|{(account or '').strip().lower()}"), ("login_fail_ip", ip)


def check_login_allowed(request: Request | None, account: str) -> None:
    """Raise 429 when this IP has had too many recent wrong passwords (for this account or overall)."""
    now = time.monotonic()
    cutoff = now - LOGIN_FAIL_WINDOW
    k_acc, k_ip = _login_keys(request, account)
    with _LOCK:
        for key, limit in ((k_acc, LOGIN_FAIL_LIMIT), (k_ip, LOGIN_FAIL_IP_LIMIT)):
            dq = _BUCKETS[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry = max(1, int(LOGIN_FAIL_WINDOW - (now - dq[0])) + 1)
                raise HTTPException(
                    status_code=429,
                    detail="Too many wrong passwords. Please wait 15 minutes and try again.",
                    headers={"Retry-After": str(retry)},
                )


def record_login_failure(request: Request | None, account: str) -> None:
    now = time.monotonic()
    k_acc, k_ip = _login_keys(request, account)
    with _LOCK:
        _sweep_if_big(now)
        _BUCKETS[k_acc].append(now)
        _BUCKETS[k_ip].append(now)


def clear_login_failures(request: Request | None, account: str) -> None:
    k_acc, _ = _login_keys(request, account)
    with _LOCK:
        _BUCKETS.pop(k_acc, None)


# ---------------------------------------------------------------------------
# Wrong shop-PC / webhook keys (only wrong guesses are counted; a correct key is never slowed)
# ---------------------------------------------------------------------------
BAD_KEY_LIMIT = 30              # wrong keys per IP ...
BAD_KEY_WINDOW = 10 * 60        # ... within 10 minutes


def reject_bad_api_key(request: Request | None):
    """Call when an X-API-Key did not match: answers 401, or 429 once this IP has guessed too often."""
    now = time.monotonic()
    key = ("bad_api_key", get_client_ip(request))
    with _LOCK:
        _sweep_if_big(now)
        dq = _BUCKETS[key]
        while dq and dq[0] <= now - BAD_KEY_WINDOW:
            dq.popleft()
        if len(dq) >= BAD_KEY_LIMIT:
            retry = max(1, int(BAD_KEY_WINDOW - (now - dq[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail="Too many wrong keys. Please wait a few minutes.",
                headers={"Retry-After": str(retry)},
            )
        dq.append(now)
    raise HTTPException(status_code=401, detail="Invalid API key")
