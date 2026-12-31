import os

from pydantic_settings import BaseSettings
from pydantic import ConfigDict, field_validator

DEFAULT_SQLITE_URL = "sqlite:///./varna.db"
LEGACY_SQLITE_URL = "sqlite:///./printq.db"


def pick_default_sqlite_url(cwd: str | None = None) -> str:
    """The default dev database is varna.db. A laptop that already has a printq.db (from before the rename) and no
    varna.db keeps using it, so renaming the product never makes local demo data disappear."""
    base = cwd or os.getcwd()
    if os.path.exists(os.path.join(base, "printq.db")) and not os.path.exists(os.path.join(base, "varna.db")):
        return LEGACY_SQLITE_URL
    return DEFAULT_SQLITE_URL


class Settings(BaseSettings):
    model_config = ConfigDict(env_file=".env", extra="ignore")

    DATABASE_URL: str = pick_default_sqlite_url()

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _normalize_pg_driver(cls, v: str) -> str:
        val = str(v or "").strip()
        if val.startswith("postgres://"):
            return "postgresql+psycopg2://" + val[len("postgres://"):]
        if val.startswith("postgresql://"):
            return "postgresql+psycopg2://" + val[len("postgresql://"):]
        return val
    SECRET_KEY: str = "change-me-in-production"
    UPLOAD_DIR: str = "./uploads"
    # Server-wide ceiling for one uploaded file. Each shop has its own limit (shops.max_file_size_mb, 100 MB for a
    # new shop); a shop can be raised towards this ceiling but never above it.
    MAX_FILE_SIZE_MB: int = 500
    MAX_JOB_SIZE_MB: int = 1024
    MAX_FILES_PER_JOB: int = 20
    MAX_PAGES_PER_FILE: int = 500
    RATE_LIMIT_UPLOAD_PER_MIN: int = 120
    RATE_LIMIT_CHUNKS_PER_MIN: int = 600
    RATE_LIMIT_JOBS_PER_MIN: int = 120
    RATE_LIMIT_PAY_INTENT_PER_MIN: int = 60
    RATE_LIMIT_MY_ORDERS_PER_MIN: int = 120
    RATE_LIMIT_STATUS_PER_MIN: int = 120      # order-status checks per order code per minute
    RATE_LIMIT_PAIR_PER_MIN: int = 20
    RATE_LIMIT_PAIR_SHOP_PER_MIN: int = 10
    RATE_LIMIT_JOIN_PER_HOUR: int = 30
    RATE_LIMIT_RIDER_SIGNUP_PER_HOUR: int = 10
    AUTO_DELETE_HOURS: int = 24
    # Upload guards (they keep strangers from filling the one shared disk). 0 switches a limit off.
    UPLOAD_DAILY_MB_PER_SHOP: int = 5000     # total received by one shop in a day (UTC day, resets 05:30 IST)
    UPLOAD_DAILY_MB_PER_IP: int = 2000       # total received from one client network in a day, across all shops
    MIN_FREE_DISK_MB: int = 2048             # new uploads are refused (503) when less than this is free on the upload disk
    ABANDONED_UPLOAD_HOURS: int = 6          # half-finished chunked uploads are deleted after this many hours of silence
    # Files of a collected or cancelled order are deleted this many minutes after it finishes (0 = right away).
    # The wait lets the shop undo a wrong tap. Orders that never finish keep their files AUTO_DELETE_HOURS.
    FINISHED_DELETE_MINUTES: int = 10
    # A delivery order is paid before it prints. If nobody pays (or says they paid) within this many minutes it is cancelled.
    DELIVERY_UNPAID_EXPIRY_MINUTES: int = 120
    # The room and handover code of a finished delivery are wiped this many hours after the order ends.
    DELIVERY_DETAILS_KEEP_HOURS: int = 24
    BASE_URL: str = "http://localhost:8000"
    # The Windows app a shop PC runs (built by the "Build shop PC app" GitHub workflow). Each shop gets this zip with its own settings added.
    AGENT_APP_ZIP_URL: str = "https://github.com/charan-poddaturi/PrintQ/releases/latest/download/Varna-ShopPC.zip"
    # The same release as it was named before the rename: used while the new one has not been built yet.
    AGENT_APP_ZIP_URL_LEGACY: str = "https://github.com/charan-poddaturi/PrintQ/releases/latest/download/PrintQ-ShopPC.zip"
    PLATFORM_COMMISSION_PCT: float = 5.0
    APP_ENV: str = "development"
    TRUST_PROXY_HEADERS: bool = True
    ENABLE_SEED: bool = False
    CONVERSION_MODE: str = "embedded"  # "embedded" (dev BackgroundTasks) | "worker" (external worker.py)

    # Kill switches (toggle via env + restart; no code edits)
    ENABLE_CHUNKED_UPLOAD: bool = True
    ENABLE_OFFLINE_QUEUE: bool = True
    ENABLE_AGENT_PREDOWNLOAD: bool = True

    # Production alerts (free Telegram Bot API or webhook; leave empty to log-only)
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    ALERT_WEBHOOK_URL: str = ""
    DISK_ALERT_PCT: int = 80
    AGENT_OFFLINE_ALERT_MINUTES: int = 10


settings = Settings()
