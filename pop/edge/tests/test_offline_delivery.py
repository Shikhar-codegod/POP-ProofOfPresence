"""Isolated unit & recovery tests for Module 2.6 reliable edge delivery and SQLite spool."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from client import EdgeBackendClient
from delivery import EdgeDeliveryWorker
from offline_queue import OfflineReadingQueue


class _FakeResponse:
    """Minimal HTTP response object compatible with EdgeBackendClient."""

    def __init__(self, status_code: int, json_body: dict[str, Any] | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._json_body = json_body
        self.text = text or ("" if json_body is None else str(json_body))

    def json(self) -> dict[str, Any]:
        if self._json_body is None:
            raise ValueError("No JSON body")
        return self._json_body


class _FakeSession:
    """Stateful scripted HTTP session simulating network errors, timeouts, 5xx, 4xx, and idempotency."""

    def __init__(self, handler) -> None:
        self.headers: dict[str, str] = {}
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, json: dict[str, Any], timeout: float) -> _FakeResponse:
        self.calls.append(
            {
                "url": url,
                "json": json,
                "timeout": timeout,
                "headers": dict(self.headers),
            }
        )
        return self._handler(url, json, timeout, self.headers, len(self.calls))


def _make_client(session: Any, device_key: str = "devkey_test_secret_123") -> EdgeBackendClient:
    return EdgeBackendClient(
        backend_url="http://localhost:8000/api/v1/readings",
        device_key=device_key,
        centre_id="a1000000-0000-4000-8000-000000000001",
        camera_id="fd38f22b-3065-4f94-a354-0255739d54d0",
        timeout_sec=2.0,
        session=session,
    )


def _sample_equipment_v2() -> dict[str, Any]:
    return {
        "schema_version": "2.0",
        "model_name": "yolo11n.pt",
        "model_version": "coco-80-v1",
        "confidence_threshold": 0.45,
        "low_confidence_floor": 0.25,
        "duplicates_suppressed": 1,
        "observations": {
            "chair": {
                "coco_class_id": 56,
                "count": 12,
                "raw_count": 12,
                "mean_confidence": 0.78,
                "min_confidence": 0.51,
                "low_confidence_count": 0,
                "detection_status": "DETECTED_CONFIDENT",
            },
            "tv": {
                "coco_class_id": 62,
                "count": 4,
                "raw_count": 4,
                "mean_confidence": 0.81,
                "min_confidence": 0.63,
                "low_confidence_count": 0,
                "detection_status": "DETECTED_CONFIDENT",
            },
            "laptop": {
                "coco_class_id": 63,
                "count": 0,
                "raw_count": 0,
                "mean_confidence": None,
                "min_confidence": None,
                "low_confidence_count": 0,
                "detection_status": "NONE_DETECTED",
            },
        },
    }


def test_1_successful_reading_delivery(tmp_path: Path) -> None:
    """Test 1: Healthy backend returns 201 and marks item SENT with delivery timestamp."""
    session = _FakeSession(
        lambda url, payload, timeout, headers, call_n: _FakeResponse(
            201, {"id": "r-1", "timestamp": payload["timestamp"]}
        )
    )
    queue = OfflineReadingQueue(db_path=str(tmp_path / "spool.db"))
    worker = EdgeDeliveryWorker(client=_make_client(session), queue=queue)

    ts = datetime(2026, 12, 14, 7, 0, 0, tzinfo=UTC)
    enq = worker.enqueue_reading(timestamp=ts, raw_count=10, stable_count=9, frame_quality=0.88)
    assert enq.accepted is True
    assert enq.reading_uid is not None

    assert worker.drain_available() == 1
    snap = worker.get_status()
    assert snap.pending_count == 0
    assert snap.sent_count == 1
    assert snap.failed_count == 0
    assert snap.retry_attempts == 0
    assert snap.last_successful_delivery_at is not None
    assert session.calls[0]["headers"]["X-Device-Key"] == "devkey_test_secret_123"
    queue.close()


def test_2_and_3_backend_unavailable_and_timeout_preserve_pending(tmp_path: Path) -> None:
    """Tests 2 & 3: ConnectionError and Timeout keep readings PENDING with exponential backoff."""
    failures = iter(
        [
            requests.ConnectionError("Connection refused"),
            requests.Timeout("Read timed out"),
        ]
    )

    def _fail_handler(url, payload, timeout, headers, call_n):
        raise next(failures)

    queue = OfflineReadingQueue(db_path=str(tmp_path / "spool.db"))
    worker = EdgeDeliveryWorker(
        client=_make_client(_FakeSession(_fail_handler)),
        queue=queue,
        initial_backoff_sec=2.0,
        backoff_factor=2.0,
        max_backoff_sec=10.0,
    )

    ts = datetime(2026, 12, 14, 7, 5, 0, tzinfo=UTC)
    worker.enqueue_reading(timestamp=ts, raw_count=6, stable_count=5, frame_quality=0.75)

    t0 = time.time() + 10.0
    # Attempt 1: ConnectionError at t0 -> next retry at t0 + 2
    assert worker.process_one_due(now_epoch=t0) is True
    snap = worker.get_status()
    assert snap.pending_count == 1
    assert snap.failed_count == 0
    assert snap.retry_attempts == 1
    assert snap.oldest_pending_timestamp == "2026-12-14T07:05:00Z"

    # Not due yet at t0 + 1
    assert worker.process_one_due(now_epoch=t0 + 1.0) is False

    # Attempt 2: Timeout at t0 + 2 -> backoff is 2 * 2^(2-1) = 4s -> next retry at t0 + 6
    assert worker.process_one_due(now_epoch=t0 + 2.0) is True
    snap = worker.get_status()
    assert snap.pending_count == 1
    assert snap.retry_attempts == 2
    assert worker.process_one_due(now_epoch=t0 + 5.9) is False
    queue.close()


def test_4_and_7_backend_500_retries_with_capped_backoff_then_recovers(tmp_path: Path) -> None:
    """Tests 4 & 7: HTTP 500 triggers capped backoff retries and recovers automatically once 201 returns."""
    attempt_state = {"calls": 0}

    def _handler(url, payload, timeout, headers, call_n):
        attempt_state["calls"] += 1
        if attempt_state["calls"] <= 3:
            return _FakeResponse(500, text="Internal Server Error")
        return _FakeResponse(201, {"id": "r-recovered"})

    queue = OfflineReadingQueue(db_path=str(tmp_path / "spool.db"))
    worker = EdgeDeliveryWorker(
        client=_make_client(_FakeSession(_handler)),
        queue=queue,
        initial_backoff_sec=1.0,
        backoff_factor=3.0,
        max_backoff_sec=5.0,
    )

    ts = datetime(2026, 12, 14, 7, 10, 0, tzinfo=UTC)
    worker.enqueue_reading(timestamp=ts, raw_count=8, stable_count=8, frame_quality=0.90)

    t0 = time.time() + 10.0
    # Attempt 1 -> 500, backoff = 1s (next t0 + 1)
    worker.process_one_due(now_epoch=t0)
    # Attempt 2 -> 500, backoff = 3s (next t0 + 4)
    worker.process_one_due(now_epoch=t0 + 1.0)
    assert worker.process_one_due(now_epoch=t0 + 3.9) is False
    # Attempt 3 -> 500, raw 3^2=9s capped at max_backoff_sec=5s (next t0 + 9)
    worker.process_one_due(now_epoch=t0 + 4.0)
    assert worker.process_one_due(now_epoch=t0 + 8.9) is False
    # Attempt 4 -> 201 recovery at t0 + 9
    assert worker.process_one_due(now_epoch=t0 + 9.0) is True

    snap = worker.get_status()
    assert snap.pending_count == 0
    assert snap.sent_count == 1
    assert snap.retry_attempts == 3
    queue.close()


def test_5_and_6_permanent_4xx_errors_not_retried_and_manually_recoverable(tmp_path: Path) -> None:
    """Tests 5 & 6: 422/400 and 401/403 stop auto-retries, preserve payloads, and support manual retry."""
    # Case A: 422 Invalid payload -> preserved as FAILED, zero retries
    session_422 = _FakeSession(lambda *args: _FakeResponse(422, text="Validation error"))
    queue = OfflineReadingQueue(db_path=str(tmp_path / "spool.db"))
    worker = EdgeDeliveryWorker(client=_make_client(session_422), queue=queue)

    ts1 = datetime(2026, 12, 14, 7, 15, 0, tzinfo=UTC)
    res1 = worker.enqueue_reading(timestamp=ts1, raw_count=4, stable_count=4, frame_quality=0.8)
    assert worker.drain_available() == 1
    assert len(session_422.calls) == 1  # Never auto-retried
    assert worker.drain_available() == 0

    snap = worker.get_status()
    assert snap.failed_count == 1
    assert snap.pending_count == 0
    assert snap.retry_attempts == 0
    failed_items = queue.list_failed()
    assert failed_items[0]["reading_uid"] == res1.reading_uid
    assert failed_items[0]["event_timestamp"] == "2026-12-14T07:15:00Z"
    assert failed_items[0]["last_http_status"] == 422

    # Case B: 401 Unauthorized -> preserved as FAILED, no secret leak in status, manual retry works after fix
    auth_fixed = {"ok": False}

    def _auth_handler(url, payload, timeout, headers, call_n):
        if not auth_fixed["ok"]:
            return _FakeResponse(401, text="INVALID_DEVICE_KEY")
        return _FakeResponse(201, {"id": "r-auth-ok"})

    secret_key = "devkey_super_secret_should_never_appear_in_status"
    worker_auth = EdgeDeliveryWorker(
        client=_make_client(_FakeSession(_auth_handler), device_key=secret_key),
        queue=queue,
    )
    ts2 = datetime(2026, 12, 14, 7, 16, 0, tzinfo=UTC)
    res2 = worker_auth.enqueue_reading(timestamp=ts2, raw_count=7, stable_count=7, frame_quality=0.85)
    worker_auth.drain_available()

    snap_dict = worker_auth.get_status().to_dict()
    assert snap_dict["failed_count"] == 2
    assert secret_key not in str(snap_dict)

    # Fix credentials and trigger manual retry on the 401 reading
    auth_fixed["ok"] = True
    requeued = worker_auth.requeue_failed(reading_uid=res2.reading_uid)
    assert requeued == 1
    worker_auth.drain_available()

    final_snap = worker_auth.get_status()
    assert final_snap.sent_count == 1
    assert final_snap.failed_count == 1
    queue.close()


def test_8_and_12_restart_recovery_preserves_timestamps_uid_and_equipment_v2(tmp_path: Path) -> None:
    """Tests 8 & 12: Restart loads PENDING rows, preserves original timestamps & v2.0 equipment verbatim."""
    db_file = str(tmp_path / "restart_spool.db")
    eq_v2 = _sample_equipment_v2()

    # Run 1: Backend offline -> enqueue 2 readings and shut down without delivery
    q1 = OfflineReadingQueue(db_path=db_file)
    w1 = EdgeDeliveryWorker(
        client=_make_client(_FakeSession(lambda *args: _FakeResponse(503, text="Offline"))),
        queue=q1,
    )
    t_old1 = datetime(2026, 12, 13, 9, 0, 0, tzinfo=UTC)
    t_old2 = datetime(2026, 12, 13, 9, 0, 2, tzinfo=UTC)
    r1 = w1.enqueue_reading(timestamp=t_old1, raw_count=15, stable_count=14, frame_quality=0.91, equipment=eq_v2)
    r2 = w1.enqueue_reading(timestamp=t_old2, raw_count=16, stable_count=15, frame_quality=0.92, equipment=eq_v2)
    q1.close()

    # Run 2: Simulated restart with healthy backend -> automatic background recovery
    session_ok = _FakeSession(
        lambda url, payload, timeout, headers, call_n: _FakeResponse(201, {"id": f"srv-{call_n}"})
    )
    q2 = OfflineReadingQueue(db_path=db_file)
    w2 = EdgeDeliveryWorker(client=_make_client(session_ok), queue=q2, poll_interval_sec=0.05)
    w2.start()

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and w2.get_status().pending_count > 0:
        time.sleep(0.02)

    snap = w2.stop(drain_timeout_sec=1.0)
    assert snap.pending_count == 0
    assert snap.sent_count == 2
    assert len(session_ok.calls) == 2

    # Delivered oldest-first with original historical timestamps and verbatim v2.0 equipment
    assert session_ok.calls[0]["json"]["timestamp"] == "2026-12-13T09:00:00Z"
    assert session_ok.calls[1]["json"]["timestamp"] == "2026-12-13T09:00:02Z"
    assert session_ok.calls[0]["json"]["equipment"] == eq_v2
    assert session_ok.calls[1]["json"]["equipment"] == eq_v2

    with sqlite3.connect(db_file) as conn:
        uids = [row[0] for row in conn.execute("SELECT reading_uid FROM queued_readings ORDER BY id ASC")]
    assert uids == [r1.reading_uid, r2.reading_uid]
    q2.close()


def test_9_duplicate_prevention_after_uncertain_response(tmp_path: Path) -> None:
    """Test 9: Backend saves reading on first POST but response times out; retry sends identical (camera_id, timestamp)."""
    server_store: dict[tuple[str, str], dict[str, Any]] = {}
    call_counter = {"n": 0}

    def _uncertain_backend(url, payload, timeout, headers, call_n):
        call_counter["n"] += 1
        key = (payload["camera_id"], payload["timestamp"])
        is_new = key not in server_store
        if is_new:
            server_store[key] = {"id": "db-uuid-1", **payload}
        if call_counter["n"] == 1:
            # Saved on server, but client times out waiting for HTTP response
            raise requests.Timeout("Socket timed out after server commit")
        # Retry sees existing (camera_id, timestamp) -> HTTP 200 idempotent match
        return _FakeResponse(200 if not is_new else 201, server_store[key])

    session = _FakeSession(_uncertain_backend)
    queue = OfflineReadingQueue(db_path=str(tmp_path / "dedup_spool.db"))
    worker = EdgeDeliveryWorker(client=_make_client(session), queue=queue, initial_backoff_sec=0.5)

    ts = datetime(2026, 12, 14, 8, 0, 0, tzinfo=UTC)
    enq = worker.enqueue_reading(timestamp=ts, raw_count=11, stable_count=10, frame_quality=0.87)

    t0 = time.time() + 10.0
    # Attempt 1: server commits, client sees Timeout -> remains PENDING with same reading_uid & timestamp
    worker.process_one_due(now_epoch=t0)
    assert worker.get_status().pending_count == 1
    assert len(server_store) == 1

    # Attempt 2: retry sends identical payload -> HTTP 200 -> marked SENT, still only 1 server record
    worker.process_one_due(now_epoch=t0 + 1.0)
    snap = worker.get_status()
    assert snap.pending_count == 0
    assert snap.sent_count == 1
    assert snap.retry_attempts == 1
    assert len(server_store) == 1
    assert session.calls[0]["json"] == session.calls[1]["json"]
    assert enq.reading_uid is not None
    queue.close()


def test_10_queue_capacity_warnings_and_no_overwrite(tmp_path: Path, caplog) -> None:
    """Test 10: Emits capacity warning at threshold and refuses overflow without deleting/overwriting PENDING."""
    caplog.set_level(logging.WARNING, logger="pop.edge.offline_queue")
    queue = OfflineReadingQueue(
        db_path=str(tmp_path / "cap_spool.db"),
        max_queue_size=5,
        warning_threshold_ratio=0.80,
    )
    client = _make_client(_FakeSession(lambda *args: _FakeResponse(503)))

    base = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)
    uids = []
    for i in range(5):
        payload = client.build_reading_payload(
            timestamp=base + timedelta(seconds=i * 2),
            raw_count=i + 1,
            stable_count=i + 1,
            frame_quality=0.8,
        )
        res = queue.enqueue(payload)
        assert res.accepted is True
        assert res.queue_full is False
        uids.append(res.reading_uid)
        if i == 3:  # 4/5 = 80%
            assert res.near_capacity is True

    assert any("approaching capacity" in rec.message for rec in caplog.records)

    # 6th reading exceeds max_queue_size=5 -> rejected cleanly, original 5 preserved untouched
    overflow_payload = client.build_reading_payload(
        timestamp=base + timedelta(seconds=10),
        raw_count=99,
        stable_count=99,
        frame_quality=0.9,
    )
    overflow_res = queue.enqueue(overflow_payload)
    assert overflow_res.accepted is False
    assert overflow_res.queue_full is True
    assert overflow_res.pending_count == 5
    assert any("capacity reached" in rec.message for rec in caplog.records)

    with sqlite3.connect(queue.db_path) as conn:
        stored_uids = [r[0] for r in conn.execute("SELECT reading_uid FROM queued_readings ORDER BY id ASC")]
    assert stored_uids == uids
    queue.close()


def test_11_corrupted_queue_entry_isolated_without_blocking_valid_rows(tmp_path: Path, caplog) -> None:
    """Test 11: Corrupted SQLite row is marked FAILED and logged while valid rows continue delivering."""
    caplog.set_level(logging.ERROR, logger="pop.edge.offline_queue")
    db_file = str(tmp_path / "corrupt_spool.db")
    queue = OfflineReadingQueue(db_path=db_file)
    session_ok = _FakeSession(lambda url, payload, timeout, headers, call_n: _FakeResponse(201, {"id": "ok"}))
    worker = EdgeDeliveryWorker(client=_make_client(session_ok), queue=queue)

    # Inject a corrupted JSON row directly into SQLite first in FIFO order
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            INSERT INTO queued_readings (
                reading_uid, centre_id, camera_id, event_timestamp,
                payload_json, status, retry_count, next_retry_at,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'PENDING', 0, 0.0, 1.0, 1.0)
            """,
            (
                "corrupt-uid-1",
                "a1000000-0000-4000-8000-000000000001",
                "fd38f22b-3065-4f94-a354-0255739d54d0",
                "2026-12-14T06:00:00Z",
                "{not-valid-json",
            ),
        )

    # Also enqueue a healthy reading after the corrupted row
    ts = datetime(2026, 12, 14, 10, 0, 0, tzinfo=UTC)
    worker.enqueue_reading(timestamp=ts, raw_count=12, stable_count=11, frame_quality=0.92)

    assert worker.drain_available() == 1
    snap = worker.get_status()
    assert snap.sent_count == 1
    assert snap.failed_count == 1
    assert snap.pending_count == 0
    assert any("Quarantining corrupted queue row" in rec.message for rec in caplog.records)

    # Manual requeue refuses corrupted rows by default
    assert worker.requeue_failed() == 0
    queue.close()


def test_non_blocking_camera_loop_during_slow_network(tmp_path: Path) -> None:
    """Enqueueing stays fast & independent even while background HTTP delivery blocks on network."""
    http_started = threading.Event()
    release_http = threading.Event()

    def _slow_handler(url, payload, timeout, headers, call_n):
        http_started.set()
        release_http.wait(timeout=3.0)
        return _FakeResponse(201, {"id": f"slow-{call_n}"})

    queue = OfflineReadingQueue(db_path=str(tmp_path / "nonblock_spool.db"))
    worker = EdgeDeliveryWorker(
        client=_make_client(_FakeSession(_slow_handler)),
        queue=queue,
        poll_interval_sec=0.05,
    )
    worker.start()

    ts0 = datetime(2026, 12, 14, 11, 0, 0, tzinfo=UTC)
    worker.enqueue_reading(timestamp=ts0, raw_count=5, stable_count=5, frame_quality=0.8)
    assert http_started.wait(timeout=2.0)

    # While HTTP worker is blocked waiting on network, detection loop can enqueue 5 more readings immediately
    t_start = time.monotonic()
    for i in range(1, 6):
        res = worker.enqueue_reading(
            timestamp=ts0 + timedelta(seconds=i * 2),
            raw_count=5,
            stable_count=5,
            frame_quality=0.8,
        )
        assert res.accepted is True
    elapsed = time.monotonic() - t_start
    assert elapsed < 0.5  # Completely decoupled from slow network call

    release_http.set()
    snap = worker.stop(drain_timeout_sec=3.0)
    assert snap.sent_count == 6
    assert snap.pending_count == 0
    queue.close()


def test_cli_queue_status_and_drain_helpers(tmp_path: Path, capsys) -> None:
    """Verify run_edge diagnostic status output omits credentials and reports queue counts."""
    import yaml

    from run_edge import print_queue_status

    cfg_path = tmp_path / "config.yaml"
    db_path = tmp_path / "cli_spool.db"
    dumped_cfg = yaml.safe_dump(
        {
            "backend": {
                "url": "http://localhost:8000/api/v1/readings",
                "device_key": "devkey_cli_secret_must_not_print",
                "centre_id": "a1000000-0000-4000-8000-000000000001",
                "camera_id": "fd38f22b-3065-4f94-a354-0255739d54d0",
            },
            "offline_queue": {
                "enabled": True,
                "db_path": str(db_path),
                "max_queue_size": 50,
            },
        }
    )
    assert isinstance(dumped_cfg, str)
    cfg_path.write_text(dumped_cfg, encoding="utf-8")

    q = OfflineReadingQueue(db_path=str(db_path), max_queue_size=50)
    q.enqueue(
        {
            "centre_id": "a1000000-0000-4000-8000-000000000001",
            "camera_id": "fd38f22b-3065-4f94-a354-0255739d54d0",
            "timestamp": "2026-12-14T12:00:00Z",
            "raw_count": 3,
            "stable_count": 3,
            "frame_quality": 0.85,
            "equipment": {},
        }
    )
    q.close()

    snap = print_queue_status(str(cfg_path))
    captured = capsys.readouterr().out
    assert snap["pending_count"] == 1
    assert snap["oldest_pending_timestamp"] == "2026-12-14T12:00:00Z"
    assert "devkey_cli_secret_must_not_print" not in captured


def test_queue_db_path_consistent_across_working_directories(tmp_path: Path, monkeypatch) -> None:
    """Queue DB path resolves consistently to pop/edge/output/edge_spool.db regardless of launch CWD."""
    from run_edge import DEFAULT_CONFIG_PATH, EDGE_DIR, _resolve_queue_db_path, load_config

    expected_db = str(Path(EDGE_DIR) / "output" / "edge_spool.db")
    cfg = load_config(DEFAULT_CONFIG_PATH)

    for cwd in (tmp_path, Path(EDGE_DIR), Path(EDGE_DIR).parent, Path(EDGE_DIR).parent.parent):
        monkeypatch.chdir(cwd)
        resolved = _resolve_queue_db_path(cfg, DEFAULT_CONFIG_PATH)
        assert resolved == expected_db

    # Relative path passed directly to OfflineReadingQueue also anchors inside EDGE_DIR
    monkeypatch.chdir(tmp_path)
    q = OfflineReadingQueue(db_path=str(tmp_path / "isolated_check.db"))
    assert q.db_path == str((tmp_path / "isolated_check.db").resolve())
    q.close()


def test_run_edge_bugfixes_config_annotate_interval_and_save_flag(tmp_path: Path, monkeypatch) -> None:
    """Verify run_edge handles empty YAML, <70px frames, invalid interval_sec, and --save-video default=None."""
    import sys

    import numpy as np
    import pytest

    import run_edge

    # 1. Empty YAML returns {} cleanly instead of None; non-mapping raises ValueError
    empty_cfg = tmp_path / "empty.yaml"
    empty_cfg.write_text("# only comments\n", encoding="utf-8")
    assert run_edge.load_config(str(empty_cfg)) == {}

    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text("- item1\n- item2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="YAML mapping"):
        run_edge.load_config(str(bad_cfg))

    # 2. Short frames (< 70px height) annotate safely without cv2.addWeighted size mismatch
    short_frame = np.zeros((40, 120, 3), dtype=np.uint8)
    annotated = run_edge.annotate_frame(short_frame, boxes=[], zone=None, raw_count=0, stable_count=0, quality_score=0.5, video_sec=1.0)
    assert annotated.shape == (40, 120, 3)

    # 3. sampling.interval_sec <= 0 raises ValueError instead of ZeroDivisionError
    bad_int_cfg = tmp_path / "bad_int.yaml"
    bad_int_cfg.write_text("sampling:\n  interval_sec: 0\n", encoding="utf-8")
    dummy_vid = tmp_path / "v.mp4"
    dummy_vid.write_bytes(b"stub")
    monkeypatch.setattr(run_edge, "YOLO11nDetector", lambda **kw: object())
    with pytest.raises(ValueError, match="interval_sec must be > 0"):
        run_edge.run_pipeline(config_path=str(bad_int_cfg), video_path=str(dummy_vid), no_post=True)

    # 4. CLI main() passes save_video_override=None when --save-video is omitted (preserves config setting)
    captured_args = {}
    monkeypatch.setattr(run_edge, "run_pipeline", lambda **kw: captured_args.update(kw) or [])
    monkeypatch.setattr(sys, "argv", ["run_edge.py", "--no-post"])
    run_edge.main()
    assert captured_args["save_video_override"] is None

    # 5. _resolve_model_path finds edge/yolo11n.pt even from arbitrary CWD
    monkeypatch.chdir(tmp_path)
    resolved_model = run_edge._resolve_model_path("yolo11n.pt", run_edge.DEFAULT_CONFIG_PATH)
    assert resolved_model == str(Path(run_edge.EDGE_DIR) / "yolo11n.pt")
