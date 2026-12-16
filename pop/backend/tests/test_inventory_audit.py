"""Integration & unit tests for Substep 2.5C UNVERIFIED-safe inventory audit and explicit flags."""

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
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.attendance_record import AttendanceRecord
from app.models.base import Base
from app.models.camera import Camera, CameraCoverageType
from app.models.centre import Centre
from app.models.flag import Flag, FlagAuditLog, FlagSeverity, FlagStatus
from app.models.reading import Reading
from app.models.sanctioned_inventory import SanctionedInventory
from app.models.user import User, UserRole
from app.services.inventory_service import INVENTORY_POTENTIAL_MISMATCH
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
    """Initialize isolated `pop_test_db`, test users, and FastAPI DB override."""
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
            email="inv_admin@pop.gov.in",
            hashed_password=get_password_hash("AdminSecret123!"),
            role=UserRole.ADMIN,
            is_active=True,
        )
        inspector = User(
            email="inv_inspector@pop.gov.in",
            hashed_password=get_password_hash("InspectorSecret123!"),
            role=UserRole.INSPECTOR,
            is_active=True,
        )
        viewer = User(
            email="inv_viewer@pop.gov.in",
            hashed_password=get_password_hash("ViewerSecret123!"),
            role=UserRole.VIEWER,
            is_active=True,
        )
        session.add_all([admin, inspector, viewer])
        await session.commit()

    def _hdr(user: User) -> dict[str, str]:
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
            "admin_headers": _hdr(admin),
            "inspector_headers": _hdr(inspector),
            "viewer_headers": _hdr(viewer),
        }
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()


def _v2_obs(
    counts: dict[str, tuple[int, float | None, str]],
) -> dict:
    """Helper building structured v2.0 equipment dict from `{raw_class: (count, conf, status)}`."""
    coco_ids = {"chair": 56, "tv": 62, "laptop": 63}
    observations = {}
    for cls_name, (cnt, conf, det_status) in counts.items():
        observations[cls_name] = {
            "coco_class_id": coco_ids.get(cls_name, 0),
            "count": cnt,
            "raw_count": cnt if det_status == "DETECTED_CONFIDENT" else 0,
            "mean_confidence": conf,
            "min_confidence": conf,
            "low_confidence_count": cnt if det_status == "LOW_CONFIDENCE" else 0,
            "detection_status": det_status,
        }
    return {
        "schema_version": "2.0",
        "model_name": "yolo11n.pt",
        "model_version": "coco-80-v1",
        "confidence_threshold": 0.45,
        "low_confidence_floor": 0.25,
        "duplicates_suppressed": 0,
        "observations": observations,
    }


async def _create_centre_with_cameras_and_inventory(
    session_factory: async_sessionmaker[AsyncSession],
    code_prefix: str,
    camera_specs: list[tuple[str, CameraCoverageType, str | None]],
    inventory_specs: list[tuple[str, int]],
) -> tuple[Centre, list[Camera]]:
    async with session_factory() as sess:
        centre = Centre(
            name=f"Inv Centre {code_prefix}",
            code=f"{code_prefix}-{uuid.uuid4().hex[:6]}",
            state="Haryana",
            district="Gurugram",
        )
        sess.add(centre)
        await sess.flush()

        cams = []
        for cam_name, ctype, czone in camera_specs:
            cam = Camera(centre_id=centre.id, name=cam_name, coverage_type=ctype, coverage_zone=czone)
            sess.add(cam)
            cams.append(cam)

        for item_type, qty in inventory_specs:
            sess.add(SanctionedInventory(centre_id=centre.id, item_type=item_type, sanctioned_quantity=qty))

        await sess.commit()
        return centre, cams


@pytest.mark.asyncio
async def test_verified_comparison_median_and_no_auto_mapping_to_desktop_computer(isolated_env: dict):
    """Multi-camera SEPARATE median aggregation verifies 'chair'/'tv'/'laptop' while keeping 'desktop_computer' UNVERIFIED."""
    sf = isolated_env["session_factory"]
    centre, cams = await _create_centre_with_cameras_and_inventory(
        sf,
        "VERIF",
        [
            ("Room 101", CameraCoverageType.SEPARATE, "room_101"),
            ("Room 204", CameraCoverageType.SEPARATE, "room_204"),
        ],
        [
            ("chair", 20),
            ("tv", 10),
            ("laptop", 5),
            ("desktop_computer", 15),   # Must NOT auto-map tv + laptop -> desktop_computer!
            ("welding_booth", 6),       # Unsupported vocational gear -> UNVERIFIED
        ],
    )

    now = datetime.now(UTC)
    async with sf() as sess:
        # Room 101 medians: chair=[10, 12, 10]->10, tv=[6, 6, 6]->6, laptop=[3, 3, 3]->3
        for offset, ch_cnt in [(30, 10), (20, 12), (10, 10)]:
            sess.add(
                Reading(
                    centre_id=centre.id,
                    camera_id=cams[0].id,
                    timestamp=now - timedelta(minutes=offset),
                    raw_count=10,
                    stable_count=10,
                    frame_quality=0.85,
                    equipment=_v2_obs(
                        {
                            "chair": (ch_cnt, 0.78, "DETECTED_CONFIDENT"),
                            "tv": (6, 0.82, "DETECTED_CONFIDENT"),
                            "laptop": (3, 0.75, "DETECTED_CONFIDENT"),
                        }
                    ),
                )
            )
        # Room 204 medians: chair=8, tv=4, laptop=2 -> Centre totals: chair=18 (90%), tv=10 (100%), laptop=5 (100%)
        sess.add(
            Reading(
                centre_id=centre.id,
                camera_id=cams[1].id,
                timestamp=now - timedelta(minutes=15),
                raw_count=8,
                stable_count=8,
                frame_quality=0.88,
                equipment=_v2_obs(
                    {
                        "chair": (8, 0.80, "DETECTED_CONFIDENT"),
                        "tv": (4, 0.84, "DETECTED_CONFIDENT"),
                        "laptop": (2, 0.76, "DETECTED_CONFIDENT"),
                    }
                ),
            )
        )
        await sess.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(
            f"/api/v1/centres/{centre.id}/inventory-audit",
            headers=isolated_env["viewer_headers"],
        )
        assert res.status_code == 200
        body = res.json()
        assert body["coverage_verified"] is True
        assert body["representative_method"] == "median"
        assert "advisory" in body["disclaimer"].lower()
        # Mixed VERIFIED + UNVERIFIED -> overall UNVERIFIED (no shortage mismatch)
        assert body["overall_status"] == "UNVERIFIED"

        by_item = {it["item_type"]: it for it in body["items"]}
        assert by_item["chair"]["status"] == "VERIFIED"
        assert by_item["chair"]["detected_active_quantity"] == 18
        assert by_item["chair"]["compliance_ratio"] == 0.9

        assert by_item["tv"]["status"] == "VERIFIED"
        assert by_item["tv"]["detected_active_quantity"] == 10

        assert by_item["laptop"]["status"] == "VERIFIED"
        assert by_item["laptop"]["detected_active_quantity"] == 5

        assert by_item["desktop_computer"]["status"] == "UNVERIFIED"
        assert by_item["desktop_computer"]["detected_active_quantity"] is None
        assert by_item["welding_booth"]["status"] == "UNVERIFIED"

        # Evaluate must create ZERO flags because all supported items are >= 0.85
        ev_res = await client.post(
            f"/api/v1/centres/{centre.id}/inventory-audit/evaluate",
            headers=isolated_env["inspector_headers"],
        )
        assert ev_res.status_code == 200
        assert ev_res.json()["eligible_mismatch_count"] == 0
        assert ev_res.json()["flag_created"] is False


@pytest.mark.asyncio
async def test_safeguards_produce_unverified_or_incomplete_and_never_trigger_flags(isolated_env: dict):
    """Verify UNKNOWN coverage, OVERLAPPING max(), missing/stale readings, legacy, poor quality, low conf, and NONE_DETECTED."""
    sf = isolated_env["session_factory"]
    now = datetime.now(UTC)

    # 1. UNKNOWN camera coverage -> UNVERIFIED
    c_unk, cams_unk = await _create_centre_with_cameras_and_inventory(
        sf, "S_UNK", [("Cam", CameraCoverageType.UNKNOWN, None)], [("tv", 20)]
    )
    # 2. OVERLAPPING cameras -> max() estimate is NOT proven unique -> UNVERIFIED
    c_ovl, cams_ovl = await _create_centre_with_cameras_and_inventory(
        sf,
        "S_OVL",
        [
            ("Front", CameraCoverageType.OVERLAPPING, "hall_1"),
            ("Rear", CameraCoverageType.OVERLAPPING, "hall_1"),
        ],
        [("tv", 20)],
    )
    # 3. Missing / stale (>24h) camera reading in 2-camera SEPARATE centre -> INCOMPLETE
    c_inc, cams_inc = await _create_centre_with_cameras_and_inventory(
        sf,
        "S_INC",
        [
            ("Lab 1", CameraCoverageType.SEPARATE, "lab_1"),
            ("Lab 2", CameraCoverageType.SEPARATE, "lab_2"),
        ],
        [("tv", 20)],
    )
    # 4. Legacy flat readings without confidence -> UNVERIFIED
    c_leg, cams_leg = await _create_centre_with_cameras_and_inventory(
        sf, "S_LEG", [("Lab", CameraCoverageType.SEPARATE, "lab")], [("chair", 20)]
    )
    # 5. Poor frame quality (<0.45) -> UNVERIFIED
    c_qual, cams_qual = await _create_centre_with_cameras_and_inventory(
        sf, "S_QUAL", [("Lab", CameraCoverageType.SEPARATE, "lab")], [("chair", 20)]
    )
    # 6. Low confidence (<0.45 / LOW_CONFIDENCE) -> UNVERIFIED
    c_conf, cams_conf = await _create_centre_with_cameras_and_inventory(
        sf, "S_CONF", [("Lab", CameraCoverageType.SEPARATE, "lab")], [("laptop", 20)]
    )
    # 7. NONE_DETECTED -> never treated as proof of absence -> UNVERIFIED
    c_none, cams_none = await _create_centre_with_cameras_and_inventory(
        sf, "S_NONE", [("Lab", CameraCoverageType.SEPARATE, "lab")], [("tv", 20)]
    )

    async with sf() as sess:
        # Low observed counts (5 vs 20) in UNKNOWN and OVERLAPPING setups
        sess.add(Reading(centre_id=c_unk.id, camera_id=cams_unk[0].id, timestamp=now - timedelta(minutes=5), raw_count=5, stable_count=5, frame_quality=0.90, equipment=_v2_obs({"tv": (5, 0.85, "DETECTED_CONFIDENT")})))
        sess.add(Reading(centre_id=c_ovl.id, camera_id=cams_ovl[0].id, timestamp=now - timedelta(minutes=5), raw_count=5, stable_count=5, frame_quality=0.90, equipment=_v2_obs({"tv": (5, 0.85, "DETECTED_CONFIDENT")})))
        sess.add(Reading(centre_id=c_ovl.id, camera_id=cams_ovl[1].id, timestamp=now - timedelta(minutes=5), raw_count=6, stable_count=6, frame_quality=0.90, equipment=_v2_obs({"tv": (6, 0.85, "DETECTED_CONFIDENT")})))

        # INCOMPLETE: Lab 1 fresh, Lab 2 stale (30h ago > 24h)
        sess.add(Reading(centre_id=c_inc.id, camera_id=cams_inc[0].id, timestamp=now - timedelta(minutes=5), raw_count=5, stable_count=5, frame_quality=0.90, equipment=_v2_obs({"tv": (5, 0.85, "DETECTED_CONFIDENT")})))
        sess.add(Reading(centre_id=c_inc.id, camera_id=cams_inc[1].id, timestamp=now - timedelta(hours=30), raw_count=5, stable_count=5, frame_quality=0.90, equipment=_v2_obs({"tv": (5, 0.85, "DETECTED_CONFIDENT")})))

        # Legacy flat reading
        sess.add(Reading(centre_id=c_leg.id, camera_id=cams_leg[0].id, timestamp=now - timedelta(minutes=5), raw_count=5, stable_count=5, frame_quality=0.90, equipment={"chair": 5}))

        # Poor frame_quality (0.30 < 0.45)
        sess.add(Reading(centre_id=c_qual.id, camera_id=cams_qual[0].id, timestamp=now - timedelta(minutes=5), raw_count=5, stable_count=5, frame_quality=0.30, equipment=_v2_obs({"chair": (5, 0.85, "DETECTED_CONFIDENT")})))

        # Low confidence (0.35 < 0.45)
        sess.add(Reading(centre_id=c_conf.id, camera_id=cams_conf[0].id, timestamp=now - timedelta(minutes=5), raw_count=5, stable_count=5, frame_quality=0.90, equipment=_v2_obs({"laptop": (2, 0.35, "LOW_CONFIDENCE")})))

        # NONE_DETECTED
        sess.add(Reading(centre_id=c_none.id, camera_id=cams_none[0].id, timestamp=now - timedelta(minutes=5), raw_count=5, stable_count=5, frame_quality=0.90, equipment=_v2_obs({"tv": (0, None, "NONE_DETECTED")})))
        await sess.commit()

    expected_statuses = [
        (c_unk.id, "UNVERIFIED"),
        (c_ovl.id, "UNVERIFIED"),
        (c_inc.id, "INCOMPLETE"),
        (c_leg.id, "UNVERIFIED"),
        (c_qual.id, "UNVERIFIED"),
        (c_conf.id, "UNVERIFIED"),
        (c_none.id, "UNVERIFIED"),
    ]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for cid, exp_status in expected_statuses:
            r_get = await client.get(f"/api/v1/centres/{cid}/inventory-audit", headers=isolated_env["viewer_headers"])
            assert r_get.status_code == 200
            assert r_get.json()["items"][0]["status"] == exp_status
            assert r_get.json()["items"][0]["detected_active_quantity"] is None

            r_ev = await client.post(f"/api/v1/centres/{cid}/inventory-audit/evaluate", headers=isolated_env["admin_headers"])
            assert r_ev.status_code == 200
            assert r_ev.json()["eligible_mismatch_count"] == 0
            assert r_ev.json()["flag_created"] is False


@pytest.mark.asyncio
async def test_potential_mismatch_read_only_get_explicit_flag_dedup_and_lifecycle(isolated_env: dict):
    """GET audit stays read-only; explicit /evaluate creates deduplicated MEDIUM flag; attendance flags preserved."""
    sf = isolated_env["session_factory"]
    centre, cams = await _create_centre_with_cameras_and_inventory(
        sf,
        "MISM",
        [("Main Lab", CameraCoverageType.SEPARATE, "main_lab")],
        [
            ("tv", 20),             # Observed 12 -> 0.60 < 0.85 -> POTENTIAL_MISMATCH
            ("chair", 20),          # Observed 10 -> 0.50 < 0.85 -> POTENTIAL_MISMATCH
            ("laptop", 10),         # Observed 9  -> 0.90 >= 0.85 -> VERIFIED (excluded from mismatch totals!)
            ("welding_booth", 5),   # Unsupported -> UNVERIFIED (excluded from mismatch totals!)
        ],
    )

    now = datetime.now(UTC)
    target_date = now.date()
    async with sf() as sess:
        # Also seed attendance mismatch on this centre to verify both flag types coexist independently!
        sess.add(
            AttendanceRecord(
                centre_id=centre.id,
                date=target_date,
                enrolled_count=30,
                official_present_count=30,
                source="portal",
            )
        )
        for hour_off, stable_people in [(4, 5), (3, 6), (2, 7), (1, 6)]:
            sess.add(
                Reading(
                    centre_id=centre.id,
                    camera_id=cams[0].id,
                    timestamp=now - timedelta(hours=hour_off),
                    raw_count=stable_people,
                    stable_count=stable_people,
                    frame_quality=0.89,
                    equipment=_v2_obs(
                        {
                            "tv": (12, 0.83, "DETECTED_CONFIDENT"),
                            "chair": (10, 0.77, "DETECTED_CONFIDENT"),
                            "laptop": (9, 0.80, "DETECTED_CONFIDENT"),
                        }
                    ),
                )
            )
        await sess.commit()

        # Run existing Module 2.2 attendance rule engine -> creates HIGH GHOST_ATTENDANCE_MISMATCH
        att_ev = await evaluate_centre_attendance_for_date(sess, centre.id, target_date)
        await sess.commit()
        assert att_ev.created is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Auth & 404 & future-date validation
        assert (await client.get(f"/api/v1/centres/{centre.id}/inventory-audit")).status_code == 401
        assert (await client.get("/api/v1/centres/00000000-0000-0000-0000-000000000000/inventory-audit", headers=isolated_env["viewer_headers"])).status_code == 404
        fut_date = (target_date + timedelta(days=2)).isoformat()
        assert (await client.get(f"/api/v1/centres/{centre.id}/inventory-audit?audit_date={fut_date}", headers=isolated_env["viewer_headers"])).status_code == 400

        # 2. Viewer RBAC: can GET audit (200), forbidden from POST /evaluate (403)
        r_get1 = await client.get(f"/api/v1/centres/{centre.id}/inventory-audit", headers=isolated_env["viewer_headers"])
        assert r_get1.status_code == 200
        assert r_get1.json()["overall_status"] == "POTENTIAL_MISMATCH"
        assert (await client.post(f"/api/v1/centres/{centre.id}/inventory-audit/evaluate", headers=isolated_env["viewer_headers"])).status_code == 403

        # Verify GET was strictly read-only: NO inventory flag exists yet!
        async with sf() as sess:
            inv_flags_before = list(
                (
                    await sess.execute(
                        select(Flag).where(Flag.centre_id == centre.id, Flag.flag_type == INVENTORY_POTENTIAL_MISMATCH)
                    )
                ).scalars().all()
            )
            assert len(inv_flags_before) == 0

        # 3. Explicit /evaluate creates 1 consolidated MEDIUM flag (official=20+20=40, observed=12+10=22)
        r_ev1 = await client.post(
            f"/api/v1/centres/{centre.id}/inventory-audit/evaluate?audit_date={target_date.isoformat()}",
            headers=isolated_env["inspector_headers"],
        )
        assert r_ev1.status_code == 200
        ev1 = r_ev1.json()
        assert ev1["eligible_mismatch_count"] == 2
        assert ev1["flag_created"] is True
        assert ev1["flag_refreshed"] is False
        flag_data = ev1["flag"]
        assert flag_data["flag_type"] == INVENTORY_POTENTIAL_MISMATCH
        assert flag_data["severity"] == FlagSeverity.MEDIUM.value
        assert flag_data["status"] == FlagStatus.OPEN.value
        assert flag_data["official_count"] == 40
        assert flag_data["observed_count"] == 22
        assert "tv" in flag_data["description"] and "chair" in flag_data["description"]

        # 4. Repeated /evaluate refreshes active flag without creating duplicate
        r_ev2 = await client.post(
            f"/api/v1/centres/{centre.id}/inventory-audit/evaluate",
            headers=isolated_env["admin_headers"],
        )
        assert r_ev2.status_code == 200
        ev2 = r_ev2.json()
        assert ev2["flag_created"] is False
        assert ev2["flag_refreshed"] is True
        assert ev2["flag"]["id"] == flag_data["id"]

        # 5. Lifecycle APIs (Module 2.3) work cleanly on inventory flag while attendance flag stays OPEN
        r_fp = await client.post(
            f"/api/v1/flags/{flag_data['id']}/false-positive",
            json={"note": "Remaining monitors and chairs stored in adjacent blind-spot store room"},
            headers=isolated_env["inspector_headers"],
        )
        assert r_fp.status_code == 200
        assert r_fp.json()["status"] == "FALSE_POSITIVE"
        assert [a["action"] for a in r_fp.json()["audit_logs"]] == [
            "CREATED_BY_RULE_ENGINE",
            "REFRESHED_BY_RULE_ENGINE",
            "FALSE_POSITIVE",
        ]

        # Existing attendance HIGH flag unaffected
        c_flags = (await client.get(f"/api/v1/centres/{centre.id}/flags", headers=isolated_env["viewer_headers"])).json()["flags"]
        by_type = {f["flag_type"]: f for f in c_flags}
        assert by_type[GHOST_ATTENDANCE_MISMATCH]["status"] == "OPEN"
        assert by_type[GHOST_ATTENDANCE_MISMATCH]["severity"] == "HIGH"
        assert by_type[INVENTORY_POTENTIAL_MISMATCH]["status"] == "FALSE_POSITIVE"

    # Double-check audit logs in pop_test_db
    async with sf() as sess:
        logs = list(
            (await sess.execute(select(FlagAuditLog).where(FlagAuditLog.flag_id == uuid.UUID(flag_data["id"])))).scalars().all()
        )
        assert len(logs) == 3
