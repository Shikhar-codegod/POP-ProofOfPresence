"""Pydantic schemas for anomaly flags, lifecycle actions, and audit history."""

import uuid
from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, Field

from app.models.flag import FlagSeverity, FlagStatus


def _strip_string(value: object) -> object:
    """Strip surrounding whitespace from string inputs before length validation."""
    if isinstance(value, str):
        return value.strip()
    return value


def _strip_optional_string(value: object) -> object:
    """Strip optional string inputs and normalize blank strings to None."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned if cleaned else None
    return value


RequiredTrimmedNote = Annotated[
    str,
    BeforeValidator(_strip_string),
    Field(
        ...,
        min_length=5,
        max_length=1000,
        description="Mandatory explanatory note (at least 5 non-whitespace characters after trimming)",
    ),
]

OptionalTrimmedNote = Annotated[
    str | None,
    BeforeValidator(_strip_optional_string),
    Field(
        default=None,
        max_length=1000,
        description="Optional explanatory note",
    ),
]


class FlagItemResponse(BaseModel):
    """Serialized flag item conforming to POP API contract Section 6.1."""

    id: uuid.UUID
    camera_id: uuid.UUID | None = None
    flag_type: str
    severity: FlagSeverity
    description: str
    date: date
    official_count: int | None = None
    observed_count: int | None = None
    status: FlagStatus
    created_at: datetime

    model_config = {"from_attributes": True}


class CentreFlagsResponse(BaseModel):
    """Response envelope for GET /api/v1/centres/{id}/flags."""

    centre_id: uuid.UUID
    flags: list[FlagItemResponse] = Field(default_factory=list)


class FlagDetailResponse(BaseModel):
    """Complete flag payload including assignment and resolution metadata."""

    id: uuid.UUID
    centre_id: uuid.UUID
    camera_id: uuid.UUID | None = None
    flag_type: str
    severity: FlagSeverity
    status: FlagStatus
    description: str
    date: date
    official_count: int | None = None
    observed_count: int | None = None
    assigned_to_id: uuid.UUID | None = None
    resolution_note: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class FlagAuditLogResponse(BaseModel):
    """Serialized immutable audit log entry for a flag."""

    id: uuid.UUID
    flag_id: uuid.UUID
    actor_user_id: uuid.UUID | None = None
    actor_email: str | None = None
    action: str
    previous_status: str | None = None
    new_status: str
    note: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class FlagWithAuditResponse(FlagDetailResponse):
    """Flag details paired with chronological audit log history."""

    audit_logs: list[FlagAuditLogResponse] = Field(default_factory=list)


class FlagListPaginated(BaseModel):
    """Paginated response envelope for GET /api/v1/flags."""

    items: list[FlagDetailResponse] = Field(default_factory=list)
    total: int


class FlagAssignRequest(BaseModel):
    """Payload to assign or reassign an open flag to an investigator/admin."""

    assignee_user_id: uuid.UUID
    note: OptionalTrimmedNote = None


class FlagConfirmRequest(BaseModel):
    """Payload to confirm an anomaly flag as genuine."""

    note: OptionalTrimmedNote = None


class FlagNoteRequiredRequest(BaseModel):
    """Payload requiring a mandatory trimmed note (FALSE_POSITIVE / RESOLVED)."""

    note: RequiredTrimmedNote
