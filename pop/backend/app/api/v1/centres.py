"""Skilling centres inspection and dossier API routes."""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import require_any_authenticated, require_inspector_or_admin
from app.models.centre import Centre
from app.models.user import User
from app.schemas.camera_health import CameraHealthEvaluationResponse, CentreCameraHealthResponse
from app.schemas.centre import CentreDetailResponse, CentreListPaginated
from app.schemas.compliance import CentreComplianceListResponse, CentreComplianceScoreResponse
from app.schemas.flag import CentreFlagsResponse
from app.schemas.inventory import InventoryAuditResponse, InventoryEvaluationResponse
from app.schemas.task import TaskQueuedResponse
from app.services.camera_health_service import evaluate_centre_camera_health, get_centre_camera_health
from app.services.centre_service import get_centre_by_id, list_centres
from app.services.compliance_service import get_centre_compliance_score, list_centre_compliance_scores
from app.services.inventory_service import audit_centre_inventory, evaluate_centre_inventory
from app.services.rule_engine import get_centre_flags
from workers.tasks import evaluate_attendance_task, evaluate_camera_health_task, evaluate_inventory_task

router = APIRouter(prefix="/centres", tags=["Centres"])


@router.get("", response_model=CentreListPaginated)
async def get_centres(
    state: str | None = Query(None, description="Filter by state (e.g. Haryana, Karnataka)"),
    is_active: bool | None = Query(True, description="Filter active/inactive centres"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> CentreListPaginated:
    """Retrieve list of accredited skilling centres with camera count and latest observed headcount.

    Accessible by all authenticated roles (admin, inspector, viewer).
    """
    return await list_centres(db=db, state=state, is_active=is_active, limit=limit, offset=offset)


@router.get("/compliance", response_model=CentreComplianceListResponse)
async def list_centres_compliance(
    state: str | None = Query(None, description="Filter by state (e.g. Haryana, Karnataka)"),
    is_active: bool | None = Query(True, description="Filter active/inactive centres"),
    sort_order: Literal["asc", "desc"] = Query(
        "asc",
        description="Sort centres by compliance_score ('asc' = lowest score / highest risk first, 'desc' = highest score first)",
    ),
    as_of_date: date | None = Query(None, description="Optional UTC reference date (YYYY-MM-DD)"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> CentreComplianceListResponse:
    """Rank skilling centres by deterministic compliance score (read-only advisory signal).

    Accessible by all authenticated roles (admin, inspector, viewer). Never modifies flags.
    """
    return await list_centre_compliance_scores(
        db=db,
        state=state,
        is_active=is_active,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
        as_of_date=as_of_date,
    )


@router.get("/{id}", response_model=CentreDetailResponse)
async def get_centre(
    id: uuid.UUID,
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> CentreDetailResponse:
    """Retrieve complete dossier for a centre, including installed cameras, latest readings, and inventory quotas.

    Accessible by all authenticated roles (admin, inspector, viewer).
    """
    return await get_centre_by_id(db=db, centre_id=id)


@router.get("/{id}/compliance", response_model=CentreComplianceScoreResponse)
async def get_centre_compliance(
    id: uuid.UUID,
    as_of_date: date | None = Query(None, description="Optional UTC reference date (YYYY-MM-DD)"),
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> CentreComplianceScoreResponse:
    """Retrieve deterministic compliance score and flag breakdown for a centre (read-only).

    Accessible by all authenticated roles (admin, inspector, viewer). Never modifies flags or audit history.
    """
    return await get_centre_compliance_score(db=db, centre_id=id, as_of_date=as_of_date)


@router.get("/{id}/flags", response_model=CentreFlagsResponse)
async def list_centre_flags(
    id: uuid.UUID,
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> CentreFlagsResponse:
    """Retrieve persisted anomaly and discrepancy flags for a skilling centre (read-only).

    Accessible by all authenticated roles (admin, inspector, viewer).
    """
    return await get_centre_flags(db=db, centre_id=id)


@router.get("/{id}/inventory-audit", response_model=InventoryAuditResponse)
async def get_centre_inventory_audit(
    id: uuid.UUID,
    audit_date: date | None = Query(None, description="Optional UTC audit date (YYYY-MM-DD)"),
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> InventoryAuditResponse:
    """Retrieve strictly read-only UNVERIFIED-safe inventory audit for a skilling centre.

    Accessible by all authenticated roles (admin, inspector, viewer). Never mutates flags.
    """
    return await audit_centre_inventory(db=db, centre_id=id, audit_date=audit_date)


@router.post(
    "/{id}/attendance/evaluate",
    response_model=TaskQueuedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def enqueue_centre_attendance_evaluation(
    id: uuid.UUID,
    as_of_date: date | None = Query(None, description="Optional UTC evaluation date (YYYY-MM-DD)"),
    lookback_days: int = Query(
        settings.ATTENDANCE_LOOKBACK_DAYS,
        ge=1,
        le=30,
        description="Rolling UTC lookback window in days",
    ),
    _: User = Depends(require_inspector_or_admin),
    db: AsyncSession = Depends(get_db),
) -> TaskQueuedResponse:
    """Enqueue asynchronous Module 2.2 attendance mismatch evaluation via Celery.

    Accessible strictly by admin and inspector roles. Returns HTTP 202 with task_id.
    """
    centre_res = await db.execute(select(Centre.id).where(Centre.id == id))
    if centre_res.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "CENTRE_NOT_FOUND", "message": f"Centre {id} does not exist."}},
        )

    today_utc = datetime.now(UTC).date()
    if as_of_date is not None and as_of_date > today_utc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "INVALID_EVALUATION_DATE",
                    "message": f"as_of_date '{as_of_date.isoformat()}' cannot be in the future.",
                }
            },
        )

    resolved_date = as_of_date or today_utc
    try:
        async_res = evaluate_attendance_task.delay(
            str(id),
            as_of_date=resolved_date.isoformat(),
            lookback_days=lookback_days,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error": {
                    "code": "TASK_QUEUE_UNAVAILABLE",
                    "message": f"Failed to enqueue evaluation task ({type(exc).__name__}).",
                }
            },
        ) from exc

    return TaskQueuedResponse(
        task_id=str(async_res.id),
        task_name="workers.evaluate_attendance",
        status="QUEUED",
        centre_id=id,
        target_date=resolved_date,
        status_url=f"/api/v1/tasks/{async_res.id}",
        message="Attendance mismatch evaluation queued for asynchronous background processing.",
    )


@router.post("/{id}/inventory-audit/evaluate", response_model=InventoryEvaluationResponse | TaskQueuedResponse)
async def evaluate_centre_inventory_route(
    id: uuid.UUID,
    audit_date: date | None = Query(None, description="Optional UTC audit date (YYYY-MM-DD)"),
    async_mode: bool = Query(
        False,
        description="If true, enqueue inventory evaluation in Celery and return HTTP 202 with task_id",
    ),
    _: User = Depends(require_inspector_or_admin),
    db: AsyncSession = Depends(get_db),
) -> InventoryEvaluationResponse | JSONResponse:
    """Explicit evaluation trigger creating/refreshing a deduplicated MEDIUM inventory mismatch flag.

    Preserves synchronous Module 2.5C response by default (`async_mode=false`), or enqueues
    non-blocking Celery execution returning HTTP 202 when `async_mode=true`.
    Accessible strictly by admin and inspector roles.
    """
    if async_mode:
        centre_res = await db.execute(select(Centre.id).where(Centre.id == id))
        if centre_res.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": {"code": "CENTRE_NOT_FOUND", "message": f"Centre {id} does not exist."}},
            )
        today_utc = datetime.now(UTC).date()
        if audit_date is not None and audit_date > today_utc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "INVALID_AUDIT_DATE",
                        "message": f"audit_date '{audit_date.isoformat()}' cannot be in the future.",
                    }
                },
            )
        resolved_date = audit_date or today_utc
        try:
            async_res = evaluate_inventory_task.delay(str(id), audit_date=resolved_date.isoformat())
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": {
                        "code": "TASK_QUEUE_UNAVAILABLE",
                        "message": f"Failed to enqueue inventory evaluation ({type(exc).__name__}).",
                    }
                },
            ) from exc

        queued = TaskQueuedResponse(
            task_id=str(async_res.id),
            task_name="workers.evaluate_inventory",
            status="QUEUED",
            centre_id=id,
            target_date=resolved_date,
            status_url=f"/api/v1/tasks/{async_res.id}",
            message="Inventory audit evaluation queued for asynchronous background processing.",
        )
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=queued.model_dump(mode="json"))

    return await evaluate_centre_inventory(db=db, centre_id=id, audit_date=audit_date)


@router.get("/{id}/camera-health", response_model=CentreCameraHealthResponse)
async def get_centre_camera_health_route(
    id: uuid.UUID,
    camera_id: uuid.UUID | None = Query(None, description="Optional filter by camera UUID at this centre"),
    limit: int = Query(50, ge=1, le=200),
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> CentreCameraHealthResponse:
    """Retrieve strictly read-only camera health summary and observation history for a centre."""
    return await get_centre_camera_health(db=db, centre_id=id, camera_id=camera_id, limit=limit)


@router.post("/{id}/camera-health/evaluate", response_model=CameraHealthEvaluationResponse | TaskQueuedResponse)
async def evaluate_centre_camera_health_route(
    id: uuid.UUID,
    as_of_timestamp: datetime | None = Query(
        None,
        description="Optional UTC evaluation timestamp (defaults to current UTC time; cannot be in the future)",
    ),
    async_mode: bool = Query(
        False,
        description="If true, enqueue camera health evaluation in Celery and return HTTP 202 with task_id",
    ),
    _: User = Depends(require_inspector_or_admin),
    db: AsyncSession = Depends(get_db),
) -> CameraHealthEvaluationResponse | JSONResponse:
    """Explicit evaluation trigger raising deduplicated MEDIUM camera health / offline flags."""
    if async_mode:
        centre_res = await db.execute(select(Centre.id).where(Centre.id == id))
        if centre_res.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": {"code": "CENTRE_NOT_FOUND", "message": f"Centre {id} does not exist."}},
            )
        now_utc = datetime.now(UTC)
        resolved_ts = (
            now_utc
            if as_of_timestamp is None
            else (as_of_timestamp.replace(tzinfo=UTC) if as_of_timestamp.tzinfo is None else as_of_timestamp.astimezone(UTC))
        )
        if resolved_ts > now_utc + timedelta(seconds=settings.MAX_FUTURE_TIMESTAMP_SKEW_SECONDS):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "INVALID_EVALUATION_TIMESTAMP",
                        "message": f"as_of_timestamp '{resolved_ts.isoformat()}' cannot be in the future.",
                    }
                },
            )
        try:
            async_res = evaluate_camera_health_task.delay(str(id), as_of_timestamp=resolved_ts.isoformat())
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": {
                        "code": "TASK_QUEUE_UNAVAILABLE",
                        "message": f"Failed to enqueue camera health evaluation ({type(exc).__name__}).",
                    }
                },
            ) from exc

        queued = TaskQueuedResponse(
            task_id=str(async_res.id),
            task_name="workers.evaluate_camera_health",
            status="QUEUED",
            centre_id=id,
            target_date=resolved_ts.date(),
            status_url=f"/api/v1/tasks/{async_res.id}",
            message="Camera health & offline evaluation queued for asynchronous background processing.",
        )
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=queued.model_dump(mode="json"))

    return await evaluate_centre_camera_health(db=db, centre_id=id, as_of_timestamp=as_of_timestamp)
