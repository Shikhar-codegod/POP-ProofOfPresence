"""UNVERIFIED-safe equipment inventory audit service and explicit mismatch flag evaluation.

Design guarantees:
- Only raw COCO classes ('chair', 'tv', 'laptop') matching sanctioned inventory categories
  are eligible for automated comparison; 'tv'/'laptop' are never merged into 'desktop_computer'.
- Unsupported vocational categories and legacy readings without confidence telemetry stay UNVERIFIED.
- UNKNOWN coverage and OVERLAPPING camera setups return UNVERIFIED (never trigger shortage flags).
- Missing or stale (>24h) required-camera readings return INCOMPLETE (never treated as zero).
- NONE_DETECTED observations are never treated as proof that equipment is absent.
- GET audit never creates, updates, or closes flags; flag generation occurs only on explicit evaluation.
"""

import logging
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.camera import Camera, CameraCoverageType
from app.models.centre import Centre
from app.models.flag import FlagSeverity
from app.models.reading import Reading
from app.models.sanctioned_inventory import SanctionedInventory
from app.schemas.flag import FlagDetailResponse
from app.schemas.inventory import (
    InventoryAuditResponse,
    InventoryAuditStatus,
    InventoryEvaluationResponse,
    InventoryItemAuditResponse,
)
from app.services.aggregation_service import _validate_camera_coverage, integer_median
from app.services.rule_engine import upsert_active_flag

logger = logging.getLogger("pop.services.inventory")

INVENTORY_POTENTIAL_MISMATCH = "INVENTORY_POTENTIAL_MISMATCH"
SUPPORTED_RAW_COCO_ITEMS: frozenset[str] = frozenset({"chair", "tv", "laptop"})


def _resolve_audit_window(audit_date: date | None) -> tuple[date, datetime, datetime]:
    """Compute `(resolved_date, window_start_utc, window_end_utc)` for fresh equipment telemetry."""
    now_utc = datetime.now(UTC)
    today_utc = now_utc.date()

    if audit_date is None:
        resolved_date = today_utc
        window_end = now_utc
    else:
        if audit_date > today_utc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "INVALID_AUDIT_DATE",
                        "message": f"audit_date '{audit_date.isoformat()}' cannot be in the future.",
                    }
                },
            )
        resolved_date = audit_date
        if audit_date == today_utc:
            window_end = now_utc
        else:
            window_end = datetime.combine(audit_date, time.max, tzinfo=UTC)

    window_start = window_end - timedelta(hours=settings.EQUIPMENT_STALE_HOURS)
    return resolved_date, window_start, window_end


def _evaluate_camera_item_readings(
    cam_readings: Sequence[Reading],
    item_key: str,
    min_quality: float,
    min_confidence: float,
) -> tuple[str, int | None, float | None, str]:
    """Evaluate one camera's fresh readings for a supported raw COCO equipment class.

    Returns:
        `(state, representative_count, mean_confidence, detail_note)`
        where state is one of `'OK'`, `'INCOMPLETE'`, `'UNVERIFIED'`.
    """
    if not cam_readings:
        return "INCOMPLETE", None, None, "no fresh readings within stale window"

    quality_readings = [r for r in cam_readings if r.frame_quality >= min_quality]
    if not quality_readings:
        return (
            "UNVERIFIED",
            None,
            None,
            f"all {len(cam_readings)} fresh reading(s) failed frame_quality >= {min_quality:.2f}",
        )

    confident_counts: list[int] = []
    confident_scores: list[float] = []
    low_conf_reading_count = 0
    saw_legacy = False
    saw_none_detected = False

    for reading in quality_readings:
        eq: dict[str, Any] = reading.equipment or {}
        if eq.get("schema_version") != "2.0" or not isinstance(eq.get("observations"), dict):
            saw_legacy = True
            continue

        obs = eq["observations"].get(item_key)
        if not isinstance(obs, dict):
            saw_none_detected = True
            continue

        det_status = obs.get("detection_status")
        mean_conf = obs.get("mean_confidence")
        count_val = obs.get("count")

        if det_status == "DETECTED_CONFIDENT" and isinstance(count_val, int):
            if mean_conf is None or float(mean_conf) < min_confidence:
                low_conf_reading_count += 1
            else:
                confident_counts.append(count_val)
                confident_scores.append(float(mean_conf))
        elif det_status == "LOW_CONFIDENCE":
            low_conf_reading_count += 1
        else:
            saw_none_detected = True

    if confident_counts and len(confident_counts) > low_conf_reading_count:
        rep_count = integer_median(confident_counts)
        avg_conf = round(sum(confident_scores) / len(confident_scores), 3)
        return "OK", rep_count, avg_conf, "confident readings available"

    if saw_legacy:
        return (
            "UNVERIFIED",
            None,
            None,
            "legacy flat equipment readings lack confidence telemetry",
        )
    if low_conf_reading_count > 0:
        return (
            "UNVERIFIED",
            None,
            None,
            f"detections fell below minimum confidence threshold ({min_confidence:.2f})",
        )
    if saw_none_detected:
        return (
            "UNVERIFIED",
            None,
            None,
            "NONE_DETECTED in quality frames; absence of detections is never treated as proof of absence",
        )

    return "UNVERIFIED", None, None, "no usable structured equipment evidence"


def evaluate_item_audit(
    item_type: str,
    sanctioned_quantity: int,
    cameras: Sequence[Camera],
    readings_by_camera: dict[uuid.UUID, list[Reading]],
    min_quality: float = settings.EQUIPMENT_MIN_FRAME_QUALITY,
    min_confidence: float = settings.EQUIPMENT_MIN_CONFIDENCE,
    stale_hours: int = settings.EQUIPMENT_STALE_HOURS,
    compliance_threshold: float = settings.EQUIPMENT_COMPLIANCE_THRESHOLD,
) -> InventoryItemAuditResponse:
    """Audit a single sanctioned inventory category with strict UNVERIFIED/INCOMPLETE safeguards."""
    norm_type = item_type.strip().lower()

    if norm_type not in SUPPORTED_RAW_COCO_ITEMS:
        return InventoryItemAuditResponse(
            item_type=item_type,
            sanctioned_quantity=sanctioned_quantity,
            detected_active_quantity=None,
            compliance_ratio=None,
            confidence_mean=None,
            status=InventoryAuditStatus.UNVERIFIED,
            reason=(
                f"Equipment category '{item_type}' has no verified COCO detection mapping "
                "(only raw COCO classes 'chair', 'tv', and 'laptop' are supported without custom training)."
            ),
        )

    validation = _validate_camera_coverage(cameras)
    if not validation.active_cameras:
        return InventoryItemAuditResponse(
            item_type=item_type,
            sanctioned_quantity=sanctioned_quantity,
            detected_active_quantity=None,
            compliance_ratio=None,
            confidence_mean=None,
            status=InventoryAuditStatus.UNVERIFIED,
            reason="Centre has no active cameras configured for inventory verification.",
        )

    if validation.unverified_camera_ids:
        return InventoryItemAuditResponse(
            item_type=item_type,
            sanctioned_quantity=sanctioned_quantity,
            detected_active_quantity=None,
            compliance_ratio=None,
            confidence_mean=None,
            status=InventoryAuditStatus.UNVERIFIED,
            reason=validation.reason or "Camera coverage is UNKNOWN or invalid; cannot verify centre inventory.",
        )

    # Guard: overlapping cameras produce max() estimates, not proven unique counts
    has_overlapping_zone = any(
        zone_type == CameraCoverageType.OVERLAPPING
        for zone_type, _ in validation.zone_to_cameras.values()
    )
    if has_overlapping_zone:
        return InventoryItemAuditResponse(
            item_type=item_type,
            sanctioned_quantity=sanctioned_quantity,
            detected_active_quantity=None,
            compliance_ratio=None,
            confidence_mean=None,
            status=InventoryAuditStatus.UNVERIFIED,
            reason=(
                "Centre uses OVERLAPPING camera coverage where max() across views is only an estimate; "
                "unique equipment counts cannot be established reliably without spatial object deduplication."
            ),
        )

    # All active cameras are verified SEPARATE zones -> require fresh confident readings from EVERY active camera
    missing_or_stale_cams: list[uuid.UUID] = []
    unverified_reasons: list[str] = []
    per_cam_counts: list[int] = []
    per_cam_confs: list[float] = []

    for cam in sorted(validation.active_cameras, key=lambda c: str(c.id)):
        cam_reads = readings_by_camera.get(cam.id, [])
        state, rep_count, mean_conf, note = _evaluate_camera_item_readings(
            cam_readings=cam_reads,
            item_key=norm_type,
            min_quality=min_quality,
            min_confidence=min_confidence,
        )
        if state == "INCOMPLETE":
            missing_or_stale_cams.append(cam.id)
        elif state == "UNVERIFIED":
            unverified_reasons.append(f"camera {cam.id}: {note}")
        elif rep_count is not None and mean_conf is not None:
            per_cam_counts.append(rep_count)
            per_cam_confs.append(mean_conf)

    if missing_or_stale_cams:
        missing_str = ", ".join(str(cid) for cid in missing_or_stale_cams)
        return InventoryItemAuditResponse(
            item_type=item_type,
            sanctioned_quantity=sanctioned_quantity,
            detected_active_quantity=None,
            compliance_ratio=None,
            confidence_mean=None,
            status=InventoryAuditStatus.INCOMPLETE,
            reason=(
                f"Missing or stale (>{stale_hours}h) readings for verified active camera(s) "
                f"[{missing_str}]; incomplete evidence is never treated as zero."
            ),
        )

    if unverified_reasons:
        return InventoryItemAuditResponse(
            item_type=item_type,
            sanctioned_quantity=sanctioned_quantity,
            detected_active_quantity=None,
            compliance_ratio=None,
            confidence_mean=None,
            status=InventoryAuditStatus.UNVERIFIED,
            reason="; ".join(unverified_reasons) + ".",
        )

    total_observed = sum(per_cam_counts)
    overall_conf = round(sum(per_cam_confs) / len(per_cam_confs), 3)

    if sanctioned_quantity <= 0:
        return InventoryItemAuditResponse(
            item_type=item_type,
            sanctioned_quantity=sanctioned_quantity,
            detected_active_quantity=total_observed,
            compliance_ratio=None,
            confidence_mean=overall_conf,
            status=InventoryAuditStatus.UNVERIFIED,
            reason="Sanctioned quantity is <= 0; compliance ratio cannot be computed.",
        )

    ratio = round(total_observed / sanctioned_quantity, 3)
    threshold_dec = Decimal(str(compliance_threshold))
    ratio_dec = Decimal(total_observed) / Decimal(sanctioned_quantity)
    threshold_pct = round(compliance_threshold * 100)

    if ratio_dec >= threshold_dec:
        return InventoryItemAuditResponse(
            item_type=item_type,
            sanctioned_quantity=sanctioned_quantity,
            detected_active_quantity=total_observed,
            compliance_ratio=ratio,
            confidence_mean=overall_conf,
            status=InventoryAuditStatus.VERIFIED,
            reason=(
                f"Observed median {total_observed} vs sanctioned {sanctioned_quantity} across "
                f"{len(per_cam_counts)} verified SEPARATE camera(s) ({ratio * 100:.1f}% >= {threshold_pct}% threshold)."
            ),
        )

    discrepancy = sanctioned_quantity - total_observed
    return InventoryItemAuditResponse(
        item_type=item_type,
        sanctioned_quantity=sanctioned_quantity,
        detected_active_quantity=total_observed,
        compliance_ratio=ratio,
        confidence_mean=overall_conf,
        status=InventoryAuditStatus.POTENTIAL_MISMATCH,
        reason=(
            f"Observed median {total_observed} vs sanctioned {sanctioned_quantity} ({ratio * 100:.1f}% compliance, "
            f"potential discrepancy {discrepancy}, below advisory {threshold_pct}% threshold). "
            "Requires human verification of camera FOV and occlusion."
        ),
    )


async def _load_centre_and_inventory_inputs(
    db: AsyncSession,
    centre_id: uuid.UUID,
    audit_date: date | None,
) -> tuple[Centre, date, list[Camera], list[SanctionedInventory], dict[uuid.UUID, list[Reading]]]:
    """Load centre, active/all cameras, sanctioned inventory, and fresh readings read-only."""
    centre_res = await db.execute(select(Centre).where(Centre.id == centre_id))
    centre = centre_res.scalar_one_or_none()
    if not centre:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "CENTRE_NOT_FOUND", "message": f"Centre {centre_id} does not exist."}},
        )

    resolved_date, window_start, window_end = _resolve_audit_window(audit_date)

    cam_res = await db.execute(select(Camera).where(Camera.centre_id == centre_id))
    cameras = list(cam_res.scalars().all())

    inv_res = await db.execute(
        select(SanctionedInventory)
        .where(SanctionedInventory.centre_id == centre_id)
        .order_by(SanctionedInventory.item_type.asc(), SanctionedInventory.id.asc())
    )
    raw_inventory = list(inv_res.scalars().all())

    readings_res = await db.execute(
        select(Reading)
        .where(
            Reading.centre_id == centre_id,
            Reading.timestamp >= window_start,
            Reading.timestamp <= window_end,
        )
        .order_by(Reading.timestamp.asc(), Reading.camera_id.asc())
    )
    readings_by_camera: dict[uuid.UUID, list[Reading]] = defaultdict(list)
    for reading in readings_res.scalars().all():
        readings_by_camera[reading.camera_id].append(reading)

    return centre, resolved_date, cameras, raw_inventory, readings_by_camera


def _consolidate_sanctioned_quantities(raw_inventory: Sequence[SanctionedInventory]) -> dict[str, int]:
    """Aggregate sanctioned quantities safely if multiple rows share a normalized item_type."""
    consolidated: dict[str, int] = defaultdict(int)
    for item in raw_inventory:
        consolidated[item.item_type.strip().lower()] += item.sanctioned_quantity
    return dict(sorted(consolidated.items()))


def _compute_overall_audit_status(items: Sequence[InventoryItemAuditResponse]) -> InventoryAuditStatus:
    """Determine overall centre audit status without masking incomplete or mismatch states."""
    if not items:
        return InventoryAuditStatus.UNVERIFIED
    statuses = {item.status for item in items}
    if InventoryAuditStatus.POTENTIAL_MISMATCH in statuses:
        return InventoryAuditStatus.POTENTIAL_MISMATCH
    if InventoryAuditStatus.INCOMPLETE in statuses:
        return InventoryAuditStatus.INCOMPLETE
    if InventoryAuditStatus.UNVERIFIED in statuses and InventoryAuditStatus.VERIFIED not in statuses:
        return InventoryAuditStatus.UNVERIFIED
    if InventoryAuditStatus.VERIFIED in statuses and InventoryAuditStatus.UNVERIFIED in statuses:
        # Mixed verified supported gear + unverified vocational gear
        return InventoryAuditStatus.UNVERIFIED
    return InventoryAuditStatus.VERIFIED


async def audit_centre_inventory(
    db: AsyncSession,
    centre_id: uuid.UUID,
    audit_date: date | None = None,
) -> InventoryAuditResponse:
    """Perform a strictly read-only inventory audit for a centre (never creates/modifies flags)."""
    _, resolved_date, cameras, raw_inventory, readings_by_camera = await _load_centre_and_inventory_inputs(
        db=db,
        centre_id=centre_id,
        audit_date=audit_date,
    )

    validation = _validate_camera_coverage(cameras)
    coverage_verified = (
        bool(validation.active_cameras)
        and not validation.unverified_camera_ids
        and all(zt == CameraCoverageType.SEPARATE for zt, _ in validation.zone_to_cameras.values())
    )

    consolidated_inv = _consolidate_sanctioned_quantities(raw_inventory)
    audited_items = [
        evaluate_item_audit(
            item_type=item_type,
            sanctioned_quantity=qty,
            cameras=cameras,
            readings_by_camera=readings_by_camera,
        )
        for item_type, qty in consolidated_inv.items()
    ]

    overall_status = _compute_overall_audit_status(audited_items)
    return InventoryAuditResponse(
        centre_id=centre_id,
        audit_date=resolved_date,
        overall_status=overall_status,
        coverage_verified=coverage_verified,
        items=audited_items,
    )


async def evaluate_centre_inventory(
    db: AsyncSession,
    centre_id: uuid.UUID,
    audit_date: date | None = None,
) -> InventoryEvaluationResponse:
    """Explicit evaluation trigger creating/refreshing a deduplicated MEDIUM INVENTORY_POTENTIAL_MISMATCH flag.

    Consolidates all eligible POTENTIAL_MISMATCH items into one active review flag per centre.
    `official_count` = sum of sanctioned quantities across eligible POTENTIAL_MISMATCH items.
    `observed_count` = sum of observed quantities across eligible POTENTIAL_MISMATCH items.
    """
    audit_res = await audit_centre_inventory(db=db, centre_id=centre_id, audit_date=audit_date)
    mismatches = [item for item in audit_res.items if item.status == InventoryAuditStatus.POTENTIAL_MISMATCH]

    if not mismatches:
        return InventoryEvaluationResponse(
            centre_id=centre_id,
            audit_date=audit_res.audit_date,
            eligible_mismatch_count=0,
            flag_created=False,
            flag_refreshed=False,
            flag=None,
            audit=audit_res,
            evaluated_at=datetime.now(UTC),
        )

    total_sanctioned = sum(item.sanctioned_quantity for item in mismatches)
    total_observed = sum(item.detected_active_quantity or 0 for item in mismatches)
    item_summaries = ", ".join(
        f"{item.item_type}: observed {item.detected_active_quantity}/{item.sanctioned_quantity} "
        f"({(item.compliance_ratio or 0.0) * 100:.1f}%)"
        for item in mismatches
    )
    threshold_pct = round(settings.EQUIPMENT_COMPLIANCE_THRESHOLD * 100)
    description = (
        f"Potential equipment inventory discrepancy on {audit_res.audit_date.isoformat()} across "
        f"{len(mismatches)} verified category(ies) below advisory {threshold_pct}% threshold: "
        f"[{item_summaries}]. Total observed {total_observed} vs sanctioned {total_sanctioned}. "
        "Advisory signal for human review only (check camera blind spots or occlusion)."
    )

    flag, created = await upsert_active_flag(
        db=db,
        centre_id=centre_id,
        flag_type=INVENTORY_POTENTIAL_MISMATCH,
        severity=FlagSeverity.MEDIUM,
        description=description,
        target_date=audit_res.audit_date,
        official_count=total_sanctioned,
        observed_count=total_observed,
    )

    return InventoryEvaluationResponse(
        centre_id=centre_id,
        audit_date=audit_res.audit_date,
        eligible_mismatch_count=len(mismatches),
        flag_created=created,
        flag_refreshed=not created,
        flag=FlagDetailResponse.model_validate(flag),
        audit=audit_res,
        evaluated_at=datetime.now(UTC),
    )
