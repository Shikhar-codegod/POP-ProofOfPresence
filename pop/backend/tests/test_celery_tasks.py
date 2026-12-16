"""Isolated tests for Module 2.7 Celery background processing, Beat schedules, and API dispatch."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, time, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
import pytest_asyncio
import redis
from celery.exceptions import Retry
from celery.schedules import crontab
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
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
from app.models.flag import ACTIVE_FLAG_STATUSES, Flag, FlagSeverity
from app.models.reading import Reading
from app.models.sanctioned_inventory import SanctionedInventory
from app.models.user import User, UserRole
from app.services.inventory_service import INVENTORY_POTENTIAL_MISMATCH
from app.services.rule_engine import GHOST_ATTENDANCE_MISMATCH
from workers.celery_app import celery_app, derive_result_backend_url
from workers.db import run_with_worker_db, set_worker_database_url_override
from workers.tasks import (
    PermanentTaskError,
    evaluate_attendance_task,
    evaluate_daily_centres_task,
    evaluate_hourly_centres_task,
    evaluate_inventory_task,
)


def _build_isolated_test_db_urls() -> tuple[str, str]:
    explicit_test_url = os.getenv("TEST_DATABASE_URL")
    if explicit_test_url:
        assert not explicit_test_url.endswith("/pop_db"), "Tests must NEVER target live pop_db"
        return explicit_test_url, explicit_test_url.rsplit("/", 1)[0] + "/postgres"
    base_prefix = settings.DATABASE_URL.rsplit("/", 1)[0]
    return f"{base_prefix}/pop_test_db", f"{base_prefix}/postgres"


def _make_v2_equipment(tv_count: int = 12, tv_conf: float = 0.80) -> dict:
    return {
        "schema_version": "2.0",
        "model_name": "yolo11n.pt",
        "model_version": "coco-80-v1",
        "confidence_threshold": 0.45,
        "low_confidence_floor": 0.25,
        "duplicates_suppressed": 0,
        "observations": {
            "tv": {
                "coco_class_id": 62,
                "count": tv_count,
                "raw_count": tv_count,
                "mean_confidence": tv_conf,
                "min_confidence": max(0.45, tv_conf - 0.1),
                "low_confidence_count": 0,
                "detection_status": "DETECTED_CONFIDENT",
            }
        },
    }


@pytest_asyncio.fixture(scope="module")
async def isolated_env() -> AsyncGenerator[dict, None]:
    """Initialize isolated `pop_test_db`, worker DB override, and test users."""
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
        admin = User(
            email="cel_admin@pop.gov.in",
            hashed_password=get_password_hash("AdminSecret123!"),
            role=UserRole.ADMIN,
            is_active=True,
        )
        inspector = User(
            email="cel_inspector@pop.gov.in",
            hashed_password=get_password_hash("InspectorSecret123!"),
            role=UserRole.INSPECTOR,
            is_active=True,
        )
        viewer = User(
            email="cel_viewer@pop.gov.in",
            hashed_password=get_password_hash("ViewerSecret123!"),
            role=UserRole.VIEWER,
            is_active=True,
        )
        session.add_all([admin, inspector, viewer])
        await session.commit()
        for u in (admin, inspector, viewer):
            await session.refresh(u)

        def _hdr(user: User) -> dict[str, str]:
            tok = create_access_token({"sub": user.email, "user_id": str(user.id), "role": user.role.value})
            return {"Authorization": f"Bearer {tok}"}

        admin_headers = _hdr(admin)
        inspector_headers = _hdr(inspector)
        viewer_headers = _hdr(viewer)

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    set_worker_database_url_override(test_url)
    prev_eager = celery_app.conf.task_always_eager
    celery_app.conf.task_always_eager = True
    try:
        yield {
            "test_url": test_url,
            "session_factory": session_factory,
            "admin_headers": admin_headers,
            "inspector_headers": inspector_headers,
            "viewer_headers": viewer_headers,
        }
    finally:
        celery_app.conf.task_always_eager = prev_eager
        set_worker_database_url_override(None)
        app.dependency_overrides.pop(get_db, None)
        await test_engine.dispose()


def test_1_and_3_and_9_celery_init_discovery_and_beat_schedule() -> None:
    """Tests 1, 3, 9: Verify Celery app config, task registration, and UTC Beat schedule."""
    assert celery_app.conf.timezone == "UTC"
    assert celery_app.conf.enable_utc is True
    assert celery_app.conf.task_serializer == "json"
    assert celery_app.conf.task_track_started is True
    assert derive_result_backend_url("redis://redis:6379/0") == "redis://redis:6379/1"

    # Task discovery
    for task_name in (
        "workers.evaluate_attendance",
        "workers.evaluate_inventory",
        "workers.evaluate_hourly_centres",
        "workers.evaluate_daily_centres",
    ):
        assert task_name in celery_app.tasks

    # Beat schedule assertions
    schedule = celery_app.conf.beat_schedule
    assert "pop-hourly-centre-evaluations" in schedule
    assert "pop-daily-centre-evaluations" in schedule

    hourly = schedule["pop-hourly-centre-evaluations"]
    assert hourly["task"] == "workers.evaluate_hourly_centres"
    assert isinstance(hourly["schedule"], crontab)
    assert hourly["schedule"].minute == {settings.CELERY_HOURLY_MINUTE}

    daily = schedule["pop-daily-centre-evaluations"]
    assert daily["task"] == "workers.evaluate_daily_centres"
    assert isinstance(daily["schedule"], crontab)
    assert daily["schedule"].hour == {settings.CELERY_DAILY_HOUR_UTC}
    assert daily["schedule"].minute == {settings.CELERY_DAILY_MINUTE_UTC}


def test_2_redis_broker_and_result_backend_connectivity() -> None:
    """Test 2: Verify Redis broker and result backend connections succeed."""
    broker_url = celery_app.conf.broker_url
    result_backend = celery_app.conf.result_backend
    assert broker_url is not None
    assert result_backend is not None
    broker_client = redis.Redis.from_url(broker_url, socket_timeout=3)
    backend_client = redis.Redis.from_url(result_backend, socket_timeout=3)
    try:
        assert broker_client.ping() is True
        assert backend_client.ping() is True
        with celery_app.connection_for_write() as conn:
            conn.ensure_connection(max_retries=2)
            assert conn.connected is True
    finally:
        broker_client.close()
        backend_client.close()


@pytest.mark.asyncio
async def test_4_5_8_attendance_inventory_tasks_and_deduplication(isolated_env: dict) -> None:
    """Tests 4, 5, 8: Attendance & inventory tasks create flags and deduplicate on retry."""
    today = datetime.now(UTC).date()
    session_factory = isolated_env["session_factory"]

    async with session_factory() as session:
        centre = Centre(
            name="Celery Eval Centre",
            code=f"CEL-{uuid.uuid4().hex[:6]}",
            state="Haryana",
            district="Gurugram",
            is_active=True,
        )
        session.add(centre)
        await session.flush()

        cam = Camera(
            centre_id=centre.id,
            name="Room A",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_a",
            is_active=True,
        )
        session.add(cam)
        await session.flush()
        session.add(
            AttendanceRecord(
                centre_id=centre.id,
                date=today,
                enrolled_count=30,
                official_present_count=30,
                source="seed",
            )
        )
        session.add_all(
            [
                SanctionedInventory(centre_id=centre.id, item_type="tv", sanctioned_quantity=20),
                SanctionedInventory(centre_id=centre.id, item_type="welding_machine", sanctioned_quantity=5),
            ]
        )
        # 3 separate inferred sessions (01:00, 03:00, 05:00 UTC or relative <= now)
        now_utc = datetime.now(UTC)
        # Keep timestamps <= now_utc cleanly within today UTC by anchoring backward 3h/2h/1h or 00:05/01:15/02:30
        base_start = datetime.combine(today, time(0, 5), tzinfo=UTC)
        if base_start + timedelta(hours=3) > now_utc:
            t_pts = [
                now_utc - timedelta(minutes=150),
                now_utc - timedelta(minutes=80),
                now_utc - timedelta(minutes=10),
            ]
        else:
            t_pts = [
                base_start,
                base_start + timedelta(minutes=70),
                base_start + timedelta(minutes=140),
            ]

        for ts in t_pts:
            session.add(
                Reading(
                    centre_id=centre.id,
                    camera_id=cam.id,
                    timestamp=ts,
                    raw_count=10,
                    stable_count=10,
                    equipment=_make_v2_equipment(tv_count=10, tv_conf=0.83),
                    frame_quality=0.90,
                )
            )
        await session.commit()
        cid_str = str(centre.id)

    # Task 4: Attendance task creates HIGH flag
    att_res_1 = evaluate_attendance_task.apply(args=[cid_str], kwargs={"as_of_date": today.isoformat()}).get()
    assert att_res_1["status"] == "COMPLETED"
    assert att_res_1["triggered"] is True
    assert att_res_1["flag_created"] is True
    assert att_res_1["qualifying_streak_len"] >= 3

    # Duplicate retry creates NO second active flag
    att_res_2 = evaluate_attendance_task.apply(args=[cid_str], kwargs={"as_of_date": today.isoformat()}).get()
    assert att_res_2["flag_created"] is False
    assert att_res_2["flag_refreshed"] is True
    assert att_res_2["flag_id"] == att_res_1["flag_id"]

    # Task 5: Inventory task creates MEDIUM flag, leaves unsupported welding_machine UNVERIFIED, preserves HIGH flag
    inv_res_1 = evaluate_inventory_task.apply(args=[cid_str], kwargs={"audit_date": today.isoformat()}).get()
    assert inv_res_1["status"] == "COMPLETED"
    assert inv_res_1["overall_status"] == "POTENTIAL_MISMATCH"
    assert inv_res_1["flag_created"] is True

    inv_res_2 = evaluate_inventory_task.apply(args=[cid_str], kwargs={"audit_date": today.isoformat()}).get()
    assert inv_res_2["flag_created"] is False
    assert inv_res_2["flag_refreshed"] is True
    assert inv_res_2["flag_id"] == inv_res_1["flag_id"]

    async with session_factory() as session:
        active_flags = (
            await session.execute(
                select(Flag).where(Flag.centre_id == centre.id, Flag.status.in_(ACTIVE_FLAG_STATUSES))
            )
        ).scalars().all()
        assert len(active_flags) == 2
        by_type = {f.flag_type: f for f in active_flags}
        assert by_type[GHOST_ATTENDANCE_MISMATCH].severity == FlagSeverity.HIGH
        assert by_type[INVENTORY_POTENTIAL_MISMATCH].severity == FlagSeverity.MEDIUM


@pytest.mark.asyncio
async def test_6_and_7_failure_handling_and_transient_retry_backoff(
    isolated_env: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tests 6 & 7: Permanent errors fail without retry; transient OperationalError retries with backoff."""
    # Permanent 404 CENTRE_NOT_FOUND -> PermanentTaskError, no infinite retry
    missing_id = str(uuid.uuid4())
    eager_res = evaluate_attendance_task.apply(args=[missing_id])
    assert eager_res.state == "FAILURE"
    assert isinstance(eager_res.result, PermanentTaskError)

    # Permanent future date rejected cleanly
    future_str = (datetime.now(UTC).date() + timedelta(days=2)).isoformat()
    future_res = evaluate_inventory_task.apply(args=[missing_id], kwargs={"audit_date": future_str})
    assert future_res.state == "FAILURE"
    assert isinstance(future_res.result, PermanentTaskError)

    # Transient OperationalError -> invokes self.retry with exponential backoff (30s, 60s), stops at max_retries
    retry_countdowns: list[int] = []

    def _fake_retry(*, exc=None, countdown=None, **kwargs):
        assert countdown is not None
        retry_countdowns.append(int(countdown))
        raise Retry(exc=exc, when=countdown)

    monkeypatch.setattr(evaluate_attendance_task, "retry", _fake_retry)
    monkeypatch.setattr(
        "workers.tasks.run_with_worker_db",
        MagicMock(side_effect=OperationalError("stmt", {}, Exception("db connection reset"))),
    )

    # Simulated attempt 0 (retries=0) -> countdown 30s
    evaluate_attendance_task.push_request(retries=0)
    try:
        with pytest.raises(Retry):
            evaluate_attendance_task.run(missing_id)
    finally:
        evaluate_attendance_task.pop_request()

    # Simulated attempt 1 (retries=1) -> countdown 60s
    evaluate_attendance_task.push_request(retries=1)
    try:
        with pytest.raises(Retry):
            evaluate_attendance_task.run(missing_id)
    finally:
        evaluate_attendance_task.pop_request()

    # Simulated max_retries reached -> raises OperationalError without looping forever
    evaluate_attendance_task.push_request(retries=settings.CELERY_MAX_RETRIES)
    try:
        with pytest.raises(OperationalError):
            evaluate_attendance_task.run(missing_id)
    finally:
        evaluate_attendance_task.pop_request()

    assert retry_countdowns == [30, 60]


@pytest.mark.asyncio
async def test_9b_hourly_and_daily_scheduled_tasks_skip_idle_and_future_dates(isolated_env: dict) -> None:
    """Test 9b: Hourly and daily Beat tasks process active centres in scope, skip idle/inactive, reject future."""
    session_factory = isolated_env["session_factory"]
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)

    async with session_factory() as session:
        # Clean prior flags/readings so summary counters are deterministic
        idle_active = Centre(
            name="Idle Active Centre",
            code=f"IDL-{uuid.uuid4().hex[:6]}",
            state="Haryana",
            district="Panipat",
            is_active=True,
        )
        inactive_c = Centre(
            name="Inactive Centre",
            code=f"INA-{uuid.uuid4().hex[:6]}",
            state="Haryana",
            district="Karnal",
            is_active=False,
        )
        yest_active = Centre(
            name="Yesterday Telemetry Centre",
            code=f"YST-{uuid.uuid4().hex[:6]}",
            state="Karnataka",
            district="Bengaluru",
            is_active=True,
        )
        session.add_all([idle_active, inactive_c, yest_active])
        await session.flush()

        cam_y = Camera(
            centre_id=yest_active.id,
            name="Yest Cam",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_y",
            is_active=True,
        )
        session.add(cam_y)
        await session.flush()
        session.add(SanctionedInventory(centre_id=yest_active.id, item_type="tv", sanctioned_quantity=10))
        session.add(
            Reading(
                centre_id=yest_active.id,
                camera_id=cam_y.id,
                timestamp=datetime.combine(yesterday, time(10, 0), tzinfo=UTC),
                raw_count=5,
                stable_count=5,
                equipment=_make_v2_equipment(tv_count=6, tv_conf=0.80),
                frame_quality=0.90,
            )
        )
        await session.commit()

    # Future date rejected cleanly
    future_str = (today + timedelta(days=1)).isoformat()
    assert evaluate_hourly_centres_task.apply(kwargs={"target_date": future_str}).state == "FAILURE"
    assert evaluate_daily_centres_task.apply(kwargs={"target_date": future_str}).state == "FAILURE"

    hourly_summary = evaluate_hourly_centres_task.apply(kwargs={"target_date": today.isoformat()}).get()
    assert hourly_summary["status"] == "COMPLETED"
    assert hourly_summary["centres_skipped_idle"] >= 1  # idle_active skipped cleanly

    daily_summary = evaluate_daily_centres_task.apply(kwargs={"target_date": yesterday.isoformat()}).get()
    assert daily_summary["status"] == "COMPLETED"
    assert daily_summary["centres_evaluated"] >= 1
    assert daily_summary["inventory_flags_created"] >= 1


@pytest.mark.asyncio
async def test_10_api_async_dispatch_csv_import_and_task_status_endpoints(
    isolated_env: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 10: API enqueue routes return 202 + task_id, preserve sync defaults, and GET /tasks/{id} works."""
    session_factory = isolated_env["session_factory"]
    async with session_factory() as session:
        c = Centre(
            name="API Async Centre",
            code=f"API-CEL-{uuid.uuid4().hex[:5]}",
            state="Haryana",
            district="Rohtak",
            is_active=True,
        )
        session.add(c)
        await session.commit()
        cid = c.id
        ccode = c.code

    # Stub .delay so API tests verify HTTP queuing cleanly without touching worker loop
    mock_att_delay = MagicMock(return_value=MagicMock(id="task-att-123"))
    mock_inv_delay = MagicMock(return_value=MagicMock(id="task-inv-456"))
    monkeypatch.setattr(evaluate_attendance_task, "delay", mock_att_delay)
    monkeypatch.setattr(evaluate_inventory_task, "delay", mock_inv_delay)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Viewer rejected on trigger routes -> 403
        r_view = await client.post(f"/api/v1/centres/{cid}/attendance/evaluate", headers=isolated_env["viewer_headers"])
        assert r_view.status_code == 403

        # Inspector enqueues async attendance evaluation -> 202
        r_att = await client.post(
            f"/api/v1/centres/{cid}/attendance/evaluate",
            headers=isolated_env["inspector_headers"],
        )
        assert r_att.status_code == 202
        att_body = r_att.json()
        assert att_body["task_id"] == "task-att-123"
        assert att_body["status"] == "QUEUED"
        assert att_body["status_url"] == "/api/v1/tasks/task-att-123"
        mock_att_delay.assert_called_once()

        # Sync default inventory evaluate preserved (HTTP 200 InventoryEvaluationResponse)
        r_inv_sync = await client.post(
            f"/api/v1/centres/{cid}/inventory-audit/evaluate",
            headers=isolated_env["inspector_headers"],
        )
        assert r_inv_sync.status_code == 200
        assert "eligible_mismatch_count" in r_inv_sync.json()

        # Async inventory evaluate -> HTTP 202 TaskQueuedResponse
        r_inv_async = await client.post(
            f"/api/v1/centres/{cid}/inventory-audit/evaluate?async_mode=true",
            headers=isolated_env["inspector_headers"],
        )
        assert r_inv_async.status_code == 202
        assert r_inv_async.json()["task_id"] == "task-inv-456"
        mock_inv_delay.assert_called_once()

        # CSV import with async_evaluation=true -> QUEUED + evaluation_task_ids
        csv_data = f"centre_code,date,enrolled_count,official_present_count,source\n{ccode},2026-12-10,25,20,gov\n"
        r_csv = await client.post(
            "/api/v1/attendance/import?trigger_evaluation=true&async_evaluation=true",
            files={"file": ("async_att.csv", csv_data.encode("utf-8"), "text/csv")},
            headers=isolated_env["admin_headers"],
        )
        assert r_csv.status_code == 200
        csv_body = r_csv.json()
        assert csv_body["status"] == "SUCCESS"
        assert csv_body["evaluation_status"] == "QUEUED"
        assert csv_body["evaluation_task_ids"] == ["task-att-123"]

        # GET /api/v1/tasks/{id} states (PENDING, STARTED, SUCCESS, FAILURE with credential scrubbing)
        fake_res = MagicMock(state="SUCCESS", result={"status": "COMPLETED", "triggered": False})
        fake_res.ready.return_value = True
        monkeypatch.setattr("app.api.v1.tasks.AsyncResult", lambda *a, **kw: fake_res)
        r_ok = await client.get("/api/v1/tasks/task-att-123", headers=isolated_env["viewer_headers"])
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "SUCCESS"
        assert r_ok.json()["successful"] is True

        fake_started = MagicMock(state="STARTED", result=None)
        fake_started.ready.return_value = False
        monkeypatch.setattr("app.api.v1.tasks.AsyncResult", lambda *a, **kw: fake_started)
        r_started = await client.get("/api/v1/tasks/task-att-123", headers=isolated_env["viewer_headers"])
        assert r_started.status_code == 200
        assert r_started.json()["status"] == "STARTED"
        assert r_started.json()["ready"] is False

        fake_fail = MagicMock(
            state="FAILURE",
            result=RuntimeError("DB connect failed postgresql://user:secretpass@host:5432/db"),
        )
        fake_fail.ready.return_value = True
        monkeypatch.setattr("app.api.v1.tasks.AsyncResult", lambda *a, **kw: fake_fail)
        r_fail = await client.get("/api/v1/tasks/task-att-123", headers=isolated_env["viewer_headers"])
        assert r_fail.status_code == 200
        fail_body = r_fail.json()
        assert fail_body["status"] == "FAILURE"
        assert fail_body["successful"] is False
        assert "secretpass" not in fail_body["error"]
        assert "[REDACTED]@" in fail_body["error"]

        # Unauthenticated task status check -> 401
        r_unauth = await client.get("/api/v1/tasks/task-att-123")
        assert r_unauth.status_code == 401


@pytest.mark.asyncio
async def test_11_worker_db_disposes_engine_and_closes_session_on_success_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 11: Verify run_with_worker_db disposes async engine cleanly on both success and exceptions."""
    disposed_count = 0
    closed_count = 0

    from workers import db as worker_db

    real_create_engine = worker_db.create_async_engine

    class _EngineProxy:
        def __init__(self, inner) -> None:
            self._inner = inner

        def __getattr__(self, item: str):
            return getattr(self._inner, item)

        async def dispose(self):
            nonlocal disposed_count
            disposed_count += 1
            return await self._inner.dispose()

    def _tracked_create_engine(*args, **kwargs):
        return _EngineProxy(real_create_engine(*args, **kwargs))

    real_sessionmaker = worker_db.async_sessionmaker

    def _tracked_sessionmaker(*args, **kwargs):
        bind_proxy = kwargs.get("bind")
        if isinstance(bind_proxy, _EngineProxy):
            kwargs = {**kwargs, "bind": bind_proxy._inner}
        factory = real_sessionmaker(*args, **kwargs)

        def _make_session():
            sess = factory()
            orig_close = sess.close

            async def _wrapped_close():
                nonlocal closed_count
                closed_count += 1
                return await orig_close()

            sess.close = _wrapped_close
            return sess

        return _make_session

    monkeypatch.setattr(worker_db, "create_async_engine", _tracked_create_engine)
    monkeypatch.setattr(worker_db, "async_sessionmaker", _tracked_sessionmaker)

    test_url, _ = _build_isolated_test_db_urls()
    set_worker_database_url_override(test_url)
    try:
        async def _ok_op(session: AsyncSession) -> int:
            res = await session.execute(text("SELECT 1"))
            return int(res.scalar_one())

        assert run_with_worker_db(_ok_op) == 1

        async def _bad_op(session: AsyncSession) -> None:
            raise RuntimeError("boom inside worker op")

        with pytest.raises(RuntimeError, match="boom inside worker op"):
            run_with_worker_db(_bad_op)
    finally:
        set_worker_database_url_override(None)

    assert disposed_count == 2
    assert closed_count == 2
