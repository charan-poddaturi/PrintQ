import socket
from urllib.parse import urlparse
from fastapi import Request

from app.config import settings


def is_production() -> bool:
    return (settings.APP_ENV or "").strip().lower() == "production"


def get_lan_ip() -> str | None:
    """Detect the machine's active LAN IPv4 address without requiring internet."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    return None


def get_effective_base_url(request: Request) -> str:
    """
    Resolve the best base URL for QR codes and customer links:
    1. Explicit custom BASE_URL in .env (anything other than localhost / 127.0.0.1)
    2. Reverse-proxy / tunnel headers (Cloudflare Tunnel, ngrok, Caddy, Nginx)
    3. Request host if non-local (e.g. phone accessing http://192.168.x.x:8000)
    4. Auto-detected LAN IP on the server's port so local laptop QRs work on phones
    """
    configured = (settings.BASE_URL or "").strip().rstrip("/")
    if configured:
        host = (urlparse(configured).hostname or "").lower()
        if host and host not in ("localhost", "127.0.0.1", "0.0.0.0"):
            return configured

    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if fwd_host:
        fwd_proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
        return f"{fwd_proto}://{fwd_host}".rstrip("/")

    req_host = (request.url.hostname or "").lower()
    if req_host and req_host not in ("localhost", "127.0.0.1", "0.0.0.0"):
        return str(request.base_url).rstrip("/")

    port = request.url.port or 8000
    if not is_production():          # never reveal the server's private LAN IP on a public server
        lan_ip = get_lan_ip()
        if lan_ip:
            return f"http://{lan_ip}:{port}"

    return configured or f"http://localhost:{port}"


if __name__ == "__main__":
    # `python -m app.network` prints this PC's address on the local network (used by start_lan_demo.bat)
    print(get_lan_ip() or "localhost")
