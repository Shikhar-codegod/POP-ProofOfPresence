"""Timestamp-batched inferred session grouping and coverage-aware attendance aggregation.

Because POP telemetry does not include official batch timetables or session IDs,
this service groups camera readings into *inferred sessions* using configurable
inactivity-gap and maximum-duration rules, then aggregates headcounts safely based
on verified camera coverage metadata.
"""

import enum
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.camera import Camera, CameraCoverageType
from app.models.reading import Reading


class ReadingLike(Protocol):
    """Minimal protocol for a reading record used in pure aggregation logic."""

    @property
    def camera_id(self) -> uuid.UUID: ...

    @property
    def timestamp(self) -> datetime: ...

    @property
    def stable_count(self) -> int: ...


class CameraLike(Protocol):
    """Minimal protocol for a camera record used in coverage validation."""

    @property
    def id(self) -> uuid.UUID: ...

    @property
    def name(self) -> str: ...

    @property
    def is_active(self) -> bool: ...

    @property
    def coverage_type(self) -> CameraCoverageType: ...

    @property
    def coverage_zone(self) -> str | None: ...


@dataclass(frozen=True)
class ReadingSample:
    """Normalized reading data point for deterministic inferred-session clustering."""

    camera_id: uuid.UUID
    timestamp: datetime
    stable_count: int


@dataclass(frozen=True)
class CameraCoverageInfo:
    """Lightweight camera coverage descriptor usable without an active ORM session."""

    id: uuid.UUID
    name: str
    is_active: bool
    coverage_type: CameraCoverageType
    coverage_zone: str | None


class InferredSessionStatus(str, enum.Enum):
    """Verification outcome for an inferred attendance session."""

    VERIFIED = "VERIFIED"
    INCOMPLETE = "INCOMPLETE"
    UNVERIFIED = "UNVERIFIED"
    NO_CAMERAS = "NO_CAMERAS"


class InferredSessionObservation(BaseModel):
    """Aggregated telemetry result for a single inferred attendance session."""

    inferred_session_id: str
    is_inferred_session: bool = True
    session_inference_method: str = "gap_and_max_duration_window"
    session_note: str = (
        "Inferred from camera telemetry gaps and maximum duration; "
        "does not represent a guaranteed official class timetable."
    )
    window_start: datetime
    window_end: datetime
    status: InferredSessionStatus
    is_verified: bool
    observed_count: int | None = None
    reading_count: int
    camera_counts: dict[uuid.UUID, int] = Field(default_factory=dict)
    zone_counts: dict[str, int] = Field(default_factory=dict)
    reported_camera_ids: list[uuid.UUID] = Field(default_factory=list)
    missing_camera_ids: list[uuid.UUID] = Field(default_factory=list)
    unverified_camera_ids: list[uuid.UUID] = Field(default_factory=list)
    reason: str


class DailyInferredAttendanceResult(BaseModel):
    """Centre-wide inferred-session breakdown for one UTC calendar date."""

    centre_id: uuid.UUID
    date: date
    active_camera_count: int
    coverage_verified: bool
    inferred_sessions: list[InferredSessionObservation] = Field(default_factory=list)
    verified_session_count: int = 0
    incomplete_session_count: int = 0
    unverified_session_count: int = 0
    session_inference_method: str = "gap_and_max_duration_window"
    disclaimer: str = (
        "Sessions are inferred from camera reading activity windows because no "
        "official class schedule or session ID exists in the current schema."
    )
    summary_reason: str


def normalize_utc(ts: datetime) -> datetime:
    """Convert any datetime to timezone-aware UTC."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def integer_median(values: Sequence[int]) -> int:
    """Compute rounded integer median matching edge RollingMedianFilter semantics."""
    if not values:
        return 0
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return round((ordered[mid - 1] + ordered[mid]) / 2.0)


@dataclass
class _RawInferredSession:
    """Mutable accumulator used only during batch partitioning."""

    window_start: datetime
    last_ts: datetime
    readings: list[ReadingSample]


@dataclass
class _CoverageValidation:
    """Result of validating all active cameras' coverage metadata."""

    active_cameras: list[CameraCoverageInfo]
    unverified_camera_ids: list[uuid.UUID]
    zone_to_cameras: dict[str, tuple[CameraCoverageType, list[uuid.UUID]]]
    reason: str | None


def _validate_camera_coverage(cameras: Sequence[CameraLike]) -> _CoverageValidation:
    """Validate active camera coverage types and zone assignments without guessing."""
    active_cameras = [
        CameraCoverageInfo(
            id=cam.id,
            name=cam.name,
            is_active=cam.is_active,
            coverage_type=cam.coverage_type,
            coverage_zone=cam.coverage_zone,
        )
        for cam in cameras
        if cam.is_active
    ]

    if not active_cameras:
        return _CoverageValidation(
            active_cameras=[],
            unverified_camera_ids=[],
            zone_to_cameras={},
            reason="Centre has no active cameras.",
        )

    unverified_set: set[uuid.UUID] = set()
    zone_entries: dict[str, list[tuple[CameraCoverageType, uuid.UUID]]] = defaultdict(list)
    issue_notes: list[str] = []

    for cam in active_cameras:
        if cam.coverage_type == CameraCoverageType.UNKNOWN:
            unverified_set.add(cam.id)
            continue

        normalized_zone = (cam.coverage_zone or "").strip().lower()
        if not normalized_zone:
            unverified_set.add(cam.id)
            issue_notes.append(f"Camera {cam.id} ({cam.coverage_type.value}) is missing coverage_zone.")
            continue

        zone_entries[normalized_zone].append((cam.coverage_type, cam.id))

    zone_to_cameras: dict[str, tuple[CameraCoverageType, list[uuid.UUID]]] = {}
    for zone_name, entries in zone_entries.items():
        types_in_zone = {ctype for ctype, _ in entries}
        cam_ids = [cid for _, cid in entries]

        if len(types_in_zone) > 1:
            unverified_set.update(cam_ids)
            issue_notes.append(f"Zone '{zone_name}' mixes separate and overlapping coverage types.")
            continue

        zone_type = next(iter(types_in_zone))
        if zone_type == CameraCoverageType.SEPARATE and len(cam_ids) > 1:
            unverified_set.update(cam_ids)
            issue_notes.append(
                f"Zone '{zone_name}' has {len(cam_ids)} SEPARATE cameras claiming the same zone."
            )
            continue

        zone_to_cameras[zone_name] = (zone_type, sorted(cam_ids, key=str))

    unknown_count = sum(1 for c in active_cameras if c.coverage_type == CameraCoverageType.UNKNOWN)
    if unknown_count > 0:
        issue_notes.insert(
            0,
            f"Camera coverage is UNKNOWN for {unknown_count} active camera(s); "
            "centre-wide attendance cannot be safely aggregated.",
        )

    return _CoverageValidation(
        active_cameras=active_cameras,
        unverified_camera_ids=sorted(unverified_set, key=str),
        zone_to_cameras=zone_to_cameras,
        reason=" ".join(issue_notes) if issue_notes else None,
    )


def assign_inferred_sessions(
    readings: Sequence[ReadingLike],
    gap_minutes: int = settings.SESSION_GAP_MINUTES,
    max_duration_minutes: int = settings.SESSION_MAX_DURATION_MINUTES,
    boundary_grace_seconds: int = settings.SESSION_BOUNDARY_GRACE_SECONDS,
) -> list[list[ReadingSample]]:
    """Group readings into deterministic inferred sessions using timestamp batches.

    Algorithm:
        1. Normalize timestamps to UTC and group identical timestamps into batches.
        2. Sort timestamp batches strictly ascending (independent of DB or UUID order).
        3. Evaluate every reading inside a timestamp batch against the exact same
           pre-batch session snapshot, then apply `staying` and `starting_new`
           assignments atomically together.
    """
    if not readings:
        return []

    by_timestamp: dict[datetime, list[ReadingSample]] = defaultdict(list)
    for r in readings:
        ts_utc = normalize_utc(r.timestamp)
        by_timestamp[ts_utc].append(
            ReadingSample(
                camera_id=r.camera_id,
                timestamp=ts_utc,
                stable_count=r.stable_count,
            )
        )

    sorted_timestamps = sorted(by_timestamp.keys())
    gap_delta = timedelta(minutes=gap_minutes)
    max_dur_delta = timedelta(minutes=max_duration_minutes)
    grace_delta = timedelta(seconds=boundary_grace_seconds)

    first_ts = sorted_timestamps[0]
    first_batch = sorted(by_timestamp[first_ts], key=lambda x: str(x.camera_id))
    sessions: list[_RawInferredSession] = [
        _RawInferredSession(window_start=first_ts, last_ts=first_ts, readings=list(first_batch))
    ]

    for ts in sorted_timestamps[1:]:
        batch = sorted(by_timestamp[ts], key=lambda x: str(x.camera_id))
        current = sessions[-1]

        # Immutable pre-batch snapshot for evaluating all items in this batch uniformly
        pre_window_start = current.window_start
        pre_last_ts = current.last_ts
        pre_readings = tuple(current.readings)

        gap = ts - pre_last_ts
        nominal_cutoff = pre_window_start + max_dur_delta
        closing_lookback = nominal_cutoff - grace_delta
        grace_end = nominal_cutoff + grace_delta

        pre_cutoff_timestamps = [
            p.timestamp for p in pre_readings if closing_lookback <= p.timestamp < nominal_cutoff
        ]
        has_closing_tick = bool(pre_cutoff_timestamps) and ((ts - max(pre_cutoff_timestamps)) <= grace_delta)
        cameras_seen_in_closing_window = {
            p.camera_id for p in pre_readings if p.timestamp >= closing_lookback
        }

        staying: list[ReadingSample] = []
        starting_new: list[ReadingSample] = []

        for sample in batch:
            if gap > gap_delta or ts > grace_end:
                starting_new.append(sample)
            elif ts < nominal_cutoff:
                staying.append(sample)
            else:
                # Inside 120s grace window [nominal_cutoff, grace_end]
                if has_closing_tick and sample.camera_id not in cameras_seen_in_closing_window:
                    staying.append(sample)
                else:
                    starting_new.append(sample)

        # Apply batch transitions together after full batch evaluation
        if staying:
            current.readings.extend(staying)
            current.last_ts = ts

        if starting_new:
            sessions.append(
                _RawInferredSession(
                    window_start=ts,
                    last_ts=ts,
                    readings=list(starting_new),
                )
            )

    return [s.readings for s in sessions]


def _evaluate_inferred_session(
    centre_id: uuid.UUID,
    session_readings: list[ReadingSample],
    validation: _CoverageValidation,
) -> InferredSessionObservation:
    """Evaluate coverage verification, missing cameras, and zone aggregation for one session."""
    window_start = min(r.timestamp for r in session_readings)
    window_end = max(r.timestamp for r in session_readings)
    inferred_session_id = f"{centre_id}:{window_start.isoformat()}"

    by_camera: dict[uuid.UUID, list[int]] = defaultdict(list)
    for r in session_readings:
        by_camera[r.camera_id].append(r.stable_count)

    camera_counts = {cam_id: integer_median(counts) for cam_id, counts in by_camera.items()}
    active_ids = [c.id for c in validation.active_cameras]
    reported_ids = sorted([cid for cid in active_ids if cid in camera_counts], key=str)
    missing_ids = sorted([cid for cid in active_ids if cid not in camera_counts], key=str)

    if not validation.active_cameras:
        return InferredSessionObservation(
            inferred_session_id=inferred_session_id,
            window_start=window_start,
            window_end=window_end,
            status=InferredSessionStatus.NO_CAMERAS,
            is_verified=False,
            observed_count=None,
            reading_count=len(session_readings),
            camera_counts=camera_counts,
            reported_camera_ids=reported_ids,
            missing_camera_ids=[],
            unverified_camera_ids=[],
            reason="Centre has no active cameras configured.",
        )

    if validation.unverified_camera_ids:
        return InferredSessionObservation(
            inferred_session_id=inferred_session_id,
            window_start=window_start,
            window_end=window_end,
            status=InferredSessionStatus.UNVERIFIED,
            is_verified=False,
            observed_count=None,
            reading_count=len(session_readings),
            camera_counts=camera_counts,
            reported_camera_ids=reported_ids,
            missing_camera_ids=missing_ids,
            unverified_camera_ids=validation.unverified_camera_ids,
            reason=validation.reason or "Unverified camera coverage configuration.",
        )

    if missing_ids:
        missing_str = ", ".join(str(cid) for cid in missing_ids)
        return InferredSessionObservation(
            inferred_session_id=inferred_session_id,
            window_start=window_start,
            window_end=window_end,
            status=InferredSessionStatus.INCOMPLETE,
            is_verified=False,
            observed_count=None,
            reading_count=len(session_readings),
            camera_counts=camera_counts,
            reported_camera_ids=reported_ids,
            missing_camera_ids=missing_ids,
            unverified_camera_ids=[],
            reason=(
                f"Missing readings for {len(missing_ids)} verified active camera(s) in inferred session "
                f"[{missing_str}]; missing readings are never treated as zero."
            ),
        )

    zone_counts: dict[str, int] = {}
    zone_parts: list[str] = []
    for zone_name, (zone_type, cam_ids) in sorted(validation.zone_to_cameras.items()):
        if zone_type == CameraCoverageType.OVERLAPPING:
            zone_val = max(camera_counts[cid] for cid in cam_ids)
            zone_parts.append(f"{zone_name}=max({','.join(str(camera_counts[c]) for c in cam_ids)})={zone_val}")
        else:
            cid = cam_ids[0]
            zone_val = camera_counts[cid]
            zone_parts.append(f"{zone_name}={zone_val}")
        zone_counts[zone_name] = zone_val

    observed_total = sum(zone_counts.values())
    return InferredSessionObservation(
        inferred_session_id=inferred_session_id,
        window_start=window_start,
        window_end=window_end,
        status=InferredSessionStatus.VERIFIED,
        is_verified=True,
        observed_count=observed_total,
        reading_count=len(session_readings),
        camera_counts=camera_counts,
        zone_counts=zone_counts,
        reported_camera_ids=reported_ids,
        missing_camera_ids=[],
        unverified_camera_ids=[],
        reason=f"Verified across {len(zone_counts)} zone(s): {' + '.join(zone_parts)} = {observed_total}.",
    )


def aggregate_centre_inferred_sessions(
    centre_id: uuid.UUID,
    target_date: date,
    cameras: Sequence[CameraLike],
    readings: Sequence[ReadingLike],
    gap_minutes: int = settings.SESSION_GAP_MINUTES,
    max_duration_minutes: int = settings.SESSION_MAX_DURATION_MINUTES,
    boundary_grace_seconds: int = settings.SESSION_BOUNDARY_GRACE_SECONDS,
) -> DailyInferredAttendanceResult:
    """Aggregate one day's readings for a centre into verified/unverified inferred sessions."""
    validation = _validate_camera_coverage(cameras)
    active_ids = {c.id for c in validation.active_cameras}
    active_readings = [r for r in readings if r.camera_id in active_ids]

    grouped_sessions = assign_inferred_sessions(
        readings=active_readings,
        gap_minutes=gap_minutes,
        max_duration_minutes=max_duration_minutes,
        boundary_grace_seconds=boundary_grace_seconds,
    )

    observations = [
        _evaluate_inferred_session(centre_id=centre_id, session_readings=group, validation=validation)
        for group in grouped_sessions
    ]

    verified_count = sum(1 for obs in observations if obs.status == InferredSessionStatus.VERIFIED)
    incomplete_count = sum(1 for obs in observations if obs.status == InferredSessionStatus.INCOMPLETE)
    unverified_count = sum(1 for obs in observations if obs.status == InferredSessionStatus.UNVERIFIED)
    coverage_verified = bool(validation.active_cameras) and not validation.unverified_camera_ids

    if not validation.active_cameras:
        summary_reason = "Centre has no active cameras configured."
    elif validation.reason:
        summary_reason = validation.reason
    elif not observations:
        summary_reason = f"No readings recorded for active cameras on {target_date.isoformat()}."
    else:
        summary_reason = (
            f"Evaluated {len(observations)} inferred session(s) on {target_date.isoformat()}: "
            f"{verified_count} VERIFIED, {incomplete_count} INCOMPLETE, {unverified_count} UNVERIFIED."
        )

    return DailyInferredAttendanceResult(
        centre_id=centre_id,
        date=target_date,
        active_camera_count=len(validation.active_cameras),
        coverage_verified=coverage_verified,
        inferred_sessions=observations,
        verified_session_count=verified_count,
        incomplete_session_count=incomplete_count,
        unverified_session_count=unverified_count,
        summary_reason=summary_reason,
    )


async def aggregate_centre_inferred_sessions_for_date(
    db: AsyncSession,
    centre_id: uuid.UUID,
    target_date: date,
    gap_minutes: int = settings.SESSION_GAP_MINUTES,
    max_duration_minutes: int = settings.SESSION_MAX_DURATION_MINUTES,
    boundary_grace_seconds: int = settings.SESSION_BOUNDARY_GRACE_SECONDS,
) -> DailyInferredAttendanceResult:
    """Query PostgreSQL for a centre's cameras and UTC-date readings, then aggregate safely."""
    cam_result = await db.execute(select(Camera).where(Camera.centre_id == centre_id))
    cameras = list(cam_result.scalars().all())

    day_start = datetime.combine(target_date, time.min, tzinfo=UTC)
    day_end = day_start + timedelta(days=1)

    readings_result = await db.execute(
        select(Reading)
        .where(
            Reading.centre_id == centre_id,
            Reading.timestamp >= day_start,
            Reading.timestamp < day_end,
        )
        .order_by(Reading.timestamp.asc(), Reading.camera_id.asc())
    )
    readings = list(readings_result.scalars().all())

    return aggregate_centre_inferred_sessions(
        centre_id=centre_id,
        target_date=target_date,
        cameras=cameras,
        readings=readings,
        gap_minutes=gap_minutes,
        max_duration_minutes=max_duration_minutes,
        boundary_grace_seconds=boundary_grace_seconds,
    )
