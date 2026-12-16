"""Pydantic schemas for Module 2.9 camera health telemetry, status retrieval, and flag evaluation."""

import enum
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, field_validator

from app.models.camera import CameraCoverageType
from app.schemas.flag import FlagItemResponse
from app.schemas.reading import ConfidenceFloat, StrictNonNegInt


def _reject_bool_nonneg_float(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("Metric value must be a numeric float >= 0.0.")
    f_val = float(value)
    if f_val < 0.0:
        raise ValueError("Metric value cannot be negative.")
    return f_val


StrictNonNegFloat = Annotated[float, BeforeValidator(_reject_bool_nonneg_float)]


class CameraHealthStatus(str, enum.Enum):
    """Edge-reported per-observation frame integrity state."""

    HEALTHY = "HEALTHY"
    WARNING = "WARNING"
    DEGRADED = "DEGRADED"
    FEED_UNAVAILABLE = "FEED_UNAVAILABLE"


class CameraConnectivityState(str, enum.Enum):
    """Edge-device communication status derived strictly from telemetry recency."""

    ONLINE = "ONLINE"
    DELAYED_IN_GRACE = "DELAYED_IN_GRACE"
    OFFLINE = "OFFLINE"
    INACTIVE = "INACTIVE"
    NEVER_SEEN = "NEVER_SEEN"


class CameraFeedState(str, enum.Enum):
    """Camera video-feed availability & integrity derived from captured-frame telemetry."""

    HEALTHY = "HEALTHY"
    WARNING = "WARNING"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"
    INACTIVE = "INACTIVE"
    UNKNOWN = "UNKNOWN"


class CameraHealthCreate(BaseModel):
    """Versioned edge camera-health payload accepted by `POST /api/v1/camera-health`."""

    model_config = {"extra": "forbid"}

    schema_version: Literal["1.0"] = "1.0"
    centre_id: uuid.UUID
    camera_id: uuid.UUID
    timestamp: datetime
    frame_captured: bool = True
    health_status: CameraHealthStatus
    frame_quality: ConfidenceFloat
    brightness_score: ConfidenceFloat
    mean_luminance: StrictNonNegFloat = Field(default=0.0, le=255.0)
    sharpness_score: ConfidenceFloat
    laplacian_variance: StrictNonNegFloat = 0.0
    dark_pixel_ratio: ConfidenceFloat = 0.0
    texture_std: StrictNonNegFloat = 0.0
    black_frame_detected: bool = False
    blurred_detected: bool = False
    obstruction_suspected: bool = False
    scene_change_score: ConfidenceFloat = 0.0
    scene_change_detected: bool = False
    frame_fingerprint: str | None = Field(default=None, max_length=64)
    perceptual_hash: str | None = Field(default=None, max_length=32)
    repeated_frame_count: StrictNonNegInt = 0
    loop_suspected: bool = False
    reason_codes: list[str] = Field(default_factory=list, max_length=16)
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator("reason_codes")
    @classmethod
    def _clean_reason_codes(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip() or len(item.strip()) > 64:
                raise ValueError("reason_codes items must be non-empty strings up to 64 characters.")
            code = item.strip().upper()
            if code not in cleaned:
                cleaned.append(code)
        return cleaned


class CameraHealthObservationResponse(BaseModel):
    """Persisted camera health observation returned by ingestion and status APIs."""

    id: uuid.UUID
    centre_id: uuid.UUID
    camera_id: uuid.UUID
    timestamp: datetime
    schema_version: str
    health_status: CameraHealthStatus
    frame_captured: bool
    frame_quality: float
    brightness_score: float
    mean_luminance: float
    sharpness_score: float
    laplacian_variance: float
    dark_pixel_ratio: float
    texture_std: float
    black_frame_detected: bool
    blurred_detected: bool
    obstruction_suspected: bool
    scene_change_score: float
    scene_change_detected: bool
    frame_fingerprint: str | None = None
    perceptual_hash: str | None = None
    repeated_frame_count: int
    loop_suspected: bool
    reason_codes: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    model_config = {"from_attributes": True}


class CameraHealthSummaryItem(BaseModel):
    """Latest edge-device connectivity and camera-feed health summary (read-only)."""

    camera_id: uuid.UUID
    camera_name: str
    is_active: bool
    coverage_type: CameraCoverageType
    coverage_zone: str | None = None
    last_telemetry_at: datetime | None = None
    minutes_since_last_telemetry: float | None = None
    last_frame_at: datetime | None = None
    last_seen_at: datetime | None = None
    minutes_since_last_frame: float | None = None
    minutes_since_last_seen: float | None = None
    connectivity_state: CameraConnectivityState
    feed_state: CameraFeedState
    latest_health_status: CameraHealthStatus | None = None
    active_health_flags: list[FlagItemResponse] = Field(default_factory=list)
    latest_observation: CameraHealthObservationResponse | None = None
    reason: str


class CentreCameraHealthResponse(BaseModel):
    """Read-only camera health summary and observation history for a skilling centre."""

    centre_id: uuid.UUID
    stale_threshold_minutes: int
    grace_period_minutes: int
    as_of_timestamp: datetime
    cameras: list[CameraHealthSummaryItem] = Field(default_factory=list)
    recent_observations: list[CameraHealthObservationResponse] = Field(default_factory=list)
    disclaimer: str = (
        "Camera health and anti-tamper signals are advisory evidence for human review; "
        "alerts do not prove intentional tampering."
    )


class SingleCameraHealthResponse(BaseModel):
    """Read-only camera health status and chronological history for a single camera."""

    centre_id: uuid.UUID
    stale_threshold_minutes: int
    grace_period_minutes: int
    as_of_timestamp: datetime
    camera: CameraHealthSummaryItem
    observations: list[CameraHealthObservationResponse] = Field(default_factory=list)
    disclaimer: str = (
        "Camera health and anti-tamper signals are advisory evidence for human review; "
        "alerts do not prove intentional tampering."
    )


class CameraHealthSignalDetection(BaseModel):
    """Diagnostic outcome for one camera and signal type evaluated against sustained rules."""

    camera_id: uuid.UUID
    camera_name: str
    signal_type: str
    triggered: bool
    flag_created: bool = False
    flag_refreshed: bool = False
    flag_id: uuid.UUID | None = None
    first_observation_at: datetime | None = None
    latest_observation_at: datetime | None = None
    observation_count: int = 0
    reason: str


class CameraHealthEvaluationResponse(BaseModel):
    """Outcome of explicit camera-health & offline flag evaluation for a centre."""

    centre_id: uuid.UUID
    as_of_timestamp: datetime
    cameras_evaluated: int
    inactive_cameras_excluded: int
    flags_created: int
    flags_refreshed: int
    detections: list[CameraHealthSignalDetection] = Field(default_factory=list)
    flags: list[FlagItemResponse] = Field(default_factory=list)
