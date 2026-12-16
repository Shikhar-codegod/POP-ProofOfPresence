"""Camera health telemetry ingestion, read-only status inspection, and tamper/offline evaluation."""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.models.camera import Camera
from app.models.camera_health import CameraHealthObservation
from app.models.centre import Centre
from app.models.device_key import DeviceKey
from app.models.flag import ACTIVE_FLAG_STATUSES, Flag, FlagSeverity
from app.models.reading import Reading
from app.schemas.camera_health import (
    CameraConnectivityState,
    CameraFeedState,
    CameraHealthCreate,
    CameraHealthEvaluationResponse,
    CameraHealthObservationResponse,
    CameraHealthSignalDetection,
    CameraHealthStatus,
    CameraHealthSummaryItem,
    CentreCameraHealthResponse,
    SingleCameraHealthResponse,
)
from app.schemas.flag import FlagItemResponse
from app.services.reading_service import validate_device_telemetry_target
from app.services.rule_engine import upsert_active_flag

logger = logging.getLogger("pop.services.camera_health")

CAMERA_OFFLINE = "CAMERA_OFFLINE"
CAMERA_FEED_UNAVAILABLE = "CAMERA_FEED_UNAVAILABLE"
CAMERA_BLACK_FRAME = "CAMERA_BLACK_FRAME"
CAMERA_BLURRED = "CAMERA_BLURRED"
CAMERA_OBSTRUCTED = "CAMERA_OBSTRUCTED"
CAMERA_SCENE_CHANGED = "CAMERA_SCENE_CHANGED"
CAMERA_LOOP_SUSPECTED = "CAMERA_LOOP_SUSPECTED"

CAMERA_HEALTH_FLAG_TYPES: tuple[str, ...] = (
    CAMERA_OFFLINE,
    CAMERA_FEED_UNAVAILABLE,
    CAMERA_BLACK_FRAME,
    CAMERA_BLURRED,
    CAMERA_OBSTRUCTED,
    CAMERA_SCENE_CHANGED,
    CAMERA_LOOP_SUSPECTED,
)


@dataclass(frozen=True)
class _VisualSignalSpec:
    flag_type: str
    label: str
    predicate: Callable[[CameraHealthObservation], bool]
    metrics_formatter: Callable[[Sequence[CameraHealthObservation]], str]


def _format_black_metrics(streak: Sequence[CameraHealthObservation]) -> str:
    avg_luma = sum(o.mean_luminance for o in streak) / len(streak)
    avg_dark = sum(o.dark_pixel_ratio for o in streak) / len(streak)
    return f"mean_luminance={avg_luma:.1f}/255, dark_pixel_ratio={avg_dark:.2f}"


def _format_blur_metrics(streak: Sequence[CameraHealthObservation]) -> str:
    avg_sharp = sum(o.sharpness_score for o in streak) / len(streak)
    avg_lap = sum(o.laplacian_variance for o in streak) / len(streak)
    return f"mean_sharpness={avg_sharp:.3f}, mean_laplacian_var={avg_lap:.1f}"


def _format_obstruction_metrics(streak: Sequence[CameraHealthObservation]) -> str:
    avg_sharp = sum(o.sharpness_score for o in streak) / len(streak)
    avg_std = sum(o.texture_std for o in streak) / len(streak)
    avg_luma = sum(o.mean_luminance for o in streak) / len(streak)
    return (
        f"mean_luminance={avg_luma:.1f}/255, mean_sharpness={avg_sharp:.3f}, "
        f"mean_texture_std={avg_std:.1f}"
    )


def _format_scene_metrics(streak: Sequence[CameraHealthObservation]) -> str:
    avg_diff = sum(o.scene_change_score for o in streak) / len(streak)
    max_diff = max(o.scene_change_score for o in streak)
    return f"mean_scene_divergence={avg_diff:.3f}, max_scene_divergence={max_diff:.3f}"


def _format_loop_metrics(streak: Sequence[CameraHealthObservation]) -> str:
    max_rep = max(o.repeated_frame_count for o in streak)
    periods = {
        o.details.get("loop_period")
        for o in streak
        if isinstance(o.details, dict) and o.details.get("loop_period") is not None
    }
    period_str = ",".join(str(p) for p in sorted(periods)) if periods else "unknown"
    return f"max_repeated_frames={max_rep}, detected_period={period_str}"


def _format_unavailable_metrics(streak: Sequence[CameraHealthObservation]) -> str:
    return f"consecutive_feed_unavailable={len(streak)}, frame_captured=False"


_VISUAL_SIGNAL_SPECS: tuple[_VisualSignalSpec, ...] = (
    _VisualSignalSpec(
        flag_type=CAMERA_FEED_UNAVAILABLE,
        label="consecutive camera-feed-unavailable events (device communicating, no frames captured)",
        predicate=lambda obs: (
            (not obs.frame_captured) or obs.health_status == CameraHealthStatus.FEED_UNAVAILABLE.value
        ),
        metrics_formatter=_format_unavailable_metrics,
    ),
    _VisualSignalSpec(
        flag_type=CAMERA_BLACK_FRAME,
        label="sustained black / near-black frames",
        predicate=lambda obs: obs.black_frame_detected,
        metrics_formatter=_format_black_metrics,
    ),
    _VisualSignalSpec(
        flag_type=CAMERA_BLURRED,
        label="sustained severely blurred frames",
        predicate=lambda obs: obs.blurred_detected,
        metrics_formatter=_format_blur_metrics,
    ),
    _VisualSignalSpec(
        flag_type=CAMERA_OBSTRUCTED,
        label="sustained potential lens obstruction",
        predicate=lambda obs: obs.obstruction_suspected,
        metrics_formatter=_format_obstruction_metrics,
    ),
    _VisualSignalSpec(
        flag_type=CAMERA_SCENE_CHANGED,
        label="persistent unexpected camera scene shift",
        predicate=lambda obs: obs.scene_change_detected,
        metrics_formatter=_format_scene_metrics,
    ),
    _VisualSignalSpec(
        flag_type=CAMERA_LOOP_SUSPECTED,
        label="sustained periodic frame repetition (suspected replay loop)",
        predicate=lambda obs: obs.loop_suspected,
        metrics_formatter=_format_loop_metrics,
    ),
)


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _trailing_streak(
    observations: Sequence[CameraHealthObservation],
    predicate: Callable[[CameraHealthObservation], bool],
) -> list[CameraHealthObservation]:
    """Return consecutive matching observations ending at the latest observation in `observations`."""
    streak_rev: list[CameraHealthObservation] = []
    for obs in reversed(observations):
        if predicate(obs):
            streak_rev.append(obs)
        else:
            break
    streak_rev.reverse()
    return streak_rev


def _resolve_as_of_timestamp(as_of_timestamp: datetime | None) -> datetime:
    now_utc = datetime.now(UTC)
    if as_of_timestamp is None:
        return now_utc
    resolved = _ensure_utc(as_of_timestamp)
    max_future = now_utc + timedelta(seconds=settings.MAX_FUTURE_TIMESTAMP_SKEW_SECONDS)
    if resolved > max_future:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "INVALID_EVALUATION_TIMESTAMP",
                    "message": f"as_of_timestamp '{resolved.isoformat()}' cannot be in the future.",
                }
            },
        )
    return resolved


def _derive_connectivity_and_feed_states(
    camera: Camera,
    effective_last_telemetry: datetime | None,
    effective_last_frame: datetime | None,
    latest_obs: CameraHealthObservation | None,
    as_of_time: datetime,
    stale_minutes: int,
    grace_minutes: int,
) -> tuple[CameraConnectivityState, CameraFeedState, float | None, float | None, str]:
    """Independently derive edge-device connectivity (from telemetry recency) and camera feed status.

    A communicating edge device with `FEED_UNAVAILABLE` frames stays `ONLINE` with `feed_state=UNAVAILABLE`
    rather than being misclassified as `OFFLINE`.
    """
    if not camera.is_active:
        return (
            CameraConnectivityState.INACTIVE,
            CameraFeedState.INACTIVE,
            None,
            None,
            f"Camera '{camera.name}' is inactive and excluded from offline/tamper alerts.",
        )

    if effective_last_telemetry is None and effective_last_frame is None and latest_obs is None:
        return (
            CameraConnectivityState.NEVER_SEEN,
            CameraFeedState.UNKNOWN,
            None,
            None,
            f"Camera '{camera.name}' has not transmitted any telemetry yet.",
        )

    mins_since_telemetry: float | None = None
    if effective_last_telemetry is not None:
        mins_since_telemetry = round(
            max(0.0, (as_of_time - _ensure_utc(effective_last_telemetry)).total_seconds() / 60.0),
            2,
        )

    mins_since_frame: float | None = None
    if effective_last_frame is not None:
        mins_since_frame = round(
            max(0.0, (as_of_time - _ensure_utc(effective_last_frame)).total_seconds() / 60.0),
            2,
        )

    offline_cutoff = float(stale_minutes + grace_minutes)
    if mins_since_telemetry is not None:
        if mins_since_telemetry >= offline_cutoff:
            conn_state = CameraConnectivityState.OFFLINE
            conn_reason = (
                f"Edge device for camera '{camera.name}' stopped sending telemetry {mins_since_telemetry:.1f}m ago "
                f"(exceeds stale={stale_minutes}m + grace={grace_minutes}m = {offline_cutoff:.0f}m)."
            )
        elif mins_since_telemetry >= float(stale_minutes):
            conn_state = CameraConnectivityState.DELAYED_IN_GRACE
            conn_reason = (
                f"Edge device telemetry delayed ({mins_since_telemetry:.1f}m since last_telemetry_at); "
                f"currently inside {grace_minutes}m grace period."
            )
        else:
            conn_state = CameraConnectivityState.ONLINE
            conn_reason = f"Edge device online; last telemetry {mins_since_telemetry:.1f}m ago."
    else:
        conn_state = CameraConnectivityState.ONLINE
        conn_reason = f"Edge device telemetry active for '{camera.name}'."

    if latest_obs is not None:
        if (not latest_obs.frame_captured) or latest_obs.health_status == CameraHealthStatus.FEED_UNAVAILABLE.value:
            feed_state = CameraFeedState.UNAVAILABLE
        elif conn_state == CameraConnectivityState.OFFLINE:
            feed_state = CameraFeedState.UNKNOWN
        elif latest_obs.health_status == CameraHealthStatus.DEGRADED.value:
            feed_state = CameraFeedState.DEGRADED
        elif latest_obs.health_status == CameraHealthStatus.WARNING.value:
            feed_state = CameraFeedState.WARNING
        else:
            feed_state = CameraFeedState.HEALTHY
    elif conn_state == CameraConnectivityState.OFFLINE:
        feed_state = CameraFeedState.UNKNOWN
    elif effective_last_frame is not None:
        feed_state = CameraFeedState.HEALTHY
    else:
        feed_state = CameraFeedState.UNKNOWN

    return conn_state, feed_state, mins_since_telemetry, mins_since_frame, conn_reason


async def ingest_camera_health(
    db: AsyncSession,
    health_in: CameraHealthCreate,
    device_key: DeviceKey,
) -> tuple[CameraHealthObservation, bool]:
    """Validate and persist idempotent edge camera-health telemetry."""
    camera, observed_ts = await validate_device_telemetry_target(
        db=db,
        device_key=device_key,
        centre_id=health_in.centre_id,
        camera_id=health_in.camera_id,
        timestamp=health_in.timestamp,
    )

    existing_res = await db.execute(
        select(CameraHealthObservation).where(
            CameraHealthObservation.camera_id == health_in.camera_id,
            CameraHealthObservation.timestamp == observed_ts,
        )
    )
    existing = existing_res.scalar_one_or_none()
    if existing is not None:
        return existing, False

    record = CameraHealthObservation(
        centre_id=health_in.centre_id,
        camera_id=health_in.camera_id,
        timestamp=observed_ts,
        schema_version=health_in.schema_version,
        health_status=health_in.health_status.value,
        frame_captured=health_in.frame_captured,
        frame_quality=health_in.frame_quality,
        brightness_score=health_in.brightness_score,
        mean_luminance=health_in.mean_luminance,
        sharpness_score=health_in.sharpness_score,
        laplacian_variance=health_in.laplacian_variance,
        dark_pixel_ratio=health_in.dark_pixel_ratio,
        texture_std=health_in.texture_std,
        black_frame_detected=health_in.black_frame_detected,
        blurred_detected=health_in.blurred_detected,
        obstruction_suspected=health_in.obstruction_suspected,
        scene_change_score=health_in.scene_change_score,
        scene_change_detected=health_in.scene_change_detected,
        frame_fingerprint=health_in.frame_fingerprint,
        perceptual_hash=health_in.perceptual_hash,
        repeated_frame_count=health_in.repeated_frame_count,
        loop_suspected=health_in.loop_suspected,
        reason_codes=health_in.reason_codes,
        details=health_in.details,
    )
    db.add(record)

    # Always advance last_telemetry_at on valid authenticated health telemetry
    if camera.last_telemetry_at is None or observed_ts > _ensure_utc(camera.last_telemetry_at):
        camera.last_telemetry_at = observed_ts

    # Advance last_seen_at (last captured frame timestamp) ONLY when a frame was captured
    if health_in.frame_captured and health_in.health_status != CameraHealthStatus.FEED_UNAVAILABLE:
        if camera.last_seen_at is None or observed_ts > _ensure_utc(camera.last_seen_at):
            camera.last_seen_at = observed_ts

    await db.flush()
    await db.refresh(record)
    return record, True


async def _load_camera_effective_timestamps(
    db: AsyncSession,
    cameras: Sequence[Camera],
) -> tuple[dict[uuid.UUID, datetime], dict[uuid.UUID, datetime]]:
    """Independently resolve `(last_telemetry_at, last_frame_at/last_seen_at)` maps."""
    cam_ids = [c.id for c in cameras]
    if not cam_ids:
        return {}, {}

    latest_readings = {
        row[0]: _ensure_utc(row[1])
        for row in (
            await db.execute(
                select(Reading.camera_id, func.max(Reading.timestamp))
                .where(Reading.camera_id.in_(cam_ids))
                .group_by(Reading.camera_id)
            )
        ).all()
        if row[1] is not None
    }
    latest_captured_health = {
        row[0]: _ensure_utc(row[1])
        for row in (
            await db.execute(
                select(CameraHealthObservation.camera_id, func.max(CameraHealthObservation.timestamp))
                .where(
                    CameraHealthObservation.camera_id.in_(cam_ids),
                    CameraHealthObservation.frame_captured.is_(True),
                )
                .group_by(CameraHealthObservation.camera_id)
            )
        ).all()
        if row[1] is not None
    }
    latest_any_health = {
        row[0]: _ensure_utc(row[1])
        for row in (
            await db.execute(
                select(CameraHealthObservation.camera_id, func.max(CameraHealthObservation.timestamp))
                .where(CameraHealthObservation.camera_id.in_(cam_ids))
                .group_by(CameraHealthObservation.camera_id)
            )
        ).all()
        if row[1] is not None
    }

    telemetry_map: dict[uuid.UUID, datetime] = {}
    frame_map: dict[uuid.UUID, datetime] = {}
    for cam in cameras:
        frame_candidates: list[datetime] = []
        if cam.last_seen_at is not None:
            frame_candidates.append(_ensure_utc(cam.last_seen_at))
        if cam.id in latest_readings:
            frame_candidates.append(latest_readings[cam.id])
        if cam.id in latest_captured_health:
            frame_candidates.append(latest_captured_health[cam.id])
        if frame_candidates:
            frame_map[cam.id] = max(frame_candidates)

        tel_candidates = list(frame_candidates)
        if cam.last_telemetry_at is not None:
            tel_candidates.append(_ensure_utc(cam.last_telemetry_at))
        if cam.id in latest_any_health:
            tel_candidates.append(latest_any_health[cam.id])
        if tel_candidates:
            telemetry_map[cam.id] = max(tel_candidates)
    return telemetry_map, frame_map


def _build_camera_summary_item(
    camera: Camera,
    effective_last_telemetry: datetime | None,
    effective_last_frame: datetime | None,
    chronological_obs: Sequence[CameraHealthObservation],
    active_flags: Sequence[Flag],
    as_of_time: datetime,
    stale_minutes: int,
    grace_minutes: int,
) -> CameraHealthSummaryItem:
    latest_obs = chronological_obs[-1] if chronological_obs else None
    conn_state, feed_state, mins_tel, mins_frame, reason = _derive_connectivity_and_feed_states(
        camera=camera,
        effective_last_telemetry=effective_last_telemetry,
        effective_last_frame=effective_last_frame,
        latest_obs=latest_obs,
        as_of_time=as_of_time,
        stale_minutes=stale_minutes,
        grace_minutes=grace_minutes,
    )
    return CameraHealthSummaryItem(
        camera_id=camera.id,
        camera_name=camera.name,
        is_active=camera.is_active,
        coverage_type=camera.coverage_type,
        coverage_zone=camera.coverage_zone,
        last_telemetry_at=effective_last_telemetry,
        minutes_since_last_telemetry=mins_tel,
        last_frame_at=effective_last_frame,
        last_seen_at=effective_last_frame,
        minutes_since_last_frame=mins_frame,
        minutes_since_last_seen=mins_frame,
        connectivity_state=conn_state,
        feed_state=feed_state,
        latest_health_status=CameraHealthStatus(latest_obs.health_status) if latest_obs else None,
        active_health_flags=[FlagItemResponse.model_validate(f) for f in active_flags],
        latest_observation=CameraHealthObservationResponse.model_validate(latest_obs) if latest_obs else None,
        reason=reason,
    )


async def get_centre_camera_health(
    db: AsyncSession,
    centre_id: uuid.UUID,
    camera_id: uuid.UUID | None = None,
    limit: int = 50,
) -> CentreCameraHealthResponse:
    """Retrieve strictly read-only camera health summary and observation history for a centre."""
    centre_res = await db.execute(
        select(Centre).where(Centre.id == centre_id).options(selectinload(Centre.cameras))
    )
    centre = centre_res.scalar_one_or_none()
    if centre is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "CENTRE_NOT_FOUND", "message": f"Centre {centre_id} does not exist."}},
        )

    cameras = sorted(centre.cameras, key=lambda c: (c.name, str(c.id)))
    if camera_id is not None:
        cameras = [c for c in cameras if c.id == camera_id]
        if not cameras:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "error": {
                        "code": "CAMERA_NOT_FOUND",
                        "message": f"Camera {camera_id} does not belong to centre {centre_id}.",
                    }
                },
            )

    now_utc = datetime.now(UTC)
    telemetry_map, frame_map = await _load_camera_effective_timestamps(db, cameras)
    cam_ids = [c.id for c in cameras]

    recent_obs: list[CameraHealthObservation] = []
    if cam_ids:
        obs_query = (
            select(CameraHealthObservation)
            .where(
                CameraHealthObservation.centre_id == centre_id,
                CameraHealthObservation.camera_id.in_(cam_ids),
            )
            .order_by(CameraHealthObservation.timestamp.desc(), CameraHealthObservation.id.asc())
            .limit(limit)
        )
        recent_obs = list((await db.execute(obs_query)).scalars().all())

    obs_by_cam: dict[uuid.UUID, list[CameraHealthObservation]] = defaultdict(list)
    for obs in reversed(recent_obs):
        obs_by_cam[obs.camera_id].append(obs)

    active_flags = (
        list(
            (
                await db.execute(
                    select(Flag).where(
                        Flag.centre_id == centre_id,
                        Flag.camera_id.in_(cam_ids),
                        Flag.flag_type.in_(CAMERA_HEALTH_FLAG_TYPES),
                        Flag.status.in_(ACTIVE_FLAG_STATUSES),
                    )
                )
            )
            .scalars()
            .all()
        )
        if cam_ids
        else []
    )
    flags_by_cam: dict[uuid.UUID, list[Flag]] = defaultdict(list)
    for flag in active_flags:
        if flag.camera_id is not None:
            flags_by_cam[flag.camera_id].append(flag)

    summaries = [
        _build_camera_summary_item(
            camera=cam,
            effective_last_telemetry=telemetry_map.get(cam.id),
            effective_last_frame=frame_map.get(cam.id),
            chronological_obs=obs_by_cam[cam.id],
            active_flags=flags_by_cam[cam.id],
            as_of_time=now_utc,
            stale_minutes=settings.CAMERA_OFFLINE_STALE_MINUTES,
            grace_minutes=settings.CAMERA_OFFLINE_GRACE_MINUTES,
        )
        for cam in cameras
    ]

    return CentreCameraHealthResponse(
        centre_id=centre_id,
        stale_threshold_minutes=settings.CAMERA_OFFLINE_STALE_MINUTES,
        grace_period_minutes=settings.CAMERA_OFFLINE_GRACE_MINUTES,
        as_of_timestamp=now_utc,
        cameras=summaries,
        recent_observations=[CameraHealthObservationResponse.model_validate(o) for o in recent_obs],
    )


async def get_single_camera_health(
    db: AsyncSession,
    camera_id: uuid.UUID,
    limit: int = 50,
) -> SingleCameraHealthResponse:
    """Retrieve strictly read-only health summary and chronological history for one camera."""
    cam_res = await db.execute(select(Camera).where(Camera.id == camera_id))
    camera = cam_res.scalar_one_or_none()
    if camera is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "CAMERA_NOT_FOUND", "message": f"Camera {camera_id} does not exist."}},
        )

    centre_health = await get_centre_camera_health(
        db=db,
        centre_id=camera.centre_id,
        camera_id=camera_id,
        limit=limit,
    )
    return SingleCameraHealthResponse(
        centre_id=camera.centre_id,
        stale_threshold_minutes=centre_health.stale_threshold_minutes,
        grace_period_minutes=centre_health.grace_period_minutes,
        as_of_timestamp=centre_health.as_of_timestamp,
        camera=centre_health.cameras[0],
        observations=centre_health.recent_observations,
    )


async def evaluate_centre_camera_health(
    db: AsyncSession,
    centre_id: uuid.UUID,
    as_of_timestamp: datetime | None = None,
    stale_minutes: int = settings.CAMERA_OFFLINE_STALE_MINUTES,
    grace_minutes: int = settings.CAMERA_OFFLINE_GRACE_MINUTES,
    window_size: int = settings.CAMERA_HEALTH_WINDOW_SIZE,
    min_sustained: int = settings.CAMERA_HEALTH_MIN_SUSTAINED_OBSERVATIONS,
    lookback_hours: int = settings.CAMERA_HEALTH_LOOKBACK_HOURS,
) -> CameraHealthEvaluationResponse:
    """Evaluate sustained camera-health and offline conditions for one centre, raising deduplicated MEDIUM flags."""
    centre_res = await db.execute(
        select(Centre).where(Centre.id == centre_id).options(selectinload(Centre.cameras))
    )
    centre = centre_res.scalar_one_or_none()
    if centre is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "CENTRE_NOT_FOUND", "message": f"Centre {centre_id} does not exist."}},
        )

    resolved_now = _resolve_as_of_timestamp(as_of_timestamp)
    lookback_start = resolved_now - timedelta(hours=lookback_hours)

    all_cameras = sorted(centre.cameras, key=lambda c: (c.name, str(c.id)))
    active_cameras = [c for c in all_cameras if c.is_active]
    inactive_excluded = len(all_cameras) - len(active_cameras)

    telemetry_map, frame_map = await _load_camera_effective_timestamps(db, active_cameras)

    detections: list[CameraHealthSignalDetection] = []
    persisted_flags: list[Flag] = []
    flags_created = 0
    flags_refreshed = 0

    for cam in active_cameras:
        obs_desc = list(
            (
                await db.execute(
                    select(CameraHealthObservation)
                    .where(
                        CameraHealthObservation.camera_id == cam.id,
                        CameraHealthObservation.timestamp >= lookback_start,
                        CameraHealthObservation.timestamp <= resolved_now,
                    )
                    .order_by(CameraHealthObservation.timestamp.desc(), CameraHealthObservation.id.asc())
                    .limit(window_size)
                )
            )
            .scalars()
            .all()
        )
        obs_chrono = list(reversed(obs_desc))

        # 1. Edge-device connectivity evaluation (strictly from last_telemetry_at staleness)
        eff_last_tel = telemetry_map.get(cam.id)
        eff_last_frame = frame_map.get(cam.id)
        conn_state, _, mins_tel, _, conn_reason = _derive_connectivity_and_feed_states(
            camera=cam,
            effective_last_telemetry=eff_last_tel,
            effective_last_frame=eff_last_frame,
            latest_obs=obs_chrono[-1] if obs_chrono else None,
            as_of_time=resolved_now,
            stale_minutes=stale_minutes,
            grace_minutes=grace_minutes,
        )

        if conn_state == CameraConnectivityState.OFFLINE:
            assert eff_last_tel is not None
            first_ts = _ensure_utc(eff_last_tel)
            latest_ts = resolved_now
            measure = (
                f"elapsed_since_last_telemetry={mins_tel:.1f}m, "
                f"threshold={stale_minutes}m_stale+{grace_minutes}m_grace"
            )

            desc = (
                f"{CAMERA_OFFLINE} detected for camera '{cam.name}' ({cam.id}) at centre {centre.id}: "
                f"{conn_reason} Measurements: [{measure}]. Window: first={first_ts.isoformat()}, "
                f"latest={latest_ts.isoformat()}. Advisory connectivity signal for human review only; "
                "not proof of intentional tampering."
            )
            flag, created = await upsert_active_flag(
                db=db,
                centre_id=centre.id,
                camera_id=cam.id,
                flag_type=CAMERA_OFFLINE,
                severity=FlagSeverity.MEDIUM,
                description=desc,
                target_date=latest_ts.date(),
                official_count=None,
                observed_count=None,
            )
            persisted_flags.append(flag)
            if created:
                flags_created += 1
            else:
                flags_refreshed += 1
            detections.append(
                CameraHealthSignalDetection(
                    camera_id=cam.id,
                    camera_name=cam.name,
                    signal_type=CAMERA_OFFLINE,
                    triggered=True,
                    flag_created=created,
                    flag_refreshed=not created,
                    flag_id=flag.id,
                    first_observation_at=first_ts,
                    latest_observation_at=latest_ts,
                    observation_count=1,
                    reason=desc,
                )
            )
        else:
            detections.append(
                CameraHealthSignalDetection(
                    camera_id=cam.id,
                    camera_name=cam.name,
                    signal_type=CAMERA_OFFLINE,
                    triggered=False,
                    observation_count=0,
                    reason=conn_reason,
                )
            )

        # 2. Sustained visual tamper signals evaluated uniformly from _VISUAL_SIGNAL_SPECS
        for spec in _VISUAL_SIGNAL_SPECS:
            streak = _trailing_streak(obs_chrono, spec.predicate)
            if len(streak) < min_sustained:
                continue

            first_ts = _ensure_utc(streak[0].timestamp)
            latest_ts = _ensure_utc(streak[-1].timestamp)
            metrics_str = spec.metrics_formatter(streak)
            desc = (
                f"{spec.flag_type} detected for camera '{cam.name}' ({cam.id}) at centre {centre.id}: "
                f"{len(streak)} consecutive observations showed {spec.label} "
                f"(threshold >= {min_sustained}). Measurements: [{metrics_str}]. "
                f"Window: first={first_ts.isoformat()}, latest={latest_ts.isoformat()}. "
                "Advisory integrity signal for human review only; not proof of intentional tampering."
            )
            flag, created = await upsert_active_flag(
                db=db,
                centre_id=centre.id,
                camera_id=cam.id,
                flag_type=spec.flag_type,
                severity=FlagSeverity.MEDIUM,
                description=desc,
                target_date=latest_ts.date(),
                official_count=None,
                observed_count=None,
            )
            persisted_flags.append(flag)
            if created:
                flags_created += 1
            else:
                flags_refreshed += 1
            detections.append(
                CameraHealthSignalDetection(
                    camera_id=cam.id,
                    camera_name=cam.name,
                    signal_type=spec.flag_type,
                    triggered=True,
                    flag_created=created,
                    flag_refreshed=not created,
                    flag_id=flag.id,
                    first_observation_at=first_ts,
                    latest_observation_at=latest_ts,
                    observation_count=len(streak),
                    reason=desc,
                )
            )

    return CameraHealthEvaluationResponse(
        centre_id=centre.id,
        as_of_timestamp=resolved_now,
        cameras_evaluated=len(active_cameras),
        inactive_cameras_excluded=inactive_excluded,
        flags_created=flags_created,
        flags_refreshed=flags_refreshed,
        detections=detections,
        flags=[FlagItemResponse.model_validate(f) for f in persisted_flags],
    )
