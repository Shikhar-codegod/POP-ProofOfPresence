"""Flag lifecycle, filtering, and audit history API routes."""

import uuid

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import require_any_authenticated, require_inspector_or_admin
from app.models.flag import FlagSeverity, FlagStatus
from app.models.user import User
from app.schemas.flag import (
    FlagAssignRequest,
    FlagConfirmRequest,
    FlagListPaginated,
    FlagNoteRequiredRequest,
    FlagWithAuditResponse,
)
from app.services.flag_service import (
    assign_flag,
    confirm_flag,
    get_flag_with_audit,
    list_flags,
    mark_flag_false_positive,
    resolve_flag,
)

router = APIRouter(prefix="/flags", tags=["Flags"])


@router.get("", response_model=FlagListPaginated)
async def get_flags(
    centre_id: uuid.UUID | None = Query(None, description="Filter by centre UUID"),
    status: FlagStatus | None = Query(None, description="Filter by flag status"),
    severity: FlagSeverity | None = Query(None, description="Filter by severity"),
    flag_type: str | None = Query(None, description="Filter by flag type"),
    assigned_to_id: uuid.UUID | None = Query(None, description="Filter by assignee user UUID"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> FlagListPaginated:
    """List and filter audit flags across centres (admin, inspector, viewer)."""
    return await list_flags(
        db=db,
        centre_id=centre_id,
        flag_status=status,
        severity=severity,
        flag_type=flag_type,
        assigned_to_id=assigned_to_id,
        limit=limit,
        offset=offset,
    )


@router.get("/{flag_id}", response_model=FlagWithAuditResponse)
async def get_flag(
    flag_id: uuid.UUID,
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> FlagWithAuditResponse:
    """Retrieve flag details and chronological audit history (admin, inspector, viewer)."""
    return await get_flag_with_audit(db=db, flag_id=flag_id)


@router.post("/{flag_id}/assign", response_model=FlagWithAuditResponse)
async def assign_flag_route(
    flag_id: uuid.UUID,
    payload: FlagAssignRequest,
    current_user: User = Depends(require_inspector_or_admin),
    db: AsyncSession = Depends(get_db),
) -> FlagWithAuditResponse:
    """Assign or reassign an active OPEN/ASSIGNED flag to an active admin or inspector."""
    return await assign_flag(
        db=db,
        flag_id=flag_id,
        assignee_user_id=payload.assignee_user_id,
        actor=current_user,
        note=payload.note,
    )


@router.post("/{flag_id}/confirm", response_model=FlagWithAuditResponse)
async def confirm_flag_route(
    flag_id: uuid.UUID,
    payload: FlagConfirmRequest | None = Body(default=None),
    current_user: User = Depends(require_inspector_or_admin),
    db: AsyncSession = Depends(get_db),
) -> FlagWithAuditResponse:
    """Confirm an OPEN/ASSIGNED flag as a genuine anomaly."""
    return await confirm_flag(
        db=db,
        flag_id=flag_id,
        actor=current_user,
        note=payload.note if payload else None,
    )


@router.post("/{flag_id}/false-positive", response_model=FlagWithAuditResponse)
async def false_positive_flag_route(
    flag_id: uuid.UUID,
    payload: FlagNoteRequiredRequest,
    current_user: User = Depends(require_inspector_or_admin),
    db: AsyncSession = Depends(get_db),
) -> FlagWithAuditResponse:
    """Close an active flag as FALSE_POSITIVE with a mandatory explanatory note."""
    return await mark_flag_false_positive(
        db=db,
        flag_id=flag_id,
        actor=current_user,
        note=payload.note,
    )


@router.post("/{flag_id}/resolve", response_model=FlagWithAuditResponse)
async def resolve_flag_route(
    flag_id: uuid.UUID,
    payload: FlagNoteRequiredRequest,
    current_user: User = Depends(require_inspector_or_admin),
    db: AsyncSession = Depends(get_db),
) -> FlagWithAuditResponse:
    """Resolve and close an active flag with a mandatory resolution note."""
    return await resolve_flag(
        db=db,
        flag_id=flag_id,
        actor=current_user,
        note=payload.note,
    )
