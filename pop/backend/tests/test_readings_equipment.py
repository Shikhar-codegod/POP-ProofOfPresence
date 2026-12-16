"""Integration tests for Substep 2.5B structured/legacy equipment ingestion validation (`pop_test_db` only)."""

import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401
from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_access_token, generate_raw_device_key, get_password_hash, hash_device_key
from app.main import app
from app.models.base import Base
from app.models.camera import Camera
from app.models.centre import Centre
from app.models.device_key import DeviceKey
from app.models.reading import Reading
from app.models.user import User, UserRole


def _build_isolated_test_db_urls() -> tuple[str, str]:
    explicit_test_url = os.getenv("TEST_DATABASE_URL")
    if explicit_test_url:
        assert not explicit_test_url.endswith("/pop_db"), "Tests must NEVER target live pop_db"
        return explicit_test_url, explicit_test_url.rsplit("/", 1)[0] + "/postgres"
    base_prefix = settings.DATABASE_URL.rsplit("/", 1)[0]
    return f"{base_prefix}/pop_test_db", f"{base_prefix}/postgres"


@pytest_asyncio.fixture(scope="module")
async def isolated_env() -> AsyncGenerator[dict, None]:
    """Initialize isolated `pop_test_db`, centres, cameras, scoped device keys, and DB override."""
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

    raw_key_cam1 = generate_raw_device_key()
    raw_key_other_centre = generate_raw_device_key()

    async with session_factory() as session:
        viewer = User(
            email="eq_viewer@pop.gov.in",
            hashed_password=get_password_hash("ViewerSecret123!"),
            role=UserRole.VIEWER,
            is_active=True,
        )
        c1 = Centre(name="Eq Centre 1", code="EQ-C1", state="Haryana", district="Gurugram")
        c2 = Centre(name="Eq Centre 2", code="EQ-C2", state="Delhi", district="New Delhi")
        session.add_all([viewer, c1, c2])
        await session.flush()

        cam1 = Camera(centre_id=c1.id, name="Lab 1 Cam")
        cam2 = Camera(centre_id=c2.id, name="Other Centre Cam")
        session.add_all([cam1, cam2])
        await session.flush()

        dk1 = DeviceKey(
            key_hash=hash_device_key(raw_key_cam1),
            name="Scoped Key Cam1",
            centre_id=c1.id,
            camera_id=cam1.id,
            is_active=True,
        )
        dk2 = DeviceKey(
            key_hash=hash_device_key(raw_key_other_centre),
            name="Scoped Key Cam2",
            centre_id=c2.id,
            camera_id=cam2.id,
            is_active=True,
        )
        session.add_all([dk1, dk2])
        await session.commit()

    viewer_token = create_access_token(
        {"sub": viewer.email, "user_id": str(viewer.id), "role": viewer.role.value}
    )

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as db_sess:
            try:
                yield db_sess
                await db_sess.commit()
            except Exception:
                await db_sess.rollback()
                raise

    app.dependency_overrides[get_db] = _override_get_db
    try:
        yield {
            "session_factory": session_factory,
            "c1": c1,
            "c2": c2,
            "cam1": cam1,
            "cam2": cam2,
            "cam1_headers": {"X-Device-Key": raw_key_cam1},
            "cam2_headers": {"X-Device-Key": raw_key_other_centre},
            "viewer_headers": {"Authorization": f"Bearer {viewer_token}"},
        }
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()


def _valid_v2_equipment() -> dict:
    return {
        "schema_version": "2.0",
        "model_name": "yolo11n.pt",
        "model_version": "coco-80-v1",
        "confidence_threshold": 0.45,
        "low_confidence_floor": 0.25,
        "duplicates_suppressed": 1,
        "observations": {
            "chair": {
                "coco_class_id": 56,
                "count": 12,
                "raw_count": 13,
                "mean_confidence": 0.74,
                "min_confidence": 0.51,
                "low_confidence_count": 1,
                "detection_status": "DETECTED_CONFIDENT",
            },
            "tv": {
                "coco_class_id": 62,
                "count": 8,
                "raw_count": 8,
                "mean_confidence": 0.81,
                "min_confidence": 0.60,
                "low_confidence_count": 0,
                "detection_status": "DETECTED_CONFIDENT",
            },
            "laptop": {
                "coco_class_id": 63,
                "count": 0,
                "raw_count": 0,
                "mean_confidence": 0.34,
                "min_confidence": 0.31,
                "low_confidence_count": 2,
                "detection_status": "LOW_CONFIDENCE",
            },
        },
    }


@pytest.mark.asyncio
async def test_ingest_v2_structured_equipment_payload_persists_and_is_idempotent(isolated_env: dict):
    """v2.0 structured payload preserves raw classes ('chair', 'tv', 'laptop') and supports idempotency."""
    ts_str = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "centre_id": str(isolated_env["c1"].id),
        "camera_id": str(isolated_env["cam1"].id),
        "timestamp": ts_str,
        "raw_count": 15,
        "stable_count": 14,
        "equipment": _valid_v2_equipment(),
        "frame_quality": 0.87,
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r1 = await client.post("/api/v1/readings", json=payload, headers=isolated_env["cam1_headers"])
        assert r1.status_code == 201
        d1 = r1.json()
        assert d1["equipment"]["schema_version"] == "2.0"
        assert set(d1["equipment"]["observations"].keys()) == {"chair", "tv", "laptop"}
        assert "desktop_computer" not in d1["equipment"]["observations"]
        assert d1["equipment"]["observations"]["tv"]["count"] == 8
        assert d1["equipment"]["observations"]["laptop"]["detection_status"] == "LOW_CONFIDENCE"

        # Idempotent retry returns 200 OK with exact same reading ID
        r2 = await client.post("/api/v1/readings", json=payload, headers=isolated_env["cam1_headers"])
        assert r2.status_code == 200
        assert r2.json()["id"] == d1["id"]

        # Verify centre dossier also exposes latest equipment JSONB cleanly
        dossier = await client.get(
            f"/api/v1/centres/{isolated_env['c1'].id}",
            headers=isolated_env["viewer_headers"],
        )
        assert dossier.status_code == 200
        assert dossier.json()["cameras"][0]["latest_reading"]["equipment"]["schema_version"] == "2.0"


@pytest.mark.asyncio
async def test_ingest_legacy_flat_and_empty_equipment_remain_compatible(isolated_env: dict):
    """Legacy flat maps like {'workstations_active': 14} and {} persist without fabricating confidence."""
    base_ts = datetime.now(UTC) - timedelta(minutes=10)
    legacy_payload = {
        "centre_id": str(isolated_env["c1"].id),
        "camera_id": str(isolated_env["cam1"].id),
        "timestamp": base_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "raw_count": 14,
        "stable_count": 14,
        "equipment": {"workstations_active": 14, "desktops_active": 0},
        "frame_quality": 0.85,
    }
    empty_payload = {
        "centre_id": str(isolated_env["c1"].id),
        "camera_id": str(isolated_env["cam1"].id),
        "timestamp": (base_ts - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "raw_count": 10,
        "stable_count": 10,
        "equipment": {},
        "frame_quality": 0.80,
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_leg = await client.post("/api/v1/readings", json=legacy_payload, headers=isolated_env["cam1_headers"])
        assert r_leg.status_code == 201
        eq = r_leg.json()["equipment"]
        assert eq == {"workstations_active": 14, "desktops_active": 0}
        assert "mean_confidence" not in eq

        r_emp = await client.post("/api/v1/readings", json=empty_payload, headers=isolated_env["cam1_headers"])
        assert r_emp.status_code == 201
        assert r_emp.json()["equipment"] == {}

        # Verify persisted row in pop_test_db
        async with isolated_env["session_factory"]() as sess:
            db_row = (
                await sess.execute(select(Reading).where(Reading.id == uuid.UUID(r_leg.json()["id"])))
            ).scalar_one()
            assert db_row.equipment == {"workstations_active": 14, "desktops_active": 0}


@pytest.mark.asyncio
async def test_rejects_invalid_v2_and_legacy_equipment_payloads(isolated_env: dict):
    """Malformed schemas, invalid confidence, missing confidence for DETECTED_CONFIDENT, and booleans fail 422."""
    ts_str = (datetime.now(UTC) - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _post_body(eq_val):
        return {
            "centre_id": str(isolated_env["c1"].id),
            "camera_id": str(isolated_env["cam1"].id),
            "timestamp": ts_str,
            "raw_count": 5,
            "stable_count": 5,
            "equipment": eq_val,
            "frame_quality": 0.80,
        }

    bad_payloads = [
        # Wrong schema version
        {**_valid_v2_equipment(), "schema_version": "1.0"},
        # Structured observations without schema_version
        {"observations": _valid_v2_equipment()["observations"]},
        # Unknown extra field at top level
        {**_valid_v2_equipment(), "unexpected_field": 123},
        # low_confidence_floor > confidence_threshold
        {**_valid_v2_equipment(), "confidence_threshold": 0.30, "low_confidence_floor": 0.45},
        # Confidence out of [0, 1]
        {**_valid_v2_equipment(), "confidence_threshold": 1.25},
        # DETECTED_CONFIDENT with missing confidence (never treat missing confidence as verified!)
        {
            **_valid_v2_equipment(),
            "observations": {
                "chair": {
                    "coco_class_id": 56,
                    "count": 5,
                    "raw_count": 5,
                    "mean_confidence": None,
                    "min_confidence": None,
                    "low_confidence_count": 0,
                    "detection_status": "DETECTED_CONFIDENT",
                }
            },
        },
        # min_confidence > mean_confidence
        {
            **_valid_v2_equipment(),
            "observations": {
                "tv": {
                    "coco_class_id": 62,
                    "count": 2,
                    "raw_count": 2,
                    "mean_confidence": 0.50,
                    "min_confidence": 0.70,
                    "low_confidence_count": 0,
                    "detection_status": "DETECTED_CONFIDENT",
                }
            },
        },
        # NONE_DETECTED with raw_count > 0
        {
            **_valid_v2_equipment(),
            "observations": {
                "tv": {
                    "coco_class_id": 62,
                    "count": 1,
                    "raw_count": 1,
                    "mean_confidence": 0.80,
                    "min_confidence": 0.80,
                    "low_confidence_count": 0,
                    "detection_status": "NONE_DETECTED",
                }
            },
        },
        # Negative count / boolean count
        {
            **_valid_v2_equipment(),
            "observations": {
                "tv": {
                    "coco_class_id": 62,
                    "count": True,
                    "raw_count": 1,
                    "mean_confidence": 0.80,
                    "min_confidence": 0.80,
                    "low_confidence_count": 0,
                    "detection_status": "DETECTED_CONFIDENT",
                }
            },
        },
        # Legacy invalid values
        {"workstations_active": -1},
        {"workstations_active": True},
        {"workstations_active": "14"},
        {"workstations_active": 14.5},
        {"": 5},
        ["chair"],
    ]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for bad_eq in bad_payloads:
            res = await client.post(
                "/api/v1/readings",
                json=_post_body(bad_eq),
                headers=isolated_env["cam1_headers"],
            )
            assert res.status_code == 422, f"Expected 422 for payload {bad_eq}, got {res.status_code}"


@pytest.mark.asyncio
async def test_existing_ingestion_auth_scoping_and_timestamp_regression(isolated_env: dict):
    """Preserve device key auth, centre/camera scoping, camera-centre match, and future timestamp checks."""
    now_str = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    future_str = (datetime.now(UTC) + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        base_body = {
            "centre_id": str(isolated_env["c1"].id),
            "camera_id": str(isolated_env["cam1"].id),
            "timestamp": now_str,
            "raw_count": 10,
            "stable_count": 10,
            "equipment": _valid_v2_equipment(),
            "frame_quality": 0.85,
        }

        # 1. Missing / bad X-Device-Key -> 401
        assert (await client.post("/api/v1/readings", json=base_body)).status_code == 401
        assert (await client.post("/api/v1/readings", json=base_body, headers={"X-Device-Key": "bad"})).status_code == 401

        # 2. Scoped key from Centre 2 cannot post to Centre 1 -> 403
        r_scope = await client.post("/api/v1/readings", json=base_body, headers=isolated_env["cam2_headers"])
        assert r_scope.status_code == 403
        assert r_scope.json()["detail"]["error"]["code"] == "DEVICE_KEY_CENTRE_MISMATCH"

        # 3. Camera belonging to Centre 2 with Centre 1 body (using a matching centre key? cam2 key has c2 scope so check c1 key with cam2!)
        mismatch_cam_body = {**base_body, "camera_id": str(isolated_env["cam2"].id)}
        r_cam = await client.post("/api/v1/readings", json=mismatch_cam_body, headers=isolated_env["cam1_headers"])
        assert r_cam.status_code == 403
        assert r_cam.json()["detail"]["error"]["code"] == "DEVICE_KEY_CAMERA_MISMATCH"

        # 4. Future timestamp skew > 300s -> 400 TIMESTAMP_FUTURE
        future_body = {**base_body, "timestamp": future_str}
        r_fut = await client.post("/api/v1/readings", json=future_body, headers=isolated_env["cam1_headers"])
        assert r_fut.status_code == 400
        assert r_fut.json()["detail"]["error"]["code"] == "TIMESTAMP_FUTURE"


@pytest.mark.asyncio
async def test_offline_delayed_replay_and_duplicate_prevention_on_camera_timestamp(isolated_env: dict):
    """Module 2.6: Past offline timestamps are accepted on recovery, and exact-timestamp retries never duplicate."""
    delayed_ts = (datetime.now(UTC) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    frozen_payload = {
        "centre_id": str(isolated_env["c1"].id),
        "camera_id": str(isolated_env["cam1"].id),
        "timestamp": delayed_ts,
        "raw_count": 14,
        "stable_count": 13,
        "equipment": _valid_v2_equipment(),
        "frame_quality": 0.91,
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # First POST succeeds (e.g. backend commits, simulated response lost before edge reads it)
        r1 = await client.post(
            "/api/v1/readings",
            json=frozen_payload,
            headers=isolated_env["cam1_headers"],
        )
        assert r1.status_code == 201
        created_id = r1.json()["id"]

        # Edge retries with the exact frozen payload & timestamp -> 200 idempotent match, same reading ID
        r2 = await client.post(
            "/api/v1/readings",
            json=frozen_payload,
            headers=isolated_env["cam1_headers"],
        )
        assert r2.status_code == 200
        assert r2.json()["id"] == created_id

    # Verify exactly 1 Reading row exists in pop_test_db for that (camera_id, timestamp)
    async with isolated_env["session_factory"]() as session:
        rows = (
            await session.execute(
                select(Reading).where(
                    Reading.camera_id == isolated_env["cam1"].id,
                    Reading.timestamp == datetime.strptime(delayed_ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC),
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].equipment["schema_version"] == "2.0"
