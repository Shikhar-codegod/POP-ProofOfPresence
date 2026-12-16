"""Reading ingestion service handling validation, future timestamp checks, and idempotent inserts."""

import logging
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.camera import Camera
from app.models.device_key import DeviceKey
from app.models.reading import Reading
from app.schemas.reading import ReadingCreate

logger = logging.getLogger("pop.services.readings")


async def validate_device_telemetry_target(
    db: AsyncSession,
    device_key: DeviceKey,
    centre_id: object,
    camera_id: object,
    timestamp: datetime,
) -> tuple[Camera, datetime]:
    """Validate device key scope, future timestamp skew, and camera/centre ownership."""
    if device_key.centre_id is not None and device_key.centre_id != centre_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": {
                    "code": "DEVICE_KEY_CENTRE_MISMATCH",
                    "message": "Authenticated device key is not authorized for this centre.",
                }
            },
        )

    if device_key.camera_id is not None and device_key.camera_id != camera_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": {
                    "code": "DEVICE_KEY_CAMERA_MISMATCH",
                    "message": "Authenticated device key is not authorized for this camera.",
                }
            },
        )

    ts_utc = timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp.astimezone(UTC)
    now_utc = datetime.now(UTC)
    max_tolerated_future = now_utc + timedelta(seconds=settings.MAX_FUTURE_TIMESTAMP_SKEW_SECONDS)
    if ts_utc > max_tolerated_future:
        logger.warning(
            f"Rejected telemetry with future timestamp: {ts_utc.isoformat()} > {max_tolerated_future.isoformat()}"
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "TIMESTAMP_FUTURE",
                    "message": (
                        f"Timestamp {ts_utc.isoformat()} is unreasonably far in the future. "
                        f"Maximum allowed clock skew is {settings.MAX_FUTURE_TIMESTAMP_SKEW_SECONDS}s."
                    ),
                }
            },
        )

    cam_res = await db.execute(select(Camera).where(Camera.id == camera_id))
    camera = cam_res.scalar_one_or_none()
    if not camera:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "CAMERA_NOT_FOUND", "message": f"Camera {camera_id} does not exist."}},
        )

    if camera.centre_id != centre_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "CAMERA_CENTRE_MISMATCH",
                    "message": f"Camera {camera_id} belongs to a different centre than specified.",
                }
            },
        )

    return camera, ts_utc


async def ingest_reading(
    db: AsyncSession,
    reading_in: ReadingCreate,
    device_key: DeviceKey,
) -> tuple[Reading, bool]:
    """Validate and ingest an edge reading with strict idempotency and skew checks."""
    camera, reading_ts = await validate_device_telemetry_target(
        db=db,
        device_key=device_key,
        centre_id=reading_in.centre_id,
        camera_id=reading_in.camera_id,
        timestamp=reading_in.timestamp,
    )

    # Check idempotency: unique constraint on (camera_id, timestamp)
    existing_query = select(Reading).where(
        Reading.camera_id == reading_in.camera_id,
        Reading.timestamp == reading_ts,
    )
    existing_res = await db.execute(existing_query)
    existing_reading = existing_res.scalar_one_or_none()

    if existing_reading:
        logger.info(
            f"Idempotent duplicate reading for camera {reading_in.camera_id} at {reading_ts.isoformat()}. "
            f"Returning existing record ID {existing_reading.id}."
        )
        return existing_reading, False

    # Insert fresh reading and track latest camera activity
    new_reading = Reading(
        centre_id=reading_in.centre_id,
        camera_id=reading_in.camera_id,
        timestamp=reading_ts,
        raw_count=reading_in.raw_count,
        stable_count=reading_in.stable_count,
        equipment=reading_in.equipment,
        frame_quality=reading_in.frame_quality,
    )
    db.add(new_reading)
    if camera.last_telemetry_at is None or reading_ts > camera.last_telemetry_at:
        camera.last_telemetry_at = reading_ts
    if camera.last_seen_at is None or reading_ts > camera.last_seen_at:
        camera.last_seen_at = reading_ts
    await db.flush()
    await db.refresh(new_reading)

    logger.info(
        f"Persisted reading {new_reading.id} for camera {new_reading.camera_id}: "
        f"raw={new_reading.raw_count}, stable={new_reading.stable_count}, quality={new_reading.frame_quality:.2f}"
    )

    return new_reading, True
