from pydantic_settings import BaseSettings
from pydantic import ConfigDict


class Settings(BaseSettings):
    model_config = ConfigDict(env_file=".env", extra="ignore")

    DATABASE_URL: str = "sqlite:///./printq.db"
    SECRET_KEY: str = "change-me-in-production"
    UPLOAD_DIR: str = "./uploads"
    MAX_FILE_SIZE_MB: int = 500
    MAX_JOB_SIZE_MB: int = 1024
    MAX_FILES_PER_JOB: int = 20
    AUTO_DELETE_HOURS: int = 24
    BASE_URL: str = "http://localhost:8000"
    PLATFORM_COMMISSION_PCT: float = 5.0
    APP_ENV: str = "development"
    ENABLE_SEED: bool = False
    CONVERSION_MODE: str = "embedded"  # "embedded" (dev BackgroundTasks) | "worker" (external worker.py)

    # Razorpay (set in .env for production)
    RAZORPAY_KEY_ID: str = "rzp_test_XXXX"
    RAZORPAY_KEY_SECRET: str = "rzp_secret_XXXX"
    RAZORPAY_WEBHOOK_SECRET: str = ""


settings = Settings()
