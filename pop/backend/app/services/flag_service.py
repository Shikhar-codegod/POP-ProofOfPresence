"""Flag lifecycle and audit history service with row-level concurrency locking."""

import logging
import uuid

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.base import utc_now
from app.models.flag import Flag, FlagAuditLog, FlagSeverity, FlagStatus
from app.models.user import User, UserRole
from app.schemas.flag import (
    FlagAuditLogResponse,
    FlagDetailResponse,
    FlagListPaginated,
    FlagWithAuditResponse,
)

logger = logging.getLogger("pop.services.flags")

# Closed terminal states cannot transition again to preserve audit integrity
TERMINAL_FLAG_STATUSES: frozenset[FlagStatus] = frozenset(
    {FlagStatus.FALSE_POSITIVE, FlagStatus.RESOLVED}
)
ASSIGNABLE_ROLES: frozenset[UserRole] = frozenset({UserRole.ADMIN, UserRole.INSPECTOR})


def _serialize_flag_with_audit(flag: Flag) -> FlagWithAuditResponse:
    """Serialize Flag ORM entity with chronologically sorted audit log entries."""
    sorted_logs = sorted(flag.audit_logs, key=lambda entry: (entry.created_at, str(entry.id)))
    audit_items = [
        FlagAuditLogResponse(
            id=entry.id,
            flag_id=entry.flag_id,
            actor_user_id=entry.actor_user_id,
            actor_email=entry.actor_user.email if entry.actor_user else None,
            action=entry.action,
            previous_status=entry.previous_status,
            new_status=entry.new_status,
            note=entry.note,
            created_at=entry.created_at,
        )
        for entry in sorted_logs
    ]

    return FlagWithAuditResponse(
        id=flag.id,
        centre_id=flag.centre_id,
        camera_id=flag.camera_id,
        flag_type=flag.flag_type,
        severity=flag.severity,
        status=flag.status,
        description=flag.description,
        date=flag.date,
        official_count=flag.official_count,
        observed_count=flag.observed_count,
        assigned_to_id=flag.assigned_to_id,
        resolution_note=flag.resolution_note,
        resolved_at=flag.resolved_at,
        created_at=flag.created_at,
        updated_at=flag.updated_at,
        audit_logs=audit_items,
    )


async def _load_flag_with_audit(db: AsyncSession, flag_id: uuid.UUID) -> Flag:
    """Reload flag and eager-loaded audit logs + actors cleanly in async session."""
    query = (
        select(Flag)
        .where(Flag.id == flag_id)
        .options(selectinload(Flag.audit_logs).selectinload(FlagAuditLog.actor_user))
        .execution_options(populate_existing=True)
    )
    res = await db.execute(query)
    flag = res.scalar_one_or_none()
    if not flag:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "FLAG_NOT_FOUND", "message": f"Flag {flag_id} does not exist."}},
        )
    return flag


async def _lock_flag_for_update(db: AsyncSession, flag_id: uuid.UUID) -> Flag:
    """Acquire a PostgreSQL FOR UPDATE row lock on a flag before transitioning state."""
    res = await db.execute(
        select(Flag)
        .where(Flag.id == flag_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    flag = res.scalar_one_or_none()
    if not flag:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "FLAG_NOT_FOUND", "message": f"Flag {flag_id} does not exist."}},
        )
    return flag


def _raise_invalid_transition(current_status: FlagStatus, action_name: str, allowed: tuple[FlagStatus, ...]) -> None:
    """Raise structured 400 error for disallowed flag lifecycle transitions."""
    allowed_names = [s.value for s in allowed]
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "error": {
                "code": "INVALID_STATUS_TRANSITION",
                "message": (
                    f"Cannot perform '{action_name}' when flag status is '{current_status.value}'. "
                    f"Allowed statuses: {allowed_names}."
                ),
            }
        },
    )


async def list_flags(
    db: AsyncSession,
    centre_id: uuid.UUID | None = None,
    flag_status: FlagStatus | None = None,
    severity: FlagSeverity | None = None,
    flag_type: str | None = None,
    assigned_to_id: uuid.UUID | None = None,
    limit: int = 50,
    offset: int = 0,
) -> FlagListPaginated:
    """List and filter flags across centres with deterministic pagination."""
    base_query = select(Flag)
    count_query = select(func.count(Flag.id))

    if centre_id is not None:
        base_query = base_query.where(Flag.centre_id == centre_id)
        count_query = count_query.where(Flag.centre_id == centre_id)

    if flag_status is not None:
        base_query = base_query.where(Flag.status == flag_status)
        count_query = count_query.where(Flag.status == flag_status)

    if severity is not None:
        base_query = base_query.where(Flag.severity == severity)
        count_query = count_query.where(Flag.severity == severity)

    if flag_type is not None and flag_type.strip():
        clean_type = flag_type.strip()
        base_query = base_query.where(Flag.flag_type == clean_type)
        count_query = count_query.where(Flag.flag_type == clean_type)

    if assigned_to_id is not None:
        base_query = base_query.where(Flag.assigned_to_id == assigned_to_id)
        count_query = count_query.where(Flag.assigned_to_id == assigned_to_id)

    total = (await db.execute(count_query)).scalar_one()

    query = (
        base_query.order_by(Flag.created_at.desc(), Flag.id.asc())
        .offset(offset)
        .limit(limit)
    )
    items = list((await db.execute(query)).scalars().all())

    return FlagListPaginated(
        items=[FlagDetailResponse.model_validate(item) for item in items],
        total=total,
    )


async def get_flag_with_audit(db: AsyncSession, flag_id: uuid.UUID) -> FlagWithAuditResponse:
    """Retrieve a single flag along with its complete chronological audit log."""
    flag = await _load_flag_with_audit(db, flag_id)
    return _serialize_flag_with_audit(flag)


async def assign_flag(
    db: AsyncSession,
    flag_id: uuid.UUID,
    assignee_user_id: uuid.UUID,
    actor: User,
    note: str | None = None,
) -> FlagWithAuditResponse:
    """Assign (or reassign) an OPEN/ASSIGNED flag to an active admin or inspector."""
    flag = await _lock_flag_for_update(db, flag_id)

    allowed = (FlagStatus.OPEN, FlagStatus.ASSIGNED)
    if flag.status not in allowed:
        _raise_invalid_transition(flag.status, "assign", allowed)

    assignee_res = await db.execute(select(User).where(User.id == assignee_user_id))
    assignee = assignee_res.scalar_one_or_none()
    if not assignee:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "USER_NOT_FOUND", "message": f"Assignee user {assignee_user_id} not found."}},
        )

    if not assignee.is_active or assignee.role not in ASSIGNABLE_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "INVALID_ASSIGNEE",
                    "message": "Flag assignee must be an active user with role 'admin' or 'inspector'.",
                }
            },
        )

    prev_status = flag.status
    action_name = "REASSIGNED" if prev_status == FlagStatus.ASSIGNED else "ASSIGNED"

    flag.assigned_to_id = assignee.id
    flag.status = FlagStatus.ASSIGNED
    flag.updated_at = utc_now()

    audit_note = f"Assigned to {assignee.email}."
    if note:
        audit_note = f"{audit_note} Note: {note}"

    db.add(
        FlagAuditLog(
            flag_id=flag.id,
            actor_user_id=actor.id,
            action=action_name,
            previous_status=prev_status.value,
            new_status=FlagStatus.ASSIGNED.value,
            note=audit_note,
        )
    )
    await db.flush()

    reloaded = await _load_flag_with_audit(db, flag.id)
    return _serialize_flag_with_audit(reloaded)


async def confirm_flag(
    db: AsyncSession,
    flag_id: uuid.UUID,
    actor: User,
    note: str | None = None,
) -> FlagWithAuditResponse:
    """Confirm an OPEN/ASSIGNED flag as a verified genuine anomaly."""
    flag = await _lock_flag_for_update(db, flag_id)

    allowed = (FlagStatus.OPEN, FlagStatus.ASSIGNED)
    if flag.status not in allowed:
        _raise_invalid_transition(flag.status, "confirm", allowed)

    prev_status = flag.status
    flag.status = FlagStatus.CONFIRMED
    flag.updated_at = utc_now()

    db.add(
        FlagAuditLog(
            flag_id=flag.id,
            actor_user_id=actor.id,
            action="CONFIRMED",
            previous_status=prev_status.value,
            new_status=FlagStatus.CONFIRMED.value,
            note=note or "Confirmed as genuine anomaly.",
        )
    )
    await db.flush()

    reloaded = await _load_flag_with_audit(db, flag.id)
    return _serialize_flag_with_audit(reloaded)


async def _close_flag(
    db: AsyncSession,
    flag_id: uuid.UUID,
    actor: User,
    target_status: FlagStatus,
    note: str,
) -> FlagWithAuditResponse:
    """Shared transactional closure transition for FALSE_POSITIVE and RESOLVED."""
    flag = await _lock_flag_for_update(db, flag_id)

    allowed = (FlagStatus.OPEN, FlagStatus.ASSIGNED, FlagStatus.CONFIRMED)
    if flag.status not in allowed:
        _raise_invalid_transition(flag.status, target_status.value.lower(), allowed)

    now = utc_now()
    prev_status = flag.status
    flag.status = target_status
    flag.resolution_note = note
    flag.resolved_at = now
    flag.updated_at = now

    db.add(
        FlagAuditLog(
            flag_id=flag.id,
            actor_user_id=actor.id,
            action=target_status.value,
            previous_status=prev_status.value,
            new_status=target_status.value,
            note=note,
        )
    )
    await db.flush()

    reloaded = await _load_flag_with_audit(db, flag.id)
    return _serialize_flag_with_audit(reloaded)


async def mark_flag_false_positive(
    db: AsyncSession,
    flag_id: uuid.UUID,
    actor: User,
    note: str,
) -> FlagWithAuditResponse:
    """Mark an active flag as FALSE_POSITIVE with a mandatory explanatory note."""
    return await _close_flag(
        db=db,
        flag_id=flag_id,
        actor=actor,
        target_status=FlagStatus.FALSE_POSITIVE,
        note=note,
    )


async def resolve_flag(
    db: AsyncSession,
    flag_id: uuid.UUID,
    actor: User,
    note: str,
) -> FlagWithAuditResponse:
    """Resolve an active flag after remediation with a mandatory resolution note."""
    return await _close_flag(
        db=db,
        flag_id=flag_id,
        actor=actor,
        target_status=FlagStatus.RESOLVED,
        note=note,
    )
