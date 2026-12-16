"""AttendanceImport model for auditing admin CSV uploads and downstream rule evaluation."""

import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.user import User


class AttendanceImport(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Audit record tracking each admin official-attendance CSV upload and rule-engine status."""

    __tablename__ = "attendance_imports"

    uploaded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    evaluation_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    total_rows: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    inserted_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    unchanged_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    flags_created: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    flags_refreshed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_summary: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        default=list,
        nullable=False,
    )
    evaluation_errors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        default=list,
        nullable=False,
    )

    uploaded_by: Mapped["User | None"] = relationship("User", foreign_keys=[uploaded_by_id])

    def __repr__(self) -> str:
        return (
            f"<AttendanceImport id={self.id} filename={self.filename} "
            f"status={self.status} eval_status={self.evaluation_status}>"
        )
