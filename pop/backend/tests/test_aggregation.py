"""Unit and isolated-DB integration tests for Module 2.1 inferred-session aggregation."""

import os
import random
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401
from app.core.config import settings
from app.models.base import Base
from app.models.camera import Camera, CameraCoverageType
from app.models.centre import Centre
from app.models.reading import Reading
from app.services.aggregation_service import (
    CameraCoverageInfo,
    InferredSessionStatus,
    ReadingSample,
    aggregate_centre_inferred_sessions,
    aggregate_centre_inferred_sessions_for_date,
    assign_inferred_sessions,
)


def _utc(hour: int, minute: int, second: int = 0, day: int = 21) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=UTC)


def _cam(
    name: str,
    coverage_type: CameraCoverageType,
    coverage_zone: str | None = None,
    cam_id: uuid.UUID | None = None,
    is_active: bool = True,
) -> CameraCoverageInfo:
    return CameraCoverageInfo(
        id=cam_id or uuid.uuid4(),
        name=name,
        is_active=is_active,
        coverage_type=coverage_type,
        coverage_zone=coverage_zone,
    )


# ---------------------------------------------------------------------------
# 1. Pure Unit Tests: Gap vs. Max-Duration & 120s Boundary Grace
# ---------------------------------------------------------------------------


def test_sparse_inputs_89m_gap_splits_via_30m_inactivity_rule():
    """Sparse readings at 09:00 and 10:29:50 (89m 50s gap > 30m) must split via inactivity rule."""
    cam1 = uuid.uuid4()
    cam2 = uuid.uuid4()
    readings = [
        ReadingSample(cam1, _utc(9, 0, 0), 14),
        ReadingSample(cam1, _utc(10, 29, 50), 15),
        ReadingSample(cam2, _utc(10, 30, 10), 10),
        ReadingSample(cam1, _utc(10, 31, 50), 14),
        ReadingSample(cam2, _utc(10, 32, 10), 11),
    ]

    sessions = assign_inferred_sessions(readings)
    assert len(sessions) == 2
    assert [r.timestamp for r in sessions[0]] == [_utc(9, 0, 0)]
    assert [r.timestamp for r in sessions[1]] == [
        _utc(10, 29, 50),
        _utc(10, 30, 10),
        _utc(10, 31, 50),
        _utc(10, 32, 10),
    ]


def test_continuous_stream_reaches_90m_and_applies_120s_grace():
    """Continuous stream hitting 90m keeps unpaired straggler (10:30:10) in Session 1 and splits at 10:31:50."""
    cam1 = uuid.uuid4()
    cam2 = uuid.uuid4()
    readings = []
    for minute in (0, 20, 40):
        readings.append(ReadingSample(cam1, _utc(9, minute, 0), 14))
        readings.append(ReadingSample(cam2, _utc(9, minute, 0), 10))
    for minute in (0, 20):
        readings.append(ReadingSample(cam1, _utc(10, minute, 0), 14))
        readings.append(ReadingSample(cam2, _utc(10, minute, 0), 10))

    # Boundary straddling around 10:30:00 (90m cutoff)
    readings.extend(
        [
            ReadingSample(cam1, _utc(10, 29, 50), 15),
            ReadingSample(cam2, _utc(10, 30, 10), 11),  # Completes closing tick -> stays in Session 1
            ReadingSample(cam1, _utc(10, 31, 50), 14),  # Cam1 already seen >= 10:28:00 -> starts Session 2
            ReadingSample(cam2, _utc(10, 32, 10), 10),  # Joins Session 2
        ]
    )

    sessions = assign_inferred_sessions(readings)
    assert len(sessions) == 2

    s1_pairs = {(r.camera_id, r.timestamp) for r in sessions[0]}
    s2_pairs = {(r.camera_id, r.timestamp) for r in sessions[1]}

    assert (cam1, _utc(10, 29, 50)) in s1_pairs
    assert (cam2, _utc(10, 30, 10)) in s1_pairs
    assert (cam1, _utc(10, 31, 50)) in s2_pairs
    assert (cam2, _utc(10, 32, 10)) in s2_pairs


def test_boundary_case_b1_already_reported_pre_cutoff_starts_new_session():
    """If Cam2 already reported inside [10:28:00, 10:30:00), a new 10:30:15 Cam2 reading starts Session 2."""
    cam1 = uuid.uuid4()
    cam2 = uuid.uuid4()
    readings = [
        ReadingSample(cam1, _utc(9, 0), 12),
        ReadingSample(cam1, _utc(9, 25), 12),
        ReadingSample(cam1, _utc(9, 50), 12),
        ReadingSample(cam1, _utc(10, 15), 12),
        ReadingSample(cam1, _utc(10, 29, 50), 12),
        ReadingSample(cam2, _utc(10, 29, 55), 8),
        ReadingSample(cam2, _utc(10, 30, 15), 9),
    ]

    sessions = assign_inferred_sessions(readings)
    assert len(sessions) == 2
    assert sessions[1] == [ReadingSample(cam2, _utc(10, 30, 15), 9)]


def test_boundary_case_b2_past_grace_starts_new_session():
    """A reading arriving strictly after cutoff + 120s (10:32:30 > 10:32:00) always starts Session 2."""
    cam1 = uuid.uuid4()
    cam2 = uuid.uuid4()
    readings = [
        ReadingSample(cam1, _utc(9, 0), 12),
        ReadingSample(cam1, _utc(9, 25), 12),
        ReadingSample(cam1, _utc(9, 50), 12),
        ReadingSample(cam1, _utc(10, 15), 12),
        ReadingSample(cam1, _utc(10, 29, 50), 12),
        ReadingSample(cam2, _utc(10, 32, 30), 9),
    ]

    sessions = assign_inferred_sessions(readings)
    assert len(sessions) == 2
    assert sessions[1] == [ReadingSample(cam2, _utc(10, 32, 30), 9)]


def test_30m_gap_before_90m_resets_max_duration_clock():
    """A 32m inactivity break after 57m creates a new session with a fresh 90m clock (cutoff pushed to 11:27)."""
    cam1 = uuid.uuid4()
    readings = [
        ReadingSample(cam1, _utc(9, 0), 12),
        ReadingSample(cam1, _utc(9, 25), 12),
        # 32-minute gap (> 30m) starts Session 2 at 09:57
        ReadingSample(cam1, _utc(9, 57), 15),
        ReadingSample(cam1, _utc(10, 20), 15),
        ReadingSample(cam1, _utc(10, 45), 15),
        ReadingSample(cam1, _utc(11, 10), 15),  # Still < 09:57 + 90m (11:27)
    ]

    sessions = assign_inferred_sessions(readings)
    assert len(sessions) == 2
    assert len(sessions[0]) == 2
    assert len(sessions[1]) == 4
    assert sessions[1][0].timestamp == _utc(9, 57)


def test_30m_gap_after_grace_window_cleanly_separates_next_block():
    """A 35m gap after a grace-paired 10:30:10 reading starts the next session cleanly."""
    cam1 = uuid.uuid4()
    cam2 = uuid.uuid4()
    readings = [
        ReadingSample(cam1, _utc(9, 0), 10),
        ReadingSample(cam1, _utc(9, 25), 10),
        ReadingSample(cam1, _utc(9, 50), 10),
        ReadingSample(cam1, _utc(10, 15), 10),
        ReadingSample(cam1, _utc(10, 29, 50), 10),
        ReadingSample(cam2, _utc(10, 30, 10), 10),
        # 34m 50s break
        ReadingSample(cam1, _utc(11, 5, 0), 11),
        ReadingSample(cam2, _utc(11, 5, 10), 11),
    ]

    sessions = assign_inferred_sessions(readings)
    assert len(sessions) == 2
    assert sessions[0][-1].timestamp == _utc(10, 30, 10)
    assert sessions[1][0].timestamp == _utc(11, 5, 0)


def test_camera_uuid_shuffling_preserves_identical_session_membership():
    """Swapping camera UUID order and shuffling reading arrival order yields identical logical sessions."""
    def run_scenario(cam_a: uuid.UUID, cam_b: uuid.UUID, cam_c: uuid.UUID, seed: int) -> list[set[tuple[str, datetime]]]:
        id_to_label = {cam_a: "A", cam_b: "B", cam_c: "C"}
        # Continuous 90m run where Cam A & Cam B have an identical timestamp tie at 10:31:50
        # while Cam C joins Session 1 on a 10:30:10 tie with Cam B (or same ts 10:31:50 as Cam A!)
        readings = [
            ReadingSample(cam_a, _utc(9, 0), 10),
            ReadingSample(cam_b, _utc(9, 0), 10),
            ReadingSample(cam_c, _utc(9, 0), 10),
            ReadingSample(cam_a, _utc(9, 25), 10),
            ReadingSample(cam_b, _utc(9, 25), 10),
            ReadingSample(cam_c, _utc(9, 25), 10),
            ReadingSample(cam_a, _utc(9, 50), 10),
            ReadingSample(cam_b, _utc(9, 50), 10),
            ReadingSample(cam_c, _utc(9, 50), 10),
            ReadingSample(cam_a, _utc(10, 15), 10),
            ReadingSample(cam_b, _utc(10, 15), 10),
            ReadingSample(cam_c, _utc(10, 15), 10),
            # Pre-cutoff: Cam A reports at 10:29:50; Cam B & C have not yet
            ReadingSample(cam_a, _utc(10, 29, 50), 10),
            # Exact timestamp tie at 10:31:50:
            # - Cam A already reported in [10:28:00, 10:31:50) -> starts Session 2
            # - Cam B & Cam C both did NOT report -> both finish Session 1 atomically!
            ReadingSample(cam_a, _utc(10, 31, 50), 11),
            ReadingSample(cam_b, _utc(10, 31, 50), 11),
            ReadingSample(cam_c, _utc(10, 31, 50), 11),
        ]
        rng = random.Random(seed)
        rng.shuffle(readings)
        grouped = assign_inferred_sessions(readings)
        return [{(id_to_label[r.camera_id], r.timestamp) for r in grp} for grp in grouped]

    # Case 1: UUID order A < B < C
    u1, u2, u3 = sorted([uuid.uuid4(), uuid.uuid4(), uuid.uuid4()], key=str)
    baseline = run_scenario(u1, u2, u3, seed=1)
    assert len(baseline) == 2
    assert ("B", _utc(10, 31, 50)) in baseline[0]
    assert ("C", _utc(10, 31, 50)) in baseline[0]
    assert ("A", _utc(10, 31, 50)) in baseline[1]

    # Case 2: Flip UUID ordering (C < B < A) and shuffle inputs multiple times
    for seed_val in (2, 7, 42):
        flipped = run_scenario(u3, u2, u1, seed=seed_val)
        assert flipped == baseline
        swapped = run_scenario(u2, u3, u1, seed=seed_val + 10)
        assert swapped == baseline


# ---------------------------------------------------------------------------
# 2. Pure Unit Tests: Coverage Rules, Unknown & Incomplete Handling
# ---------------------------------------------------------------------------


def test_unknown_camera_coverage_returns_unverified():
    """Active cameras with UNKNOWN coverage must return UNVERIFIED and observed_count=None."""
    centre_id = uuid.uuid4()
    cam1 = _cam("Cam 1", CameraCoverageType.UNKNOWN, None)
    readings = [ReadingSample(cam1.id, _utc(9, 0), 22)]

    result = aggregate_centre_inferred_sessions(centre_id, date(2026, 11, 21), [cam1], readings)
    assert result.coverage_verified is False
    assert result.unverified_session_count == 1
    assert result.verified_session_count == 0
    obs = result.inferred_sessions[0]
    assert obs.status == InferredSessionStatus.UNVERIFIED
    assert obs.is_verified is False
    assert obs.observed_count is None
    assert cam1.id in obs.unverified_camera_ids


def test_mixed_verified_and_unknown_camera_returns_unverified():
    """If one camera is SEPARATE and another is UNKNOWN, entire centre aggregation stays UNVERIFIED."""
    centre_id = uuid.uuid4()
    cam1 = _cam("Room 1", CameraCoverageType.SEPARATE, "room_1")
    cam2 = _cam("Room 2", CameraCoverageType.UNKNOWN, None)
    readings = [
        ReadingSample(cam1.id, _utc(9, 0), 15),
        ReadingSample(cam2.id, _utc(9, 0), 12),
    ]

    result = aggregate_centre_inferred_sessions(centre_id, date(2026, 11, 21), [cam1, cam2], readings)
    assert result.coverage_verified is False
    assert result.inferred_sessions[0].status == InferredSessionStatus.UNVERIFIED
    assert result.inferred_sessions[0].observed_count is None
    assert result.inferred_sessions[0].unverified_camera_ids == [cam2.id]


def test_missing_verified_camera_returns_incomplete_never_zero():
    """Missing camera reading in a session returns INCOMPLETE (never treated as 0)."""
    centre_id = uuid.uuid4()
    cam1 = _cam("Room 101", CameraCoverageType.SEPARATE, "room_101")
    cam2 = _cam("Room 204", CameraCoverageType.SEPARATE, "room_204")
    readings = [
        ReadingSample(cam1.id, _utc(9, 0), 14),
        ReadingSample(cam1.id, _utc(9, 5), 15),
        # cam2 missing during 09:00 session, but reports at 11:30 session with cam1
        ReadingSample(cam1.id, _utc(11, 30), 14),
        ReadingSample(cam2.id, _utc(11, 30), 11),
    ]

    result = aggregate_centre_inferred_sessions(centre_id, date(2026, 11, 21), [cam1, cam2], readings)
    assert result.coverage_verified is True
    assert result.incomplete_session_count == 1
    assert result.verified_session_count == 1

    s1, s2 = result.inferred_sessions
    assert s1.status == InferredSessionStatus.INCOMPLETE
    assert s1.is_verified is False
    assert s1.observed_count is None
    assert s1.missing_camera_ids == [cam2.id]

    assert s2.status == InferredSessionStatus.VERIFIED
    assert s2.is_verified is True
    assert s2.observed_count == 25


def test_overlapping_uses_max_and_separate_uses_sum():
    """Verify exact numerical example: max(18, 20) in overlapping zone + 10 in separate zone = 30."""
    centre_id = uuid.uuid4()
    cam1 = _cam("Hall Front", CameraCoverageType.OVERLAPPING, "main_hall")
    cam2 = _cam("Hall Rear", CameraCoverageType.OVERLAPPING, "main_hall")
    cam3 = _cam("Solar Lab", CameraCoverageType.SEPARATE, "solar_lab")

    readings = [
        ReadingSample(cam1.id, _utc(9, 0), 18),
        ReadingSample(cam1.id, _utc(9, 2), 19),
        ReadingSample(cam1.id, _utc(9, 4), 18),
        ReadingSample(cam2.id, _utc(9, 0), 20),
        ReadingSample(cam2.id, _utc(9, 2), 21),
        ReadingSample(cam2.id, _utc(9, 4), 20),
        ReadingSample(cam3.id, _utc(9, 0), 10),
        ReadingSample(cam3.id, _utc(9, 2), 10),
        ReadingSample(cam3.id, _utc(9, 4), 11),
    ]

    result = aggregate_centre_inferred_sessions(centre_id, date(2026, 11, 21), [cam1, cam2, cam3], readings)
    assert result.verified_session_count == 1
    obs = result.inferred_sessions[0]
    assert obs.status == InferredSessionStatus.VERIFIED
    assert obs.observed_count == 30
    assert obs.zone_counts == {"main_hall": 20, "solar_lab": 10}
    assert obs.reading_count == 9


def test_missing_zone_or_duplicate_separate_zone_returns_unverified():
    """Verified cameras missing coverage_zone or sharing SEPARATE zone return UNVERIFIED defensively."""
    centre_id = uuid.uuid4()
    cam1 = _cam("A", CameraCoverageType.SEPARATE, "lab_a")
    cam2 = _cam("B", CameraCoverageType.SEPARATE, "LAB_A ")
    cam3 = _cam("C", CameraCoverageType.OVERLAPPING, None)

    res_dup = aggregate_centre_inferred_sessions(
        centre_id,
        date(2026, 11, 21),
        [cam1, cam2],
        [ReadingSample(cam1.id, _utc(9, 0), 10), ReadingSample(cam2.id, _utc(9, 0), 10)],
    )
    assert res_dup.coverage_verified is False
    assert res_dup.inferred_sessions[0].status == InferredSessionStatus.UNVERIFIED
    assert res_dup.inferred_sessions[0].observed_count is None

    res_missing_zone = aggregate_centre_inferred_sessions(
        centre_id,
        date(2026, 11, 21),
        [cam3],
        [ReadingSample(cam3.id, _utc(9, 0), 10)],
    )
    assert res_missing_zone.coverage_verified is False
    assert res_missing_zone.inferred_sessions[0].status == InferredSessionStatus.UNVERIFIED


def test_multiple_readings_same_session_collapse_to_median():
    """Verify multiple readings in one inferred session collapse to 1 session using rounded integer median."""
    centre_id = uuid.uuid4()
    cam1 = _cam("Main Lab", CameraCoverageType.SEPARATE, "main_lab")
    readings = [
        ReadingSample(cam1.id, _utc(9, 0), 12),
        ReadingSample(cam1.id, _utc(9, 2), 13),
        ReadingSample(cam1.id, _utc(9, 4), 14),
        ReadingSample(cam1.id, _utc(9, 6), 30),  # Transient spike -> median of [12, 13, 14, 30] = round(13.5) = 14
    ]

    result = aggregate_centre_inferred_sessions(centre_id, date(2026, 11, 21), [cam1], readings)
    assert result.verified_session_count == 1
    assert len(result.inferred_sessions) == 1
    obs = result.inferred_sessions[0]
    assert obs.reading_count == 4
    assert obs.observed_count == 14


# ---------------------------------------------------------------------------
# 3. Isolated PostgreSQL Test-DB Integration Tests (NEVER touches live pop_db)
# ---------------------------------------------------------------------------


def _build_isolated_test_db_urls() -> tuple[str, str]:
    """Derive isolated test DB URL (`pop_test_db`), guaranteeing it never equals `pop_db`."""
    explicit_test_url = os.getenv("TEST_DATABASE_URL")
    if explicit_test_url:
        assert not explicit_test_url.endswith("/pop_db"), "Tests must NEVER target live pop_db"
        base_admin = explicit_test_url.rsplit("/", 1)[0] + "/postgres"
        return explicit_test_url, base_admin

    base_prefix = settings.DATABASE_URL.rsplit("/", 1)[0]
    return f"{base_prefix}/pop_test_db", f"{base_prefix}/postgres"


@pytest_asyncio.fixture(scope="module")
async def isolated_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Create and migrate/initialize an isolated `pop_test_db`, never touching live `pop_db`."""
    test_url, admin_url = _build_isolated_test_db_urls()
    db_name = test_url.rsplit("/", 1)[-1]
    assert db_name != "pop_db", "Refusing to run integration tests against live pop_db"

    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with admin_engine.connect() as conn:
        exists = await conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :name"),
            {"name": db_name},
        )
        if not exists.scalar():
            await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    await admin_engine.dispose()

    test_engine = create_async_engine(test_url, poolclass=NullPool)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await test_engine.dispose()


@pytest.mark.asyncio
async def test_db_camera_defaults_unknown_and_separate_zone_unique_index(isolated_db_session: AsyncSession):
    """Verify PostgreSQL defaults coverage_type=UNKNOWN and enforces unique active SEPARATE zone per centre."""
    centre = Centre(
        name="Isolated Test Centre",
        code=f"TST-{uuid.uuid4().hex[:6]}",
        state="Delhi",
        district="New Delhi",
    )
    isolated_db_session.add(centre)
    await isolated_db_session.flush()

    default_cam = Camera(centre_id=centre.id, name="Default Cam")
    isolated_db_session.add(default_cam)
    await isolated_db_session.flush()
    assert default_cam.coverage_type == CameraCoverageType.UNKNOWN
    assert default_cam.coverage_zone is None

    # Adding two active SEPARATE cameras with normalized matching zone must fail in PostgreSQL
    sep_cam_1 = Camera(
        centre_id=centre.id,
        name="Lab A Cam 1",
        coverage_type=CameraCoverageType.SEPARATE,
        coverage_zone="Room_101",
    )
    isolated_db_session.add(sep_cam_1)
    await isolated_db_session.flush()

    sep_cam_2 = Camera(
        centre_id=centre.id,
        name="Lab A Cam 2",
        coverage_type=CameraCoverageType.SEPARATE,
        coverage_zone=" room_101 ",
    )
    isolated_db_session.add(sep_cam_2)
    with pytest.raises(IntegrityError):
        await isolated_db_session.flush()
    await isolated_db_session.rollback()


@pytest.mark.asyncio
async def test_db_aggregate_centre_inferred_sessions_for_date(isolated_db_session: AsyncSession):
    """Verify full DB query aggregation across OVERLAPPING + SEPARATE cameras and INCOMPLETE fallback."""
    centre = Centre(
        name="Isolated MultiCam Centre",
        code=f"MC-{uuid.uuid4().hex[:6]}",
        state="Karnataka",
        district="Bengaluru",
    )
    isolated_db_session.add(centre)
    await isolated_db_session.flush()

    c1 = Camera(
        centre_id=centre.id,
        name="Hall Front",
        coverage_type=CameraCoverageType.OVERLAPPING,
        coverage_zone="main_hall",
    )
    c2 = Camera(
        centre_id=centre.id,
        name="Hall Rear",
        coverage_type=CameraCoverageType.OVERLAPPING,
        coverage_zone="main_hall",
    )
    c3 = Camera(
        centre_id=centre.id,
        name="Solar Bay",
        coverage_type=CameraCoverageType.SEPARATE,
        coverage_zone="solar_bay",
    )
    isolated_db_session.add_all([c1, c2, c3])
    await isolated_db_session.flush()

    target = date(2026, 11, 20)
    db_readings = [
        # Session 1 (09:00): All 3 cameras report -> VERIFIED: max(18, 20) + 10 = 30
        Reading(centre_id=centre.id, camera_id=c1.id, timestamp=_utc(9, 0, day=20), raw_count=18, stable_count=18, frame_quality=0.9),
        Reading(centre_id=centre.id, camera_id=c2.id, timestamp=_utc(9, 0, day=20), raw_count=20, stable_count=20, frame_quality=0.9),
        Reading(centre_id=centre.id, camera_id=c3.id, timestamp=_utc(9, 0, day=20), raw_count=10, stable_count=10, frame_quality=0.9),
        # Session 2 (11:30): c3 missing -> INCOMPLETE
        Reading(centre_id=centre.id, camera_id=c1.id, timestamp=_utc(11, 30, day=20), raw_count=16, stable_count=16, frame_quality=0.9),
        Reading(centre_id=centre.id, camera_id=c2.id, timestamp=_utc(11, 30, day=20), raw_count=17, stable_count=17, frame_quality=0.9),
    ]
    isolated_db_session.add_all(db_readings)
    await isolated_db_session.commit()

    res = await aggregate_centre_inferred_sessions_for_date(isolated_db_session, centre.id, target)
    assert res.active_camera_count == 3
    assert res.coverage_verified is True
    assert res.verified_session_count == 1
    assert res.incomplete_session_count == 1
    assert res.inferred_sessions[0].observed_count == 30
    assert res.inferred_sessions[1].status == InferredSessionStatus.INCOMPLETE
    assert res.inferred_sessions[1].missing_camera_ids == [c3.id]
