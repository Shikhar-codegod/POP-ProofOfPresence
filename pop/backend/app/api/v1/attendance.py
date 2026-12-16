"""Admin-only official attendance CSV import and audit history API routes."""

from fastapi import APIRouter, Depends, File, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import require_admin
from app.models.user import User
from app.schemas.attendance import AttendanceImportListPaginated, AttendanceImportResponse
from app.services.attendance_service import import_attendance_csv, list_attendance_imports

router = APIRouter(prefix="/attendance", tags=["Attendance Import"])


@router.post("/import", response_model=AttendanceImportResponse)
async def import_official_attendance(
    file: UploadFile = File(..., description="UTF-8 CSV containing official attendance records"),
    trigger_evaluation: bool = Query(
        True,
        description="Trigger Module 2.2 rule evaluation for all valid affected (centre, date) pairs",
    ),
    strict: bool = Query(
        False,
        description="If true, roll back all attendance changes on any row error while logging a FAILED import record",
    ),
    async_evaluation: bool = Query(
        False,
        description="If true with trigger_evaluation=true, enqueue Celery evaluation tasks instead of running inline",
    ),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AttendanceImportResponse:
    """Admin-only endpoint to upload official attendance records via CSV."""
    return await import_attendance_csv(
        db=db,
        file=file,
        actor=current_user,
        trigger_evaluation=trigger_evaluation,
        strict=strict,
        async_evaluation=async_evaluation,
    )


@router.get("/imports", response_model=AttendanceImportListPaginated)
async def get_attendance_import_history(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> AttendanceImportListPaginated:
    """Admin-only paginated audit history of official attendance CSV uploads."""
    return await list_attendance_imports(db=db, limit=limit, offset=offset)
