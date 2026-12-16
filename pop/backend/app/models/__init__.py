"""Models package initialization and declarative registry export."""

from app.models.attendance_import import AttendanceImport
from app.models.attendance_record import AttendanceRecord
from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.camera import Camera, CameraCoverageType
from app.models.camera_health import CameraHealthObservation
from app.models.centre import Centre
from app.models.device_key import DeviceKey
from app.models.flag import ACTIVE_FLAG_STATUSES, Flag, FlagAuditLog, FlagSeverity, FlagStatus
from app.models.reading import Reading
from app.models.sanctioned_inventory import SanctionedInventory
from app.models.user import User, UserRole

__all__ = [
    "Base",
    "TimestampMixin",
    "UUIDPrimaryKeyMixin",
    "User",
    "UserRole",
    "Centre",
    "Camera",
    "CameraCoverageType",
    "CameraHealthObservation",
    "DeviceKey",
    "Flag",
    "FlagAuditLog",
    "FlagSeverity",
    "FlagStatus",
    "ACTIVE_FLAG_STATUSES",
    "Reading",
    "SanctionedInventory",
    "AttendanceRecord",
    "AttendanceImport",
]
