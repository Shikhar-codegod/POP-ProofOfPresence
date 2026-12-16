"""Application configuration and environment settings using Pydantic Settings."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """POP Backend global configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Application
    PROJECT_NAME: str = "ProofOfPresence (POP)"
    VERSION: str = "1.0.0"
    ENVIRONMENT: str = Field(default="development", description="Environment mode: development, staging, production, test")
    LOG_LEVEL: str = Field(default="INFO", description="Logging level")
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000

    # Security & JWT Tokens
    SECRET_KEY: str = Field(
        default="default_insecure_secret_key_change_in_production_894f28a9b31d4e78",
        description="Cryptographic secret key for signing JWT tokens",
    )
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # CORS
    BACKEND_CORS_ORIGINS: list[str] = ["*"]

    # PostgreSQL Database
    DATABASE_URL: str = Field(
        default="postgresql+asyncpg://pop_user:pop_password@localhost:5432/pop_db",
        description="Async SQLAlchemy database connection URI",
    )
    DATABASE_SYNC_URL: str = Field(
        default="postgresql+psycopg2://pop_user:pop_password@localhost:5432/pop_db",
        description="Sync SQLAlchemy database connection URI for Alembic migrations",
    )

    # Redis Cache & Broker
    REDIS_URL: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection URI",
    )

    # Edge Ingestion Rules
    MAX_FUTURE_TIMESTAMP_SKEW_SECONDS: int = Field(
        default=300,
        description="Maximum tolerated future timestamp difference in seconds before rejecting edge readings",
    )
    DEFAULT_ROLLING_WINDOW_K: int = Field(
        default=5,
        description="Default rolling window size K for median filter on edge",
    )

    # Inferred Attendance Session Grouping (Phase 2)
    SESSION_GAP_MINUTES: int = Field(
        default=30,
        ge=1,
        le=240,
        description="Minimum silence gap in minutes between readings before starting a new inferred session",
    )
    SESSION_MAX_DURATION_MINUTES: int = Field(
        default=90,
        ge=5,
        le=720,
        description="Maximum duration in minutes of a single continuous inferred session window",
    )
    SESSION_BOUNDARY_GRACE_SECONDS: int = Field(
        default=120,
        ge=0,
        le=600,
        description="Grace window in seconds at the 90-minute boundary for pairing multi-camera closing ticks",
    )

    # Attendance Mismatch Rule Engine Thresholds (Phase 2)
    ATTENDANCE_RATIO_THRESHOLD: float = Field(
        default=0.70,
        gt=0.0,
        le=1.0,
        description="Minimum observed-to-official attendance ratio before flagging a verified session",
    )
    ATTENDANCE_MIN_LOW_SESSIONS: int = Field(
        default=3,
        ge=1,
        le=50,
        description="Consecutive low verified inferred sessions required to raise a HIGH attendance mismatch flag",
    )
    ATTENDANCE_LOOKBACK_DAYS: int = Field(
        default=7,
        ge=1,
        le=30,
        description="Default lookback window in UTC calendar days for multi-day rule evaluation",
    )
    MAX_ATTENDANCE_CSV_BYTES: int = Field(
        default=5 * 1024 * 1024,
        ge=1024,
        le=50 * 1024 * 1024,
        description="Maximum allowed file size in bytes for official attendance CSV imports",
    )

    # Equipment Inventory Audit Thresholds (Module 2.5C)
    EQUIPMENT_MIN_FRAME_QUALITY: float = Field(
        default=0.45,
        ge=0.0,
        le=1.0,
        description="Minimum frame_quality required before trusting equipment detection counts",
    )
    EQUIPMENT_MIN_CONFIDENCE: float = Field(
        default=0.45,
        ge=0.0,
        le=1.0,
        description="Minimum mean detection confidence required before verifying equipment counts",
    )
    EQUIPMENT_STALE_HOURS: int = Field(
        default=24,
        ge=1,
        le=168,
        description="Maximum age in hours for camera readings before inventory evidence is stale/INCOMPLETE",
    )
    EQUIPMENT_COMPLIANCE_THRESHOLD: float = Field(
        default=0.85,
        gt=0.0,
        le=1.0,
        description="Advisory compliance ratio below which verified items produce POTENTIAL_MISMATCH",
    )

    # Celery Background Processing & Beat Schedules (Module 2.7)
    CELERY_BROKER_URL: str | None = Field(
        default=None,
        description="Optional override for Celery broker URI (defaults to REDIS_URL)",
    )
    CELERY_RESULT_BACKEND: str | None = Field(
        default=None,
        description="Optional override for Celery result backend URI (defaults to Redis DB 1)",
    )
    CELERY_TASK_ALWAYS_EAGER: bool = Field(
        default=False,
        description="Execute Celery tasks synchronously in-process when True (for local testing)",
    )
    CELERY_HOURLY_MINUTE: int = Field(
        default=5,
        ge=0,
        le=59,
        description="UTC minute past each hour when scheduled hourly evaluation runs",
    )
    CELERY_DAILY_HOUR_UTC: int = Field(
        default=1,
        ge=0,
        le=23,
        description="UTC hour when scheduled daily evaluation runs for the prior UTC calendar day",
    )
    CELERY_DAILY_MINUTE_UTC: int = Field(
        default=5,
        ge=0,
        le=59,
        description="UTC minute when scheduled daily evaluation runs",
    )
    CELERY_MAX_RETRIES: int = Field(
        default=3,
        ge=0,
        le=10,
        description="Maximum automatic retry attempts for transient Celery task errors",
    )
    CELERY_RETRY_BACKOFF_MAX_SEC: int = Field(
        default=300,
        ge=10,
        le=3600,
        description="Upper cap in seconds on exponential backoff for Celery task retries",
    )

    # Centre Compliance Score Weights & Recency Rules (Module 2.8)
    COMPLIANCE_WEIGHT_HIGH: float = Field(
        default=30.0,
        ge=0.0,
        le=100.0,
        description="Base compliance score deduction per active HIGH severity flag",
    )
    COMPLIANCE_WEIGHT_MEDIUM: float = Field(
        default=15.0,
        ge=0.0,
        le=100.0,
        description="Base compliance score deduction per active MEDIUM severity flag",
    )
    COMPLIANCE_WEIGHT_LOW: float = Field(
        default=5.0,
        ge=0.0,
        le=100.0,
        description="Base compliance score deduction per active LOW severity flag",
    )
    COMPLIANCE_RECENCY_RECENT_DAYS: int = Field(
        default=7,
        ge=0,
        le=90,
        description="Age threshold in days within which unresolved flags carry full weight",
    )
    COMPLIANCE_RECENCY_MEDIUM_DAYS: int = Field(
        default=30,
        ge=1,
        le=365,
        description="Age threshold in days within which unresolved flags carry medium decay weight",
    )
    COMPLIANCE_RECENCY_RECENT_WEIGHT: float = Field(
        default=1.00,
        gt=0.0,
        le=2.0,
        description="Multiplier for active flags aged <= COMPLIANCE_RECENCY_RECENT_DAYS",
    )
    COMPLIANCE_RECENCY_MEDIUM_WEIGHT: float = Field(
        default=0.75,
        gt=0.0,
        le=2.0,
        description="Multiplier for active flags aged (RECENT_DAYS, MEDIUM_DAYS]",
    )
    COMPLIANCE_RECENCY_OLD_WEIGHT: float = Field(
        default=0.50,
        gt=0.0,
        le=2.0,
        description="Floor multiplier for chronic unresolved flags aged > COMPLIANCE_RECENCY_MEDIUM_DAYS",
    )

    # Camera Health & Anti-Tampering Detection (Module 2.9)
    CAMERA_OFFLINE_STALE_MINUTES: int = Field(
        default=30,
        ge=1,
        le=1440,
        description="Minutes without camera frame telemetry before camera is marked delayed/stale",
    )
    CAMERA_OFFLINE_GRACE_MINUTES: int = Field(
        default=15,
        ge=0,
        le=1440,
        description="Grace period in minutes past stale threshold before raising CAMERA_OFFLINE flag",
    )
    CAMERA_HEALTH_WINDOW_SIZE: int = Field(
        default=12,
        ge=1,
        le=100,
        description="Number of recent chronological health observations inspected per camera",
    )
    CAMERA_HEALTH_MIN_SUSTAINED_OBSERVATIONS: int = Field(
        default=3,
        ge=1,
        le=50,
        description="Minimum consecutive anomalous observations required to raise a camera-health flag",
    )
    CAMERA_HEALTH_LOOKBACK_HOURS: int = Field(
        default=24,
        ge=1,
        le=168,
        description="Lookback horizon in hours when evaluating camera health observations",
    )
    CAMERA_HEALTH_EVALUATION_MINUTES: int = Field(
        default=15,
        ge=1,
        le=60,
        description="Interval in minutes for periodic Beat camera-health & offline checks",
    )


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings singleton instance."""
    return Settings()


settings = get_settings()
