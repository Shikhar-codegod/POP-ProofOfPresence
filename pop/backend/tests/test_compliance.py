"""Isolated unit & API tests for Module 2.8 centre compliance score and risk ranking (`pop_test_db` only)."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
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
from app.schemas.compliance import CentreEvidenceStatus, ComplianceRiskLevel
from app.services.compliance_service import _deduplicate_active_flags, compute_centre_compliance_summary
from app.services.rule_engine import GHOST_ATTENDANCE_MISMATCH, upsert_active_flag


def _build_isolated_test_db_urls() -> tuple[str, str]:
    explicit_test_url = os.getenv("TEST_DATABASE_URL")
    if explicit_test_url:
        assert not explicit_test_url.endswith("/pop_db"), "Tests must NEVER target live pop_db"
        return explicit_test_url, explicit_test_url.rsplit("/", 1)[0] + "/postgres"
    base_prefix = settings.DATABASE_URL.rsplit("/", 1)[0]
    return f"{base_prefix}/pop_test_db", f"{base_prefix}/postgres"


@pytest_asyncio.fixture(scope="module")
async def isolated_env() -> AsyncGenerator[dict, None]:
    """Initialize isolated `pop_test_db`, users, and DB override."""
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
            email="comp_admin@pop.gov.in",
            hashed_password=get_password_hash("AdminSecret123!"),
            role=UserRole.ADMIN,
            is_active=True,
        )
        inspector = User(
            email="comp_inspector@pop.gov.in",
            hashed_password=get_password_hash("InspectorSecret123!"),
            role=UserRole.INSPECTOR,
            is_active=True,
        )
        viewer = User(
            email="comp_viewer@pop.gov.in",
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
        async with session_factory() as db_sess:
            try:
                yield db_sess
                await db_sess.commit()
            except Exception:
                await db_sess.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield {
            "session_factory": session_factory,
            "admin_headers": admin_headers,
            "inspector_headers": inspector_headers,
            "viewer_headers": viewer_headers,
        }
    finally:
        app.dependency_overrides.pop(get_db, None)
        await test_engine.dispose()


def _make_dummy_centre(code: str = "C-1", coverage: CameraCoverageType = CameraCoverageType.SEPARATE) -> Centre:
    cid = uuid.uuid4()
    cam = Camera(
        id=uuid.uuid4(),
        centre_id=cid,
        name="Cam 1",
        coverage_type=coverage,
        coverage_zone="room_1" if coverage == CameraCoverageType.SEPARATE else None,
        is_active=True,
    )
    return Centre(
        id=cid,
        name=f"Centre {code}",
        code=code,
        state="Haryana",
        district="Gurugram",
        is_active=True,
        cameras=[cam],
    )


def _make_flag(
    centre_id: uuid.UUID,
    flag_type: str,
    severity: FlagSeverity,
    status_val: FlagStatus,
    flag_date: date,
    camera_id: uuid.UUID | None = None,
) -> Flag:
    now = datetime.now(UTC)
    return Flag(
        id=uuid.uuid4(),
        centre_id=centre_id,
        camera_id=camera_id,
        flag_type=flag_type,
        severity=severity,
        status=status_val,
        description="Synthetic flag for scoring unit test",
        date=flag_date,
        created_at=now,
        updated_at=now,
    )


def test_unit_zero_flags_and_insufficient_evidence_never_punished() -> None:
    """Centres with 0 active flags score 100.0; UNKNOWN coverage or NO_EVIDENCE is never penalized."""
    as_of = date(2026, 12, 15)

    # Case 1: Verified evidence present, 0 flags -> 100.0 VERIFIED_EVIDENCE_PRESENT
    c_verified = _make_dummy_centre("VER-1", CameraCoverageType.SEPARATE)
    res_v = compute_centre_compliance_summary(c_verified, [], reading_count=10, attendance_count=5, as_of_date=as_of)
    assert res_v.compliance_score == 100.0
    assert res_v.risk_level == ComplianceRiskLevel.LOW_RISK
    assert res_v.evidence_status == CentreEvidenceStatus.VERIFIED_EVIDENCE_PRESENT
    assert res_v.active_flag_count == 0

    # Case 2: UNKNOWN camera coverage, 0 flags -> still 100.0, NEVER LOW_RISK -> INSUFFICIENT_EVIDENCE
    c_unk = _make_dummy_centre("UNK-1", CameraCoverageType.UNKNOWN)
    res_u = compute_centre_compliance_summary(c_unk, [], reading_count=10, attendance_count=5, as_of_date=as_of)
    assert res_u.compliance_score == 100.0
    assert res_u.risk_level == ComplianceRiskLevel.INSUFFICIENT_EVIDENCE
    assert res_u.evidence_status == CentreEvidenceStatus.UNVERIFIED_COVERAGE
    assert "not treated as verified LOW_RISK" in res_u.explanation

    # Case 3: No telemetry readings -> still 100.0, NEVER LOW_RISK -> INSUFFICIENT_EVIDENCE
    c_empty = _make_dummy_centre("EMP-1", CameraCoverageType.SEPARATE)
    res_e = compute_centre_compliance_summary(c_empty, [], reading_count=0, attendance_count=0, as_of_date=as_of)
    assert res_e.compliance_score == 100.0
    assert res_e.risk_level == ComplianceRiskLevel.INSUFFICIENT_EVIDENCE
    assert res_e.evidence_status == CentreEvidenceStatus.NO_EVIDENCE
    assert "not classified as verified LOW_RISK" in res_e.explanation


def test_unit_centre_scoped_deduplication_and_null_camera_ids() -> None:
    """Two centres with identical flag_type and NULL camera_id stay independent; same-centre NULLs deduplicate."""
    as_of = date(2026, 12, 15)
    c1 = _make_dummy_centre("C1", CameraCoverageType.SEPARATE)
    c2 = _make_dummy_centre("C2", CameraCoverageType.SEPARATE)
    cam_1a = uuid.uuid4()
    cam_1b = uuid.uuid4()

    f_c1_null_a = _make_flag(c1.id, "GHOST_ATTENDANCE_MISMATCH", FlagSeverity.HIGH, FlagStatus.OPEN, as_of, camera_id=None)
    f_c1_null_b = _make_flag(c1.id, "GHOST_ATTENDANCE_MISMATCH", FlagSeverity.HIGH, FlagStatus.OPEN, as_of, camera_id=None)
    f_c2_null = _make_flag(c2.id, "GHOST_ATTENDANCE_MISMATCH", FlagSeverity.HIGH, FlagStatus.OPEN, as_of, camera_id=None)
    f_c1_cam_a = _make_flag(c1.id, "CAMERA_TAMPER", FlagSeverity.MEDIUM, FlagStatus.OPEN, as_of, camera_id=cam_1a)
    f_c1_cam_b = _make_flag(c1.id, "CAMERA_TAMPER", FlagSeverity.MEDIUM, FlagStatus.OPEN, as_of, camera_id=cam_1b)

    deduped = _deduplicate_active_flags([f_c1_null_a, f_c1_null_b, f_c2_null, f_c1_cam_a, f_c1_cam_b])
    # Expect 4 flags: 1 for c1 NULL, 1 for c2 NULL (never combined across centres), + 2 distinct cameras in c1
    assert len(deduped) == 4
    c1_scored = compute_centre_compliance_summary(
        c1,
        [f_c1_null_a, f_c1_null_b, f_c2_null, f_c1_cam_a, f_c1_cam_b],
        reading_count=5,
        attendance_count=2,
        as_of_date=as_of,
    )
    assert c1_scored.active_flag_count == 3  # 1 attendance (NULL) + 2 distinct camera tamper flags
    assert c1_scored.compliance_score == 40.0  # 100 - (30 + 15 + 15)


def test_unit_severity_weights_recency_closed_exclusion_and_dedup() -> None:
    """Verify exact weights, recency tiers, OPEN/ASSIGNED/CONFIRMED inclusion, RESOLVED/FP exclusion, and dedup."""
    as_of = date(2026, 12, 15)
    c = _make_dummy_centre("SCR-1", CameraCoverageType.SEPARATE)
    cid = c.id

    flags = [
        # Recent HIGH (age 2d <= 7d -> 30 * 1.0 = 30.0)
        _make_flag(cid, "GHOST_ATTENDANCE_MISMATCH", FlagSeverity.HIGH, FlagStatus.OPEN, as_of - timedelta(days=2)),
        # Aging MEDIUM (age 15d in 8..30 -> 15 * 0.75 = 11.25)
        _make_flag(
            cid, "INVENTORY_POTENTIAL_MISMATCH", FlagSeverity.MEDIUM, FlagStatus.ASSIGNED, as_of - timedelta(days=15)
        ),
        # Chronic LOW (age 45d > 30d -> 5 * 0.50 = 2.5)
        _make_flag(cid, "CAMERA_TAMPER_DARK", FlagSeverity.LOW, FlagStatus.CONFIRMED, as_of - timedelta(days=45)),
        # Duplicate refreshed GHOST_ATTENDANCE_MISMATCH row -> must NOT double-count!
        _make_flag(cid, "GHOST_ATTENDANCE_MISMATCH", FlagSeverity.HIGH, FlagStatus.OPEN, as_of - timedelta(days=5)),
        # Closed RESOLVED and FALSE_POSITIVE flags -> excluded (0 deduction)
        _make_flag(cid, "OLD_RESOLVED", FlagSeverity.HIGH, FlagStatus.RESOLVED, as_of - timedelta(days=1)),
        _make_flag(cid, "OLD_FP", FlagSeverity.HIGH, FlagStatus.FALSE_POSITIVE, as_of - timedelta(days=1)),
    ]

    res = compute_centre_compliance_summary(c, flags, reading_count=5, attendance_count=2, as_of_date=as_of)
    # 100 - (30.0 + 11.25 + 2.5) = 56.25 -> MODERATE_RISK
    assert res.active_flag_count == 3
    assert res.excluded_closed_flag_count == 2
    assert res.total_penalty_applied == 43.75
    assert res.compliance_score == 56.25
    assert res.risk_level == ComplianceRiskLevel.MODERATE_RISK
    assert res.severity_breakdown == {"HIGH": 1, "MEDIUM": 1, "LOW": 1}

    # Verify old vs recent unresolved ordering: same severity, recent flag hurts score more than old flag
    c_rec = _make_dummy_centre("REC-1")
    c_old = _make_dummy_centre("OLD-1")
    s_rec = compute_centre_compliance_summary(
        c_rec,
        [_make_flag(c_rec.id, "F1", FlagSeverity.HIGH, FlagStatus.OPEN, as_of - timedelta(days=1))],
        reading_count=1,
        attendance_count=1,
        as_of_date=as_of,
    )
    s_old = compute_centre_compliance_summary(
        c_old,
        [_make_flag(c_old.id, "F1", FlagSeverity.HIGH, FlagStatus.OPEN, as_of - timedelta(days=60))],
        reading_count=1,
        attendance_count=1,
        as_of_date=as_of,
    )
    assert s_rec.compliance_score == 70.0
    assert s_old.compliance_score == 85.0
    assert s_rec.compliance_score < s_old.compliance_score


@pytest.mark.asyncio
async def test_db_and_api_compliance_ranking_consistency_rbac_and_readonly(isolated_env: dict) -> None:
    """Full pop_test_db integration test for single/list endpoints, ranking, dedup, RBAC, and read-only safety."""
    session_factory = isolated_env["session_factory"]
    today = datetime.now(UTC).date()
    tag = uuid.uuid4().hex[:5]

    async with session_factory() as session:
        # Centre A: High risk (HIGH OPEN + MEDIUM ASSIGNED recent -> 100 - 45 = 55.0, or add LOW/second HIGH -> 25.0)
        c_high_risk = Centre(
            name=f"Risk High {tag}",
            code=f"HR-A-{tag}",
            state="Haryana",
            district="Gurugram",
            is_active=True,
        )
        # Centre B: Moderate risk (1 recent HIGH OPEN via upsert_active_flag refreshed twice -> 70.0, no double count)
        c_mod_risk = Centre(
            name=f"Risk Mod {tag}",
            code=f"HR-B-{tag}",
            state="Haryana",
            district="Panipat",
            is_active=True,
        )
        # Centre C: Clean 100.0 (only RESOLVED + FALSE_POSITIVE flags, verified camera + readings)
        c_clean = Centre(
            name=f"Clean Verified {tag}",
            code=f"KA-C-{tag}",
            state="Karnataka",
            district="Bengaluru",
            is_active=True,
        )
        # Centre D: 100.0 with UNKNOWN coverage and no flags -> INSUFFICIENT_EVIDENCE
        c_unverified = Centre(
            name=f"Unknown Cov {tag}",
            code=f"HR-D-{tag}",
            state="Haryana",
            district="Rohtak",
            is_active=True,
        )
        # Centre E: 100.0 with NO readings (alphabetically earlier code AA-*) -> INSUFFICIENT_EVIDENCE
        c_no_readings = Centre(
            name=f"No Readings {tag}",
            code=f"AA-E-{tag}",
            state="Haryana",
            district="Karnal",
            is_active=True,
        )
        session.add_all([c_high_risk, c_mod_risk, c_clean, c_unverified, c_no_readings])
        await session.flush()

        cam_a = Camera(
            centre_id=c_high_risk.id,
            name="Cam A",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_a",
            is_active=True,
        )
        cam_b = Camera(
            centre_id=c_mod_risk.id,
            name="Cam B",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_b",
            is_active=True,
        )
        cam_c = Camera(
            centre_id=c_clean.id,
            name="Cam C",
            coverage_type=CameraCoverageType.SEPARATE,
            coverage_zone="room_c",
            is_active=True,
        )
        cam_d = Camera(
            centre_id=c_unverified.id,
            name="Cam D",
            coverage_type=CameraCoverageType.UNKNOWN,
            is_active=True,
        )
        session.add_all([cam_a, cam_b, cam_c, cam_d])
        await session.flush()

        for c, cam in ((c_high_risk, cam_a), (c_mod_risk, cam_b), (c_clean, cam_c), (c_unverified, cam_d)):
            session.add(
                Reading(
                    centre_id=c.id,
                    camera_id=cam.id,
                    timestamp=datetime.now(UTC) - timedelta(hours=1),
                    raw_count=10,
                    stable_count=10,
                    equipment={},
                    frame_quality=0.90,
                )
            )
            session.add(
                AttendanceRecord(
                    centre_id=c.id,
                    date=today,
                    enrolled_count=20,
                    official_present_count=20,
                    source="seed",
                )
            )

        # Centre A: HIGH (OPEN) + HIGH (ASSIGNED, diff flag_type) = 100 - 60 = 40.0 HIGH_RISK
        session.add_all(
            [
                Flag(
                    centre_id=c_high_risk.id,
                    flag_type="GHOST_ATTENDANCE_MISMATCH",
                    severity=FlagSeverity.HIGH,
                    status=FlagStatus.OPEN,
                    description="High attendance mismatch",
                    date=today,
                ),
                Flag(
                    centre_id=c_high_risk.id,
                    flag_type="CAMERA_OFFLINE_TAMPER",
                    severity=FlagSeverity.HIGH,
                    status=FlagStatus.ASSIGNED,
                    description="Repeated tamper alert",
                    date=today - timedelta(days=1),
                ),
                Flag(
                    centre_id=c_clean.id,
                    flag_type="OLD_ISSUE",
                    severity=FlagSeverity.HIGH,
                    status=FlagStatus.RESOLVED,
                    description="Fixed issue",
                    date=today,
                    resolution_note="Resolved after audit.",
                    resolved_at=datetime.now(UTC),
                ),
                Flag(
                    centre_id=c_clean.id,
                    flag_type="FALSE_ALARM",
                    severity=FlagSeverity.MEDIUM,
                    status=FlagStatus.FALSE_POSITIVE,
                    description="Sunlight reflection",
                    date=today,
                    resolution_note="Verified lighting artifact.",
                    resolved_at=datetime.now(UTC),
                ),
            ]
        )

        # Centre B: upsert_active_flag created AND refreshed -> must stay single active flag (score 70.0)
        await upsert_active_flag(
            db=session,
            centre_id=c_mod_risk.id,
            flag_type=GHOST_ATTENDANCE_MISMATCH,
            severity=FlagSeverity.HIGH,
            description="Initial attendance mismatch",
            target_date=today,
            official_count=30,
            observed_count=10,
        )
        await upsert_active_flag(
            db=session,
            centre_id=c_mod_risk.id,
            flag_type=GHOST_ATTENDANCE_MISMATCH,
            severity=FlagSeverity.HIGH,
            description="Refreshed attendance mismatch",
            target_date=today,
            official_count=30,
            observed_count=12,
        )
        await session.commit()

        before_flags = int((await session.execute(select(func.count(Flag.id)))).scalar_one())
        before_logs = int((await session.execute(select(func.count(FlagAuditLog.id)))).scalar_one())

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Unauthenticated -> 401
        assert (await client.get("/api/v1/centres/compliance")).status_code == 401
        assert (await client.get(f"/api/v1/centres/{c_high_risk.id}/compliance")).status_code == 401

        # 2. Viewer/Inspector/Admin allowed (200)
        r_view = await client.get("/api/v1/centres/compliance?sort_order=asc", headers=isolated_env["viewer_headers"])
        assert r_view.status_code == 200
        assert (
            await client.get(f"/api/v1/centres/{c_high_risk.id}/compliance", headers=isolated_env["inspector_headers"])
        ).status_code == 200

        # 3. 404 on unknown centre & 400 on future as_of_date
        assert (
            await client.get(f"/api/v1/centres/{uuid.uuid4()}/compliance", headers=isolated_env["admin_headers"])
        ).status_code == 404
        future_str = (today + timedelta(days=2)).isoformat()
        assert (
            await client.get(
                f"/api/v1/centres/compliance?as_of_date={future_str}",
                headers=isolated_env["admin_headers"],
            )
        ).status_code == 400

        # 4. Verify asc ranking (HIGH_RISK -> MODERATE_RISK -> INSUFFICIENT_EVIDENCE -> LOW_RISK)
        body_asc = r_view.json()
        by_code = {item["centre_code"]: item for item in body_asc["items"]}
        assert by_code[c_high_risk.code]["compliance_score"] == 40.0
        assert by_code[c_high_risk.code]["risk_level"] == "HIGH_RISK"
        assert by_code[c_mod_risk.code]["compliance_score"] == 70.0
        assert by_code[c_mod_risk.code]["risk_level"] == "MODERATE_RISK"
        assert by_code[c_mod_risk.code]["active_flag_count"] == 1
        assert by_code[c_clean.code]["compliance_score"] == 100.0
        assert by_code[c_clean.code]["risk_level"] == "LOW_RISK"
        assert by_code[c_clean.code]["excluded_closed_flag_count"] == 2
        assert by_code[c_clean.code]["evidence_status"] == "VERIFIED_EVIDENCE_PRESENT"
        assert by_code[c_unverified.code]["compliance_score"] == 100.0
        assert by_code[c_unverified.code]["risk_level"] == "INSUFFICIENT_EVIDENCE"
        assert by_code[c_unverified.code]["evidence_status"] == "UNVERIFIED_COVERAGE"
        assert by_code[c_no_readings.code]["compliance_score"] == 100.0
        assert by_code[c_no_readings.code]["risk_level"] == "INSUFFICIENT_EVIDENCE"
        assert by_code[c_no_readings.code]["evidence_status"] == "NO_EVIDENCE"

        scores_asc = [item["compliance_score"] for item in body_asc["items"]]
        assert scores_asc == sorted(scores_asc)
        # Under asc, INSUFFICIENT_EVIDENCE centres appear before verified LOW_RISK
        risks_asc = [item["risk_level"] for item in body_asc["items"]]
        assert risks_asc.index("INSUFFICIENT_EVIDENCE") < risks_asc.index("LOW_RISK")

        # 5. All-centres sort_order=desc puts verified LOW_RISK strictly ahead of INSUFFICIENT_EVIDENCE
        r_desc_all = await client.get(
            "/api/v1/centres/compliance?sort_order=desc",
            headers=isolated_env["admin_headers"],
        )
        assert r_desc_all.status_code == 200
        desc_all_risks = [item["risk_level"] for item in r_desc_all.json()["items"]]
        assert desc_all_risks[0] == "LOW_RISK"
        assert desc_all_risks.index("LOW_RISK") < desc_all_risks.index("INSUFFICIENT_EVIDENCE")

        # State filter + sort_order=desc
        r_desc = await client.get(
            "/api/v1/centres/compliance?state=Haryana&sort_order=desc",
            headers=isolated_env["admin_headers"],
        )
        assert r_desc.status_code == 200
        desc_items = r_desc.json()["items"]
        assert all(item["state"] == "Haryana" for item in desc_items)
        assert [item["compliance_score"] for item in desc_items] == sorted(
            [item["compliance_score"] for item in desc_items], reverse=True
        )

        # 6. Consistency check: single-centre endpoint matches list item exactly
        r_single = await client.get(
            f"/api/v1/centres/{c_mod_risk.id}/compliance",
            headers=isolated_env["admin_headers"],
        )
        assert r_single.status_code == 200
        single_data = r_single.json()
        list_mod = by_code[c_mod_risk.code]
        for key in (
            "compliance_score",
            "risk_level",
            "evidence_status",
            "active_flag_count",
            "excluded_closed_flag_count",
            "total_penalty_applied",
            "severity_breakdown",
        ):
            assert single_data[key] == list_mod[key]

    # Confirm strictly read-only (no flag or audit_log mutations)
    async with session_factory() as session:
        after_flags = int((await session.execute(select(func.count(Flag.id)))).scalar_one())
        after_logs = int((await session.execute(select(func.count(FlagAuditLog.id)))).scalar_one())
        assert after_flags == before_flags
        assert after_logs == before_logs
