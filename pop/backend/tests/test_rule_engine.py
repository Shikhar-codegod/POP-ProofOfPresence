"""Unit and isolated-DB integration tests for Module 2.2 rule engine & /centres/{id}/flags."""

import os
import random
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401
from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.attendance_record import AttendanceRecord
from app.models.base import Base
from app.models.camera import Camera, CameraCoverageType
from app.models.centre import Centre
from app.models.flag import Flag, FlagAuditLog, FlagSeverity, FlagStatus
from app.models.reading import Reading
from app.models.user import User, UserRole
from app.services.aggregation_service import InferredSessionObservation, InferredSessionStatus
from app.services.rule_engine import (
    GHOST_ATTENDANCE_MISMATCH,
    detect_consecutive_ghost_attendance_streak,
    evaluate_centre_attendance,
    evaluate_centre_attendance_for_date,
)


def _utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, 0, tzinfo=UTC)


def _obs(
    centre_id: uuid.UUID,
    day: int,
    hour: int,
    observed_count: int | None,
    status: InferredSessionStatus = InferredSessionStatus.VERIFIED,
    suffix: str = "",
) -> InferredSessionObservation:
    ws = _utc(day, hour)
    we = _utc(day, hour, 30)
    return InferredSessionObservation(
        inferred_session_id=f"{centre_id}:{ws.isoformat()}{suffix}",
        window_start=ws,
        window_end=we,
        status=status,
        is_verified=(status == InferredSessionStatus.VERIFIED),
        observed_count=observed_count,
        reading_count=2 if observed_count is not None else 1,
        reason="Test observation",
    )


# ---------------------------------------------------------------------------
# 1. Pure Unit Tests: Streak, Reset, Ignored States & Same-Date Matching
# ---------------------------------------------------------------------------


def test_rule_triggers_high_flag_when_3_or_more_verified_sessions_below_70_pct():
    """3+ consecutive verified inferred sessions below 70% triggers a HIGH evaluation with exact numbers."""
    cid = uuid.uuid4()
    sessions = [
        _obs(cid, 21, 9, 7),
        _obs(cid, 21, 11, 8),
        _obs(cid, 21, 14, 9),
        _obs(cid, 21, 16, 7),
    ]
    attendance = {date(2026, 11, 21): 32}  # 70% = 22.4

    ev = detect_consecutive_ghost_attendance_streak(sessions, attendance)
    assert ev.triggered is True
    assert len(ev.qualifying_streak) == 4
    assert ev.anchor_date == date(2026, 11, 21)
    assert ev.anchor_official_count == 32
    assert ev.anchor_observed_count == 9
    assert ev.description is not None
    assert "32" in ev.description
    assert "9" in ev.description
    assert "70%" in ev.description
    assert "2026-11-21" in ev.description


def test_rule_does_not_trigger_below_min_sessions():
    """Only 2 violating sessions (< 3 required) must not trigger a HIGH mismatch flag."""
    cid = uuid.uuid4()
    sessions = [
        _obs(cid, 21, 9, 10),
        _obs(cid, 21, 11, 12),
        _obs(cid, 21, 14, 25),  # Compliant
        _obs(cid, 21, 16, 26),  # Compliant
    ]
    ev = detect_consecutive_ghost_attendance_streak(sessions, {date(2026, 11, 21): 30})
    assert ev.triggered is False


def test_rule_boundary_exact_70_percent_is_compliant():
    """Observed == 70.0% (7/10 and 21/30) is compliant; strictly < 70% (6/10) violates."""
    cid = uuid.uuid4()
    compliant_sessions = [
        _obs(cid, 21, 9, 7),
        _obs(cid, 21, 11, 7),
        _obs(cid, 21, 14, 7),
    ]
    ev_compliant = detect_consecutive_ghost_attendance_streak(compliant_sessions, {date(2026, 11, 21): 10})
    assert ev_compliant.triggered is False

    violating_sessions = [
        _obs(cid, 21, 9, 6),
        _obs(cid, 21, 11, 6),
        _obs(cid, 21, 14, 6),
    ]
    ev_violating = detect_consecutive_ghost_attendance_streak(violating_sessions, {date(2026, 11, 21): 10})
    assert ev_violating.triggered is True
    assert ev_violating.anchor_observed_count == 6


def test_rule_ignores_unverified_and_incomplete_sessions():
    """UNVERIFIED and INCOMPLETE sessions (even with observed_count=None or 0) never trigger false flags."""
    cid = uuid.uuid4()
    sessions = [
        _obs(cid, 21, 9, None, status=InferredSessionStatus.UNVERIFIED),
        _obs(cid, 21, 11, None, status=InferredSessionStatus.INCOMPLETE),
        _obs(cid, 21, 14, 0, status=InferredSessionStatus.UNVERIFIED),
        _obs(cid, 21, 16, None, status=InferredSessionStatus.INCOMPLETE),
    ]
    ev = detect_consecutive_ghost_attendance_streak(sessions, {date(2026, 11, 21): 30})
    assert ev.triggered is False
    assert ev.ignored_unverified_or_incomplete == 4


def test_rule_compliant_verified_session_resets_low_session_streak():
    """2 low + 1 compliant (>= 70%) + 1 low resets streak to 1 and must NOT trigger a flag."""
    cid = uuid.uuid4()
    sessions = [
        _obs(cid, 21, 9, 5),   # Low (streak = 1)
        _obs(cid, 21, 11, 6),  # Low (streak = 2)
        _obs(cid, 21, 14, 24), # Compliant 80% -> resets streak to 0!
        _obs(cid, 21, 16, 5),  # Low (streak = 1)
    ]
    ev = detect_consecutive_ghost_attendance_streak(sessions, {date(2026, 11, 21): 30})
    assert ev.triggered is False
    assert ev.compliant_resets == 1


def test_rule_unverified_session_ignored_between_low_sessions_does_not_reset_streak():
    """An INCOMPLETE gap does not falsely erase prior violating sessions or count as a violation itself."""
    cid = uuid.uuid4()
    sessions = [
        _obs(cid, 21, 9, 5),
        _obs(cid, 21, 11, 6),
        _obs(cid, 21, 13, None, status=InferredSessionStatus.INCOMPLETE),
        _obs(cid, 21, 16, 7),
    ]
    ev = detect_consecutive_ghost_attendance_streak(sessions, {date(2026, 11, 21): 30})
    assert ev.triggered is True
    assert len(ev.qualifying_streak) == 3
    assert ev.ignored_unverified_or_incomplete == 1


def test_rule_multi_day_consecutive_streak_matches_same_date_official_count():
    """Each session compares strictly against same-date official attendance; flag stores matching anchor date counts."""
    cid = uuid.uuid4()
    # Day 1 (Nov 20): official = 30; observed = 15 (50%) and 14 (46.7%)
    # Day 2 (Nov 21): official = 10; observed = 4 (40%)
    # Flag anchor MUST come strictly from Day 2 (official=10, observed=4), NOT Day 1's 15!
    sessions = [
        _obs(cid, 20, 9, 15),
        _obs(cid, 20, 14, 14),
        _obs(cid, 21, 9, 4),
    ]
    attendance = {
        date(2026, 11, 20): 30,
        date(2026, 11, 21): 10,
    }
    ev = detect_consecutive_ghost_attendance_streak(sessions, attendance)
    assert ev.triggered is True
    assert ev.anchor_date == date(2026, 11, 21)
    assert ev.anchor_official_count == 10
    assert ev.anchor_observed_count == 4
    assert ev.description is not None
    assert "15/30" in ev.description
    assert "14/30" in ev.description
    assert "4/10" in ev.description


def test_rule_deterministic_ordering_with_identical_session_timestamps():
    """Shuffling input observations including identical window_start timestamps yields identical results."""
    cid = uuid.uuid4()
    base_sessions = [
        _obs(cid, 21, 9, 5, suffix="_a"),
        _obs(cid, 21, 9, 6, suffix="_b"),
        _obs(cid, 21, 11, 25, suffix="_c"),
        _obs(cid, 21, 14, 7, suffix="_d"),
        _obs(cid, 21, 16, 8, suffix="_e"),
    ]
    attendance = {date(2026, 11, 21): 30}
    baseline = detect_consecutive_ghost_attendance_streak(base_sessions, attendance)

    for seed in (1, 9, 42):
        shuffled = list(base_sessions)
        random.Random(seed).shuffle(shuffled)
        result = detect_consecutive_ghost_attendance_streak(shuffled, attendance)
        assert result == baseline


def test_rule_handles_zero_official_attendance_safely():
    """official_present_count == 0 skips safely without division-by-zero."""
    cid = uuid.uuid4()
    sessions = [_obs(cid, 21, 9, 0), _obs(cid, 21, 11, 0), _obs(cid, 21, 14, 0)]
    ev = detect_consecutive_ghost_attendance_streak(sessions, {date(2026, 11, 21): 0})
    assert ev.triggered is False
    assert ev.ignored_missing_attendance == 3


# ---------------------------------------------------------------------------
# 2. Isolated PostgreSQL Test-DB Tests (`pop_test_db` ONLY - never pop_db)
# ---------------------------------------------------------------------------


def _build_isolated_test_db_urls() -> tuple[str, str]:
    explicit_test_url = os.getenv("TEST_DATABASE_URL")
    if explicit_test_url:
        assert not explicit_test_url.endswith("/pop_db"), "Tests must NEVER target live pop_db"
        return explicit_test_url, explicit_test_url.rsplit("/", 1)[0] + "/postgres"
    base_prefix = settings.DATABASE_URL.rsplit("/", 1)[0]
    return f"{base_prefix}/pop_test_db", f"{base_prefix}/postgres"


@pytest_asyncio.fixture(scope="module")
async def isolated_db_session() -> AsyncGenerator[tuple[AsyncSession, async_sessionmaker[AsyncSession]], None]:
    """Initialize isolated `pop_test_db`, never touching live `pop_db`."""
    test_url, admin_url = _build_isolated_test_db_urls()
    db_name = test_url.rsplit("/", 1)[-1]
    assert db_name != "pop_db", "Refusing to run integration tests against live pop_db"

    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with admin_engine.connect() as conn:
        exists = await conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": db_name})
        if not exists.scalar():
            await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    await admin_engine.dispose()

    test_engine = create_async_engine(test_url, poolclass=NullPool)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session, session_factory

    await test_engine.dispose()


async def _seed_verified_mismatch_centre(
    session: AsyncSession,
    code_prefix: str = "RULE",
) -> tuple[Centre, Camera]:
    centre = Centre(
        name="Isolated Mismatch Centre",
        code=f"{code_prefix}-{uuid.uuid4().hex[:6]}",
        state="Odisha",
        district="Khordha",
    )
    session.add(centre)
    await session.flush()

    cam = Camera(
        centre_id=centre.id,
        name="Main Stitching Hall",
        coverage_type=CameraCoverageType.SEPARATE,
        coverage_zone="stitching_hall",
    )
    session.add(cam)
    await session.flush()

    att = AttendanceRecord(
        centre_id=centre.id,
        date=date(2026, 11, 21),
        enrolled_count=35,
        official_present_count=32,
        source="portal",
    )
    session.add(att)

    for hour, stable in [(9, 6), (11, 7), (14, 9), (16, 7)]:
        session.add(
            Reading(
                centre_id=centre.id,
                camera_id=cam.id,
                timestamp=_utc(21, hour),
                raw_count=stable,
                stable_count=stable,
                frame_quality=0.88,
            )
        )

    await session.commit()
    return centre, cam


@pytest.mark.asyncio
async def test_db_evaluate_creates_flag_audit_log_and_deduplicates_active_statuses(
    isolated_db_session: tuple[AsyncSession, async_sessionmaker[AsyncSession]],
):
    """Repeated evaluation creates only 1 active flag (OPEN/ASSIGNED/CONFIRMED) and logs refreshes."""
    session, _ = isolated_db_session
    centre, _ = await _seed_verified_mismatch_centre(session, "DEDUP")

    # 1. First evaluation creates OPEN flag + CREATED_BY_RULE_ENGINE audit entry
    res1 = await evaluate_centre_attendance_for_date(session, centre.id, date(2026, 11, 21))
    await session.commit()
    assert res1.created is True
    assert res1.flag is not None
    assert res1.flag.severity == FlagSeverity.HIGH
    assert res1.flag.status == FlagStatus.OPEN
    assert res1.flag.official_count == 32
    assert res1.flag.observed_count == 9
    first_flag_id = res1.flag.id

    # 2. Re-evaluation refreshes existing OPEN flag without inserting a duplicate
    res2 = await evaluate_centre_attendance(session, centre.id, as_of_date=date(2026, 11, 21))
    await session.commit()
    assert res2.created is False
    assert res2.refreshed is True
    assert res2.flag is not None
    assert res2.flag.id == first_flag_id

    # 3. Even when flag is ASSIGNED or CONFIRMED, deduplication keeps its status & blocks duplicates
    for active_status in (FlagStatus.ASSIGNED, FlagStatus.CONFIRMED):
        res2.flag.status = active_status
        await session.commit()

        res_repeat = await evaluate_centre_attendance(session, centre.id, as_of_date=date(2026, 11, 21))
        await session.commit()
        assert res_repeat.created is False
        assert res_repeat.flag is not None
        assert res_repeat.flag.id == first_flag_id
        assert res_repeat.flag.status == active_status

    # Verify DB partial unique index `uq_flags_active_dedup` also blocks direct duplicate active inserts
    dup_flag = Flag(
        centre_id=centre.id,
        camera_id=None,
        flag_type=GHOST_ATTENDANCE_MISMATCH,
        severity=FlagSeverity.HIGH,
        status=FlagStatus.OPEN,
        description="Duplicate insert should fail constraint",
        date=date(2026, 11, 21),
        official_count=32,
        observed_count=9,
    )
    session.add(dup_flag)
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()

    logs_res = await session.execute(
        select(FlagAuditLog).where(FlagAuditLog.flag_id == first_flag_id).order_by(FlagAuditLog.created_at.asc())
    )
    logs = list(logs_res.scalars().all())
    assert len(logs) == 4
    assert logs[0].action == "CREATED_BY_RULE_ENGINE"
    assert logs[1].action == "REFRESHED_BY_RULE_ENGINE"


@pytest.mark.asyncio
async def test_db_reopens_new_flag_after_resolved_or_false_positive(
    isolated_db_session: tuple[AsyncSession, async_sessionmaker[AsyncSession]],
):
    """Once previous flag is RESOLVED or FALSE_POSITIVE, a subsequent violation opens a new flag."""
    session, _ = isolated_db_session
    centre, _ = await _seed_verified_mismatch_centre(session, "REOPEN")

    res1 = await evaluate_centre_attendance_for_date(session, centre.id, date(2026, 11, 21))
    assert res1.flag is not None
    res1.flag.status = FlagStatus.RESOLVED
    await session.commit()

    res2 = await evaluate_centre_attendance_for_date(session, centre.id, date(2026, 11, 21))
    await session.commit()
    assert res2.created is True
    assert res2.flag is not None
    assert res2.flag.id != res1.flag.id
    assert res2.flag.status == FlagStatus.OPEN


@pytest.mark.asyncio
async def test_db_unverified_camera_centre_raises_zero_flags(
    isolated_db_session: tuple[AsyncSession, async_sessionmaker[AsyncSession]],
):
    """Centre whose camera coverage is UNKNOWN produces zero mismatch flags even with low counts."""
    session, _ = isolated_db_session
    centre = Centre(
        name="Unverified Coverage Centre",
        code=f"UNK-{uuid.uuid4().hex[:6]}",
        state="Uttar Pradesh",
        district="Varanasi",
    )
    session.add(centre)
    await session.flush()

    cam = Camera(centre_id=centre.id, name="Unverified Cam", coverage_type=CameraCoverageType.UNKNOWN)
    session.add(cam)
    await session.flush()

    session.add(
        AttendanceRecord(
            centre_id=centre.id,
            date=date(2026, 11, 21),
            enrolled_count=30,
            official_present_count=28,
            source="portal",
        )
    )
    for hour in (9, 11, 14, 16):
        session.add(
            Reading(
                centre_id=centre.id,
                camera_id=cam.id,
                timestamp=_utc(21, hour),
                raw_count=2,
                stable_count=2,
                frame_quality=0.90,
            )
        )
    await session.commit()

    res = await evaluate_centre_attendance_for_date(session, centre.id, date(2026, 11, 21))
    assert res.created is False
    assert res.flag is None
    assert res.evaluation.ignored_unverified_or_incomplete == 4


@pytest.mark.asyncio
async def test_api_get_centre_flags_read_only_rbac_and_404(
    isolated_db_session: tuple[AsyncSession, async_sessionmaker[AsyncSession]],
):
    """GET /api/v1/centres/{id}/flags enforces auth, returns contract JSON read-only, and 404s unknown IDs."""
    session, session_factory = isolated_db_session
    centre, _ = await _seed_verified_mismatch_centre(session, "API")
    await evaluate_centre_attendance_for_date(session, centre.id, date(2026, 11, 21))

    test_user = User(
        email=f"viewer.{uuid.uuid4().hex[:6]}@pop.gov.in",
        hashed_password=get_password_hash("ViewerSecret123!"),
        role=UserRole.VIEWER,
        is_active=True,
    )
    session.add(test_user)
    await session.commit()

    token = create_access_token(
        {"sub": test_user.email, "user_id": str(test_user.id), "role": test_user.role.value}
    )
    headers = {"Authorization": f"Bearer {token}"}

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as test_db_sess:
            yield test_db_sess

    app.dependency_overrides[get_db] = _override_get_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            unauth = await client.get(f"/api/v1/centres/{centre.id}/flags")
            assert unauth.status_code == 401

            ok_res = await client.get(f"/api/v1/centres/{centre.id}/flags", headers=headers)
            assert ok_res.status_code == 200
            body = ok_res.json()
            assert body["centre_id"] == str(centre.id)
            assert len(body["flags"]) == 1
            item = body["flags"][0]
            assert item["flag_type"] == GHOST_ATTENDANCE_MISMATCH
            assert item["severity"] == "HIGH"
            assert item["status"] == "OPEN"
            assert item["official_count"] == 32
            assert item["observed_count"] == 9
            assert item["date"] == "2026-11-21"
            assert "32" in item["description"]

            missing_res = await client.get(
                "/api/v1/centres/00000000-0000-0000-0000-000000000000/flags",
                headers=headers,
            )
            assert missing_res.status_code == 404
            assert missing_res.json()["detail"]["error"]["code"] == "CENTRE_NOT_FOUND"
    finally:
        app.dependency_overrides.clear()
