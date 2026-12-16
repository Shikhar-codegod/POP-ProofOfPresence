"""Integration tests for Module 2.4 admin official-attendance CSV import & audit history."""

import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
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
from app.models.flag import Flag
from app.models.reading import Reading
from app.models.user import User, UserRole
from app.services import attendance_service


def _build_isolated_test_db_urls() -> tuple[str, str]:
    explicit_test_url = os.getenv("TEST_DATABASE_URL")
    if explicit_test_url:
        assert not explicit_test_url.endswith("/pop_db"), "Tests must NEVER target live pop_db"
        return explicit_test_url, explicit_test_url.rsplit("/", 1)[0] + "/postgres"
    base_prefix = settings.DATABASE_URL.rsplit("/", 1)[0]
    return f"{base_prefix}/pop_test_db", f"{base_prefix}/postgres"


@pytest_asyncio.fixture(scope="module")
async def isolated_env() -> AsyncGenerator[dict, None]:
    """Initialize isolated `pop_test_db`, users, centres, and FastAPI DB override."""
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
            email="imp_admin@pop.gov.in",
            hashed_password=get_password_hash("AdminSecret123!"),
            role=UserRole.ADMIN,
            is_active=True,
        )
        inspector = User(
            email="imp_inspector@pop.gov.in",
            hashed_password=get_password_hash("InspectorSecret123!"),
            role=UserRole.INSPECTOR,
            is_active=True,
        )
        viewer = User(
            email="imp_viewer@pop.gov.in",
            hashed_password=get_password_hash("ViewerSecret123!"),
            role=UserRole.VIEWER,
            is_active=True,
        )
        c_verified_mismatch = Centre(
            name="Verified Mismatch Centre",
            code="IMP-OD-01",
            state="Odisha",
            district="Khordha",
        )
        c_verified_normal = Centre(
            name="Verified Normal Centre",
            code="IMP-KA-02",
            state="Karnataka",
            district="Bengaluru",
        )
        c_unknown = Centre(
            name="Unknown Coverage Centre",
            code="IMP-UP-03",
            state="Uttar Pradesh",
            district="Varanasi",
        )
        session.add_all([admin, inspector, viewer, c_verified_mismatch, c_verified_normal, c_unknown])
        await session.flush()

        cam_od = Camera(
            centre_id=c_verified_mismatch.id,
            name="OD Main Hall",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="od_hall",
        )
        cam_ka = Camera(
            centre_id=c_verified_normal.id,
            name="KA Main Lab",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="ka_lab",
        )
        cam_up = Camera(
            centre_id=c_unknown.id,
            name="UP Studio",
            coverage_type=CameraCoverageType.UNKNOWN,
        )
        session.add_all([cam_od, cam_ka, cam_up])
        await session.flush()

        # Seed 4 inferred sessions on 2026-11-21 for each centre
        for hour, cnt in [(9, 5), (11, 6), (14, 7), (16, 6)]:
            ts = datetime(2026, 11, 21, hour, 0, 0, tzinfo=UTC)
            session.add(
                Reading(centre_id=c_verified_mismatch.id, camera_id=cam_od.id, timestamp=ts, raw_count=cnt, stable_count=cnt, frame_quality=0.88)
            )
            session.add(
                Reading(centre_id=c_verified_normal.id, camera_id=cam_ka.id, timestamp=ts, raw_count=24, stable_count=24, frame_quality=0.90)
            )
            session.add(
                Reading(centre_id=c_unknown.id, camera_id=cam_up.id, timestamp=ts, raw_count=4, stable_count=4, frame_quality=0.85)
            )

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
            "c_mismatch": c_verified_mismatch,
            "c_normal": c_verified_normal,
            "c_unknown": c_unknown,
            "admin_headers": _auth_header(admin),
            "inspector_headers": _auth_header(inspector),
            "viewer_headers": _auth_header(viewer),
        }
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()


def _csv_file(content: str | bytes, filename: str = "attendance.csv") -> dict:
    raw = content.encode("utf-8") if isinstance(content, str) else content
    return {"file": (filename, raw, "text/csv")}


@pytest.mark.asyncio
async def test_attendance_import_rbac_permissions(isolated_env: dict):
    """Only admin can POST /attendance/import or GET /attendance/imports."""
    csv_body = "centre_code,date,enrolled_count,official_present_count\nIMP-KA-02,2026-11-20,30,25\n"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        assert (await client.post("/api/v1/attendance/import", files=_csv_file(csv_body))).status_code == 401
        assert (await client.get("/api/v1/attendance/imports")).status_code == 401

        for hdrs in (isolated_env["viewer_headers"], isolated_env["inspector_headers"]):
            assert (await client.post("/api/v1/attendance/import", files=_csv_file(csv_body), headers=hdrs)).status_code == 403
            assert (await client.get("/api/v1/attendance/imports", headers=hdrs)).status_code == 403


@pytest.mark.asyncio
async def test_valid_csv_import_upsert_and_evaluation_retries(isolated_env: dict):
    """Test insert, re-import unchanged evaluation retry, update, and rule-engine flag creation."""
    ah = isolated_env["admin_headers"]
    session_factory: async_sessionmaker[AsyncSession] = isolated_env["session_factory"]

    csv_v1 = (
        "\ufeffCentre_Code , Date , Enrolled_Count , Official_Present_Count , Source\n"
        "imp-od-01,2026-11-21,35,32,biometric_portal\n"
        "IMP-KA-02,2026-11-21,28,26,biometric_portal\n"
        "IMP-UP-03,2026-11-21,30,28,biometric_portal\n"
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Fresh insert + rule evaluation: OD gets HIGH flag, KA compliant, UP ignored (UNKNOWN coverage)
        r1 = await client.post("/api/v1/attendance/import", files=_csv_file(csv_v1, "day1.csv"), headers=ah)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["status"] == "SUCCESS"
        assert d1["evaluation_status"] == "SUCCEEDED"
        assert d1["inserted_count"] == 3
        assert d1["updated_count"] == 0
        assert d1["unchanged_count"] == 0
        assert d1["failed_count"] == 0
        assert d1["flags_created"] == 1
        assert d1["flags_refreshed"] == 0

        # 2. Identical re-upload -> all 3 unchanged, STILL runs evaluation & refreshes OD's active flag (dedup!)
        r2 = await client.post("/api/v1/attendance/import", files=_csv_file(csv_v1, "day1_retry.csv"), headers=ah)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["status"] == "SUCCESS"
        assert d2["evaluation_status"] == "SUCCEEDED"
        assert d2["inserted_count"] == 0
        assert d2["updated_count"] == 0
        assert d2["unchanged_count"] == 3
        assert d2["flags_created"] == 0
        assert d2["flags_refreshed"] == 1

        # 3. Updated count re-upload -> updated_count == 1
        csv_v2 = (
            "centre_code,date,enrolled_count,official_present_count,source\n"
            "IMP-OD-01,2026-11-21,35,34,biometric_corrected\n"
            "IMP-KA-02,2026-11-21,28,26,biometric_portal\n"
        )
        r3 = await client.post("/api/v1/attendance/import", files=_csv_file(csv_v2, "day1_fix.csv"), headers=ah)
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["updated_count"] == 1
        assert d3["unchanged_count"] == 1
        assert d3["flags_refreshed"] == 1

    # Verify exact AttendanceRecord values and single deduplicated Flag
    async with session_factory() as sess:
        att = (
            await sess.execute(
                select(AttendanceRecord).where(
                    AttendanceRecord.centre_id == isolated_env["c_mismatch"].id,
                    AttendanceRecord.date == date(2026, 11, 21),
                )
            )
        ).scalar_one()
        assert att.enrolled_count == 35
        assert att.official_present_count == 34
        assert att.source == "biometric_corrected"

        od_flags = list(
            (await sess.execute(select(Flag).where(Flag.centre_id == isolated_env["c_mismatch"].id))).scalars().all()
        )
        assert len(od_flags) == 1
        assert od_flags[0].official_count == 34

        up_flags = list(
            (await sess.execute(select(Flag).where(Flag.centre_id == isolated_env["c_unknown"].id))).scalars().all()
        )
        assert len(up_flags) == 0


@pytest.mark.asyncio
async def test_invalid_csv_files_and_partial_row_validation(isolated_env: dict):
    """Test bad files, missing columns, and partial-import row-level error diagnostics."""
    ah = isolated_env["admin_headers"]
    future_str = (datetime.now(UTC).date() + timedelta(days=3)).isoformat()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Bad extension, empty file, invalid UTF-8, header-only, missing required column
        assert (await client.post("/api/v1/attendance/import", files=_csv_file("a,b\n", "bad.txt"), headers=ah)).status_code == 400
        assert (await client.post("/api/v1/attendance/import", files=_csv_file(b"", "empty.csv"), headers=ah)).status_code == 400
        assert (await client.post("/api/v1/attendance/import", files=_csv_file(b"\xff\xfe\x00", "bin.csv"), headers=ah)).status_code == 400

        r_missing_col = await client.post(
            "/api/v1/attendance/import",
            files=_csv_file("centre_code,date,enrolled_count\nIMP-KA-02,2026-11-19,28\n"),
            headers=ah,
        )
        assert r_missing_col.status_code == 400
        assert r_missing_col.json()["detail"]["error"]["code"] == "MISSING_CSV_COLUMNS"

        # Mixed valid + invalid rows in partial mode (strict=false)
        mixed_csv = (
            "centre_code,date,enrolled_count,official_present_count\n"
            "IMP-KA-02,2026-11-19,28,25\n"                   # Row 2: Valid
            "UNKNOWN-99,2026-11-19,28,25\n"                  # Row 3: Unknown centre
            "IMP-KA-02,bad-date,28,25\n"                     # Row 4: Invalid date
            f"IMP-KA-02,{future_str},28,25\n"                # Row 5: Future date
            "IMP-KA-02,2026-11-19,28,24\n"                   # Row 6: Duplicate in same CSV
            "IMP-KA-02,2026-11-18,20,25\n"                   # Row 7: present > enrolled
            "IMP-KA-02,2026-11-17,-5,0\n"                    # Row 8: Negative integer
            "IMP-KA-02,2026-11-16,20,18,extra_col\n"         # Row 9: Extra column
        )
        r_partial = await client.post(
            "/api/v1/attendance/import?trigger_evaluation=false",
            files=_csv_file(mixed_csv, "mixed.csv"),
            headers=ah,
        )
        assert r_partial.status_code == 200
        dp = r_partial.json()
        assert dp["status"] == "PARTIAL_SUCCESS"
        assert dp["evaluation_status"] == "SKIPPED"
        assert dp["total_rows"] == 8
        assert dp["inserted_count"] == 1
        assert dp["failed_count"] == 7
        assert [e["error_code"] for e in dp["errors"]] == [
            "UNKNOWN_CENTRE_CODE",
            "INVALID_DATE",
            "FUTURE_DATE",
            "DUPLICATE_IN_FILE",
            "PRESENT_EXCEEDS_ENROLLED",
            "INVALID_ENROLLED_COUNT",
            "MALFORMED_ROW",
        ]


@pytest.mark.asyncio
async def test_strict_mode_rolls_back_attendance_and_persists_failed_audit(isolated_env: dict):
    """Under strict=true, row failure rolls back all AttendanceRecord writes while persisting FAILED audit history."""
    ah = isolated_env["admin_headers"]
    session_factory: async_sessionmaker[AsyncSession] = isolated_env["session_factory"]

    strict_csv = (
        "centre_code,date,enrolled_count,official_present_count\n"
        "IMP-KA-02,2026-11-10,28,25\n"       # Would be valid, MUST roll back!
        "IMP-KA-02,2026-11-11,20,30\n"       # Invalid: 30 > 20
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.post(
            "/api/v1/attendance/import?strict=true",
            files=_csv_file(strict_csv, "strict_bad.csv"),
            headers=ah,
        )
        assert res.status_code == 400
        err = res.json()["detail"]["error"]
        assert err["code"] == "CSV_VALIDATION_FAILED"
        failed_import_id = err["details"]["import_id"]

        # Verify audit log persisted independently in GET /attendance/imports
        hist_res = await client.get("/api/v1/attendance/imports?limit=10", headers=ah)
        assert hist_res.status_code == 200
        items = hist_res.json()["items"]
        matched = next(item for item in items if item["id"] == failed_import_id)
        assert matched["filename"] == "strict_bad.csv"
        assert matched["status"] == "FAILED"
        assert matched["evaluation_status"] == "NOT_RUN"
        assert matched["inserted_count"] == 0
        assert matched["failed_count"] == 1
        assert matched["uploaded_by_email"] == isolated_env["admin"].email
        assert matched["error_summary"][0]["error_code"] == "PRESENT_EXCEEDS_ENROLLED"

    # Confirm 2026-11-10 was rolled back and NOT written to attendance_records
    async with session_factory() as sess:
        rec = (
            await sess.execute(
                select(AttendanceRecord).where(
                    AttendanceRecord.centre_id == isolated_env["c_normal"].id,
                    AttendanceRecord.date == date(2026, 11, 10),
                )
            )
        ).scalar_one_or_none()
        assert rec is None


@pytest.mark.asyncio
async def test_evaluation_failure_handling_savepoints_and_retry_recovery(
    isolated_env: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify savepoints isolate SQL/DB evaluation failures cleanly and attendance stays committed."""
    ah = isolated_env["admin_headers"]
    session_factory: async_sessionmaker[AsyncSession] = isolated_env["session_factory"]
    mismatch_id = isolated_env["c_mismatch"].id
    orig_eval = attendance_service.evaluate_centre_attendance

    # 1. PARTIAL_FAILURE: Simulate a real failing SQL statement inside savepoint for c_mismatch, normal for c_normal
    async def _partial_fail_eval(db: AsyncSession, centre_id: uuid.UUID, as_of_date: date | None = None, **kwargs):
        if centre_id == mismatch_id:
            # Deliberately execute invalid SQL inside savepoint to prove PostgreSQL ROLLBACK TO SAVEPOINT keeps session usable
            await db.execute(text("SELECT * FROM nonexistent_savepoint_probe_table"))
        return await orig_eval(db=db, centre_id=centre_id, as_of_date=as_of_date, **kwargs)

    monkeypatch.setattr(attendance_service, "evaluate_centre_attendance", _partial_fail_eval)

    csv_partial_eval = (
        "centre_code,date,enrolled_count,official_present_count\n"
        "IMP-OD-01,2026-11-12,35,31\n"
        "IMP-KA-02,2026-11-12,28,25\n"
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_part = await client.post("/api/v1/attendance/import", files=_csv_file(csv_partial_eval, "part_eval.csv"), headers=ah)
        assert r_part.status_code == 200
        dp = r_part.json()
        assert dp["status"] == "SUCCESS"
        assert dp["inserted_count"] == 2
        assert dp["evaluation_status"] == "PARTIAL_FAILURE"
        assert len(dp["evaluation_errors"]) == 1
        assert dp["evaluation_errors"][0]["centre_id"] == str(mismatch_id)

        # 2. Total evaluation FAILED: Fail EVERY evaluation target via SQL savepoint error + verify persistence
        async def _all_fail_eval(db: AsyncSession, centre_id: uuid.UUID, as_of_date: date | None = None, **kwargs):
            await db.execute(text("SELECT * FROM nonexistent_savepoint_probe_table"))

        monkeypatch.setattr(attendance_service, "evaluate_centre_attendance", _all_fail_eval)

        csv_all_fail = "centre_code,date,enrolled_count,official_present_count\nIMP-OD-01,2026-11-13,35,33\n"
        r_fail = await client.post("/api/v1/attendance/import", files=_csv_file(csv_all_fail, "all_eval_fail.csv"), headers=ah)
        assert r_fail.status_code == 200
        df = r_fail.json()
        assert df["status"] == "SUCCESS"
        assert df["inserted_count"] == 1
        assert df["evaluation_status"] == "FAILED"
        assert len(df["evaluation_errors"]) == 1

        # Confirm history API reflects exact persisted evaluation_status="FAILED" & evaluation_errors
        hist = await client.get("/api/v1/attendance/imports?limit=5", headers=ah)
        assert hist.status_code == 200
        top_hist = next(i for i in hist.json()["items"] if i["id"] == df["import_id"])
        assert top_hist["status"] == "SUCCESS"
        assert top_hist["evaluation_status"] == "FAILED"
        assert len(top_hist["evaluation_errors"]) == 1

        # 3. Restore evaluation & retry with exact same unchanged CSV -> unchanged_count=1 & evaluation SUCCEEDED!
        monkeypatch.undo()
        r_retry = await client.post("/api/v1/attendance/import", files=_csv_file(csv_all_fail, "all_eval_retry.csv"), headers=ah)
        assert r_retry.status_code == 200
        dr = r_retry.json()
        assert dr["status"] == "SUCCESS"
        assert dr["unchanged_count"] == 1
        assert dr["evaluation_status"] == "SUCCEEDED"
        assert dr["evaluation_errors"] == []

    # Verify attendance records from failed-evaluation uploads remained committed in pop_test_db
    async with session_factory() as sess:
        rec = (
            await sess.execute(
                select(AttendanceRecord).where(
                    AttendanceRecord.centre_id == mismatch_id,
                    AttendanceRecord.date == date(2026, 11, 13),
                )
            )
        ).scalar_one_or_none()
        assert rec is not None
        assert rec.official_present_count == 33
