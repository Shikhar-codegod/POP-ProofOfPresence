"""Pydantic schemas for asynchronous Celery task queuing and status inspection."""

import uuid
from datetime import date
from typing import Any

from pydantic import BaseModel


class TaskQueuedResponse(BaseModel):
    """Response returned when an evaluation job is enqueued to Celery."""

    task_id: str
    task_name: str
    status: str = "QUEUED"
    centre_id: uuid.UUID
    target_date: date | None = None
    status_url: str
    message: str


class TaskStatusResponse(BaseModel):
    """Read-only Celery task execution status returned by GET /api/v1/tasks/{task_id}."""

    task_id: str
    status: str
    ready: bool
    successful: bool | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    note: str | None = None
