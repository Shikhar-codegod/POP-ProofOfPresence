"""Admin CSV import service for official attendance records with separate audit & evaluation transactions."""

import csv
import io
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.models.attendance_import import AttendanceImport
from app.models.attendance_record import AttendanceRecord
from app.models.centre import Centre
from app.models.user import User
from app.schemas.attendance import (
    AttendanceEvaluationError,
    AttendanceImportHistoryItem,
    AttendanceImportListPaginated,
    AttendanceImportResponse,
    AttendanceImportRowError,
)
from app.services.rule_engine import evaluate_centre_attendance

logger = logging.getLogger("pop.services.attendance")

REQUIRED_CSV_COLUMNS: frozenset[str] = frozenset(
    {"centre_code", "date", "enrolled_count", "official_present_count"}
)


@dataclass(frozen=True)
class _ParsedAttendanceRow:
    """Validated CSV attendance row ready for database upsert."""

    row_number: int
    centre_id: uuid.UUID
    centre_code: str
    parsed_date: date
    enrolled_count: int
    official_present_count: int
    source: str


def _parse_strict_non_negative_int(raw_val: str | None, field_name: str) -> int:
    """Parse strict integer >= 0 (rejecting blanks, decimals, and negatives)."""
    if raw_val is None or not raw_val.strip():
        raise ValueError(f"'{field_name}' is required.")
    cleaned = raw_val.strip()
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    if not cleaned.isdigit():
        raise ValueError(f"'{field_name}' must be a non-negative integer, got '{raw_val.strip()}'.")
    return int(cleaned)


async def _persist_failed_strict_audit(
    db: AsyncSession,
    uploaded_by_id: uuid.UUID,
    filename: str,
    total_rows: int,
    errors: list[AttendanceImportRowError],
) -> uuid.UUID:
    """Persist a FAILED attendance_imports audit row in an independent transaction on the same engine."""
    bind = db.bind
    if bind is None:
        raise RuntimeError("Database session has no active engine bind for audit persistence.")
    engine_bind: AsyncEngine = bind.engine if isinstance(bind, AsyncConnection) else bind
    audit_session_factory = async_sessionmaker(
        bind=engine_bind,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with audit_session_factory() as audit_sess:
        record = AttendanceImport(
            uploaded_by_id=uploaded_by_id,
            filename=filename[:255],
            status="FAILED",
            evaluation_status="NOT_RUN",
            total_rows=total_rows,
            inserted_count=0,
            updated_count=0,
            unchanged_count=0,
            failed_count=len(errors),
            flags_created=0,
            flags_refreshed=0,
            error_summary=[e.model_dump() for e in errors],
            evaluation_errors=[],
        )
        audit_sess.add(record)
        await audit_sess.commit()
        await audit_sess.refresh(record)
        return record.id


def _validate_upload_metadata(file: UploadFile) -> str:
    """Validate uploaded CSV filename before reading payload."""
    filename = (file.filename or "").strip()
    if not filename or not filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "INVALID_CSV_FILE",
                    "message": "Uploaded file must have a '.csv' extension.",
                }
            },
        )
    return filename


def _decode_csv_text(raw_bytes: bytes) -> str:
    """Validate file size, non-emptiness, and UTF-8 encoding."""
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": {"code": "INVALID_CSV_FILE", "message": "Uploaded CSV file is empty."}},
        )
    if len(raw_bytes) > settings.MAX_ATTENDANCE_CSV_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "INVALID_CSV_FILE",
                    "message": f"CSV file exceeds maximum size of {settings.MAX_ATTENDANCE_CSV_BYTES} bytes.",
                }
            },
        )
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "INVALID_CSV_FILE",
                    "message": "CSV file must be valid UTF-8 encoded text.",
                }
            },
        ) from err


async def import_attendance_csv(
    db: AsyncSession,
    file: UploadFile,
    actor: User,
    trigger_evaluation: bool = True,
    strict: bool = False,
    async_evaluation: bool = False,
) -> AttendanceImportResponse:
    """Parse, validate, and upsert official attendance CSV records, then evaluate rules cleanly.

    Transaction 1 persists valid AttendanceRecord upserts + initial AttendanceImport audit row.
    Transaction 2 evaluates each affected (centre_id, date) inside isolated savepoints so
    evaluation failures never roll back valid attendance records and always persist diagnostics.
    """
    filename = _validate_upload_metadata(file)
    actor_id = actor.id
    raw_bytes = await file.read()
    csv_text = _decode_csv_text(raw_bytes)

    reader = csv.DictReader(io.StringIO(csv_text, newline=""))
    if not reader.fieldnames:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": {"code": "INVALID_CSV_FILE", "message": "CSV file is missing a header row."}},
        )

    header_map: dict[str, str] = {}
    for raw_header in reader.fieldnames:
        if raw_header is None:
            continue
        norm = raw_header.strip().lower()
        if norm in header_map:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "INVALID_CSV_FILE",
                        "message": f"Duplicate CSV header column detected: '{norm}'.",
                    }
                },
            )
        header_map[norm] = raw_header

    missing_cols = sorted(REQUIRED_CSV_COLUMNS - set(header_map.keys()))
    if missing_cols:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "MISSING_CSV_COLUMNS",
                    "message": f"CSV is missing mandatory columns: {missing_cols}.",
                    "details": {"missing_columns": missing_cols},
                }
            },
        )

    raw_rows = list(reader)
    if not raw_rows:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": {"code": "INVALID_CSV_FILE", "message": "CSV file contains no data rows."}},
        )

    # Preload referenced centres in one query
    code_col = header_map["centre_code"]
    referenced_codes = {
        (row.get(code_col) or "").strip().lower()
        for row in raw_rows
        if row.get(code_col) and (row.get(code_col) or "").strip()
    }
    centres_by_lower_code: dict[str, Centre] = {}
    if referenced_codes:
        centre_res = await db.execute(
            select(Centre).where(func.lower(Centre.code).in_(referenced_codes))
        )
        for centre in centre_res.scalars().all():
            centres_by_lower_code[centre.code.lower()] = centre

    today_utc = datetime.now(UTC).date()
    valid_rows: list[_ParsedAttendanceRow] = []
    row_errors: list[AttendanceImportRowError] = []
    seen_keys: set[tuple[uuid.UUID, date]] = set()

    date_col = header_map["date"]
    enrolled_col = header_map["enrolled_count"]
    present_col = header_map["official_present_count"]
    source_col = header_map.get("source")

    for idx, raw_row in enumerate(raw_rows, start=2):
        raw_code = (raw_row.get(code_col) or "").strip() if raw_row.get(code_col) is not None else ""
        raw_date = (raw_row.get(date_col) or "").strip() if raw_row.get(date_col) is not None else ""

        if None in raw_row:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=raw_code or None,
                    date=raw_date or None,
                    error_code="MALFORMED_ROW",
                    message="Row has extra unmapped columns (trailing commas).",
                )
            )
            continue

        if not raw_code:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=None,
                    date=raw_date or None,
                    error_code="MISSING_CENTRE_CODE",
                    message="'centre_code' cannot be empty.",
                )
            )
            continue

        centre = centres_by_lower_code.get(raw_code.lower())
        if not centre:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=raw_code,
                    date=raw_date or None,
                    error_code="UNKNOWN_CENTRE_CODE",
                    message=f"Centre with code '{raw_code}' does not exist.",
                )
            )
            continue

        try:
            if not raw_date:
                raise ValueError("'date' is required.")
            parsed_date = date.fromisoformat(raw_date)
        except ValueError:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=centre.code,
                    date=raw_date or None,
                    error_code="INVALID_DATE",
                    message=f"Invalid ISO date '{raw_date}'. Expected YYYY-MM-DD.",
                )
            )
            continue

        if parsed_date > today_utc:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=centre.code,
                    date=raw_date,
                    error_code="FUTURE_DATE",
                    message=f"Attendance date '{raw_date}' cannot be in the future (today UTC: {today_utc.isoformat()}).",
                )
            )
            continue

        dedup_key = (centre.id, parsed_date)
        if dedup_key in seen_keys:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=centre.code,
                    date=raw_date,
                    error_code="DUPLICATE_IN_FILE",
                    message=f"Duplicate entry for centre '{centre.code}' on '{raw_date}' within the same CSV.",
                )
            )
            continue

        try:
            enrolled_count = _parse_strict_non_negative_int(raw_row.get(enrolled_col), "enrolled_count")
        except ValueError as err:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=centre.code,
                    date=raw_date,
                    error_code="INVALID_ENROLLED_COUNT",
                    message=str(err),
                )
            )
            continue

        try:
            present_count = _parse_strict_non_negative_int(
                raw_row.get(present_col), "official_present_count"
            )
        except ValueError as err:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=centre.code,
                    date=raw_date,
                    error_code="INVALID_PRESENT_COUNT",
                    message=str(err),
                )
            )
            continue

        if present_count > enrolled_count:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=centre.code,
                    date=raw_date,
                    error_code="PRESENT_EXCEEDS_ENROLLED",
                    message=f"official_present_count ({present_count}) cannot exceed enrolled_count ({enrolled_count}).",
                )
            )
            continue

        raw_source = raw_row.get(source_col) if source_col else None
        source_val = raw_source.strip() if raw_source and raw_source.strip() else "csv_import"
        if len(source_val) > 64:
            row_errors.append(
                AttendanceImportRowError(
                    row_number=idx,
                    centre_code=centre.code,
                    date=raw_date,
                    error_code="SOURCE_TOO_LONG",
                    message="'source' must be at most 64 characters.",
                )
            )
            continue

        seen_keys.add(dedup_key)
        valid_rows.append(
            _ParsedAttendanceRow(
                row_number=idx,
                centre_id=centre.id,
                centre_code=centre.code,
                parsed_date=parsed_date,
                enrolled_count=enrolled_count,
                official_present_count=present_count,
                source=source_val,
            )
        )

    total_rows = len(raw_rows)

    # Strict mode: roll back attendance work and persist FAILED audit record independently
    if strict and row_errors:
        await db.rollback()
        audit_id = await _persist_failed_strict_audit(
            db=db,
            uploaded_by_id=actor_id,
            filename=filename,
            total_rows=total_rows,
            errors=row_errors,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "CSV_VALIDATION_FAILED",
                    "message": f"Strict CSV import rejected due to {len(row_errors)} validation error(s). All attendance changes rolled back.",
                    "details": {
                        "import_id": str(audit_id),
                        "errors": [e.model_dump() for e in row_errors],
                    },
                }
            },
        )

    # -----------------------------------------------------------------------
    # Transaction 1: Persist valid AttendanceRecord upserts + initial Audit row
    # -----------------------------------------------------------------------
    inserted_count = 0
    updated_count = 0
    unchanged_count = 0
    affected_targets: set[tuple[uuid.UUID, date]] = set()

    if valid_rows:
        target_centres = {r.centre_id for r in valid_rows}
        target_dates = {r.parsed_date for r in valid_rows}
        existing_res = await db.execute(
            select(AttendanceRecord).where(
                AttendanceRecord.centre_id.in_(target_centres),
                AttendanceRecord.date.in_(target_dates),
            )
        )
        existing_map = {(rec.centre_id, rec.date): rec for rec in existing_res.scalars().all()}

        for row in valid_rows:
            key = (row.centre_id, row.parsed_date)
            existing_rec = existing_map.get(key)
            if existing_rec is None:
                db.add(
                    AttendanceRecord(
                        centre_id=row.centre_id,
                        date=row.parsed_date,
                        enrolled_count=row.enrolled_count,
                        official_present_count=row.official_present_count,
                        source=row.source,
                    )
                )
                inserted_count += 1
            elif (
                existing_rec.enrolled_count == row.enrolled_count
                and existing_rec.official_present_count == row.official_present_count
                and existing_rec.source == row.source
            ):
                unchanged_count += 1
            else:
                existing_rec.enrolled_count = row.enrolled_count
                existing_rec.official_present_count = row.official_present_count
                existing_rec.source = row.source
                updated_count += 1

            # Include inserted, updated, AND unchanged valid pairs for evaluation retries
            affected_targets.add(key)

    failed_count = len(row_errors)
    if failed_count == 0 and valid_rows:
        import_status = "SUCCESS"
    elif valid_rows and failed_count > 0:
        import_status = "PARTIAL_SUCCESS"
    else:
        import_status = "FAILED"

    should_evaluate = trigger_evaluation and bool(affected_targets)
    initial_eval_status = "PENDING" if should_evaluate else "SKIPPED"

    import_record = AttendanceImport(
        uploaded_by_id=actor_id,
        filename=filename[:255],
        status=import_status,
        evaluation_status=initial_eval_status,
        total_rows=total_rows,
        inserted_count=inserted_count,
        updated_count=updated_count,
        unchanged_count=unchanged_count,
        failed_count=failed_count,
        flags_created=0,
        flags_refreshed=0,
        error_summary=[e.model_dump() for e in row_errors],
        evaluation_errors=[],
    )
    db.add(import_record)
    await db.flush()
    await db.refresh(import_record)
    import_id = import_record.id

    # Commit Transaction 1 BEFORE running rule evaluation so valid attendance is never lost
    await db.commit()

    # -----------------------------------------------------------------------
    # Transaction 2: Isolated per-target savepoint rule evaluation
    # -----------------------------------------------------------------------
    flags_created = 0
    flags_refreshed = 0
    eval_errors: list[AttendanceEvaluationError] = []
    evaluation_task_ids: list[str] = []
    eval_successes = 0
    final_eval_status = initial_eval_status

    if should_evaluate and async_evaluation:
        from workers.tasks import evaluate_attendance_task

        sorted_targets = sorted(affected_targets, key=lambda pair: (str(pair[0]), pair[1]))
        for centre_id, target_date in sorted_targets:
            try:
                task_res = evaluate_attendance_task.delay(
                    str(centre_id),
                    as_of_date=target_date.isoformat(),
                )
                evaluation_task_ids.append(str(task_res.id))
                eval_successes += 1
            except Exception as exc:
                logger.exception(
                    f"Failed to enqueue attendance evaluation task for centre={centre_id} date={target_date}: {exc}"
                )
                eval_errors.append(
                    AttendanceEvaluationError(
                        centre_id=str(centre_id),
                        date=target_date.isoformat(),
                        message=str(exc),
                    )
                )

        if not eval_errors:
            final_eval_status = "QUEUED"
        elif eval_successes > 0:
            final_eval_status = "PARTIAL_FAILURE"
        else:
            final_eval_status = "FAILED"

        refetched = (
            await db.execute(select(AttendanceImport).where(AttendanceImport.id == import_id))
        ).scalar_one()
        refetched.evaluation_status = final_eval_status
        refetched.evaluation_errors = [e.model_dump() for e in eval_errors]
        await db.commit()
        await db.refresh(refetched)
        created_at = refetched.created_at
    elif should_evaluate:
        sorted_targets = sorted(affected_targets, key=lambda pair: (str(pair[0]), pair[1]))
        for centre_id, target_date in sorted_targets:
            try:
                async with db.begin_nested():
                    ev_res = await evaluate_centre_attendance(
                        db=db,
                        centre_id=centre_id,
                        as_of_date=target_date,
                    )
                    await db.flush()
                    if ev_res.created:
                        flags_created += 1
                    elif ev_res.refreshed:
                        flags_refreshed += 1
                    eval_successes += 1
            except Exception as exc:
                logger.exception(
                    f"Rule evaluation failed for centre={centre_id} date={target_date}: {exc}"
                )
                eval_errors.append(
                    AttendanceEvaluationError(
                        centre_id=str(centre_id),
                        date=target_date.isoformat(),
                        message=str(exc),
                    )
                )

        if not eval_errors:
            final_eval_status = "SUCCEEDED"
        elif eval_successes > 0:
            final_eval_status = "PARTIAL_FAILURE"
        else:
            final_eval_status = "FAILED"

        # Verify session remains usable after any failed savepoints and persist final audit outcome
        refetched = (
            await db.execute(select(AttendanceImport).where(AttendanceImport.id == import_id))
        ).scalar_one()
        refetched.flags_created = flags_created
        refetched.flags_refreshed = flags_refreshed
        refetched.evaluation_status = final_eval_status
        refetched.evaluation_errors = [e.model_dump() for e in eval_errors]
        await db.commit()
        await db.refresh(refetched)
        created_at = refetched.created_at
    else:
        created_at = import_record.created_at

    return AttendanceImportResponse(
        import_id=import_id,
        filename=filename[:255],
        status=import_status,
        evaluation_status=final_eval_status,
        total_rows=total_rows,
        inserted_count=inserted_count,
        updated_count=updated_count,
        unchanged_count=unchanged_count,
        failed_count=failed_count,
        flags_created=flags_created,
        flags_refreshed=flags_refreshed,
        errors=row_errors,
        evaluation_errors=eval_errors,
        evaluation_task_ids=evaluation_task_ids,
        created_at=created_at,
    )


async def list_attendance_imports(
    db: AsyncSession,
    limit: int = 50,
    offset: int = 0,
) -> AttendanceImportListPaginated:
    """List paginated attendance CSV import audit history ordered newest-first."""
    total_res = await db.execute(select(func.count(AttendanceImport.id)))
    total = total_res.scalar_one()

    query = (
        select(AttendanceImport)
        .options(selectinload(AttendanceImport.uploaded_by))
        .order_by(AttendanceImport.created_at.desc(), AttendanceImport.id.asc())
        .offset(offset)
        .limit(limit)
    )
    records = list((await db.execute(query)).scalars().all())

    items = [
        AttendanceImportHistoryItem(
            id=rec.id,
            uploaded_by_id=rec.uploaded_by_id,
            uploaded_by_email=rec.uploaded_by.email if rec.uploaded_by else None,
            filename=rec.filename,
            status=rec.status,
            evaluation_status=rec.evaluation_status,
            total_rows=rec.total_rows,
            inserted_count=rec.inserted_count,
            updated_count=rec.updated_count,
            unchanged_count=rec.unchanged_count,
            failed_count=rec.failed_count,
            flags_created=rec.flags_created,
            flags_refreshed=rec.flags_refreshed,
            error_summary=[AttendanceImportRowError(**e) for e in (rec.error_summary or [])],
            evaluation_errors=[AttendanceEvaluationError(**e) for e in (rec.evaluation_errors or [])],
            created_at=rec.created_at,
        )
        for rec in records
    ]
    return AttendanceImportListPaginated(items=items, total=total)
