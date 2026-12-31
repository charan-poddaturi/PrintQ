import hashlib
import json
import os
import pathlib
import logging
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse

from app.bodylimit import BodyLimitMiddleware
from app.config import settings
from app.alerts import evaluate_health_alerts, send_admin_alert
from app.routers import shop_public, jobs, dashboard, admin, account, join, agent_app, rider, admin_riders
from app.routers import payments as payments_router
from app.routers import qr as qr_router

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)


class _HealthAccessFilter(logging.Filter):
    """Drop repetitive /health checks from uvicorn.access container logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = getattr(record, "args", None)
        if isinstance(args, tuple) and len(args) >= 3 and args[2] == "/health":
            return False
        msg = record.getMessage()
        return '"GET /health ' not in msg and ' /health ' not in msg


_uvicorn_access_logger = logging.getLogger("uvicorn.access")
if not any(isinstance(f, _HealthAccessFilter) for f in _uvicorn_access_logger.filters):
    _uvicorn_access_logger.addFilter(_HealthAccessFilter())


def _start_cleanup_scheduler():
    """Run hourly file cleanup and periodic health alerts in a background daemon thread."""
    def _loop():
        tick = 0
        while True:
            try:
                from app.cleanup import cleanup_finished_files, expire_unpaid_delivery_orders, purge_delivery_details
                expire_unpaid_delivery_orders()      # delivery orders nobody paid for are cancelled, then their files go below
                cleanup_finished_files()
                purge_delivery_details()             # the room and code of delivered orders are wiped a day later
                if tick % 12 == 0:
                    from app.cleanup import cleanup_old_files
                    cleanup_old_files()
                    from app import agent_release     # hourly: is there a newer shop PC app? (own thread: a download may take a while)
                    threading.Thread(target=agent_release.refresh, daemon=True, name="agent-release").start()
                from app.database import SessionLocal
                with SessionLocal() as db:
                    evaluate_health_alerts(db)
            except Exception as e:
                logger.error(json.dumps({"level": "ERROR", "event": "scheduler_error", "error": str(e)}))
            tick += 1
            time.sleep(300)  # every 5m: finished-order files, disk and offline agents; every 60m: the 24-hour file sweep
    t = threading.Thread(target=_loop, daemon=True, name="cleanup-and-alerts")
    t.start()


_WEAK_SECRET_VALUES = {
    "",
    "change-me-in-production",
    "change-me-in-production-use-openssl-rand-hex-32",
    "test-secret-key",
}


def validate_runtime_security():
    """Fail fast in production if default credentials or weak secrets are configured."""
    if (settings.APP_ENV or "").strip().lower() != "production":
        return
    sk = (settings.SECRET_KEY or "").strip()
    if sk in _WEAK_SECRET_VALUES or len(sk) < 16:
        raise RuntimeError("SECRET_KEY must be set to a strong random value (>= 16 chars) in production")
    if "printq_strong_password" in (settings.DATABASE_URL or ""):
        raise RuntimeError("Default POSTGRES password detected in DATABASE_URL in production")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Varna API...")
    # Every request that is allowed in (uvicorn --limit-concurrency, 300) must be able to get a worker
    # thread. If threads ran out while requests holding database connections waited for one, the
    # server would freeze until the pool timeout. Keep tokens > the concurrency limit.
    import anyio.to_thread
    anyio.to_thread.current_default_thread_limiter().total_tokens = 400
    validate_runtime_security()
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    logger.info(f"Upload dir: {settings.UPLOAD_DIR}")
    if settings.CONVERSION_MODE != "worker":
        _start_cleanup_scheduler()
    yield
    logger.info("Shutting down Varna API.")


_PRODUCTION = (settings.APP_ENV or "").strip().lower() == "production"

# The interactive API docs list every endpoint (admin ones too): keep them for local development only.
app = FastAPI(
    title="Varna API",
    description="QR-based print shop management system",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None if _PRODUCTION else "/docs",
    redoc_url=None if _PRODUCTION else "/redoc",
    openapi_url=None if _PRODUCTION else "/openapi.json",
)

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(BodyLimitMiddleware)

_REQUEST_ID_OK = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), usb=(), bluetooth=(), interest-cohort=()"
_HSTS = "max-age=31536000"
_NOT_FOUND = {"detail": "Not found"}


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    return (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() == "https"


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    req_id = (request.headers.get("x-request-id") or "").strip()
    if not _REQUEST_ID_OK.match(req_id):
        req_id = uuid.uuid4().hex[:16]
    request.state.request_id = req_id
    t0 = time.perf_counter()
    response = await call_next(request)
    dur_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    response.headers["X-Request-ID"] = req_id
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", _PERMISSIONS_POLICY)
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    if _PRODUCTION and _is_https(request):
        response.headers.setdefault("Strict-Transport-Security", _HSTS)
    path = request.url.path
    if path in ("/admin", "/dashboard"):
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    if path.startswith("/api/") and "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"   # sign-in answers carry tokens; never let a browser keep them
    if request.url.path != "/health":
        logger.info(json.dumps({
            "event": "http_request",
            "request_id": req_id,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": dur_ms,
        }))
    if request.url.path == "/admin":
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
        )
    elif not request.url.path.startswith("/docs") and not request.url.path.startswith("/redoc"):
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
        )
    return response


# No CORS: every page is served by this same server, so browsers never need cross-site access.
# (The old wildcard CORS let any website use a visitor's logged-in admin session.)

app.include_router(shop_public.router)
app.include_router(jobs.router)
app.include_router(dashboard.router)
app.include_router(admin.router)
app.include_router(admin_riders.router)
app.include_router(rider.router)
app.include_router(join.router)
app.include_router(agent_app.router)
app.include_router(account.router)
app.include_router(payments_router.upi_router)
app.include_router(qr_router.router)

# Uploaded files are intentionally NOT mounted publicly; served only via
# authenticated shop/agent endpoints or short-lived HMAC-signed thumbnail URLs.

# Frontend directory (three levels up from app/main.py -> backend/app -> backend -> repo root -> frontend)
FRONTEND_DIR = pathlib.Path(__file__).parent.parent.parent / "frontend"


def _admin_js_hash() -> str:
    p = FRONTEND_DIR / "admin.js"
    if not p.exists():
        return "0"
    return hashlib.sha256(p.read_bytes()).hexdigest()[:10]


@app.get("/join", include_in_schema=False)
async def join_page():
    p = FRONTEND_DIR / "join.html"
    return FileResponse(str(p), headers={"Cache-Control": "no-cache"}) if p.exists() else JSONResponse(status_code=404, content=_NOT_FOUND)


@app.get("/rider", include_in_schema=False)
async def rider_page():
    p = FRONTEND_DIR / "rider.html"
    return FileResponse(str(p), headers={"Cache-Control": "no-cache"}) if p.exists() else JSONResponse(status_code=404, content=_NOT_FOUND)


@app.get("/static/rider.js", include_in_schema=False)
async def rider_js():
    p = FRONTEND_DIR / "rider.js"
    return FileResponse(str(p), media_type="application/javascript", headers={"Cache-Control": "no-cache"}) if p.exists() else JSONResponse(status_code=404, content=_NOT_FOUND)


@app.get("/terms", include_in_schema=False)
async def terms_page():
    p = FRONTEND_DIR / "terms.html"
    return FileResponse(str(p), headers={"Cache-Control": "no-cache"}) if p.exists() else JSONResponse(status_code=404, content=_NOT_FOUND)


@app.get("/run-anyway", include_in_schema=False)
async def run_anyway_page():
    p = FRONTEND_DIR / "run-anyway.html"
    return FileResponse(str(p), headers={"Cache-Control": "no-cache"}) if p.exists() else JSONResponse(status_code=404, content=_NOT_FOUND)


@app.get("/dashboard", include_in_schema=False)
async def dashboard_page():
    p = FRONTEND_DIR / "dashboard.html"
    return FileResponse(str(p), headers={"Cache-Control": "no-cache"}) if p.exists() else JSONResponse(status_code=404, content=_NOT_FOUND)


@app.get("/admin", include_in_schema=False)
async def admin_page():
    p = FRONTEND_DIR / "admin.html"
    if not p.exists():
        return JSONResponse(status_code=404, content=_NOT_FOUND)
    html = p.read_text(encoding="utf-8")
    ver = _admin_js_hash()
    html = html.replace('src="/static/admin.js"', f'src="/static/admin.js?v={ver}"')
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache"})


@app.get("/static/admin.js", include_in_schema=False)
async def admin_js(v: str | None = None):
    p = FRONTEND_DIR / "admin.js"
    if not p.exists():
        return JSONResponse(status_code=404, content=_NOT_FOUND)
    cc = (
        "public, max-age=31536000, immutable"
        if v and v == _admin_js_hash()
        else "public, no-cache"
    )
    return FileResponse(str(p), media_type="application/javascript", headers={"Cache-Control": cc})


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    # Served from the root so it can cover every shop page.
    return FileResponse(str(FRONTEND_DIR / "sw.js"), media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/static/theme.css", include_in_schema=False)
async def theme_css():
    return FileResponse(str(FRONTEND_DIR / "theme.css"), media_type="text/css", headers={"Cache-Control": "no-cache"})


@app.get("/static/idcard.js", include_in_schema=False)
async def idcard_js():
    return FileResponse(str(FRONTEND_DIR / "idcard.js"), media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/static/i18n.js", include_in_schema=False)
async def i18n_js():
    return FileResponse(str(FRONTEND_DIR / "i18n.js"), media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health():
    return {"status": "ok", "version": "1.0.0"}


@app.get("/api/network-info")
async def network_info(request: Request):
    from app.network import get_lan_ip, get_effective_base_url, is_production
    if is_production():
        # Public server: never reveal the private LAN IP.
        return {"lan_ip": None, "lan_url": None, "effective_url": get_effective_base_url(request)}
    lan_ip = get_lan_ip()
    port = request.url.port or 8000
    return {
        "lan_ip": lan_ip,
        "lan_url": f"http://{lan_ip}:{port}" if lan_ip else None,
        "effective_url": get_effective_base_url(request),
    }


@app.get("/", include_in_schema=False)
async def root():
    p = FRONTEND_DIR / "portal.html"
    return FileResponse(str(p), headers={"Cache-Control": "no-cache"}) if p.exists() else JSONResponse(status_code=404, content=_NOT_FOUND)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    return JSONResponse(status_code=404, content={"detail": "Not found"})


@app.exception_handler(500)
async def server_error(request: Request, exc):
    req_id = getattr(request.state, "request_id", "-")
    logger.error(json.dumps({
        "event": "server_error",
        "request_id": req_id,
        "path": request.url.path,
        "error": str(exc),
    }))
    send_admin_alert("server_500", f"500 on {request.url.path}", f"request_id={req_id} error={exc}")
    return JSONResponse(status_code=500, content={"detail": "Internal server error", "request_id": req_id})
