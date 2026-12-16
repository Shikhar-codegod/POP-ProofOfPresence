"""Configurable attendance discrepancy rule engine and deduplicated flag persistence.

All evaluation functions in Module 2.2 are explicit async service entrypoints;
no background scheduler or automatic ingestion trigger is wired in this module.
"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.attendance_record import AttendanceRecord
from app.models.base import utc_now
from app.models.centre import Centre
from app.models.flag import ACTIVE_FLAG_STATUSES, Flag, FlagAuditLog, FlagSeverity, FlagStatus
from app.schemas.flag import CentreFlagsResponse, FlagItemResponse
from app.services.aggregation_service import (
    InferredSessionObservation,
    InferredSessionStatus,
    aggregate_centre_inferred_sessions_for_date,
)

logger = logging.getLogger("pop.services.rule_engine")

GHOST_ATTENDANCE_MISMATCH = "GHOST_ATTENDANCE_MISMATCH"


@dataclass(frozen=True)
class EvaluatedSessionPoint:
    """One verified inferred session paired strictly against same-date official attendance."""

    session_date: date
    inferred_session_id: str
    window_start: datetime
    window_end: datetime
    official_count: int
    observed_count: int
    ratio_pct: float


@dataclass(frozen=True)
class AttendanceMismatchEvaluation:
    """Outcome of evaluating consecutive verified inferred sessions for a centre."""

    triggered: bool
    qualifying_streak: list[EvaluatedSessionPoint]
    anchor_date: date | None
    anchor_official_count: int | None
    anchor_observed_count: int | None
    description: str | None
    ignored_unverified_or_incomplete: int
    ignored_missing_attendance: int
    compliant_resets: int


@dataclass(frozen=True)
class FlagPersistenceResult:
    """Result of creating or refreshing a deduplicated active flag."""

    flag: Flag | None
    created: bool
    refreshed: bool
    evaluation: AttendanceMismatchEvaluation


def detect_consecutive_ghost_attendance_streak(
    sessions: Sequence[InferredSessionObservation],
    attendance_by_date: dict[date, int],
    ratio_threshold: float = settings.ATTENDANCE_RATIO_THRESHOLD,
    min_low_sessions: int = settings.ATTENDANCE_MIN_LOW_SESSIONS,
) -> AttendanceMismatchEvaluation:
    """Evaluate verified inferred sessions chronologically for >= K consecutive < threshold violations.

    Rules:
        - Deterministic sort by `(window_start, window_end, inferred_session_id)`.
        - Each session is paired strictly with `attendance_by_date` for `session.window_start.date()`.
        - UNVERIFIED, INCOMPLETE, NO_CAMERAS, or dates without positive official attendance are ignored
          (neither extending nor resetting the streak).
        - Compliant VERIFIED sessions (`observed >= ratio_threshold * official`) reset the streak.
        - Violating VERIFIED sessions (`observed < ratio_threshold * official`) extend the streak.
        - Flag `official_count` and `observed_count` always come from the same anchor date (`streak[-1]`).
    """
    ordered_sessions = sorted(
        sessions,
        key=lambda obs: (obs.window_start, obs.window_end, obs.inferred_session_id),
    )

    threshold_dec = Decimal(str(ratio_threshold))
    current_streak: list[EvaluatedSessionPoint] = []
    latest_qualifying_streak: list[EvaluatedSessionPoint] = []
    ignored_unverified = 0
    ignored_missing_att = 0
    compliant_resets = 0

    for obs in ordered_sessions:
        if obs.status != InferredSessionStatus.VERIFIED or not obs.is_verified or obs.observed_count is None:
            ignored_unverified += 1
            continue

        session_date = obs.window_start.date()
        official_count = attendance_by_date.get(session_date)
        if official_count is None or official_count <= 0:
            ignored_missing_att += 1
            continue

        observed_dec = Decimal(obs.observed_count)
        cutoff_dec = threshold_dec * Decimal(official_count)
        ratio_pct = round((obs.observed_count / official_count) * 100.0, 1)

        if observed_dec < cutoff_dec:
            current_streak.append(
                EvaluatedSessionPoint(
                    session_date=session_date,
                    inferred_session_id=obs.inferred_session_id,
                    window_start=obs.window_start,
                    window_end=obs.window_end,
                    official_count=official_count,
                    observed_count=obs.observed_count,
                    ratio_pct=ratio_pct,
                )
            )
            if len(current_streak) >= min_low_sessions:
                latest_qualifying_streak = list(current_streak)
        else:
            if current_streak:
                compliant_resets += 1
            current_streak = []

    if not latest_qualifying_streak:
        return AttendanceMismatchEvaluation(
            triggered=False,
            qualifying_streak=[],
            anchor_date=None,
            anchor_official_count=None,
            anchor_observed_count=None,
            description=None,
            ignored_unverified_or_incomplete=ignored_unverified,
            ignored_missing_attendance=ignored_missing_att,
            compliant_resets=compliant_resets,
        )

    anchor_date = latest_qualifying_streak[-1].session_date
    anchor_official = latest_qualifying_streak[-1].official_count
    anchor_observed = max(
        pt.observed_count for pt in latest_qualifying_streak if pt.session_date == anchor_date
    )

    threshold_pct = round(ratio_threshold * 100)
    discrepancy_pct = round(((anchor_official - anchor_observed) / anchor_official) * 100.0, 1)
    comparisons_summary = ", ".join(
        f"{pt.window_start.strftime('%Y-%m-%d %H:%MZ')}: {pt.observed_count}/{pt.official_count} ({pt.ratio_pct}%)"
        for pt in latest_qualifying_streak
    )

    description = (
        f"Ghost attendance mismatch across {len(latest_qualifying_streak)} consecutive verified inferred "
        f"sessions below {threshold_pct}% threshold (min required: {min_low_sessions}): "
        f"[{comparisons_summary}]. Anchor date {anchor_date.isoformat()} peak observed: "
        f"{anchor_observed} vs official {anchor_official} ({discrepancy_pct}% discrepancy)."
    )

    return AttendanceMismatchEvaluation(
        triggered=True,
        qualifying_streak=latest_qualifying_streak,
        anchor_date=anchor_date,
        anchor_official_count=anchor_official,
        anchor_observed_count=anchor_observed,
        description=description,
        ignored_unverified_or_incomplete=ignored_unverified,
        ignored_missing_attendance=ignored_missing_att,
        compliant_resets=compliant_resets,
    )


async def upsert_active_flag(
    db: AsyncSession,
    centre_id: uuid.UUID,
    flag_type: str,
    severity: FlagSeverity,
    description: str,
    target_date: date,
    official_count: int | None,
    observed_count: int | None,
    camera_id: uuid.UUID | None = None,
) -> tuple[Flag, bool]:
    """Create a new OPEN flag or refresh an existing active flag (deduplication)."""
    cam_filter = Flag.camera_id.is_(None) if camera_id is None else Flag.camera_id == camera_id
    existing_query = select(Flag).where(
        Flag.centre_id == centre_id,
        Flag.flag_type == flag_type,
        cam_filter,
        Flag.status.in_(ACTIVE_FLAG_STATUSES),
    )
    existing_res = await db.execute(existing_query)
    existing = existing_res.scalar_one_or_none()

    if existing is not None:
        prev_status = existing.status.value
        existing.severity = severity
        existing.description = description
        existing.date = target_date
        existing.official_count = official_count
        existing.observed_count = observed_count
        existing.updated_at = utc_now()

        audit_entry = FlagAuditLog(
            flag_id=existing.id,
            actor_user_id=None,
            action="REFRESHED_BY_RULE_ENGINE",
            previous_status=prev_status,
            new_status=prev_status,
            note=f"Deduplicated rule evaluation refreshed counts for {target_date.isoformat()}.",
        )
        db.add(audit_entry)
        await db.flush()
        await db.refresh(existing)
        return existing, False

    new_flag = Flag(
        centre_id=centre_id,
        camera_id=camera_id,
        flag_type=flag_type,
        severity=severity,
        status=FlagStatus.OPEN,
        description=description,
        date=target_date,
        official_count=official_count,
        observed_count=observed_count,
    )
    db.add(new_flag)
    await db.flush()
    await db.refresh(new_flag)

    audit_entry = FlagAuditLog(
        flag_id=new_flag.id,
        actor_user_id=None,
        action="CREATED_BY_RULE_ENGINE",
        previous_status=None,
        new_status=FlagStatus.OPEN.value,
        note=description,
    )
    db.add(audit_entry)
    await db.flush()
    return new_flag, True


async def _ensure_centre_exists(db: AsyncSession, centre_id: uuid.UUID) -> Centre:
    res = await db.execute(select(Centre).where(Centre.id == centre_id))
    centre = res.scalar_one_or_none()
    if not centre:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "CENTRE_NOT_FOUND", "message": f"Centre {centre_id} does not exist."}},
        )
    return centre


async def evaluate_centre_attendance_for_date(
    db: AsyncSession,
    centre_id: uuid.UUID,
    target_date: date,
    ratio_threshold: float = settings.ATTENDANCE_RATIO_THRESHOLD,
    min_low_sessions: int = settings.ATTENDANCE_MIN_LOW_SESSIONS,
) -> FlagPersistenceResult:
    """Explicitly evaluate verified inferred sessions against official attendance for one UTC date."""
    await _ensure_centre_exists(db, centre_id)

    att_res = await db.execute(
        select(AttendanceRecord).where(
            AttendanceRecord.centre_id == centre_id,
            AttendanceRecord.date == target_date,
        )
    )
    att = att_res.scalar_one_or_none()
    attendance_by_date = {att.date: att.official_present_count} if att else {}

    daily_result = await aggregate_centre_inferred_sessions_for_date(
        db=db,
        centre_id=centre_id,
        target_date=target_date,
    )

    evaluation = detect_consecutive_ghost_attendance_streak(
        sessions=daily_result.inferred_sessions,
        attendance_by_date=attendance_by_date,
        ratio_threshold=ratio_threshold,
        min_low_sessions=min_low_sessions,
    )

    if not evaluation.triggered or evaluation.anchor_date is None or evaluation.description is None:
        return FlagPersistenceResult(flag=None, created=False, refreshed=False, evaluation=evaluation)

    flag, created = await upsert_active_flag(
        db=db,
        centre_id=centre_id,
        flag_type=GHOST_ATTENDANCE_MISMATCH,
        severity=FlagSeverity.HIGH,
        description=evaluation.description,
        target_date=evaluation.anchor_date,
        official_count=evaluation.anchor_official_count,
        observed_count=evaluation.anchor_observed_count,
    )
    return FlagPersistenceResult(
        flag=flag,
        created=created,
        refreshed=not created,
        evaluation=evaluation,
    )


async def evaluate_centre_attendance(
    db: AsyncSession,
    centre_id: uuid.UUID,
    as_of_date: date | None = None,
    lookback_days: int = settings.ATTENDANCE_LOOKBACK_DAYS,
    ratio_threshold: float = settings.ATTENDANCE_RATIO_THRESHOLD,
    min_low_sessions: int = settings.ATTENDANCE_MIN_LOW_SESSIONS,
) -> FlagPersistenceResult:
    """Explicitly evaluate a centre's inferred sessions across a rolling UTC lookback window."""
    await _ensure_centre_exists(db, centre_id)

    end_date = as_of_date or datetime.now(UTC).date()
    start_date = end_date - timedelta(days=lookback_days - 1)

    att_res = await db.execute(
        select(AttendanceRecord).where(
            AttendanceRecord.centre_id == centre_id,
            AttendanceRecord.date >= start_date,
            AttendanceRecord.date <= end_date,
        )
    )
    attendance_records = list(att_res.scalars().all())
    attendance_by_date = {a.date: a.official_present_count for a in attendance_records}

    all_sessions: list[InferredSessionObservation] = []
    for offset in range(lookback_days):
        day = start_date + timedelta(days=offset)
        daily = await aggregate_centre_inferred_sessions_for_date(
            db=db,
            centre_id=centre_id,
            target_date=day,
        )
        all_sessions.extend(daily.inferred_sessions)

    evaluation = detect_consecutive_ghost_attendance_streak(
        sessions=all_sessions,
        attendance_by_date=attendance_by_date,
        ratio_threshold=ratio_threshold,
        min_low_sessions=min_low_sessions,
    )

    if not evaluation.triggered or evaluation.anchor_date is None or evaluation.description is None:
        return FlagPersistenceResult(flag=None, created=False, refreshed=False, evaluation=evaluation)

    flag, created = await upsert_active_flag(
        db=db,
        centre_id=centre_id,
        flag_type=GHOST_ATTENDANCE_MISMATCH,
        severity=FlagSeverity.HIGH,
        description=evaluation.description,
        target_date=evaluation.anchor_date,
        official_count=evaluation.anchor_official_count,
        observed_count=evaluation.anchor_observed_count,
    )
    return FlagPersistenceResult(
        flag=flag,
        created=created,
        refreshed=not created,
        evaluation=evaluation,
    )


async def get_centre_flags(
    db: AsyncSession,
    centre_id: uuid.UUID,
) -> CentreFlagsResponse:
    """Read persisted flags for a centre strictly read-only without mutating DB state."""
    await _ensure_centre_exists(db, centre_id)

    res = await db.execute(
        select(Flag)
        .where(Flag.centre_id == centre_id)
        .order_by(Flag.created_at.desc(), Flag.id.asc())
    )
    flags = list(res.scalars().all())

    return CentreFlagsResponse(
        centre_id=centre_id,
        flags=[FlagItemResponse.model_validate(f) for f in flags],
    )
