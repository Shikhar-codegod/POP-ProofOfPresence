"""HTTP telemetry client for edge gateways to transmit readings to POP backend."""

from __future__ import annotations

import enum
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import requests

logger = logging.getLogger("pop.edge.client")

RETRYABLE_CLIENT_HTTP_CODES = frozenset({408, 429})


class DeliveryOutcome(str, enum.Enum):
    """Classified outcome of a single HTTP POST attempt to /api/v1/readings."""

    SENT_CREATED = "SENT_CREATED"
    SENT_IDEMPOTENT = "SENT_IDEMPOTENT"
    RETRYABLE_FAILURE = "RETRYABLE_FAILURE"
    PERMANENT_FAILURE = "PERMANENT_FAILURE"


@dataclass(frozen=True)
class DeliveryAttemptResult:
    """Result returned by a single non-blocking HTTP ingestion attempt."""

    outcome: DeliveryOutcome
    http_status: int | None = None
    response_json: dict[str, Any] | None = None
    error_message: str | None = None


class EdgeBackendClient:
    """HTTP client responsible for dispatching aggregated telemetry to the central POP API.

    Features:
    - Custom X-Device-Key authentication header.
    - Reuses backend (camera_id, timestamp) idempotency constraint (`uq_readings_camera_timestamp`).
    - Classifies transient (network/timeout/5xx/408/429) vs permanent (400/401/403/404/422) errors.
    """

    def __init__(
        self,
        backend_url: str,
        device_key: str,
        centre_id: str,
        camera_id: str,
        max_retries: int = 4,
        backoff_factor: float = 1.5,
        max_backoff_sec: float = 60.0,
        timeout_sec: float = 8.0,
        session: requests.Session | None = None,
        health_url: str | None = None,
    ) -> None:
        """Initialize the edge HTTP client."""
        self.backend_url = backend_url.rstrip("/")
        if health_url and health_url.strip():
            self.health_url = health_url.strip().rstrip("/")
        elif self.backend_url.endswith("/readings"):
            self.health_url = self.backend_url[: -len("/readings")] + "/camera-health"
        else:
            self.health_url = f"{self.backend_url}/camera-health"
        self.device_key = device_key.strip()
        self.centre_id = centre_id.strip()
        self.camera_id = camera_id.strip()
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.max_backoff_sec = max_backoff_sec
        self.timeout_sec = timeout_sec

        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "Content-Type": "application/json",
                "User-Agent": "POP-EdgeGateway/1.0.0",
                "X-Device-Key": self.device_key,
            }
        )

    def build_reading_payload(
        self,
        timestamp: datetime,
        raw_count: int,
        stable_count: int,
        frame_quality: float,
        equipment: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Construct validated JSON payload conforming to POP API Contract."""
        if timestamp.tzinfo is None:
            ts_utc = timestamp.replace(tzinfo=UTC)
        else:
            ts_utc = timestamp.astimezone(UTC)

        return {
            "centre_id": self.centre_id,
            "camera_id": self.camera_id,
            "timestamp": ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "raw_count": raw_count,
            "stable_count": stable_count,
            "equipment": equipment or {},
            "frame_quality": float(round(frame_quality, 3)),
        }

    def post_payload_once(
        self,
        payload: dict[str, Any],
        reading_uid: str | None = None,
        target_url: str | None = None,
    ) -> DeliveryAttemptResult:
        """Attempt a single non-sleeping HTTP POST of a reading or camera-health payload."""
        post_url = target_url.rstrip("/") if target_url else self.backend_url
        uid_label = f" uid={reading_uid}" if reading_uid else ""
        try:
            response = self._session.post(
                post_url,
                json=payload,
                timeout=self.timeout_sec,
            )

            if response.status_code in (200, 201):
                try:
                    res_json = response.json()
                except ValueError:
                    res_json = {}
                outcome = (
                    DeliveryOutcome.SENT_CREATED
                    if response.status_code == 201
                    else DeliveryOutcome.SENT_IDEMPOTENT
                )
                status_text = "created" if response.status_code == 201 else "idempotent match"
                logger.debug(
                    f"Delivered reading ({status_text}){uid_label} for camera {payload.get('camera_id')} "
                    f"@ {payload.get('timestamp')}"
                )
                return DeliveryAttemptResult(
                    outcome=outcome,
                    http_status=response.status_code,
                    response_json=res_json,
                )

            body_preview = (response.text or "")[:300]
            if response.status_code in RETRYABLE_CLIENT_HTTP_CODES or response.status_code >= 500:
                msg = f"Transient HTTP {response.status_code} from {post_url}: {body_preview}"
                return DeliveryAttemptResult(
                    outcome=DeliveryOutcome.RETRYABLE_FAILURE,
                    http_status=response.status_code,
                    error_message=msg,
                )

            if 400 <= response.status_code < 500:
                msg = f"Permanent client error HTTP {response.status_code}: {body_preview}"
                logger.error(f"Non-retryable client rejection{uid_label}: {msg}")
                return DeliveryAttemptResult(
                    outcome=DeliveryOutcome.PERMANENT_FAILURE,
                    http_status=response.status_code,
                    error_message=msg,
                )

            msg = f"Unexpected HTTP status {response.status_code}: {body_preview}"
            return DeliveryAttemptResult(
                outcome=DeliveryOutcome.RETRYABLE_FAILURE,
                http_status=response.status_code,
                error_message=msg,
            )

        except (requests.ConnectionError, requests.Timeout) as exc:
            return DeliveryAttemptResult(
                outcome=DeliveryOutcome.RETRYABLE_FAILURE,
                error_message=f"Network failure ({type(exc).__name__}): {exc}",
            )
        except requests.exceptions.InvalidURL as exc:
            return DeliveryAttemptResult(
                outcome=DeliveryOutcome.PERMANENT_FAILURE,
                error_message=f"Invalid backend URL configuration: {exc}",
            )
        except requests.RequestException as exc:
            return DeliveryAttemptResult(
                outcome=DeliveryOutcome.RETRYABLE_FAILURE,
                error_message=f"HTTP transport error ({type(exc).__name__}): {exc}",
            )
        except Exception as exc:
            return DeliveryAttemptResult(
                outcome=DeliveryOutcome.PERMANENT_FAILURE,
                error_message=f"Unexpected client error ({type(exc).__name__}): {exc}",
            )

    def post_health(self, health_payload: dict[str, Any]) -> dict[str, Any] | None:
        """Synchronous helper dispatching camera-health telemetry with bounded retries."""
        delay = 1.0
        for attempt in range(1, self.max_retries + 1):
            result = self.post_payload_once(health_payload, target_url=self.health_url)
            if result.outcome in (DeliveryOutcome.SENT_CREATED, DeliveryOutcome.SENT_IDEMPOTENT):
                return result.response_json
            if result.outcome == DeliveryOutcome.PERMANENT_FAILURE:
                return None
            if attempt < self.max_retries:
                time.sleep(delay)
                delay = min(delay * self.backoff_factor, self.max_backoff_sec)
        return None

    def post_reading(
        self,
        timestamp: datetime,
        raw_count: int,
        stable_count: int,
        frame_quality: float,
        equipment: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Synchronous helper with bounded exponential backoff (retained for direct callers)."""
        payload = self.build_reading_payload(
            timestamp=timestamp,
            raw_count=raw_count,
            stable_count=stable_count,
            frame_quality=frame_quality,
            equipment=equipment,
        )

        delay = 1.0
        for attempt in range(1, self.max_retries + 1):
            result = self.post_payload_once(payload)
            if result.outcome in (DeliveryOutcome.SENT_CREATED, DeliveryOutcome.SENT_IDEMPOTENT):
                return result.response_json
            if result.outcome == DeliveryOutcome.PERMANENT_FAILURE:
                return None

            logger.warning(
                f"Attempt {attempt}/{self.max_retries} failed ({result.error_message}). "
                f"Retrying in {delay:.1f}s..."
            )
            if attempt < self.max_retries:
                time.sleep(delay)
                delay = min(delay * self.backoff_factor, self.max_backoff_sec)

        logger.error(
            f"Failed direct post after {self.max_retries} attempts for timestamp {payload['timestamp']}."
        )
        return None
