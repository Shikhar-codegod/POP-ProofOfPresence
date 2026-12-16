"""Camera health & anti-tampering observation model (Module 2.9)."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.camera import Camera
    from app.models.centre import Centre


class CameraHealthObservation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Persisted edge camera-health and tamper-indicator telemetry observation.

    Enforces idempotency via `(camera_id, timestamp)` so offline queue retries never duplicate rows.
    """

    __tablename__ = "camera_health_observations"
    __table_args__ = (
        UniqueConstraint("camera_id", "timestamp", name="uq_camera_health_camera_timestamp"),
        Index("ix_camera_health_centre_ts", "centre_id", "timestamp"),
        Index("ix_camera_health_camera_ts", "camera_id", "timestamp"),
    )

    centre_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("centres.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    camera_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("cameras.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
        comment="UTC capture timestamp for this camera health sample",
    )
    schema_version: Mapped[str] = mapped_column(String(16), default="1.0", nullable=False)
    health_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    frame_captured: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    frame_quality: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    brightness_score: Mapped[float] = mapped_column(Float, nullable=False)
    mean_luminance: Mapped[float] = mapped_column(Float, nullable=False)
    sharpness_score: Mapped[float] = mapped_column(Float, nullable=False)
    laplacian_variance: Mapped[float] = mapped_column(Float, nullable=False)
    dark_pixel_ratio: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    texture_std: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    black_frame_detected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    blurred_detected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    obstruction_suspected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    scene_change_score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    scene_change_detected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    frame_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    perceptual_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)
    repeated_frame_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    loop_suspected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    reason_codes: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        default=list,
        nullable=False,
    )
    details: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        default=dict,
        nullable=False,
    )

    centre: Mapped["Centre"] = relationship("Centre")
    camera: Mapped["Camera"] = relationship("Camera", back_populates="health_observations")

    def __repr__(self) -> str:
        return (
            f"<CameraHealthObservation camera_id={self.camera_id} ts={self.timestamp.isoformat()} "
            f"status={self.health_status}>"
        )
