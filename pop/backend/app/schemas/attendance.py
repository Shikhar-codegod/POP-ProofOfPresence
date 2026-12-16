"""Pydantic schemas for admin official-attendance CSV import and audit history."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class AttendanceImportRowError(BaseModel):
    """Row-level validation error produced while parsing an uploaded CSV."""

    row_number: int
    centre_code: str | None = None
    date: str | None = None
    error_code: str
    message: str


class AttendanceEvaluationError(BaseModel):
    """Per-target rule evaluation error captured after attendance ingestion."""

    centre_id: str
    date: str
    message: str


class AttendanceImportResponse(BaseModel):
    """Response returned after POST /api/v1/attendance/import."""

    import_id: uuid.UUID
    filename: str
    status: str
    evaluation_status: str
    total_rows: int
    inserted_count: int
    updated_count: int
    unchanged_count: int
    failed_count: int
    flags_created: int
    flags_refreshed: int
    errors: list[AttendanceImportRowError] = Field(default_factory=list)
    evaluation_errors: list[AttendanceEvaluationError] = Field(default_factory=list)
    evaluation_task_ids: list[str] = Field(default_factory=list)
    created_at: datetime


class AttendanceImportHistoryItem(BaseModel):
    """Serialized audit history entry for GET /api/v1/attendance/imports."""

    id: uuid.UUID
    uploaded_by_id: uuid.UUID | None = None
    uploaded_by_email: str | None = None
    filename: str
    status: str
    evaluation_status: str
    total_rows: int
    inserted_count: int
    updated_count: int
    unchanged_count: int
    failed_count: int
    flags_created: int
    flags_refreshed: int
    error_summary: list[AttendanceImportRowError] = Field(default_factory=list)
    evaluation_errors: list[AttendanceEvaluationError] = Field(default_factory=list)
    created_at: datetime


class AttendanceImportListPaginated(BaseModel):
    """Paginated response envelope for GET /api/v1/attendance/imports."""

    items: list[AttendanceImportHistoryItem] = Field(default_factory=list)
    total: int
