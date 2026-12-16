"""Camera health telemetry ingestion and camera-level status API routes (Module 2.9)."""

import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import require_any_authenticated, validate_device_key
from app.models.device_key import DeviceKey
from app.models.user import User
from app.schemas.camera_health import (
    CameraHealthCreate,
    CameraHealthObservationResponse,
    SingleCameraHealthResponse,
)
from app.services.camera_health_service import get_single_camera_health, ingest_camera_health

router = APIRouter(tags=["Camera Health"])


@router.post("/camera-health", response_model=CameraHealthObservationResponse)
async def post_camera_health(
    health_in: CameraHealthCreate,
    response: Response,
    device_key: DeviceKey = Depends(validate_device_key),
    db: AsyncSession = Depends(get_db),
) -> CameraHealthObservationResponse:
    """Ingest edge camera-health and anti-tamper telemetry.

    - Authenticated via `X-Device-Key` header with centre and camera ownership checks.
    - Idempotent on `(camera_id, timestamp)` (201 Created vs 200 OK).
    """
    obs_record, is_new = await ingest_camera_health(db=db, health_in=health_in, device_key=device_key)
    response.status_code = status.HTTP_201_CREATED if is_new else status.HTTP_200_OK
    return CameraHealthObservationResponse.model_validate(obs_record)


@router.get("/cameras/{camera_id}/health", response_model=SingleCameraHealthResponse)
async def get_camera_health_status(
    camera_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=200),
    _: User = Depends(require_any_authenticated),
    db: AsyncSession = Depends(get_db),
) -> SingleCameraHealthResponse:
    """Retrieve strictly read-only camera health status and observation history for one camera."""
    return await get_single_camera_health(db=db, camera_id=camera_id, limit=limit)
