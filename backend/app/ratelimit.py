import ipaddress
import threading
import time
from collections import defaultdict, deque
from fastapi import HTTPException, Request

from app.config import settings

_LOCK = threading.Lock()
_BUCKETS: dict[tuple[str, str], deque[float]] = defaultdict(deque)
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