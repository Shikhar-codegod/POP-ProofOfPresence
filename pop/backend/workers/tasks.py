"""Celery background tasks for attendance mismatch, inventory audit, and Beat schedules."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError

from app.core.config import settings
from app.models.attendance_record import AttendanceRecord
from app.models.camera import Camera
from app.models.camera_health import CameraHealthObservation
from app.models.centre import Centre
from app.models.reading import Reading
from app.models.sanctioned_inventory import SanctionedInventory
from app.services.camera_health_service import evaluate_centre_camera_health
from app.services.inventory_service import evaluate_centre_inventory
from app.services.rule_engine import evaluate_centre_attendance
from workers.celery_app import celery_app
from workers.db import run_with_worker_db

logger = logging.getLogger("pop.workers.tasks")


class PermanentTaskError(RuntimeError):
    """Non-retryable task validation or domain error (4xx HTTPException, bad UUID/date)."""


def _parse_uuid(raw_id: Any, field_name: str = "centre_id") -> uuid.UUID:
    try:
        return uuid.UUID(str(raw_id).strip())
    except (ValueError, TypeError, AttributeError) as exc:
        raise PermanentTaskError(f"Invalid UUID for {field_name}: '{raw_id}'.") from exc


def _parse_non_future_date(raw_date: Any, default_date: date, field_name: str = "date") -> date:
    if raw_date is None:
        resolved = default_date
    else:
        try:
            resolved = date.fromisoformat(str(raw_date).strip())
        except (ValueError, TypeError, AttributeError) as exc:
            raise PermanentTaskError(f"Invalid ISO date for {field_name}: '{raw_date}'.") from exc

    today_utc = datetime.now(UTC).date()
    if resolved > today_utc:
        raise PermanentTaskError(
            f"{field_name} '{resolved.isoformat()}' cannot be in the future (today UTC: {today_utc.isoformat()})."
        )
    return resolved


def _parse_non_future_timestamp(raw_ts: Any, default_ts: datetime, field_name: str = "as_of_timestamp") -> datetime:
    if raw_ts is None:
        resolved = default_ts
    else:
        try:
            parsed = datetime.fromisoformat(str(raw_ts).strip())
            resolved = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except (ValueError, TypeError, AttributeError) as exc:
            raise PermanentTaskError(f"Invalid ISO timestamp for {field_name}: '{raw_ts}'.") from exc

    now_utc = datetime.now(UTC)
    max_future = now_utc + timedelta(seconds=settings.MAX_FUTURE_TIMESTAMP_SKEW_SECONDS)
    if resolved > max_future:
        raise PermanentTaskError(
            f"{field_name} '{resolved.isoformat()}' cannot be in the future (now UTC: {now_utc.isoformat()})."
        )
    return resolved


def _extract_http_detail_message(exc: HTTPException) -> str:
    detail: Any = exc.detail
    if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
        code = detail["error"].get("code", "HTTP_ERROR")
        msg = detail["error"].get("message", str(detail))
        return f"{code}: {msg}"
    return str(detail)


def is_transient_task_error(exc: Exception) -> bool:
    """Classify transient DB/network/5xx errors eligible for bounded exponential retry."""
    if isinstance(exc, PermanentTaskError | ValueError | TypeError | KeyError):
        return False
    if isinstance(exc, HTTPException):
        return exc.status_code >= 500
    if isinstance(exc, OperationalError | InterfaceError | TimeoutError | ConnectionError | OSError):
        return True
    if isinstance(exc, SQLAlchemyError):
        # Other unexpected DB driver disconnects/timeouts may be transient
        return True
    return False


def _handle_task_exception(task: Any, exc: Exception, context: str) -> None:
    """Retry transient failures with capped backoff; convert permanent 4xx errors cleanly."""
    if isinstance(exc, HTTPException) and 400 <= exc.status_code < 500:
        msg = _extract_http_detail_message(exc)
        logger.error(f"[{context}] Permanent failure ({exc.status_code}): {msg}")
        raise PermanentTaskError(msg) from exc

    if is_transient_task_error(exc):
        retries_done = int(getattr(task.request, "retries", 0) or 0)
        max_retries = int(getattr(task, "max_retries", settings.CELERY_MAX_RETRIES) or 0)
        if retries_done < max_retries:
            countdown = min(30 * (2**retries_done), settings.CELERY_RETRY_BACKOFF_MAX_SEC)
            logger.warning(
                f"[{context}] Transient error ({type(exc).__name__}); scheduling retry "
                f"{retries_done + 1}/{max_retries} in {countdown}s."
            )
            raise task.retry(exc=exc, countdown=countdown)

        logger.error(
            f"[{context}] Exhausted max retries ({max_retries}) due to {type(exc).__name__}."
        )
        raise exc

    logger.exception(f"[{context}] Unhandled permanent task failure: {type(exc).__name__}")
    raise exc


def _try_acquire_beat_lock(lock_key: str, ttl_seconds: int) -> bool:
    """Best-effort advisory Redis lock preventing overlapping Beat runs on the same slot."""
    if celery_app.conf.task_always_eager:
        return True
    try:
        import redis

        client = redis.Redis.from_url(settings.CELERY_BROKER_URL or settings.REDIS_URL, socket_timeout=2)
        try:
            return bool(client.set(lock_key, "1", nx=True, ex=ttl_seconds))
        finally:
            client.close()
    except Exception as exc:
        logger.warning(f"Advisory Beat lock unavailable for {lock_key} ({type(exc).__name__}); proceeding.")
        return True


@celery_app.task(
    bind=True,
    name="workers.evaluate_attendance",
    max_retries=settings.CELERY_MAX_RETRIES,
)
def evaluate_attendance_task(
    self: Any,
    centre_id: str,
    as_of_date: str | None = None,
    lookback_days: int | None = None,
) -> dict[str, Any]:
    """Run existing Module 2.2 attendance mismatch rule engine asynchronously for one centre."""
    context = f"evaluate_attendance centre={centre_id}"
    try:
        centre_uuid = _parse_uuid(centre_id, "centre_id")
        resolved_date = _parse_non_future_date(as_of_date, datetime.now(UTC).date(), "as_of_date")
        resolved_lookback = settings.ATTENDANCE_LOOKBACK_DAYS if lookback_days is None else lookback_days
        if not (1 <= resolved_lookback <= 30):
            raise PermanentTaskError("lookback_days must be between 1 and 30.")

        async def _op(session):
            return await evaluate_centre_attendance(
                db=session,
                centre_id=centre_uuid,
                as_of_date=resolved_date,
                lookback_days=resolved_lookback,
            )

        res = run_with_worker_db(_op)
        outcome = {
            "status": "COMPLETED",
            "centre_id": str(centre_uuid),
            "as_of_date": resolved_date.isoformat(),
            "lookback_days": resolved_lookback,
            "triggered": res.evaluation.triggered,
            "flag_created": res.created,
            "flag_refreshed": res.refreshed,
            "flag_id": str(res.flag.id) if res.flag else None,
            "qualifying_streak_len": len(res.evaluation.qualifying_streak),
            "ignored_unverified_or_incomplete": res.evaluation.ignored_unverified_or_incomplete,
            "compliant_resets": res.evaluation.compliant_resets,
        }
        logger.info(
            f"[{context}] Completed for {resolved_date.isoformat()}: triggered={outcome['triggered']}, "
            f"created={outcome['flag_created']}, refreshed={outcome['flag_refreshed']}"
        )
        return outcome
    except Exception as exc:
        _handle_task_exception(self, exc, context)
        raise  # pragma: no cover


@celery_app.task(
    bind=True,
    name="workers.evaluate_inventory",
    max_retries=settings.CELERY_MAX_RETRIES,
)
def evaluate_inventory_task(
    self: Any,
    centre_id: str,
    audit_date: str | None = None,
) -> dict[str, Any]:
    """Run existing Module 2.5C UNVERIFIED-safe inventory audit & mismatch flagging asynchronously."""
    context = f"evaluate_inventory centre={centre_id}"
    try:
        centre_uuid = _parse_uuid(centre_id, "centre_id")
        resolved_date = _parse_non_future_date(audit_date, datetime.now(UTC).date(), "audit_date")

        async def _op(session):
            return await evaluate_centre_inventory(
                db=session,
                centre_id=centre_uuid,
                audit_date=resolved_date,
            )

        res = run_with_worker_db(_op)
        outcome = {
            "status": "COMPLETED",
            "centre_id": str(res.centre_id),
            "audit_date": res.audit_date.isoformat(),
            "overall_status": res.audit.overall_status.value,
            "coverage_verified": res.audit.coverage_verified,
            "eligible_mismatch_count": res.eligible_mismatch_count,
            "flag_created": res.flag_created,
            "flag_refreshed": res.flag_refreshed,
            "flag_id": str(res.flag.id) if res.flag else None,
        }
        logger.info(
            f"[{context}] Completed for {res.audit_date.isoformat()}: status={outcome['overall_status']}, "
            f"created={outcome['flag_created']}, refreshed={outcome['flag_refreshed']}"
        )
        return outcome
    except Exception as exc:
        _handle_task_exception(self, exc, context)
        raise  # pragma: no cover


@celery_app.task(
    bind=True,
    name="workers.evaluate_hourly_centres",
    max_retries=settings.CELERY_MAX_RETRIES,
)
def evaluate_hourly_centres_task(
    self: Any,
    target_date: str | None = None,
) -> dict[str, Any]:
    """Hourly Beat task evaluating active centres with recent telemetry on the current UTC date.

    Skips idle centres without telemetry/records in scope and relies on existing flag deduplication
    so overlapping runs never create duplicate active flags.
    """
    now_utc = datetime.now(UTC)
    context = "evaluate_hourly_centres"
    try:
        resolved_date = _parse_non_future_date(target_date, now_utc.date(), "target_date")
        if target_date is None:
            slot_key = f"pop:beat:hourly:{now_utc.strftime('%Y-%m-%dT%H')}"
            if not _try_acquire_beat_lock(slot_key, ttl_seconds=3000):
                logger.info(f"[{context}] Skipping overlapping hourly Beat slot {slot_key}.")
                return {
                    "status": "SKIPPED_LOCKED",
                    "target_date": resolved_date.isoformat(),
                    "centres_evaluated": 0,
                    "centres_skipped_idle": 0,
                    "attendance_flags_created": 0,
                    "attendance_flags_refreshed": 0,
                    "inventory_flags_created": 0,
                    "inventory_flags_refreshed": 0,
                    "errors": [],
                }

        day_start = datetime.combine(resolved_date, time.min, tzinfo=UTC)
        day_end = datetime.combine(resolved_date, time.max, tzinfo=UTC)
        recent_ingest_cutoff = now_utc - timedelta(hours=2)
        lookback_start = resolved_date - timedelta(days=settings.ATTENDANCE_LOOKBACK_DAYS - 1)

        async def _op(session):
            active_centres = list(
                (
                    await session.execute(
                        select(Centre).where(Centre.is_active.is_(True)).order_by(Centre.id.asc())
                    )
                )
                .scalars()
                .all()
            )

            # Centres with readings on target_date OR newly ingested readings in the last 2h
            active_reading_centres = set(
                (
                    await session.execute(
                        select(Reading.centre_id)
                        .where(
                            ((Reading.timestamp >= day_start) & (Reading.timestamp <= day_end))
                            | (Reading.created_at >= recent_ingest_cutoff)
                        )
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            att_centres = set(
                (
                    await session.execute(
                        select(AttendanceRecord.centre_id)
                        .where(
                            AttendanceRecord.date >= lookback_start,
                            AttendanceRecord.date <= resolved_date,
                        )
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            inv_centres = set(
                (
                    await session.execute(select(SanctionedInventory.centre_id).distinct())
                )
                .scalars()
                .all()
            )

            evaluated = 0
            skipped_idle = 0
            att_created = 0
            att_refreshed = 0
            inv_created = 0
            inv_refreshed = 0
            errors: list[dict[str, str]] = []

            for centre in active_centres:
                cid = centre.id
                if cid not in active_reading_centres:
                    skipped_idle += 1
                    continue

                did_any = False
                if cid in att_centres:
                    did_any = True
                    try:
                        async with session.begin_nested():
                            att_res = await evaluate_centre_attendance(
                                db=session,
                                centre_id=cid,
                                as_of_date=resolved_date,
                            )
                            await session.flush()
                            if att_res.created:
                                att_created += 1
                            elif att_res.refreshed:
                                att_refreshed += 1
                    except Exception as exc:
                        logger.warning(f"[{context}] Attendance evaluation error for {cid}: {exc}")
                        errors.append({"centre_id": str(cid), "scope": "attendance", "message": str(exc)[:300]})

                if cid in inv_centres:
                    did_any = True
                    try:
                        async with session.begin_nested():
                            inv_res = await evaluate_centre_inventory(
                                db=session,
                                centre_id=cid,
                                audit_date=resolved_date,
                            )
                            await session.flush()
                            if inv_res.flag_created:
                                inv_created += 1
                            elif inv_res.flag_refreshed:
                                inv_refreshed += 1
                    except Exception as exc:
                        logger.warning(f"[{context}] Inventory evaluation error for {cid}: {exc}")
                        errors.append({"centre_id": str(cid), "scope": "inventory", "message": str(exc)[:300]})

                if did_any:
                    evaluated += 1
                else:
                    skipped_idle += 1

            return {
                "status": "COMPLETED_WITH_ERRORS" if errors else "COMPLETED",
                "target_date": resolved_date.isoformat(),
                "centres_evaluated": evaluated,
                "centres_skipped_idle": skipped_idle,
                "attendance_flags_created": att_created,
                "attendance_flags_refreshed": att_refreshed,
                "inventory_flags_created": inv_created,
                "inventory_flags_refreshed": inv_refreshed,
                "errors": errors,
            }

        summary = run_with_worker_db(_op)
        logger.info(f"[{context}] Summary: {summary}")
        return summary
    except Exception as exc:
        _handle_task_exception(self, exc, context)
        raise  # pragma: no cover


@celery_app.task(
    bind=True,
    name="workers.evaluate_daily_centres",
    max_retries=settings.CELERY_MAX_RETRIES,
)
def evaluate_daily_centres_task(
    self: Any,
    target_date: str | None = None,
) -> dict[str, Any]:
    """Daily Beat task performing end-of-UTC-day attendance and inventory rollup for active centres.

    Defaults to yesterday UTC (`today_utc - 1 day`) so full-day telemetry and CSV imports have settled.
    Never evaluates future dates.
    """
    now_utc = datetime.now(UTC)
    default_daily_date = now_utc.date() - timedelta(days=1)
    context = "evaluate_daily_centres"
    try:
        resolved_date = _parse_non_future_date(target_date, default_daily_date, "target_date")
        if target_date is None:
            slot_key = f"pop:beat:daily:{resolved_date.isoformat()}"
            if not _try_acquire_beat_lock(slot_key, ttl_seconds=79200):
                logger.info(f"[{context}] Skipping overlapping daily Beat slot {slot_key}.")
                return {
                    "status": "SKIPPED_LOCKED",
                    "target_date": resolved_date.isoformat(),
                    "centres_evaluated": 0,
                    "centres_skipped_idle": 0,
                    "attendance_flags_created": 0,
                    "attendance_flags_refreshed": 0,
                    "inventory_flags_created": 0,
                    "inventory_flags_refreshed": 0,
                    "errors": [],
                }

        lookback_start = resolved_date - timedelta(days=settings.ATTENDANCE_LOOKBACK_DAYS - 1)
        window_end = datetime.combine(resolved_date, time.max, tzinfo=UTC)
        reading_window_start = min(
            datetime.combine(lookback_start, time.min, tzinfo=UTC),
            window_end - timedelta(hours=settings.EQUIPMENT_STALE_HOURS),
        )

        async def _op(session):
            active_centres = list(
                (
                    await session.execute(
                        select(Centre).where(Centre.is_active.is_(True)).order_by(Centre.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            centres_with_readings = set(
                (
                    await session.execute(
                        select(Reading.centre_id)
                        .where(
                            Reading.timestamp >= reading_window_start,
                            Reading.timestamp <= window_end,
                        )
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            centres_with_att = set(
                (
                    await session.execute(
                        select(AttendanceRecord.centre_id)
                        .where(
                            AttendanceRecord.date >= lookback_start,
                            AttendanceRecord.date <= resolved_date,
                        )
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            centres_with_inv = set(
                (
                    await session.execute(select(SanctionedInventory.centre_id).distinct())
                )
                .scalars()
                .all()
            )

            evaluated = 0
            skipped_idle = 0
            att_created = 0
            att_refreshed = 0
            inv_created = 0
            inv_refreshed = 0
            errors: list[dict[str, str]] = []

            for centre in active_centres:
                cid = centre.id
                has_att_scope = (cid in centres_with_readings) and (cid in centres_with_att)
                has_inv_scope = (cid in centres_with_readings) and (cid in centres_with_inv)
                if not has_att_scope and not has_inv_scope:
                    skipped_idle += 1
                    continue

                evaluated += 1
                if has_att_scope:
                    try:
                        async with session.begin_nested():
                            att_res = await evaluate_centre_attendance(
                                db=session,
                                centre_id=cid,
                                as_of_date=resolved_date,
                            )
                            await session.flush()
                            if att_res.created:
                                att_created += 1
                            elif att_res.refreshed:
                                att_refreshed += 1
                    except Exception as exc:
                        logger.warning(f"[{context}] Attendance evaluation error for {cid}: {exc}")
                        errors.append({"centre_id": str(cid), "scope": "attendance", "message": str(exc)[:300]})

                if has_inv_scope:
                    try:
                        async with session.begin_nested():
                            inv_res = await evaluate_centre_inventory(
                                db=session,
                                centre_id=cid,
                                audit_date=resolved_date,
                            )
                            await session.flush()
                            if inv_res.flag_created:
                                inv_created += 1
                            elif inv_res.flag_refreshed:
                                inv_refreshed += 1
                    except Exception as exc:
                        logger.warning(f"[{context}] Inventory evaluation error for {cid}: {exc}")
                        errors.append({"centre_id": str(cid), "scope": "inventory", "message": str(exc)[:300]})

            return {
                "status": "COMPLETED_WITH_ERRORS" if errors else "COMPLETED",
                "target_date": resolved_date.isoformat(),
                "centres_evaluated": evaluated,
                "centres_skipped_idle": skipped_idle,
                "attendance_flags_created": att_created,
                "attendance_flags_refreshed": att_refreshed,
                "inventory_flags_created": inv_created,
                "inventory_flags_refreshed": inv_refreshed,
                "errors": errors,
            }

        summary = run_with_worker_db(_op)
        logger.info(f"[{context}] Summary: {summary}")
        return summary
    except Exception as exc:
        _handle_task_exception(self, exc, context)
        raise  # pragma: no cover


@celery_app.task(
    bind=True,
    name="workers.evaluate_camera_health",
    max_retries=settings.CELERY_MAX_RETRIES,
)
def evaluate_camera_health_task(
    self: Any,
    centre_id: str,
    as_of_timestamp: str | None = None,
) -> dict[str, Any]:
    """Evaluate sustained camera-health anomalies & offline status asynchronously for one centre."""
    context = f"evaluate_camera_health centre={centre_id}"
    try:
        centre_uuid = _parse_uuid(centre_id, "centre_id")
        resolved_ts = _parse_non_future_timestamp(as_of_timestamp, datetime.now(UTC), "as_of_timestamp")

        async def _op(session):
            return await evaluate_centre_camera_health(
                db=session,
                centre_id=centre_uuid,
                as_of_timestamp=resolved_ts,
            )

        res = run_with_worker_db(_op)
        triggered_signals = [d.signal_type for d in res.detections if d.triggered]
        outcome = {
            "status": "COMPLETED",
            "centre_id": str(res.centre_id),
            "as_of_timestamp": res.as_of_timestamp.isoformat(),
            "cameras_evaluated": res.cameras_evaluated,
            "inactive_cameras_excluded": res.inactive_cameras_excluded,
            "flags_created": res.flags_created,
            "flags_refreshed": res.flags_refreshed,
            "triggered_signals": triggered_signals,
        }
        logger.info(
            f"[{context}] Completed at {outcome['as_of_timestamp']}: cameras={outcome['cameras_evaluated']}, "
            f"created={outcome['flags_created']}, refreshed={outcome['flags_refreshed']}"
        )
        return outcome
    except Exception as exc:
        _handle_task_exception(self, exc, context)
        raise  # pragma: no cover


@celery_app.task(
    bind=True,
    name="workers.evaluate_all_camera_health",
    max_retries=settings.CELERY_MAX_RETRIES,
)
def evaluate_all_camera_health_task(
    self: Any,
    as_of_timestamp: str | None = None,
) -> dict[str, Any]:
    """Periodic Beat task checking stale/offline cameras and sustained camera-health signals across active centres."""
    now_utc = datetime.now(UTC)
    context = "evaluate_all_camera_health"
    try:
        resolved_ts = _parse_non_future_timestamp(as_of_timestamp, now_utc, "as_of_timestamp")
        if as_of_timestamp is None:
            interval_min = max(1, settings.CAMERA_HEALTH_EVALUATION_MINUTES)
            slot_bucket = resolved_ts.minute // interval_min
            slot_key = f"pop:beat:camera_health:{resolved_ts.strftime('%Y-%m-%dT%H')}:b{slot_bucket}"
            ttl = max(30, interval_min * 60 - 15)
            if not _try_acquire_beat_lock(slot_key, ttl_seconds=ttl):
                logger.info(f"[{context}] Skipping overlapping Beat slot {slot_key}.")
                return {
                    "status": "SKIPPED_LOCKED",
                    "as_of_timestamp": resolved_ts.isoformat(),
                    "centres_evaluated": 0,
                    "centres_skipped_idle": 0,
                    "flags_created": 0,
                    "flags_refreshed": 0,
                    "errors": [],
                }

        async def _op(session):
            active_centres = list(
                (
                    await session.execute(
                        select(Centre).where(Centre.is_active.is_(True)).order_by(Centre.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            centres_with_last_seen = set(
                (
                    await session.execute(
                        select(Camera.centre_id)
                        .where(
                            Camera.is_active.is_(True),
                            or_(Camera.last_telemetry_at.is_not(None), Camera.last_seen_at.is_not(None)),
                        )
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            centres_with_readings = set(
                (
                    await session.execute(
                        select(Camera.centre_id)
                        .join(Reading, Reading.camera_id == Camera.id)
                        .where(Camera.is_active.is_(True))
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            centres_with_health_obs = set(
                (
                    await session.execute(
                        select(Camera.centre_id)
                        .join(CameraHealthObservation, CameraHealthObservation.camera_id == Camera.id)
                        .where(Camera.is_active.is_(True))
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            eligible_centres = centres_with_last_seen | centres_with_readings | centres_with_health_obs

            evaluated = 0
            skipped_idle = 0
            flags_created = 0
            flags_refreshed = 0
            errors: list[dict[str, str]] = []

            for centre in active_centres:
                cid = centre.id
                if cid not in eligible_centres:
                    skipped_idle += 1
                    continue

                evaluated += 1
                try:
                    async with session.begin_nested():
                        res = await evaluate_centre_camera_health(
                            db=session,
                            centre_id=cid,
                            as_of_timestamp=resolved_ts,
                        )
                        await session.flush()
                        flags_created += res.flags_created
                        flags_refreshed += res.flags_refreshed
                except Exception as exc:
                    logger.warning(f"[{context}] Camera health evaluation error for {cid}: {exc}")
                    errors.append({"centre_id": str(cid), "message": str(exc)[:300]})

            return {
                "status": "COMPLETED_WITH_ERRORS" if errors else "COMPLETED",
                "as_of_timestamp": resolved_ts.isoformat(),
                "centres_evaluated": evaluated,
                "centres_skipped_idle": skipped_idle,
                "flags_created": flags_created,
                "flags_refreshed": flags_refreshed,
                "errors": errors,
            }

        summary = run_with_worker_db(_op)
        logger.info(f"[{context}] Summary: {summary}")
        return summary
    except Exception as exc:
        _handle_task_exception(self, exc, context)
        raise  # pragma: no cover
