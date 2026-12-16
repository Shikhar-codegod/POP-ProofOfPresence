"""Read-only verification script inspecting existing Gurugram (HR-GGN-0104) telemetry in pop_db.

Executes inside an explicit PostgreSQL READ ONLY transaction and makes zero mutations.
"""

import asyncio
import uuid
from datetime import date

from sqlalchemy import select, text

from app.core.database import AsyncSessionLocal, async_engine
from app.models.attendance_record import AttendanceRecord
from app.models.camera import Camera
from app.services.aggregation_service import aggregate_centre_inferred_sessions_for_date

GURUGRAM_CENTRE_ID = uuid.UUID("a1000000-0000-4000-8000-000000000001")


async def inspect_gurugram_readonly() -> None:
    """Inspect existing Gurugram cameras, inferred sessions, and coverage state strictly read-only."""
    async with AsyncSessionLocal() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))

        cam_res = await session.execute(
            select(Camera).where(Camera.centre_id == GURUGRAM_CENTRE_ID).order_by(Camera.name.asc())
        )
        cameras = list(cam_res.scalars().all())

        print("=" * 88)
        print(" POP MODULE 2.1 READ-ONLY GURUGRAM (HR-GGN-0104) VERIFICATION")
        print("=" * 88)
        print(f"Active Cameras ({len(cameras)}):")
        for cam in cameras:
            print(
                f"  - {cam.name} ({cam.id}) | location='{cam.location_description}' "
                f"| coverage_type={cam.coverage_type.value} | coverage_zone={cam.coverage_zone}"
            )

        att_res = await session.execute(
            select(AttendanceRecord)
            .where(AttendanceRecord.centre_id == GURUGRAM_CENTRE_ID)
            .order_by(AttendanceRecord.date.desc())
            .limit(3)
        )
        attendance_days = list(att_res.scalars().all())
        target_dates = sorted({a.date for a in attendance_days} | {date(2026, 11, 20), date(2026, 11, 21)})

        for target_date in target_dates[-2:]:
            result = await aggregate_centre_inferred_sessions_for_date(
                db=session,
                centre_id=GURUGRAM_CENTRE_ID,
                target_date=target_date,
            )
            att = next((a for a in attendance_days if a.date == target_date), None)
            official_str = str(att.official_present_count) if att else "N/A"
            print("-" * 88)
            print(
                f"Date: {target_date} | Official Present: {official_str} | "
                f"Coverage Verified: {result.coverage_verified}"
            )
            print(f"Summary: {result.summary_reason}")
            for obs in result.inferred_sessions:
                cam_counts_str = ", ".join(f"{str(k)[:8]}={v}" for k, v in obs.camera_counts.items())
                print(
                    f"  * Session {obs.window_start.strftime('%H:%M:%S')}..{obs.window_end.strftime('%H:%M:%S')} UTC "
                    f"| status={obs.status.value} | observed={obs.observed_count} | readings={obs.reading_count} "
                    f"| per_cam=[{cam_counts_str}]"
                )
        print("=" * 88)

    await async_engine.dispose()


if __name__ == "__main__":
    asyncio.run(inspect_gurugram_readonly())
