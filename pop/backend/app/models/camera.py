"""Camera model representing a CCTV sensor installed at a skilling centre."""

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.camera_health import CameraHealthObservation
    from app.models.centre import Centre
    from app.models.device_key import DeviceKey
    from app.models.reading import Reading


class CameraCoverageType(str, enum.Enum):
    """Verified physical field-of-view relationship for a camera within a centre."""

    UNKNOWN = "unknown"
    SEPARATE = "separate"
    OVERLAPPING = "overlapping"


class Camera(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """CCTV camera / sensor node stationed at a training centre classroom or lab."""

    __tablename__ = "cameras"

    centre_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("centres.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    rtsp_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    location_description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    coverage_type: Mapped[CameraCoverageType] = mapped_column(
        Enum(
            CameraCoverageType,
            name="camera_coverage_type_enum",
            values_callable=lambda x: [e.value for e in x],
        ),
        default=CameraCoverageType.UNKNOWN,
        server_default=CameraCoverageType.UNKNOWN.value,
        nullable=False,
        index=True,
    )
    coverage_zone: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_telemetry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    __table_args__ = (
        Index(
            "uq_cameras_separate_zone",
            centre_id,
            func.lower(func.btrim(coverage_zone)),
            unique=True,
            postgresql_where=text(
                "coverage_type = 'separate' AND is_active = true AND coverage_zone IS NOT NULL"
            ),
        ),
    )

    # Relationships
    centre: Mapped["Centre"] = relationship("Centre", back_populates="cameras")
    readings: Mapped[list["Reading"]] = relationship(
        "Reading", back_populates="camera", cascade="all, delete-orphan"
    )
    device_keys: Mapped[list["DeviceKey"]] = relationship(
        "DeviceKey", back_populates="camera"
    )
    health_observations: Mapped[list["CameraHealthObservation"]] = relationship(
        "CameraHealthObservation", back_populates="camera", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return (
            f"<Camera id={self.id} name={self.name} centre_id={self.centre_id} "
            f"coverage_type={self.coverage_type.value}>"
        )
