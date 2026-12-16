"""Deterministic, read-only compliance scoring and risk ranking service (Module 2.8)."""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Literal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.models.attendance_record import AttendanceRecord
from app.models.centre import Centre
from app.models.flag import ACTIVE_FLAG_STATUSES, Flag, FlagSeverity
from app.models.reading import Reading
from app.schemas.compliance import (
    CentreComplianceListResponse,
    CentreComplianceScoreResponse,
    CentreEvidenceStatus,
    ComplianceFlagContribution,
    ComplianceRiskLevel,
)
from app.services.aggregation_service import _validate_camera_coverage

logger = logging.getLogger("pop.services.compliance")

NIL_CAMERA_UUID = uuid.UUID("00000000-0000-0000-0000-000000000000")

_SEVERITY_RANK: dict[FlagSeverity, int] = {
    FlagSeverity.HIGH: 3,
    FlagSeverity.MEDIUM: 2,
    FlagSeverity.LOW: 1,
}

_RISK_ASC_PRIORITY: dict[ComplianceRiskLevel, int] = {
    ComplianceRiskLevel.HIGH_RISK: 0,
    ComplianceRiskLevel.MODERATE_RISK: 1,
    ComplianceRiskLevel.INSUFFICIENT_EVIDENCE: 2,
    ComplianceRiskLevel.LOW_RISK: 3,
}

_RISK_DESC_PRIORITY: dict[ComplianceRiskLevel, int] = {
    ComplianceRiskLevel.LOW_RISK: 0,
    ComplianceRiskLevel.INSUFFICIENT_EVIDENCE: 1,
    ComplianceRiskLevel.MODERATE_RISK: 2,
    ComplianceRiskLevel.HIGH_RISK: 3,
}


def resolve_severity_weight(severity: FlagSeverity) -> float:
    """Return configured base penalty points for a flag severity."""
    if severity == FlagSeverity.HIGH:
        return float(settings.COMPLIANCE_WEIGHT_HIGH)
    if severity == FlagSeverity.MEDIUM:
        return float(settings.COMPLIANCE_WEIGHT_MEDIUM)
    return float(settings.COMPLIANCE_WEIGHT_LOW)


def resolve_recency_multiplier(flag_date: date, as_of_date: date) -> tuple[int, str, float]:
    """Compute `(age_days, recency_bucket, recency_weight)` for an active unresolved flag."""
    age_days = max(0, (as_of_date - flag_date).days)
    if age_days <= settings.COMPLIANCE_RECENCY_RECENT_DAYS:
        return age_days, f"RECENT_0_{settings.COMPLIANCE_RECENCY_RECENT_DAYS}D", float(settings.COMPLIANCE_RECENCY_RECENT_WEIGHT)
    if age_days <= settings.COMPLIANCE_RECENCY_MEDIUM_DAYS:
        return (
            age_days,
            f"AGING_{settings.COMPLIANCE_RECENCY_RECENT_DAYS + 1}_{settings.COMPLIANCE_RECENCY_MEDIUM_DAYS}D",
            float(settings.COMPLIANCE_RECENCY_MEDIUM_WEIGHT),
        )
    return age_days, f"CHRONIC_GT_{settings.COMPLIANCE_RECENCY_MEDIUM_DAYS}D", float(settings.COMPLIANCE_RECENCY_OLD_WEIGHT)


def classify_risk_level(
    score: float,
    evidence_status: CentreEvidenceStatus,
) -> ComplianceRiskLevel:
    """Map deterministic 0-100 score and evidence state into an advisory priority tier.

    Unverified/no-evidence centres are never labelled LOW_RISK solely because they have 0 flags.
    """
    if score < 50.0:
        return ComplianceRiskLevel.HIGH_RISK
    if score < 80.0:
        return ComplianceRiskLevel.MODERATE_RISK
    if evidence_status != CentreEvidenceStatus.VERIFIED_EVIDENCE_PRESENT:
        return ComplianceRiskLevel.INSUFFICIENT_EVIDENCE
    return ComplianceRiskLevel.LOW_RISK


def determine_evidence_status(
    centre: Centre,
    reading_count: int,
    attendance_count: int,
) -> CentreEvidenceStatus:
    """Assess whether automated verification evidence exists without penalizing missing data."""
    validation = _validate_camera_coverage(centre.cameras)
    if not validation.active_cameras or reading_count <= 0:
        return CentreEvidenceStatus.NO_EVIDENCE
    if validation.unverified_camera_ids:
        return CentreEvidenceStatus.UNVERIFIED_COVERAGE
    return CentreEvidenceStatus.VERIFIED_EVIDENCE_PRESENT


def _deduplicate_active_flags(active_flags: Sequence[Flag]) -> list[Flag]:
    """Deduplicate active alerts using the centre-scoped key matching PostgreSQL `uq_flags_active_dedup`.

    Key: `(centre_id, flag_type, COALESCE(camera_id, NIL_CAMERA_UUID))` so different centres never
    collide and centre-level flags with `camera_id IS NULL` are deduplicated consistently.
    """
    best_by_key: dict[tuple[uuid.UUID, str, uuid.UUID], Flag] = {}
    for flag in active_flags:
        normalized_cam = flag.camera_id if flag.camera_id is not None else NIL_CAMERA_UUID
        key = (flag.centre_id, flag.flag_type, normalized_cam)
        existing = best_by_key.get(key)
        if existing is None:
            best_by_key[key] = flag
            continue
        cand_rank = (_SEVERITY_RANK[flag.severity], flag.date, flag.updated_at, str(flag.id))
        cur_rank = (_SEVERITY_RANK[existing.severity], existing.date, existing.updated_at, str(existing.id))
        if cand_rank > cur_rank:
            best_by_key[key] = flag
    return list(best_by_key.values())


def compute_centre_compliance_summary(
    centre: Centre,
    flags: Sequence[Flag],
    reading_count: int,
    attendance_count: int,
    as_of_date: date,
) -> CentreComplianceScoreResponse:
    """Compute deterministic 0-100 compliance score and explainable breakdown for a centre."""
    centre_flags = [f for f in flags if f.centre_id == centre.id]
    active_raw = [f for f in centre_flags if f.status in ACTIVE_FLAG_STATUSES]
    closed_count = sum(1 for f in centre_flags if f.status not in ACTIVE_FLAG_STATUSES)
    deduped_active = _deduplicate_active_flags(active_raw)

    severity_counts: dict[str, int] = {
        FlagSeverity.HIGH.value: 0,
        FlagSeverity.MEDIUM.value: 0,
        FlagSeverity.LOW.value: 0,
    }
    contributions: list[ComplianceFlagContribution] = []
    total_penalty = 0.0

    for flag in deduped_active:
        base_w = resolve_severity_weight(flag.severity)
        age_days, bucket, recency_w = resolve_recency_multiplier(flag.date, as_of_date)
        penalty = round(base_w * recency_w, 2)
        total_penalty += penalty
        severity_counts[flag.severity.value] += 1
        contributions.append(
            ComplianceFlagContribution(
                flag_id=flag.id,
                flag_type=flag.flag_type,
                severity=flag.severity,
                status=flag.status,
                date=flag.date,
                age_days=age_days,
                recency_bucket=bucket,
                base_weight=base_w,
                recency_weight=recency_w,
                penalty_points=penalty,
            )
        )

    contributions.sort(
        key=lambda item: (-item.penalty_points, -item.age_days, item.flag_type, str(item.flag_id))
    )
    total_penalty_rounded = round(total_penalty, 2)
    score = max(0.0, round(100.0 - total_penalty_rounded, 2))
    evidence_status = determine_evidence_status(
        centre=centre,
        reading_count=reading_count,
        attendance_count=attendance_count,
    )
    risk_level = classify_risk_level(score, evidence_status)

    if not contributions:
        if evidence_status == CentreEvidenceStatus.VERIFIED_EVIDENCE_PRESENT:
            explanation = (
                f"Score {score:.1f}/100 ({risk_level.value}): 0 active unresolved flags "
                f"(excluded {closed_count} closed RESOLVED/FALSE_POSITIVE flag(s)). "
                "Verified telemetry evidence is present."
            )
        elif evidence_status == CentreEvidenceStatus.UNVERIFIED_COVERAGE:
            explanation = (
                f"Score {score:.1f}/100 ({risk_level.value}): 0 active unresolved flags; "
                "however, active camera coverage is UNKNOWN/unverified, so absence of flags "
                "is not treated as verified LOW_RISK."
            )
        else:
            explanation = (
                f"Score {score:.1f}/100 ({risk_level.value}): 0 active unresolved flags; "
                "no verified telemetry readings are available yet, so this centre is not classified as "
                "verified LOW_RISK (missing data is not treated as non-compliance)."
            )
    else:
        parts = [f"{k}={v}" for k, v in severity_counts.items() if v > 0]
        explanation = (
            f"Score {score:.1f}/100 ({risk_level.value}): {len(contributions)} active unresolved flag(s) "
            f"[{', '.join(parts)}] deducted {total_penalty_rounded:.2f} point(s) from baseline 100.0 "
            f"(excluded {closed_count} closed flag(s))."
        )

    return CentreComplianceScoreResponse(
        centre_id=centre.id,
        centre_code=centre.code,
        centre_name=centre.name,
        state=centre.state,
        district=centre.district,
        is_active=centre.is_active,
        compliance_score=score,
        risk_level=risk_level,
        evidence_status=evidence_status,
        active_flag_count=len(contributions),
        excluded_closed_flag_count=closed_count,
        total_penalty_applied=total_penalty_rounded,
        severity_breakdown=severity_counts,
        contributing_flags=contributions,
        explanation=explanation,
        as_of_date=as_of_date,
        scored_at=datetime.now(UTC),
    )


def _resolve_as_of_date(as_of_date: date | None) -> date:
    today_utc = datetime.now(UTC).date()
    if as_of_date is None:
        return today_utc
    if as_of_date > today_utc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "INVALID_SCORING_DATE",
                    "message": f"as_of_date '{as_of_date.isoformat()}' cannot be in the future.",
                }
            },
        )
    return as_of_date


async def get_centre_compliance_score(
    db: AsyncSession,
    centre_id: uuid.UUID,
    as_of_date: date | None = None,
) -> CentreComplianceScoreResponse:
    """Read-only calculation of deterministic compliance score and breakdown for one centre."""
    resolved_date = _resolve_as_of_date(as_of_date)

    centre_res = await db.execute(
        select(Centre)
        .where(Centre.id == centre_id)
        .options(selectinload(Centre.cameras))
    )
    centre = centre_res.scalar_one_or_none()
    if not centre:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "CENTRE_NOT_FOUND", "message": f"Centre {centre_id} does not exist."}},
        )

    flags = list((await db.execute(select(Flag).where(Flag.centre_id == centre_id))).scalars().all())
    reading_count = (
        await db.execute(select(func.count(Reading.id)).where(Reading.centre_id == centre_id))
    ).scalar_one()
    attendance_count = (
        await db.execute(
            select(func.count(AttendanceRecord.id)).where(AttendanceRecord.centre_id == centre_id)
        )
    ).scalar_one()

    return compute_centre_compliance_summary(
        centre=centre,
        flags=flags,
        reading_count=reading_count,
        attendance_count=attendance_count,
        as_of_date=resolved_date,
    )


async def list_centre_compliance_scores(
    db: AsyncSession,
    state: str | None = None,
    is_active: bool | None = True,
    sort_order: Literal["asc", "desc"] = "asc",
    limit: int = 50,
    offset: int = 0,
    as_of_date: date | None = None,
) -> CentreComplianceListResponse:
    """Read-only sorted compliance risk ranking across filtered skilling centres."""
    resolved_date = _resolve_as_of_date(as_of_date)

    centre_query = select(Centre).options(selectinload(Centre.cameras))
    if state:
        centre_query = centre_query.where(Centre.state.ilike(f"%{state.strip()}%"))
    if is_active is not None:
        centre_query = centre_query.where(Centre.is_active == is_active)

    centres = list((await db.execute(centre_query)).scalars().all())
    if not centres:
        return CentreComplianceListResponse(
            items=[],
            total=0,
            sort_order=sort_order,
            as_of_date=resolved_date,
        )

    centre_ids = [c.id for c in centres]

    flags_by_centre: dict[uuid.UUID, list[Flag]] = defaultdict(list)
    for flag in (await db.execute(select(Flag).where(Flag.centre_id.in_(centre_ids)))).scalars().all():
        flags_by_centre[flag.centre_id].append(flag)

    reading_counts: dict[uuid.UUID, int] = {
        row[0]: row[1]
        for row in (
            await db.execute(
                select(Reading.centre_id, func.count(Reading.id))
                .where(Reading.centre_id.in_(centre_ids))
                .group_by(Reading.centre_id)
            )
        ).all()
    }
    attendance_counts: dict[uuid.UUID, int] = {
        row[0]: row[1]
        for row in (
            await db.execute(
                select(AttendanceRecord.centre_id, func.count(AttendanceRecord.id))
                .where(AttendanceRecord.centre_id.in_(centre_ids))
                .group_by(AttendanceRecord.centre_id)
            )
        ).all()
    }

    scored = [
        compute_centre_compliance_summary(
            centre=centre,
            flags=flags_by_centre[centre.id],
            reading_count=reading_counts.get(centre.id, 0),
            attendance_count=attendance_counts.get(centre.id, 0),
            as_of_date=resolved_date,
        )
        for centre in centres
    ]

    if sort_order == "desc":
        scored.sort(
            key=lambda item: (
                _RISK_DESC_PRIORITY[item.risk_level],
                -item.compliance_score,
                item.active_flag_count,
                item.centre_code,
                str(item.centre_id),
            )
        )
    else:
        scored.sort(
            key=lambda item: (
                _RISK_ASC_PRIORITY[item.risk_level],
                item.compliance_score,
                -item.active_flag_count,
                item.centre_code,
                str(item.centre_id),
            )
        )

    total = len(scored)
    paginated = scored[offset : offset + limit]
    return CentreComplianceListResponse(
        items=paginated,
        total=total,
        sort_order=sort_order,
        as_of_date=resolved_date,
    )
