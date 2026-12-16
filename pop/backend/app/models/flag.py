"""Flag and FlagAuditLog models for persistent anomaly detection and audit history."""

import enum
import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import Date, DateTime, Enum, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utc_now

if TYPE_CHECKING:
    from app.models.camera import Camera
    from app.models.centre import Centre
    from app.models.user import User


class FlagSeverity(str, enum.Enum):
    """Severity classification for platform discrepancy and tamper alerts."""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class FlagStatus(str, enum.Enum):
    """Lifecycle states for audit flags."""

    OPEN = "OPEN"
    ASSIGNED = "ASSIGNED"
    CONFIRMED = "CONFIRMED"
    FALSE_POSITIVE = "FALSE_POSITIVE"
    RESOLVED = "RESOLVED"


ACTIVE_FLAG_STATUSES: tuple[FlagStatus, ...] = (
    FlagStatus.OPEN,
    FlagStatus.ASSIGNED,
    FlagStatus.CONFIRMED,
)


class Flag(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Persistent discrepancy or anomaly alert generated for a skilling centre."""

    __tablename__ = "flags"

    centre_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("centres.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    camera_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("cameras.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    flag_type: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
    )
    severity: Mapped[FlagSeverity] = mapped_column(
        Enum(
            FlagSeverity,
            name="flag_severity_enum",
            values_callable=lambda x: [e.value for e in x],
        ),
        nullable=False,
        index=True,
    )
    status: Mapped[FlagStatus] = mapped_column(
        Enum(
            FlagStatus,
            name="flag_status_enum",
            values_callable=lambda x: [e.value for e in x],
        ),
        default=FlagStatus.OPEN,
        server_default=FlagStatus.OPEN.value,
        nullable=False,
        index=True,
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    official_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    observed_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    assigned_to_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
        nullable=False,
    )

    __table_args__ = (
        Index(
            "uq_flags_active_dedup",
            centre_id,
            flag_type,
            text("COALESCE(camera_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
            unique=True,
            postgresql_where=text("status IN ('OPEN', 'ASSIGNED', 'CONFIRMED')"),
        ),
    )

    # Relationships
    centre: Mapped["Centre"] = relationship("Centre", back_populates="flags")
    camera: Mapped["Camera | None"] = relationship("Camera")
    assigned_to: Mapped["User | None"] = relationship("User", foreign_keys=[assigned_to_id])
    audit_logs: Mapped[list["FlagAuditLog"]] = relationship(
        "FlagAuditLog",
        back_populates="flag",
        cascade="all, delete-orphan",
        order_by="FlagAuditLog.created_at.asc()",
    )

    def __repr__(self) -> str:
        return (
            f"<Flag id={self.id} centre_id={self.centre_id} type={self.flag_type} "
            f"severity={self.severity.value} status={self.status.value}>"
        )


class FlagAuditLog(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Immutable audit log entry tracking flag creation, refreshes, and lifecycle changes."""

    __tablename__ = "flag_audit_logs"

    flag_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("flags.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    new_status: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Relationships
    flag: Mapped["Flag"] = relationship("Flag", back_populates="audit_logs")
    actor_user: Mapped["User | None"] = relationship("User", foreign_keys=[actor_user_id])

    def __repr__(self) -> str:
        return f"<FlagAuditLog flag_id={self.flag_id} action={self.action} new_status={self.new_status}>"
