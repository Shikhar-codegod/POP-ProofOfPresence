"""Read-only Celery task status inspection routes."""

import re

from celery.result import AsyncResult
from fastapi import APIRouter, Depends, HTTPException, status

from app.core.deps import require_any_authenticated
from app.models.user import User
from app.schemas.task import TaskStatusResponse
from workers.celery_app import celery_app

router = APIRouter(prefix="/tasks", tags=["Tasks"])

_CREDENTIAL_URI_RE = re.compile(r"://[^/@\s]+@")


def _sanitize_task_error(raw_exc: object) -> str:
    """Extract concise exception info without exposing credentials or full stack traces."""
    if raw_exc is None:
        return "Task failed with an unspecified error."
    exc_type = type(raw_exc).__name__ if isinstance(raw_exc, BaseException) else "TaskError"
    msg = _CREDENTIAL_URI_RE.sub("://[REDACTED]@", str(raw_exc)).strip()
    if len(msg) > 300:
        msg = msg[:297] + "..."
    return f"{exc_type}: {msg}" if msg else exc_type


@router.get("/{task_id}", response_model=TaskStatusResponse)
async def get_task_status(
    task_id: str,
    _: User = Depends(require_any_authenticated),
) -> TaskStatusResponse:
    """Inspect Celery task execution state (`PENDING`, `STARTED`, `RETRY`, `SUCCESS`, `FAILURE`).

    Strictly read-only; accessible by all authenticated roles (admin, inspector, viewer).
    """
    clean_id = task_id.strip()
    if not clean_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": {"code": "INVALID_TASK_ID", "message": "task_id cannot be empty."}},
        )

    try:
        async_res = AsyncResult(clean_id, app=celery_app)
        state = str(async_res.state)
        is_ready = async_res.ready()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error": {
                    "code": "TASK_BACKEND_UNAVAILABLE",
                    "message": f"Task status backend unavailable ({type(exc).__name__}).",
                }
            },
        ) from exc

    if state == "SUCCESS":
        raw_res = async_res.result
        res_dict = raw_res if isinstance(raw_res, dict) else {"value": raw_res}
        return TaskStatusResponse(
            task_id=clean_id,
            status=state,
            ready=True,
            successful=True,
            result=res_dict,
        )

    if state == "FAILURE":
        return TaskStatusResponse(
            task_id=clean_id,
            status=state,
            ready=True,
            successful=False,
            error=_sanitize_task_error(async_res.result),
        )

    if state == "RETRY":
        info = async_res.info
        return TaskStatusResponse(
            task_id=clean_id,
            status=state,
            ready=False,
            successful=None,
            error=_sanitize_task_error(info) if info is not None else None,
            note="Task encountered a transient error and is awaiting scheduled retry.",
        )

    note = (
        "Task is queued and waiting for a worker (Celery also reports PENDING for unknown/expired IDs)."
        if state == "PENDING"
        else None
    )
    return TaskStatusResponse(
        task_id=clean_id,
        status=state,
        ready=is_ready,
        successful=None,
        note=note,
    )
