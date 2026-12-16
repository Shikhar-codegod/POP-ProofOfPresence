"""Non-blocking background delivery worker bridging YOLO edge detection and SQLite spool."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any

from client import DeliveryOutcome, EdgeBackendClient
from offline_queue import (
    OfflineReadingQueue,
    QueueEnqueueResult,
    QueueStatusSnapshot,
)

logger = logging.getLogger("pop.edge.delivery")


class EdgeDeliveryWorker:
    """Asynchronous background worker draining pending readings from OfflineReadingQueue.

    - Detection loop calls `enqueue_reading(...)` and returns immediately without waiting for network I/O.
    - Background daemon thread processes PENDING readings oldest-first with capped exponential backoff.
    - On startup, automatically resumes any PENDING readings left over from previous runs.
    """

    def __init__(
        self,
        client: EdgeBackendClient,
        queue: OfflineReadingQueue,
        initial_backoff_sec: float = 1.0,
        backoff_factor: float = 2.0,
        max_backoff_sec: float = 60.0,
        poll_interval_sec: float = 1.0,
    ) -> None:
        self.client = client
        self.queue = queue
        self.initial_backoff_sec = max(0.05, float(initial_backoff_sec))
        self.backoff_factor = max(1.0, float(backoff_factor))
        self.max_backoff_sec = max(self.initial_backoff_sec, float(max_backoff_sec))
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()

    def compute_backoff_seconds(self, retry_attempt_number: int) -> float:
        """Compute bounded exponential backoff delay in seconds for the Nth retry attempt."""
        exponent = max(0, retry_attempt_number - 1)
        delay = self.initial_backoff_sec * (self.backoff_factor**exponent)
        return float(min(delay, self.max_backoff_sec))

    def start(self) -> None:
        """Start the background delivery thread and immediately trigger recovery of pending rows."""
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.set()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="pop-edge-delivery-worker",
                daemon=True,
            )
            self._thread.start()

        status = self.queue.get_status()
        if status.pending_count > 0:
            logger.info(
                f"Startup queue recovery: found {status.pending_count} PENDING reading(s) "
                f"(oldest @ {status.oldest_pending_timestamp}). Resuming background delivery."
            )

    def enqueue_reading(
        self,
        timestamp: datetime,
        raw_count: int,
        stable_count: int,
        frame_quality: float,
        equipment: dict[str, Any] | None = None,
        reading_uid: str | None = None,
    ) -> QueueEnqueueResult:
        """Build payload once (freezing UTC timestamp) and persist in local SQLite queue."""
        payload = self.client.build_reading_payload(
            timestamp=timestamp,
            raw_count=raw_count,
            stable_count=stable_count,
            frame_quality=frame_quality,
            equipment=equipment,
        )
        return self.enqueue_payload(payload=payload, reading_uid=reading_uid)

    def enqueue_payload(
        self,
        payload: dict[str, Any],
        reading_uid: str | None = None,
        payload_kind: str | None = None,
    ) -> QueueEnqueueResult:
        """Persist pre-built reading or camera-health payload into SQLite and wake delivery thread."""
        result = self.queue.enqueue(payload=payload, reading_uid=reading_uid, payload_kind=payload_kind)
        if result.accepted:
            self._wake_event.set()
        return result

    def enqueue_health(
        self,
        health_payload: dict[str, Any],
        reading_uid: str | None = None,
    ) -> QueueEnqueueResult:
        """Persist a camera-health observation payload in SQLite and wake delivery worker."""
        return self.enqueue_payload(
            payload=health_payload,
            reading_uid=reading_uid,
            payload_kind="camera_health",
        )

    def process_one_due(self, now_epoch: float | None = None) -> bool:
        """Process at most one due PENDING entry from SQLite. Returns True if an entry was attempted."""
        item = self.queue.fetch_next_due(now_epoch=now_epoch)
        if item is None:
            return False

        attempt_time = time.time() if now_epoch is None else now_epoch
        if item.payload_kind == "camera_health":
            target_url = getattr(self.client, "health_url", None)
            result = self.client.post_payload_once(
                item.payload,
                reading_uid=item.reading_uid,
                target_url=target_url,
            )
        else:
            result = self.client.post_payload_once(item.payload, reading_uid=item.reading_uid)

        if result.outcome in (DeliveryOutcome.SENT_CREATED, DeliveryOutcome.SENT_IDEMPOTENT):
            self.queue.mark_sent(item.reading_uid, http_status=result.http_status or 200)
            mode_label = "created" if result.outcome == DeliveryOutcome.SENT_CREATED else "idempotent match"
            logger.info(
                f"Delivered queued reading uid={item.reading_uid} ({mode_label}) "
                f"camera={item.camera_id} @ {item.event_timestamp}"
            )
            return True

        if result.outcome == DeliveryOutcome.RETRYABLE_FAILURE:
            next_attempt_num = item.retry_count + 1
            backoff_sec = self.compute_backoff_seconds(next_attempt_num)
            next_retry_at = attempt_time + backoff_sec
            self.queue.mark_retryable_failure(
                reading_uid=item.reading_uid,
                error_message=result.error_message or "Transient delivery failure",
                next_retry_at=next_retry_at,
                http_status=result.http_status,
            )
            logger.warning(
                f"Retry #{next_attempt_num} scheduled in {backoff_sec:.1f}s for uid={item.reading_uid} "
                f"@ {item.event_timestamp}: {result.error_message}"
            )
            return True

        # Permanent failure (400/401/403/404/422 or invalid client config)
        self.queue.mark_permanent_failure(
            reading_uid=item.reading_uid,
            error_message=result.error_message or "Permanent client rejection",
            http_status=result.http_status,
        )
        logger.error(
            f"Marked reading uid={item.reading_uid} @ {item.event_timestamp} as FAILED "
            f"(HTTP {result.http_status}); payload preserved for manual retry after fix."
        )
        return True

    def drain_available(
        self,
        max_items: int | None = None,
        now_epoch: float | None = None,
    ) -> int:
        """Synchronously process due PENDING readings up to `max_items` (returns attempted count)."""
        processed = 0
        while max_items is None or processed < max_items:
            if not self.process_one_due(now_epoch=now_epoch):
                break
            processed += 1
        return processed

    def requeue_failed(
        self,
        reading_uid: str | None = None,
        include_corrupted: bool = False,
    ) -> int:
        """Manually requeue recoverable FAILED items back to PENDING and wake delivery worker."""
        requeued = self.queue.requeue_failed(
            reading_uid=reading_uid,
            include_corrupted=include_corrupted,
        )
        if requeued > 0:
            self._wake_event.set()
        return requeued

    def get_status(self) -> QueueStatusSnapshot:
        """Return safe diagnostic status snapshot (contains zero credentials)."""
        return self.queue.get_status()

    def _run_loop(self) -> None:
        """Background thread loop delivering due readings without blocking detection."""
        while not self._stop_event.is_set():
            try:
                did_work = self.process_one_due()
            except Exception as exc:  # Defensive boundary so worker thread never dies silently
                logger.exception(f"Unexpected error in EdgeDeliveryWorker loop: {exc}")
                did_work = False

            if did_work:
                continue

            next_delay = self.queue.next_due_delay()
            wait_sec = self.poll_interval_sec if next_delay is None else min(self.poll_interval_sec, max(0.05, next_delay))
            self._wake_event.wait(timeout=wait_sec)
            self._wake_event.clear()

    def stop(self, drain_timeout_sec: float = 0.0) -> QueueStatusSnapshot:
        """Optionally wait up to `drain_timeout_sec` for pending readings, then stop cleanly."""
        if drain_timeout_sec > 0:
            deadline = time.monotonic() + drain_timeout_sec
            self._wake_event.set()
            while time.monotonic() < deadline:
                snap = self.queue.get_status()
                if snap.pending_count == 0:
                    break
                due_delay = self.queue.next_due_delay()
                remaining = deadline - time.monotonic()
                # If backend is down and next backoff exceeds remaining shutdown budget, exit promptly
                if due_delay is not None and due_delay > remaining:
                    break
                time.sleep(min(0.1, max(0.01, remaining)))

        self._stop_event.set()
        self._wake_event.set()
        with self._lifecycle_lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

        return self.queue.get_status()
