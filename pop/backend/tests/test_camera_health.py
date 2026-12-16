"""Isolated unit, integration, and Celery tests for Module 2.9 camera health & anti-tampering (`pop_test_db` only)."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401
from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_access_token, generate_raw_device_key, get_password_hash, hash_device_key
from app.main import app
from app.models.base import Base
from app.models.camera import Camera, CameraCoverageType
from app.models.camera_health import CameraHealthObservation
from app.models.centre import Centre
from app.models.device_key import DeviceKey
from app.models.flag import Flag, FlagStatus
from app.models.reading import Reading
from app.models.user import User, UserRole
from app.services.camera_health_service import (
    CAMERA_BLACK_FRAME,
    CAMERA_BLURRED,
    CAMERA_FEED_UNAVAILABLE,
    CAMERA_LOOP_SUSPECTED,
    CAMERA_OBSTRUCTED,
    CAMERA_OFFLINE,
    CAMERA_SCENE_CHANGED,
)
from workers.celery_app import celery_app
from workers.db import set_worker_database_url_override
from workers.tasks import evaluate_all_camera_health_task, evaluate_camera_health_task


def _build_isolated_test_db_urls() -> tuple[str, str]:
    explicit_test_url = os.getenv("TEST_DATABASE_URL")
    if explicit_test_url:
        assert not explicit_test_url.endswith("/pop_db"), "Tests must NEVER target live pop_db"
        return explicit_test_url, explicit_test_url.rsplit("/", 1)[0] + "/postgres"
    base_prefix = settings.DATABASE_URL.rsplit("/", 1)[0]
    return f"{base_prefix}/pop_test_db", f"{base_prefix}/postgres"


@pytest_asyncio.fixture(scope="module")
async def isolated_env() -> AsyncGenerator[dict[str, Any], None]:
    """Provision isolated pop_test_db schema, test users, and test Celery URL override."""
    test_url, admin_url = _build_isolated_test_db_urls()
    assert test_url.endswith("/pop_test_db") or "test" in test_url.lower()

    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with admin_engine.connect() as conn:
        exists_res = await conn.execute(text("SELECT 1 FROM pg_database WHERE datname = 'pop_test_db'"))
        if exists_res.scalar_one_or_none() is None:
            await conn.execute(text("CREATE DATABASE pop_test_db"))
    await admin_engine.dispose()

    test_engine = create_async_engine(test_url, poolclass=NullPool)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    tag = uuid.uuid4().hex[:6]
    async with session_factory() as session:
        pw = get_password_hash("TestPass123!")
        admin_user = User(email=f"ch_admin_{tag}@pop.gov.in", hashed_password=pw, role=UserRole.ADMIN, is_active=True)
        insp_user = User(email=f"ch_insp_{tag}@pop.gov.in", hashed_password=pw, role=UserRole.INSPECTOR, is_active=True)
        view_user = User(email=f"ch_view_{tag}@pop.gov.in", hashed_password=pw, role=UserRole.VIEWER, is_active=True)
        session.add_all([admin_user, insp_user, view_user])
        await session.commit()

        admin_tok = create_access_token({"sub": admin_user.email, "user_id": str(admin_user.id), "role": admin_user.role.value})
        insp_tok = create_access_token({"sub": insp_user.email, "user_id": str(insp_user.id), "role": insp_user.role.value})
        view_tok = create_access_token({"sub": view_user.email, "user_id": str(view_user.id), "role": view_user.role.value})

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as db_sess:
            try:
                yield db_sess
                await db_sess.commit()
            except Exception:
                await db_sess.rollback()
                raise

    prev_eager = celery_app.conf.task_always_eager
    celery_app.conf.task_always_eager = True
    set_worker_database_url_override(test_url)
    app.dependency_overrides[get_db] = override_get_db

    try:
        yield {
            "session_factory": session_factory,
            "admin_headers": {"Authorization": f"Bearer {admin_tok}"},
            "inspector_headers": {"Authorization": f"Bearer {insp_tok}"},
            "viewer_headers": {"Authorization": f"Bearer {view_tok}"},
        }
    finally:
        celery_app.conf.task_always_eager = prev_eager
        set_worker_database_url_override(None)
        app.dependency_overrides.pop(get_db, None)
        await test_engine.dispose()


def _health_payload(
    centre_id: uuid.UUID,
    camera_id: uuid.UUID,
    ts: datetime,
    *,
    health_status: str = "HEALTHY",
    frame_captured: bool = True,
    brightness_score: float = 0.88,
    mean_luminance: float = 128.0,
    sharpness_score: float = 0.85,
    laplacian_variance: float = 255.0,
    dark_pixel_ratio: float = 0.02,
    texture_std: float = 42.0,
    black: bool = False,
    blurred: bool = False,
    obstructed: bool = False,
    scene_score: float = 0.05,
    scene_changed: bool = False,
    repeated_frame_count: int = 0,
    loop_suspected: bool = False,
    reason_codes: list[str] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "centre_id": str(centre_id),
        "camera_id": str(camera_id),
        "timestamp": ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "frame_captured": frame_captured,
        "health_status": health_status,
        "frame_quality": round(0.4 * brightness_score + 0.6 * sharpness_score, 3),
        "brightness_score": brightness_score,
        "mean_luminance": mean_luminance,
        "sharpness_score": sharpness_score,
        "laplacian_variance": laplacian_variance,
        "dark_pixel_ratio": dark_pixel_ratio,
        "texture_std": texture_std,
        "black_frame_detected": black,
        "blurred_detected": blurred,
        "obstruction_suspected": obstructed,
        "scene_change_score": scene_score,
        "scene_change_detected": scene_changed,
        "frame_fingerprint": "a" * 32 if frame_captured else None,
        "perceptual_hash": "0123456789abcdef" if frame_captured else None,
        "repeated_frame_count": repeated_frame_count,
        "loop_suspected": loop_suspected,
        "reason_codes": reason_codes or [],
        "details": details or {},
    }


@pytest.mark.asyncio
async def test_health_ingestion_validation_device_auth_ownership_and_idempotency(isolated_env: dict[str, Any]) -> None:
    """Verify valid/invalid health payloads, X-Device-Key auth, camera ownership, last_seen update, and idempotency."""
    session_factory = isolated_env["session_factory"]
    tag = uuid.uuid4().hex[:5]

    async with session_factory() as session:
        c1 = Centre(name=f"Health C1 {tag}", code=f"CH-1-{tag}", state="Haryana", district="Gurugram", is_active=True)
        c2 = Centre(name=f"Health C2 {tag}", code=f"CH-2-{tag}", state="Karnataka", district="Bengaluru", is_active=True)
        session.add_all([c1, c2])
        await session.flush()

        cam1 = Camera(centre_id=c1.id, name="Cam 1", coverage_type=CameraCoverageType.SEPARATE, coverage_zone="z1", is_active=True)
        cam2 = Camera(centre_id=c2.id, name="Cam 2", coverage_type=CameraCoverageType.SEPARATE, coverage_zone="z2", is_active=True)
        session.add_all([cam1, cam2])
        await session.flush()

        raw_key_cam1 = generate_raw_device_key()
        session.add(
            DeviceKey(
                key_hash=hash_device_key(raw_key_cam1),
                name="Cam 1 Scoped Key",
                centre_id=c1.id,
                camera_id=cam1.id,
                is_active=True,
                expires_at=datetime.now(UTC) + timedelta(days=30),
            )
        )
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    now_utc = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        valid_body = _health_payload(c1.id, cam1.id, now_utc)

        # 1. Missing or invalid X-Device-Key -> 401
        assert (await client.post("/api/v1/camera-health", json=valid_body)).status_code == 401
        assert (
            await client.post("/api/v1/camera-health", json=valid_body, headers={"X-Device-Key": "invalid"})
        ).status_code == 401

        # 2. Scoped key posting for another centre or another camera -> 403
        wrong_cam = _health_payload(c1.id, cam2.id, now_utc)
        r_wrong_cam = await client.post("/api/v1/camera-health", json=wrong_cam, headers={"X-Device-Key": raw_key_cam1})
        assert r_wrong_cam.status_code == 403
        assert r_wrong_cam.json()["detail"]["error"]["code"] == "DEVICE_KEY_CAMERA_MISMATCH"

        wrong_centre = _health_payload(c2.id, cam2.id, now_utc)
        r_wrong_centre = await client.post("/api/v1/camera-health", json=wrong_centre, headers={"X-Device-Key": raw_key_cam1})
        assert r_wrong_centre.status_code == 403
        assert r_wrong_centre.json()["detail"]["error"]["code"] == "DEVICE_KEY_CENTRE_MISMATCH"

        # 3. Invalid payloads -> 422 (bool metric / bad schema_version / future ts -> 400)
        bad_bool = _health_payload(c1.id, cam1.id, now_utc)
        bad_bool["brightness_score"] = True
        assert (
            await client.post("/api/v1/camera-health", json=bad_bool, headers={"X-Device-Key": raw_key_cam1})
        ).status_code == 422

        bad_schema = _health_payload(c1.id, cam1.id, now_utc)
        bad_schema["schema_version"] = "9.9"
        assert (
            await client.post("/api/v1/camera-health", json=bad_schema, headers={"X-Device-Key": raw_key_cam1})
        ).status_code == 422

        future_body = _health_payload(c1.id, cam1.id, now_utc + timedelta(hours=2))
        r_future = await client.post("/api/v1/camera-health", json=future_body, headers={"X-Device-Key": raw_key_cam1})
        assert r_future.status_code == 400
        assert r_future.json()["detail"]["error"]["code"] == "TIMESTAMP_FUTURE"

        # 4. Valid insert -> 201 Created, replay -> 200 OK idempotent match
        r_create = await client.post("/api/v1/camera-health", json=valid_body, headers={"X-Device-Key": raw_key_cam1})
        assert r_create.status_code == 201
        created_id = r_create.json()["id"]

        r_dup = await client.post("/api/v1/camera-health", json=valid_body, headers={"X-Device-Key": raw_key_cam1})
        assert r_dup.status_code == 200
        assert r_dup.json()["id"] == created_id

    # Verify DB persisted once & updated BOTH Camera.last_telemetry_at and Camera.last_seen_at
    async with session_factory() as session:
        obs_cnt = (
            await session.execute(
                select(func.count(CameraHealthObservation.id)).where(CameraHealthObservation.camera_id == cam1.id)
            )
        ).scalar_one()
        assert obs_cnt == 1
        db_cam = (await session.execute(select(Camera).where(Camera.id == cam1.id))).scalar_one()
        assert db_cam.last_telemetry_at == now_utc
        assert db_cam.last_seen_at == now_utc

    # 5. Edge device sends regular FEED_UNAVAILABLE telemetry (no frames captured):
    #    last_telemetry_at MUST advance while last_seen_at/last_frame_at stays at now_utc;
    #    device remains ONLINE while feed_state becomes UNAVAILABLE and raises CAMERA_FEED_UNAVAILABLE (not CAMERA_OFFLINE).
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for idx in range(1, 4):
            unavail_body = _health_payload(
                c1.id,
                cam1.id,
                now_utc + timedelta(seconds=10 * idx),
                health_status="FEED_UNAVAILABLE",
                frame_captured=False,
                brightness_score=0.0,
                mean_luminance=0.0,
                sharpness_score=0.0,
                laplacian_variance=0.0,
                dark_pixel_ratio=0.0,
                texture_std=0.0,
                reason_codes=["FEED_UNAVAILABLE"],
            )
            r_u = await client.post("/api/v1/camera-health", json=unavail_body, headers={"X-Device-Key": raw_key_cam1})
            assert r_u.status_code == 201

        latest_tel_ts = now_utc + timedelta(seconds=30)
        r_status = await client.get(f"/api/v1/cameras/{cam1.id}/health", headers=isolated_env["viewer_headers"])
        assert r_status.status_code == 200
        cam_summary = r_status.json()["camera"]
        assert cam_summary["connectivity_state"] == "ONLINE"
        assert cam_summary["feed_state"] == "UNAVAILABLE"

        r_eval = await client.post(
            f"/api/v1/centres/{c1.id}/camera-health/evaluate",
            headers=isolated_env["inspector_headers"],
        )
        assert r_eval.status_code == 200
        eval_body = r_eval.json()
        flag_types = {f["flag_type"] for f in eval_body["flags"]}
        assert CAMERA_FEED_UNAVAILABLE in flag_types
        assert CAMERA_OFFLINE not in flag_types

    async with session_factory() as session:
        db_cam = (await session.execute(select(Camera).where(Camera.id == cam1.id))).scalar_one()
        assert db_cam.last_telemetry_at == latest_tel_ts
        assert db_cam.last_seen_at == now_utc


@pytest.mark.asyncio
async def test_sustained_visual_tamper_offline_grace_inactive_and_lifecycle(isolated_env: dict[str, Any]) -> None:
    """Verify sustained anomalies, offline grace period, inactive exclusion, dedup, lifecycle, and RBAC."""
    session_factory = isolated_env["session_factory"]
    tag = uuid.uuid4().hex[:5]
    eval_now = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=30)

    async with session_factory() as session:
        centre = Centre(name=f"Eval Centre {tag}", code=f"EV-C-{tag}", state="Haryana", district="Gurugram", is_active=True)
        session.add(centre)
        await session.flush()

        # Cam 1: Online (< 30m), sustained CAMERA_BLACK_FRAME + CAMERA_OBSTRUCTED + isolated blur (only 2 -> must NOT flag blur)
        cam_black = Camera(
            centre_id=centre.id,
            name="Cam Black",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_black",
            is_active=True,
            last_telemetry_at=eval_now - timedelta(minutes=5),
            last_seen_at=eval_now - timedelta(minutes=5),
        )
        # Cam 2: Online, delayed inside grace period (35m ago: >= 30m stale but < 45m stale+grace -> NO offline flag),
        #        AND sustained scene change + periodic loop
        cam_scene_loop = Camera(
            centre_id=centre.id,
            name="Cam Scene Loop",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_scene",
            is_active=True,
            last_telemetry_at=eval_now - timedelta(minutes=35),
            last_seen_at=eval_now - timedelta(minutes=35),
        )
        # Cam 3: Offline past grace period (60m ago >= 45m cutoff) -> CAMERA_OFFLINE
        cam_offline = Camera(
            centre_id=centre.id,
            name="Cam Offline",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_off",
            is_active=True,
            last_telemetry_at=eval_now - timedelta(minutes=60),
            last_seen_at=eval_now - timedelta(minutes=60),
        )
        # Cam 4: Inactive camera with very old telemetry/last_seen_at (48h ago) -> excluded!
        cam_inactive = Camera(
            centre_id=centre.id,
            name="Cam Inactive",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_inact",
            is_active=False,
            last_telemetry_at=eval_now - timedelta(hours=48),
            last_seen_at=eval_now - timedelta(hours=48),
        )
        # Cam 5: Never-seen active camera -> NEVER_SEEN, NO offline flag!
        cam_never = Camera(
            centre_id=centre.id,
            name="Cam Never Seen",
            coverage_type=CameraCoverageType.UNKNOWN,
            is_active=True,
            last_telemetry_at=None,
            last_seen_at=None,
        )
        # Cam 6: Sustained CAMERA_BLURRED (non-black textured blur x 3)
        cam_blur = Camera(
            centre_id=centre.id,
            name="Cam Blur",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_blur",
            is_active=True,
            last_telemetry_at=eval_now - timedelta(minutes=2),
            last_seen_at=eval_now - timedelta(minutes=2),
        )
        session.add_all([cam_black, cam_scene_loop, cam_offline, cam_inactive, cam_never, cam_blur])
        await session.flush()

        # Also add a historical Reading to ensure Reading queries coexist cleanly
        session.add(
            Reading(
                centre_id=centre.id,
                camera_id=cam_black.id,
                timestamp=eval_now - timedelta(minutes=10),
                raw_count=8,
                stable_count=8,
                equipment={},
                frame_quality=0.85,
            )
        )

        # Cam 1: 2 blurry frames (isolated < 3) followed by 3 sustained black+obstructed frames
        for idx in range(2):
            session.add(
                CameraHealthObservation(
                    centre_id=centre.id,
                    camera_id=cam_black.id,
                    timestamp=eval_now - timedelta(minutes=8 - idx),
                    health_status="DEGRADED",
                    frame_captured=True,
                    brightness_score=0.8,
                    mean_luminance=120.0,
                    sharpness_score=0.05,
                    laplacian_variance=15.0,
                    dark_pixel_ratio=0.05,
                    texture_std=25.0,
                    blurred_detected=True,
                )
            )
        for idx in range(3):
            session.add(
                CameraHealthObservation(
                    centre_id=centre.id,
                    camera_id=cam_black.id,
                    timestamp=eval_now - timedelta(minutes=5 - idx),
                    health_status="DEGRADED",
                    frame_captured=True,
                    brightness_score=0.02,
                    mean_luminance=4.0,
                    sharpness_score=0.0,
                    laplacian_variance=0.0,
                    dark_pixel_ratio=0.99,
                    texture_std=1.2,
                    black_frame_detected=True,
                    obstruction_suspected=True,
                    reason_codes=[CAMERA_BLACK_FRAME, CAMERA_OBSTRUCTED],
                )
            )

        # Cam 2: 3 consecutive scene-changed + loop-suspected observations
        for idx in range(3):
            session.add(
                CameraHealthObservation(
                    centre_id=centre.id,
                    camera_id=cam_scene_loop.id,
                    timestamp=eval_now - timedelta(minutes=38 - idx),
                    health_status="DEGRADED",
                    frame_captured=True,
                    brightness_score=0.85,
                    mean_luminance=130.0,
                    sharpness_score=0.80,
                    laplacian_variance=220.0,
                    scene_change_score=0.72,
                    scene_change_detected=True,
                    repeated_frame_count=6,
                    loop_suspected=True,
                    reason_codes=[CAMERA_SCENE_CHANGED, CAMERA_LOOP_SUSPECTED],
                    details={"loop_period": 3},
                )
            )

        # Cam 6: 3 sustained blurred observations (not obstructed)
        for idx in range(3):
            session.add(
                CameraHealthObservation(
                    centre_id=centre.id,
                    camera_id=cam_blur.id,
                    timestamp=eval_now - timedelta(minutes=4 - idx),
                    health_status="DEGRADED",
                    frame_captured=True,
                    brightness_score=0.82,
                    mean_luminance=125.0,
                    sharpness_score=0.06,
                    laplacian_variance=18.0,
                    texture_std=22.0,
                    blurred_detected=True,
                    reason_codes=[CAMERA_BLURRED],
                )
            )

        # Cam 4 (inactive): degraded observations must ALSO be ignored
        for idx in range(3):
            session.add(
                CameraHealthObservation(
                    centre_id=centre.id,
                    camera_id=cam_inactive.id,
                    timestamp=eval_now - timedelta(minutes=5 - idx),
                    health_status="DEGRADED",
                    frame_captured=True,
                    brightness_score=0.01,
                    mean_luminance=2.0,
                    sharpness_score=0.0,
                    laplacian_variance=0.0,
                    black_frame_detected=True,
                )
            )
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    as_of_iso = eval_now.strftime("%Y-%m-%dT%H:%M:%SZ")
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Read-only GET checks & RBAC (401 unauth, 200 viewer)
        assert (await client.get(f"/api/v1/centres/{centre.id}/camera-health")).status_code == 401
        r_read_before = await client.get(
            f"/api/v1/centres/{centre.id}/camera-health",
            headers=isolated_env["viewer_headers"],
        )
        assert r_read_before.status_code == 200
        read_data = r_read_before.json()
        by_cam_name = {item["camera_name"]: item for item in read_data["cameras"]}
        assert by_cam_name["Cam Offline"]["connectivity_state"] == "OFFLINE"
        assert by_cam_name["Cam Offline"]["feed_state"] == "UNKNOWN"
        assert by_cam_name["Cam Scene Loop"]["connectivity_state"] == "DELAYED_IN_GRACE"
        assert by_cam_name["Cam Inactive"]["connectivity_state"] == "INACTIVE"
        assert by_cam_name["Cam Inactive"]["feed_state"] == "INACTIVE"
        assert by_cam_name["Cam Never Seen"]["connectivity_state"] == "NEVER_SEEN"
        assert by_cam_name["Cam Never Seen"]["feed_state"] == "UNKNOWN"
        assert by_cam_name["Cam Black"]["connectivity_state"] == "ONLINE"
        assert by_cam_name["Cam Black"]["feed_state"] == "DEGRADED"

        # Single-camera read-only route
        r_single_cam = await client.get(
            f"/api/v1/cameras/{cam_black.id}/health",
            headers=isolated_env["viewer_headers"],
        )
        assert r_single_cam.status_code == 200
        assert len(r_single_cam.json()["observations"]) == 5

        # Read-only GETs must NOT create any flags
        async with session_factory() as s_chk:
            assert (
                await s_chk.execute(select(func.count(Flag.id)).where(Flag.centre_id == centre.id))
            ).scalar_one() == 0

        # 2. Viewer forbidden from POST evaluate -> 403
        assert (
            await client.post(
                f"/api/v1/centres/{centre.id}/camera-health/evaluate?as_of_timestamp={as_of_iso}",
                headers=isolated_env["viewer_headers"],
            )
        ).status_code == 403

        # 3. Inspector triggers synchronous evaluation -> creates 6 MEDIUM flags cleanly
        r_eval1 = await client.post(
            f"/api/v1/centres/{centre.id}/camera-health/evaluate?as_of_timestamp={as_of_iso}",
            headers=isolated_env["inspector_headers"],
        )
        assert r_eval1.status_code == 200
        eval1 = r_eval1.json()
        assert eval1["cameras_evaluated"] == 5
        assert eval1["inactive_cameras_excluded"] == 1
        assert eval1["flags_created"] == 6
        assert eval1["flags_refreshed"] == 0

        created_types_cams = {(f["flag_type"], f["camera_id"]) for f in eval1["flags"]}
        assert created_types_cams == {
            (CAMERA_BLACK_FRAME, str(cam_black.id)),
            (CAMERA_OBSTRUCTED, str(cam_black.id)),
            (CAMERA_SCENE_CHANGED, str(cam_scene_loop.id)),
            (CAMERA_LOOP_SUSPECTED, str(cam_scene_loop.id)),
            (CAMERA_OFFLINE, str(cam_offline.id)),
            (CAMERA_BLURRED, str(cam_blur.id)),
        }
        for flag_item in eval1["flags"]:
            assert flag_item["severity"] == "MEDIUM"
            assert flag_item["status"] == "OPEN"
            assert "first=" in flag_item["description"]
            assert "latest=" in flag_item["description"]
            assert "not proof of intentional tampering" in flag_item["description"]

        # 4. Re-evaluating refreshes existing active flags WITHOUT creating duplicates
        r_eval2 = await client.post(
            f"/api/v1/centres/{centre.id}/camera-health/evaluate?as_of_timestamp={as_of_iso}",
            headers=isolated_env["admin_headers"],
        )
        assert r_eval2.status_code == 200
        eval2 = r_eval2.json()
        assert eval2["flags_created"] == 0
        assert eval2["flags_refreshed"] == 6

        # 5. Later HEALTHY observation & reconnect on Cam Black / Cam Offline MUST NOT auto-resolve OPEN flags
        reconnect_ts = eval_now + timedelta(seconds=15)
        async with session_factory() as session:
            session.add(
                CameraHealthObservation(
                    centre_id=centre.id,
                    camera_id=cam_black.id,
                    timestamp=eval_now + timedelta(seconds=10),
                    health_status="HEALTHY",
                    frame_captured=True,
                    brightness_score=0.90,
                    mean_luminance=128.0,
                    sharpness_score=0.90,
                    laplacian_variance=270.0,
                )
            )
            session.add(
                CameraHealthObservation(
                    centre_id=centre.id,
                    camera_id=cam_offline.id,
                    timestamp=reconnect_ts,
                    health_status="HEALTHY",
                    frame_captured=True,
                    brightness_score=0.88,
                    mean_luminance=126.0,
                    sharpness_score=0.88,
                    laplacian_variance=260.0,
                )
            )
            db_off_cam = (await session.execute(select(Camera).where(Camera.id == cam_offline.id))).scalar_one()
            db_off_cam.last_telemetry_at = reconnect_ts
            db_off_cam.last_seen_at = reconnect_ts
            await session.commit()

        await client.post(
            f"/api/v1/centres/{centre.id}/camera-health/evaluate",
            headers=isolated_env["inspector_headers"],
        )
        r_reconn = await client.get(f"/api/v1/cameras/{cam_offline.id}/health", headers=isolated_env["viewer_headers"])
        assert r_reconn.status_code == 200
        assert r_reconn.json()["camera"]["connectivity_state"] == "ONLINE"
        assert r_reconn.json()["camera"]["feed_state"] == "HEALTHY"
        assert len(r_reconn.json()["camera"]["active_health_flags"]) == 1

        r_flags = await client.get(f"/api/v1/centres/{centre.id}/flags", headers=isolated_env["viewer_headers"])
        assert r_flags.status_code == 200
        still_open = [f for f in r_flags.json()["flags"] if f["camera_id"] == str(cam_black.id)]
        assert len(still_open) == 2
        assert all(f["status"] == "OPEN" for f in still_open)
        off_flags = [f for f in r_flags.json()["flags"] if f["camera_id"] == str(cam_offline.id)]
        assert len(off_flags) == 1
        assert off_flags[0]["flag_type"] == CAMERA_OFFLINE
        assert off_flags[0]["status"] == "OPEN"

        # 6. Inspector resolves CAMERA_BLURRED via Module 2.3 lifecycle API (creates RESOLVED + audit log)
        blur_flag_id = next(f["id"] for f in eval1["flags"] if f["flag_type"] == CAMERA_BLURRED)
        r_resolve = await client.post(
            f"/api/v1/flags/{blur_flag_id}/resolve",
            json={"note": "Cleaned dust smudge on classroom lens."},
            headers=isolated_env["inspector_headers"],
        )
        assert r_resolve.status_code == 200
        assert r_resolve.json()["status"] == FlagStatus.RESOLVED.value
        assert any(a["action"] == "REFRESHED_BY_RULE_ENGINE" for a in r_resolve.json()["audit_logs"])
        assert r_resolve.json()["audit_logs"][-1]["new_status"] == FlagStatus.RESOLVED.value


@pytest.mark.asyncio
async def test_celery_camera_health_tasks_and_async_dispatch(isolated_env: dict[str, Any]) -> None:
    """Verify Celery tasks (`evaluate_camera_health` & Beat `evaluate_all_camera_health`) in isolated test DB."""
    assert "workers.evaluate_camera_health" in celery_app.tasks
    assert "workers.evaluate_all_camera_health" in celery_app.tasks
    assert "pop-periodic-camera-health" in celery_app.conf.beat_schedule

    session_factory = isolated_env["session_factory"]
    tag = uuid.uuid4().hex[:5]
    now_utc = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=10)

    async with session_factory() as session:
        centre = Centre(name=f"Celery CH {tag}", code=f"CCH-{tag}", state="Haryana", district="Gurugram", is_active=True)
        idle_centre = Centre(name=f"Celery Idle {tag}", code=f"CID-{tag}", state="Haryana", district="Rohtak", is_active=True)
        session.add_all([centre, idle_centre])
        await session.flush()

        cam_unavail = Camera(
            centre_id=centre.id,
            name="Cam Unavail",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_u",
            is_active=True,
            last_seen_at=now_utc - timedelta(minutes=10),
        )
        cam_idle_never = Camera(
            centre_id=idle_centre.id,
            name="Idle Never Seen",
            coverage_type=CameraCoverageType.UNKNOWN,
            is_active=True,
            last_seen_at=None,
        )
        session.add_all([cam_unavail, cam_idle_never])
        await session.flush()

        for idx in range(3):
            session.add(
                CameraHealthObservation(
                    centre_id=centre.id,
                    camera_id=cam_unavail.id,
                    timestamp=now_utc - timedelta(minutes=3 - idx),
                    health_status="FEED_UNAVAILABLE",
                    frame_captured=False,
                    brightness_score=0.0,
                    mean_luminance=0.0,
                    sharpness_score=0.0,
                    laplacian_variance=0.0,
                    reason_codes=["FEED_UNAVAILABLE"],
                )
            )
        await session.commit()

    # 1. Async HTTP enqueue (`async_mode=true`) returns HTTP 202 and executes task via Celery
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_q = await client.post(
            f"/api/v1/centres/{centre.id}/camera-health/evaluate?async_mode=true",
            headers=isolated_env["inspector_headers"],
        )
        assert r_q.status_code == 202
        q_body = r_q.json()
        assert q_body["task_name"] == "workers.evaluate_camera_health"
        assert q_body["status"] == "QUEUED"

    # 2. Verify active CAMERA_FEED_UNAVAILABLE flag created once (device is ONLINE, NOT CAMERA_OFFLINE),
    #    and periodic Beat task refreshes without duplicates
    async with session_factory() as session:
        cnt = (
            await session.execute(
                select(func.count(Flag.id)).where(
                    Flag.centre_id == centre.id,
                    Flag.camera_id == cam_unavail.id,
                    Flag.flag_type == CAMERA_FEED_UNAVAILABLE,
                )
            )
        ).scalar_one()
        assert cnt == 1
        off_cnt = (
            await session.execute(
                select(func.count(Flag.id)).where(
                    Flag.centre_id == centre.id,
                    Flag.camera_id == cam_unavail.id,
                    Flag.flag_type == CAMERA_OFFLINE,
                )
            )
        ).scalar_one()
        assert off_cnt == 0

    beat_res = evaluate_all_camera_health_task.apply(kwargs={"as_of_timestamp": now_utc.isoformat()}).get()
    assert beat_res["status"] == "COMPLETED"
    assert beat_res["centres_skipped_idle"] >= 1
    assert beat_res["errors"] == []

    # Repeat run stays strictly idempotent (zero new flags created on repeated Beat run)
    beat_res2 = evaluate_all_camera_health_task.apply(kwargs={"as_of_timestamp": now_utc.isoformat()}).get()
    assert beat_res2["status"] == "COMPLETED"
    assert beat_res2["flags_created"] == 0
    assert beat_res2["errors"] == []
    async with session_factory() as session:
        cnt_after = (
            await session.execute(
                select(func.count(Flag.id)).where(
                    Flag.centre_id == centre.id,
                    Flag.camera_id == cam_unavail.id,
                    Flag.flag_type == CAMERA_FEED_UNAVAILABLE,
                )
            )
        ).scalar_one()
        assert cnt_after == 1

    # 3. Direct task check: future as_of_timestamp fails cleanly without retry storm
    future_iso = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    bad_res = evaluate_camera_health_task.apply(args=[str(centre.id)], kwargs={"as_of_timestamp": future_iso})
    assert bad_res.state == "FAILURE"
