"""Persistent SQLite offline reading queue for reliable edge-to-backend delivery."""

from __future__ import annotations

import enum
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("pop.edge.offline_queue")

EDGE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_QUEUE_DB_PATH = os.path.join(EDGE_DIR, "output", "edge_spool.db")
CORRUPTED_ENTRY_PREFIX = "CORRUPTED_QUEUE_ENTRY:"
REQUIRED_PAYLOAD_KEYS = (
    "centre_id",
    "camera_id",
    "timestamp",
    "raw_count",
    "stable_count",
    "frame_quality",
)
REQUIRED_CAMERA_HEALTH_KEYS = (
    "schema_version",
    "centre_id",
    "camera_id",
    "timestamp",
    "health_status",
    "frame_quality",
    "brightness_score",
    "sharpness_score",
)
PAYLOAD_KIND_READING = "reading"
PAYLOAD_KIND_CAMERA_HEALTH = "camera_health"
VALID_PAYLOAD_KINDS = (PAYLOAD_KIND_READING, PAYLOAD_KIND_CAMERA_HEALTH)


class QueueItemStatus(str, enum.Enum):
    """Lifecycle states for readings stored in the edge SQLite spool."""

    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"


@dataclass(frozen=True)
class QueuedReading:
    """Deserialized queue entry fetched for delivery."""

    id: int
    reading_uid: str
    centre_id: str
    camera_id: str
    event_timestamp: str
    payload_json: str
    payload: dict[str, Any]
    status: QueueItemStatus
    retry_count: int
    next_retry_at: float
    last_attempt_at: str | None
    sent_at: str | None
    last_http_status: int | None
    last_error: str | None
    created_at: float
    updated_at: float
    payload_kind: str = PAYLOAD_KIND_READING


@dataclass(frozen=True)
class QueueEnqueueResult:
    """Outcome of attempting to persist a reading into the local SQLite queue."""

    accepted: bool
    queue_full: bool
    near_capacity: bool
    reading_uid: str | None
    pending_count: int
    max_queue_size: int
    warning_message: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class QueueStatusSnapshot:
    """Thread-safe diagnostic view of local queue counters and timestamps (no secrets)."""

    pending_count: int
    sent_count: int
    failed_count: int
    retry_attempts: int
    oldest_pending_timestamp: str | None
    last_successful_delivery_at: str | None
    max_queue_size: int
    warning_threshold_ratio: float
    utilization_ratio: float
    near_capacity: bool
    queue_full: bool
    db_path: str
    last_error: str | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot into plain JSON-safe primitives."""
        return {
            "pending_count": self.pending_count,
            "sent_count": self.sent_count,
            "failed_count": self.failed_count,
            "retry_attempts": self.retry_attempts,
            "oldest_pending_timestamp": self.oldest_pending_timestamp,
            "last_successful_delivery_at": self.last_successful_delivery_at,
            "max_queue_size": self.max_queue_size,
            "warning_threshold_ratio": self.warning_threshold_ratio,
            "utilization_ratio": self.utilization_ratio,
            "near_capacity": self.near_capacity,
            "queue_full": self.queue_full,
            "db_path": self.db_path,
            "last_error": self.last_error,
        }


def _utc_iso_now() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _infer_payload_kind(parsed: dict[str, Any], explicit_kind: str | None = None) -> str:
    """Resolve and validate payload kind ('reading' vs 'camera_health')."""
    if explicit_kind is not None:
        if explicit_kind not in VALID_PAYLOAD_KINDS:
            raise ValueError(f"Unsupported payload_kind: '{explicit_kind}'.")
        return explicit_kind
    if "health_status" in parsed and "raw_count" not in parsed:
        return PAYLOAD_KIND_CAMERA_HEALTH
    return PAYLOAD_KIND_READING


def _validate_deserialized_payload(raw_json: str, expected_kind: str | None = None) -> dict[str, Any]:
    """Parse and validate a queued reading or camera-health payload JSON string."""
    parsed = json.loads(raw_json)
    if not isinstance(parsed, dict):
        raise ValueError("Payload JSON must decode to a dictionary.")

    kind = _infer_payload_kind(parsed, explicit_kind=expected_kind)
    if kind == PAYLOAD_KIND_CAMERA_HEALTH:
        missing = [key for key in REQUIRED_CAMERA_HEALTH_KEYS if key not in parsed]
        if missing:
            raise ValueError(f"Camera health payload missing required keys: {', '.join(missing)}.")
        for str_key in ("schema_version", "centre_id", "camera_id", "timestamp", "health_status"):
            val = parsed[str_key]
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"Field '{str_key}' must be a non-empty string.")
        for score_key in ("frame_quality", "brightness_score", "sharpness_score"):
            val = parsed[score_key]
            if isinstance(val, bool) or not isinstance(val, int | float) or not (0.0 <= float(val) <= 1.0):
                raise ValueError(f"Field '{score_key}' must be a float between 0.0 and 1.0.")
        return parsed

    missing = [key for key in REQUIRED_PAYLOAD_KEYS if key not in parsed]
    if missing:
        raise ValueError(f"Payload missing required keys: {', '.join(missing)}.")

    for str_key in ("centre_id", "camera_id", "timestamp"):
        val = parsed[str_key]
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Field '{str_key}' must be a non-empty string.")

    for int_key in ("raw_count", "stable_count"):
        val = parsed[int_key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"Field '{int_key}' must be a non-negative integer.")

    fq = parsed["frame_quality"]
    if isinstance(fq, bool) or not isinstance(fq, int | float) or not (0.0 <= float(fq) <= 1.0):
        raise ValueError("Field 'frame_quality' must be a float between 0.0 and 1.0.")

    equipment = parsed.get("equipment", {})
    if not isinstance(equipment, dict):
        raise ValueError("Field 'equipment' must be a dictionary when present.")

    return parsed


class OfflineReadingQueue:
    """Thread-safe SQLite persistent spool for edge readings.

    Guarantees:
    - Preserves original serialized reading payloads (including Module 2.5A equipment telemetry)
      and original event timestamps across restarts and retries.
    - Assigns a stable local `reading_uid` per reading while relying on the backend's
      `(camera_id, timestamp)` unique constraint for idempotent deduplication.
    - Enforces `max_queue_size` without ever overwriting or deleting existing PENDING rows.
    - Quarantines corrupted rows to FAILED so healthy rows continue delivering.
    """

    def __init__(
        self,
        db_path: str = DEFAULT_QUEUE_DB_PATH,
        max_queue_size: int = 10000,
        warning_threshold_ratio: float = 0.80,
    ) -> None:
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be at least 1.")
        if not (0.0 < warning_threshold_ratio <= 1.0):
            raise ValueError("warning_threshold_ratio must be in (0.0, 1.0].")

        if os.path.isabs(db_path):
            self.db_path = os.path.abspath(db_path)
        else:
            self.db_path = os.path.abspath(os.path.join(EDGE_DIR, db_path))
        self.max_queue_size = max_queue_size
        self.warning_threshold_ratio = float(warning_threshold_ratio)
        self._lock = threading.RLock()

        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        """Initialize SQLite WAL mode, tables, and indexes."""
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS queued_readings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reading_uid TEXT NOT NULL UNIQUE,
                    centre_id TEXT NOT NULL,
                    camera_id TEXT NOT NULL,
                    event_timestamp TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_kind TEXT NOT NULL DEFAULT 'reading',
                    status TEXT NOT NULL CHECK (status IN ('PENDING', 'SENT', 'FAILED')),
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL,
                    last_attempt_at TEXT NULL,
                    sent_at TEXT NULL,
                    last_http_status INTEGER NULL,
                    last_error TEXT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            cols = {
                str(r["name"]) for r in self._conn.execute("PRAGMA table_info(queued_readings)").fetchall()
            }
            if "payload_kind" not in cols:
                self._conn.execute(
                    "ALTER TABLE queued_readings ADD COLUMN payload_kind TEXT NOT NULL DEFAULT 'reading'"
                )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS ix_queued_readings_status_due
                ON queued_readings (status, next_retry_at, id)
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS queue_metrics (
                    metric_key TEXT PRIMARY KEY,
                    metric_value TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                INSERT OR IGNORE INTO queue_metrics (metric_key, metric_value)
                VALUES ('total_retry_attempts', '0')
                """
            )

    def _set_metric(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO queue_metrics (metric_key, metric_value)
            VALUES (?, ?)
            ON CONFLICT(metric_key) DO UPDATE SET metric_value = excluded.metric_value
            """,
            (key, value),
        )

    def _get_metric(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute(
            "SELECT metric_value FROM queue_metrics WHERE metric_key = ?",
            (key,),
        ).fetchone()
        return str(row["metric_value"]) if row is not None else default

    def enqueue(
        self,
        payload: dict[str, Any],
        reading_uid: str | None = None,
        payload_kind: str | None = None,
    ) -> QueueEnqueueResult:
        """Persist a reading or camera-health payload as PENDING in SQLite without blocking on network I/O."""
        serialized = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        # Validate structure before acquiring SQLite lock
        validated_payload = _validate_deserialized_payload(serialized, expected_kind=payload_kind)
        resolved_kind = _infer_payload_kind(validated_payload, explicit_kind=payload_kind)
        uid = reading_uid or str(uuid.uuid4())
        now_epoch = time.time()

        with self._lock, self._conn:
            pending_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM queued_readings WHERE status = ?",
                (QueueItemStatus.PENDING.value,),
            ).fetchone()
            pending_count = int(pending_row["cnt"])

            if pending_count >= self.max_queue_size:
                err_msg = (
                    f"Offline queue capacity reached ({pending_count}/{self.max_queue_size} PENDING). "
                    f"Refusing reading {uid} @ {validated_payload['timestamp']} without overwriting "
                    "existing pending readings."
                )
                self._set_metric("last_error", err_msg[:500])
                logger.error(err_msg)
                return QueueEnqueueResult(
                    accepted=False,
                    queue_full=True,
                    near_capacity=True,
                    reading_uid=None,
                    pending_count=pending_count,
                    max_queue_size=self.max_queue_size,
                    error_message=err_msg,
                )

            self._conn.execute(
                """
                INSERT INTO queued_readings (
                    reading_uid, centre_id, camera_id, event_timestamp,
                    payload_json, payload_kind, status, retry_count, next_retry_at,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    uid,
                    validated_payload["centre_id"],
                    validated_payload["camera_id"],
                    validated_payload["timestamp"],
                    serialized,
                    resolved_kind,
                    QueueItemStatus.PENDING.value,
                    now_epoch,
                    now_epoch,
                    now_epoch,
                ),
            )
            new_pending = pending_count + 1
            ratio = new_pending / self.max_queue_size
            near_capacity = ratio >= self.warning_threshold_ratio
            warn_msg: str | None = None
            if near_capacity:
                warn_msg = (
                    f"Offline queue approaching capacity: {new_pending}/{self.max_queue_size} "
                    f"PENDING ({ratio * 100:.1f}% >= {self.warning_threshold_ratio * 100:.0f}%)."
                )
                logger.warning(warn_msg)

            return QueueEnqueueResult(
                accepted=True,
                queue_full=False,
                near_capacity=near_capacity,
                reading_uid=uid,
                pending_count=new_pending,
                max_queue_size=self.max_queue_size,
                warning_message=warn_msg,
            )

    def fetch_next_due(self, now_epoch: float | None = None) -> QueuedReading | None:
        """Fetch oldest due PENDING reading, safely isolating corrupted SQLite rows as FAILED."""
        current_epoch = time.time() if now_epoch is None else now_epoch

        with self._lock:
            while True:
                row = self._conn.execute(
                    """
                    SELECT *
                    FROM queued_readings
                    WHERE status = ? AND next_retry_at <= ?
                    ORDER BY created_at ASC, id ASC
                    LIMIT 1
                    """,
                    (QueueItemStatus.PENDING.value, current_epoch),
                ).fetchone()

                if row is None:
                    return None

                try:
                    raw_kind = row["payload_kind"] if "payload_kind" in row.keys() else PAYLOAD_KIND_READING
                    row_kind = str(raw_kind or PAYLOAD_KIND_READING)
                    parsed_payload = _validate_deserialized_payload(
                        str(row["payload_json"]),
                        expected_kind=row_kind,
                    )
                    return QueuedReading(
                        id=int(row["id"]),
                        reading_uid=str(row["reading_uid"]),
                        centre_id=str(row["centre_id"]),
                        camera_id=str(row["camera_id"]),
                        event_timestamp=str(row["event_timestamp"]),
                        payload_json=str(row["payload_json"]),
                        payload=parsed_payload,
                        status=QueueItemStatus(str(row["status"])),
                        retry_count=int(row["retry_count"]),
                        next_retry_at=float(row["next_retry_at"]),
                        last_attempt_at=row["last_attempt_at"],
                        sent_at=row["sent_at"],
                        last_http_status=row["last_http_status"],
                        last_error=row["last_error"],
                        created_at=float(row["created_at"]),
                        updated_at=float(row["updated_at"]),
                        payload_kind=row_kind,
                    )
                except Exception as exc:
                    err_msg = f"{CORRUPTED_ENTRY_PREFIX} {exc}"
                    logger.error(
                        f"Quarantining corrupted queue row id={row['id']} uid={row['reading_uid']}: {err_msg}"
                    )
                    with self._conn:
                        self._conn.execute(
                            """
                            UPDATE queued_readings
                            SET status = ?, last_error = ?, last_attempt_at = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                QueueItemStatus.FAILED.value,
                                err_msg[:500],
                                _utc_iso_now(),
                                time.time(),
                                int(row["id"]),
                            ),
                        )
                        self._set_metric("last_error", err_msg[:500])

    def mark_sent(self, reading_uid: str, http_status: int) -> None:
        """Mark a queued reading as SENT and update delivery timestamp."""
        now_iso = _utc_iso_now()
        now_epoch = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE queued_readings
                SET status = ?, sent_at = ?, last_attempt_at = ?,
                    last_http_status = ?, last_error = NULL, updated_at = ?
                WHERE reading_uid = ?
                """,
                (
                    QueueItemStatus.SENT.value,
                    now_iso,
                    now_iso,
                    http_status,
                    now_epoch,
                    reading_uid,
                ),
            )
            self._set_metric("last_successful_delivery_at", now_iso)

    def mark_retryable_failure(
        self,
        reading_uid: str,
        error_message: str,
        next_retry_at: float,
        http_status: int | None = None,
    ) -> int:
        """Keep reading PENDING, schedule exponential backoff, and record retry counter."""
        now_iso = _utc_iso_now()
        now_epoch = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE queued_readings
                SET status = ?,
                    retry_count = retry_count + 1,
                    next_retry_at = ?,
                    last_attempt_at = ?,
                    last_http_status = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE reading_uid = ?
                """,
                (
                    QueueItemStatus.PENDING.value,
                    float(next_retry_at),
                    now_iso,
                    http_status,
                    error_message[:500],
                    now_epoch,
                    reading_uid,
                ),
            )
            prev_attempts = int(self._get_metric("total_retry_attempts", "0") or "0")
            self._set_metric("total_retry_attempts", str(prev_attempts + 1))
            self._set_metric("last_error", error_message[:500])

            row = self._conn.execute(
                "SELECT retry_count FROM queued_readings WHERE reading_uid = ?",
                (reading_uid,),
            ).fetchone()
            return int(row["retry_count"]) if row is not None else 0

    def mark_permanent_failure(
        self,
        reading_uid: str,
        error_message: str,
        http_status: int | None = None,
    ) -> None:
        """Transition reading to FAILED while preserving original payload & timestamp for recovery."""
        now_iso = _utc_iso_now()
        now_epoch = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE queued_readings
                SET status = ?,
                    last_attempt_at = ?,
                    last_http_status = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE reading_uid = ?
                """,
                (
                    QueueItemStatus.FAILED.value,
                    now_iso,
                    http_status,
                    error_message[:500],
                    now_epoch,
                    reading_uid,
                ),
            )
            self._set_metric("last_error", error_message[:500])

    def requeue_failed(
        self,
        reading_uid: str | None = None,
        include_corrupted: bool = False,
    ) -> int:
        """Safely re-queue recoverable FAILED readings back to PENDING after issue resolution.

        Preserves original `reading_uid`, `event_timestamp`, and `payload_json`.
        Respects `max_queue_size` so existing PENDING items are never overwritten or dropped.
        """
        now_epoch = time.time()
        with self._lock, self._conn:
            pending_cnt = int(
                self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM queued_readings WHERE status = ?",
                    (QueueItemStatus.PENDING.value,),
                ).fetchone()["cnt"]
            )
            available_slots = max(0, self.max_queue_size - pending_cnt)
            if available_slots == 0:
                logger.warning(
                    "Cannot re-queue FAILED readings: offline queue is already at capacity "
                    f"({pending_cnt}/{self.max_queue_size})."
                )
                return 0

            clauses = ["status = ?"]
            params: list[Any] = [QueueItemStatus.FAILED.value]
            if reading_uid is not None:
                clauses.append("reading_uid = ?")
                params.append(reading_uid)
            if not include_corrupted:
                clauses.append("(last_error IS NULL OR last_error NOT LIKE ?)")
                params.append(f"{CORRUPTED_ENTRY_PREFIX}%")

            where_sql = " AND ".join(clauses)
            rows = self._conn.execute(
                f"""
                SELECT id, reading_uid, payload_json
                FROM queued_readings
                WHERE {where_sql}
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (*params, available_slots),
            ).fetchall()

            requeued = 0
            for row in rows:
                try:
                    _validate_deserialized_payload(str(row["payload_json"]))
                except Exception as exc:
                    logger.warning(
                        f"Skipping re-queue of invalid/corrupted FAILED entry {row['reading_uid']}: {exc}"
                    )
                    continue

                self._conn.execute(
                    """
                    UPDATE queued_readings
                    SET status = ?, retry_count = 0, next_retry_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (QueueItemStatus.PENDING.value, now_epoch, now_epoch, int(row["id"])),
                )
                requeued += 1

            if requeued > 0:
                logger.info(f"Re-queued {requeued} recoverable FAILED reading(s) back to PENDING.")
            return requeued

    def list_failed(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return safe inspection summaries of FAILED queue rows (without any credentials)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT reading_uid, centre_id, camera_id, event_timestamp,
                       retry_count, last_http_status, last_error, last_attempt_at
                FROM queued_readings
                WHERE status = ?
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (QueueItemStatus.FAILED.value, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def next_due_delay(self, now_epoch: float | None = None) -> float | None:
        """Return seconds until next PENDING reading is eligible for retry, or None if none pending."""
        current_epoch = time.time() if now_epoch is None else now_epoch
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MIN(next_retry_at) AS min_next
                FROM queued_readings
                WHERE status = ?
                """,
                (QueueItemStatus.PENDING.value,),
            ).fetchone()
            if row is None or row["min_next"] is None:
                return None
            return max(0.0, float(row["min_next"]) - current_epoch)

    def get_status(self) -> QueueStatusSnapshot:
        """Return current queue counts, retry total, oldest pending timestamp, and delivery stats."""
        with self._lock:
            counts: dict[str, int] = {s.value: 0 for s in QueueItemStatus}
            for row in self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM queued_readings GROUP BY status"
            ).fetchall():
                counts[str(row["status"])] = int(row["cnt"])

            oldest_row = self._conn.execute(
                """
                SELECT event_timestamp
                FROM queued_readings
                WHERE status = ?
                ORDER BY created_at ASC, id ASC
                LIMIT 1
                """,
                (QueueItemStatus.PENDING.value,),
            ).fetchone()
            oldest_ts = str(oldest_row["event_timestamp"]) if oldest_row is not None else None

            retry_attempts = int(self._get_metric("total_retry_attempts", "0") or "0")
            last_delivered = self._get_metric("last_successful_delivery_at", None)
            last_error = self._get_metric("last_error", None)

            pending_cnt = counts[QueueItemStatus.PENDING.value]
            ratio = round(pending_cnt / self.max_queue_size, 4)

            return QueueStatusSnapshot(
                pending_count=pending_cnt,
                sent_count=counts[QueueItemStatus.SENT.value],
                failed_count=counts[QueueItemStatus.FAILED.value],
                retry_attempts=retry_attempts,
                oldest_pending_timestamp=oldest_ts,
                last_successful_delivery_at=last_delivered,
                max_queue_size=self.max_queue_size,
                warning_threshold_ratio=self.warning_threshold_ratio,
                utilization_ratio=ratio,
                near_capacity=ratio >= self.warning_threshold_ratio,
                queue_full=pending_cnt >= self.max_queue_size,
                db_path=self.db_path,
                last_error=last_error,
            )

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self._lock:
            self._conn.close()
