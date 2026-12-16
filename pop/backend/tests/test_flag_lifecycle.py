"""Integration tests for Module 2.3 flag lifecycle APIs, validation, concurrency, and audit logs."""

import asyncio
import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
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
from app.models.flag import FlagStatus
from app.models.reading import Reading
from app.models.user import User, UserRole
from app.services.rule_engine import GHOST_ATTENDANCE_MISMATCH, evaluate_centre_attendance_for_date


def _build_isolated_test_db_urls() -> tuple[str, str]:
    explicit_test_url = os.getenv("TEST_DATABASE_URL")
    if explicit_test_url:
        assert not explicit_test_url.endswith("/pop_db"), "Tests must NEVER target live pop_db"
        return explicit_test_url, explicit_test_url.rsplit("/", 1)[0] + "/postgres"
    base_prefix = settings.DATABASE_URL.rsplit("/", 1)[0]
    return f"{base_prefix}/pop_test_db", f"{base_prefix}/postgres"


@pytest_asyncio.fixture(scope="module")
async def isolated_env() -> AsyncGenerator[dict, None]:
    """Create isolated `pop_test_db` schema, users, and FastAPI DB override."""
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
            email="lc_admin@pop.gov.in",
            hashed_password=get_password_hash("AdminSecret123!"),
            role=UserRole.ADMIN,
            is_active=True,
        )
        inspector = User(
            email="lc_inspector@pop.gov.in",
            hashed_password=get_password_hash("InspectorSecret123!"),
            role=UserRole.INSPECTOR,
            is_active=True,
        )
        viewer = User(
            email="lc_viewer@pop.gov.in",
            hashed_password=get_password_hash("ViewerSecret123!"),
            role=UserRole.VIEWER,
            is_active=True,
        )
        inactive_inspector = User(
            email="lc_inactive@pop.gov.in",
            hashed_password=get_password_hash("InactiveSecret123!"),
            role=UserRole.INSPECTOR,
            is_active=False,
        )
        session.add_all([admin, inspector, viewer, inactive_inspector])
        await session.commit()

    def _auth_header(user: User) -> dict[str, str]:
        tok = create_access_token({"sub": user.email, "user_id": str(user.id), "role": user.role.value})
        return {"Authorization": f"Bearer {tok}"}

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
            "admin": admin,
            "inspector": inspector,
            "viewer": viewer,
            "inactive_inspector": inactive_inspector,
            "admin_headers": _auth_header(admin),
            "inspector_headers": _auth_header(inspector),
            "viewer_headers": _auth_header(viewer),
        }
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()


async def _create_mismatch_flag(session_factory: async_sessionmaker[AsyncSession], code_prefix: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Seed an isolated mismatch centre and trigger rule engine to create an OPEN flag."""
    async with session_factory() as session:
        centre = Centre(
            name=f"Lifecycle Centre {code_prefix}",
            code=f"{code_prefix}-{uuid.uuid4().hex[:6]}",
            state="Odisha",
            district="Khordha",
        )
        session.add(centre)
        await session.flush()

        cam = Camera(
            centre_id=centre.id,
            name="Stitching Bay",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="bay_1",
        )
        session.add(cam)
        await session.flush()

        session.add(
            AttendanceRecord(
                centre_id=centre.id,
                date=date(2026, 11, 21),
                enrolled_count=30,
                official_present_count=30,
                source="portal",
            )
        )
        for hour, cnt in [(9, 5), (11, 6), (14, 7), (16, 6)]:
            session.add(
                Reading(
                    centre_id=centre.id,
                    camera_id=cam.id,
                    timestamp=datetime(2026, 11, 21, hour, 0, 0, tzinfo=UTC),
                    raw_count=cnt,
                    stable_count=cnt,
                    frame_quality=0.88,
                )
            )
        await session.commit()

        res = await evaluate_centre_attendance_for_date(session, centre.id, date(2026, 11, 21))
        await session.commit()
        assert res.flag is not None
        return centre.id, res.flag.id


@pytest.mark.asyncio
async def test_flag_lifecycle_rbac_permissions(isolated_env: dict):
    """Viewer can read flags but receives 403 on all mutation endpoints; unauthenticated gets 401."""
    _, flag_id = await _create_mismatch_flag(isolated_env["session_factory"], "RBAC")
    inspector_id = str(isolated_env["inspector"].id)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unauthenticated
        assert (await client.get("/api/v1/flags")).status_code == 401
        assert (await client.get(f"/api/v1/flags/{flag_id}")).status_code == 401

        # Viewer reads succeed
        assert (await client.get("/api/v1/flags", headers=isolated_env["viewer_headers"])).status_code == 200
        assert (await client.get(f"/api/v1/flags/{flag_id}", headers=isolated_env["viewer_headers"])).status_code == 200

        # Viewer mutations forbidden (403)
        vh = isolated_env["viewer_headers"]
        assert (await client.post(f"/api/v1/flags/{flag_id}/assign", json={"assignee_user_id": inspector_id}, headers=vh)).status_code == 403
        assert (await client.post(f"/api/v1/flags/{flag_id}/confirm", json={}, headers=vh)).status_code == 403
        assert (await client.post(f"/api/v1/flags/{flag_id}/false-positive", json={"note": "Valid reason note"}, headers=vh)).status_code == 403
        assert (await client.post(f"/api/v1/flags/{flag_id}/resolve", json={"note": "Valid resolve note"}, headers=vh)).status_code == 403


@pytest.mark.asyncio
async def test_flag_full_forward_lifecycle_and_audit_history(isolated_env: dict):
    """Test OPEN -> ASSIGNED -> REASSIGNED -> CONFIRMED -> RESOLVED with full chronological audit trail."""
    centre_id, flag_id = await _create_mismatch_flag(isolated_env["session_factory"], "FWD")
    inspector = isolated_env["inspector"]
    admin = isolated_env["admin"]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Assign (OPEN -> ASSIGNED)
        r1 = await client.post(
            f"/api/v1/flags/{flag_id}/assign",
            json={"assignee_user_id": str(inspector.id), "note": "  Check biometric logbook  "},
            headers=isolated_env["admin_headers"],
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["status"] == "ASSIGNED"
        assert d1["assigned_to_id"] == str(inspector.id)

        # 2. Reassign (ASSIGNED -> ASSIGNED)
        r2 = await client.post(
            f"/api/v1/flags/{flag_id}/assign",
            json={"assignee_user_id": str(admin.id)},
            headers=isolated_env["inspector_headers"],
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "ASSIGNED"
        assert r2.json()["assigned_to_id"] == str(admin.id)

        # 3. Confirm (ASSIGNED -> CONFIRMED)
        r3 = await client.post(
            f"/api/v1/flags/{flag_id}/confirm",
            json={"note": "Verified on floor CCTV"},
            headers=isolated_env["inspector_headers"],
        )
        assert r3.status_code == 200
        assert r3.json()["status"] == "CONFIRMED"

        # 4. Cannot pull CONFIRMED backward to ASSIGNED
        r_bad = await client.post(
            f"/api/v1/flags/{flag_id}/assign",
            json={"assignee_user_id": str(inspector.id)},
            headers=isolated_env["admin_headers"],
        )
        assert r_bad.status_code == 400
        assert r_bad.json()["detail"]["error"]["code"] == "INVALID_STATUS_TRANSITION"

        # 5. Resolve (CONFIRMED -> RESOLVED) with whitespace trimming
        r4 = await client.post(
            f"/api/v1/flags/{flag_id}/resolve",
            json={"note": "   Centre issued formal warning and attendance corrected   "},
            headers=isolated_env["admin_headers"],
        )
        assert r4.status_code == 200
        d4 = r4.json()
        assert d4["status"] == "RESOLVED"
        assert d4["resolution_note"] == "Centre issued formal warning and attendance corrected"
        assert d4["resolved_at"] is not None

        # 6. Verify audit history chronological chain & actors
        audit = d4["audit_logs"]
        assert [entry["action"] for entry in audit] == [
            "CREATED_BY_RULE_ENGINE",
            "ASSIGNED",
            "REASSIGNED",
            "CONFIRMED",
            "RESOLVED",
        ]
        assert audit[0]["actor_email"] is None
        assert audit[1]["actor_email"] == admin.email
        assert audit[2]["actor_email"] == inspector.email
        assert audit[3]["previous_status"] == "ASSIGNED"
        assert audit[3]["new_status"] == "CONFIRMED"
        assert audit[4]["previous_status"] == "CONFIRMED"
        assert audit[4]["new_status"] == "RESOLVED"

        # 7. Filter listing verifies RESOLVED status + centre_id filter
        list_res = await client.get(
            f"/api/v1/flags?centre_id={centre_id}&status=RESOLVED&severity=HIGH&flag_type={GHOST_ATTENDANCE_MISMATCH}",
            headers=isolated_env["viewer_headers"],
        )
        assert list_res.status_code == 200
        assert list_res.json()["total"] == 1
        assert list_res.json()["items"][0]["id"] == str(flag_id)


@pytest.mark.asyncio
async def test_note_trimming_validation_and_terminal_locks(isolated_env: dict):
    """Whitespace-only or < 5 char trimmed notes return HTTP 422; closed flags reject all transitions."""
    _, flag_id = await _create_mismatch_flag(isolated_env["session_factory"], "NOTE")
    ih = isolated_env["inspector_headers"]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for bad_note in ("     ", "\t\n  ", "abc", "  abcd  "):
            res_fp = await client.post(f"/api/v1/flags/{flag_id}/false-positive", json={"note": bad_note}, headers=ih)
            assert res_fp.status_code == 422

            res_rs = await client.post(f"/api/v1/flags/{flag_id}/resolve", json={"note": bad_note}, headers=ih)
            assert res_rs.status_code == 422

        # Exact 5 non-whitespace chars surrounded by spaces succeeds & trims
        ok_fp = await client.post(
            f"/api/v1/flags/{flag_id}/false-positive",
            json={"note": "  valid  "},
            headers=ih,
        )
        assert ok_fp.status_code == 200
        assert ok_fp.json()["status"] == "FALSE_POSITIVE"
        assert ok_fp.json()["resolution_note"] == "valid"

        # Closed flag rejects all subsequent lifecycle endpoints with 400
        assert (await client.post(f"/api/v1/flags/{flag_id}/confirm", json={}, headers=ih)).status_code == 400
        assert (await client.post(f"/api/v1/flags/{flag_id}/resolve", json={"note": "Cannot resolve again"}, headers=ih)).status_code == 400
        assert (await client.post(f"/api/v1/flags/{flag_id}/false-positive", json={"note": "Cannot close again"}, headers=ih)).status_code == 400

        # Invalid assignee checks & 404 checks
        assert (await client.get("/api/v1/flags/00000000-0000-0000-0000-000000000000", headers=ih)).status_code == 404


@pytest.mark.asyncio
async def test_assign_rejects_viewer_inactive_or_missing_user(isolated_env: dict):
    """Assign endpoint rejects viewer/inactive users with 400 and unknown users with 404."""
    _, flag_id = await _create_mismatch_flag(isolated_env["session_factory"], "ASSG")
    ah = isolated_env["admin_headers"]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_viewer = await client.post(
            f"/api/v1/flags/{flag_id}/assign",
            json={"assignee_user_id": str(isolated_env["viewer"].id)},
            headers=ah,
        )
        assert r_viewer.status_code == 400
        assert r_viewer.json()["detail"]["error"]["code"] == "INVALID_ASSIGNEE"

        r_inactive = await client.post(
            f"/api/v1/flags/{flag_id}/assign",
            json={"assignee_user_id": str(isolated_env["inactive_inspector"].id)},
            headers=ah,
        )
        assert r_inactive.status_code == 400
        assert r_inactive.json()["detail"]["error"]["code"] == "INVALID_ASSIGNEE"

        r_missing = await client.post(
            f"/api/v1/flags/{flag_id}/assign",
            json={"assignee_user_id": "00000000-0000-0000-0000-000000000000"},
            headers=ah,
        )
        assert r_missing.status_code == 404
        assert r_missing.json()["detail"]["error"]["code"] == "USER_NOT_FOUND"


@pytest.mark.asyncio
async def test_concurrent_lifecycle_updates_serialized_with_row_lock(isolated_env: dict):
    """Concurrent false-positive vs resolve serialize via SELECT FOR UPDATE: strictly one 200 and one 400."""
    _, flag_id = await _create_mismatch_flag(isolated_env["session_factory"], "RACE")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        req_fp = client.post(
            f"/api/v1/flags/{flag_id}/false-positive",
            json={"note": "Exam batch held outside in hall"},
            headers=isolated_env["inspector_headers"],
        )
        req_resolve = client.post(
            f"/api/v1/flags/{flag_id}/resolve",
            json={"note": "Remediation completed by coordinator"},
            headers=isolated_env["admin_headers"],
        )

        res_fp, res_resolve = await asyncio.gather(req_fp, req_resolve)

        # With SELECT ... FOR UPDATE, strictly one terminal transition succeeds (200) and the loser gets 400
        assert sorted([res_fp.status_code, res_resolve.status_code]) == [200, 400]

        winner_status = "FALSE_POSITIVE" if res_fp.status_code == 200 else "RESOLVED"
        detail_res = await client.get(f"/api/v1/flags/{flag_id}", headers=isolated_env["viewer_headers"])
        assert detail_res.status_code == 200
        detail = detail_res.json()
        assert detail["status"] == winner_status

        audit = detail["audit_logs"]
        assert len(audit) == 2
        assert audit[0]["action"] == "CREATED_BY_RULE_ENGINE"
        assert audit[1]["previous_status"] == "OPEN"
        assert audit[1]["new_status"] == winner_status


@pytest.mark.asyncio
async def test_closed_flag_allows_reopening_new_flag_by_rule_engine(isolated_env: dict):
    """Once closed via lifecycle API, rule engine opens a fresh flag without mutating closed history."""
    centre_id, first_flag_id = await _create_mismatch_flag(isolated_env["session_factory"], "REOP")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res_close = await client.post(
            f"/api/v1/flags/{first_flag_id}/false-positive",
            json={"note": "Power outage during morning exam"},
            headers=isolated_env["admin_headers"],
        )
        assert res_close.status_code == 200

    async with isolated_env["session_factory"]() as session:
        ev_res = await evaluate_centre_attendance_for_date(session, centre_id, date(2026, 11, 21))
        await session.commit()
        assert ev_res.created is True
        assert ev_res.flag is not None
        assert ev_res.flag.id != first_flag_id
        assert ev_res.flag.status == FlagStatus.OPEN
