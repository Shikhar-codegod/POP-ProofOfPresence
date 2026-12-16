"""Isolated unit & queue-recovery tests for Module 2.9 edge camera health and anti-tampering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import cv2
import numpy as np
import pytest

from camera_health import (
    REASON_CAMERA_BLACK_FRAME,
    REASON_CAMERA_BLURRED,
    REASON_CAMERA_LOOP_SUSPECTED,
    REASON_CAMERA_OBSTRUCTED,
    REASON_CAMERA_SCENE_CHANGED,
    REASON_FEED_UNAVAILABLE,
    CameraHealthAnalyzer,
    CameraHealthThresholds,
    build_unavailable_health_observation,
)
from client import EdgeBackendClient
from delivery import EdgeDeliveryWorker
from offline_queue import OfflineReadingQueue

TEST_CENTRE_ID = "a1000000-0000-4000-8000-000000000001"
TEST_CAMERA_ID = "fd38f22b-3065-4f94-a354-0255739d54d0"


def _make_textured_classroom_frame(seed: int = 42, height: int = 240, width: int = 320) -> np.ndarray:
    """Create a rich, realistic high-sharpness synthetic classroom frame."""
    rng = np.random.default_rng(seed)
    base = np.full((height, width, 3), 120, dtype=np.uint8)
    # Desks / chairs checkerboard & edges so Laplacian variance and structure are clear
    for r in range(3):
        for c in range(4):
            y1 = 60 + r * 55
            x1 = 30 + c * 70
            cv2.rectangle(base, (x1, y1), (x1 + 45, y1 + 35), (60 + c * 30, 140 - r * 20, 190), -1)
            cv2.rectangle(base, (x1, y1), (x1 + 45, y1 + 35), (25, 25, 25), 2)
    # Blackboard & projector poster in front
    cv2.rectangle(base, (20, 10), (180, 48), (30, 80, 30), -1)
    cv2.putText(base, f"POP LAB {seed}", (30, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (240, 240, 240), 2)
    noise = rng.integers(-8, 9, size=base.shape, dtype=np.int16)
    return np.clip(base.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def _make_distinct_scene_frame(variant: int) -> np.ndarray:
    """Construct structurally orthogonal scenes for scene-change and multi-frame loop tests."""
    frame = np.full((240, 320, 3), 110, dtype=np.uint8)
    if variant == 1:
        # Left bright stripes + top-right circle cluster
        for x in range(10, 150, 20):
            cv2.rectangle(frame, (x, 20), (x + 10, 210), (235, 50, 50), -1)
        cv2.circle(frame, (240, 60), 40, (250, 230, 40), -1)
        cv2.line(frame, (170, 150), (300, 220), (20, 20, 20), 4)
    elif variant == 2:
        # Horizontal floor bars shifted to opposite quadrants
        for y in range(15, 225, 28):
            cv2.rectangle(frame, (160, y), (305, y + 14), (40, 220, 120), -1)
        cv2.circle(frame, (70, 180), 45, (30, 30, 220), -1)
        cv2.putText(frame, "HALLWAY VIEW", (15, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (250, 250, 250), 2)
    else:
        # Diagonal checkered pattern
        for y in range(0, 240, 30):
            for x in range(0, 320, 30):
                if ((x // 30) + (y // 30)) % 2 == 0:
                    cv2.rectangle(frame, (x, y), (x + 28, y + 28), (230, 230, 230), -1)
                else:
                    cv2.rectangle(frame, (x, y), (x + 28, y + 28), (35, 35, 35), -1)
    return frame


def test_normal_frame_reports_healthy_and_resets_streaks() -> None:
    """Normal classroom frame yields HEALTHY with good brightness, sharpness, and empty alerts."""
    analyzer = CameraHealthAnalyzer()
    frame = _make_textured_classroom_frame(seed=1)
    obs = analyzer.analyze_frame(frame, timestamp=datetime(2026, 12, 15, 9, 0, 0, tzinfo=UTC))

    assert obs.frame_captured is True
    assert obs.health_status == "HEALTHY"
    assert obs.brightness_score > 0.70
    assert obs.sharpness_score > 0.30
    assert obs.black_frame_detected is False
    assert obs.blurred_detected is False
    assert obs.obstruction_suspected is False
    assert obs.scene_change_detected is False
    assert obs.loop_suspected is False
    assert obs.reason_codes == ()


def test_black_frame_hysteresis_ignores_isolated_dark_and_flags_sustained() -> None:
    """Single black frame only warns; >=3 sustained black frames trigger CAMERA_BLACK_FRAME."""
    analyzer = CameraHealthAnalyzer(CameraHealthThresholds(sustained_black_frames=3, sustained_obstruction_frames=3))
    normal = _make_textured_classroom_frame(seed=2)
    black = np.zeros((240, 320, 3), dtype=np.uint8)
    ts0 = datetime(2026, 12, 15, 9, 0, 0, tzinfo=UTC)

    assert analyzer.analyze_frame(normal, ts0).health_status == "HEALTHY"

    # Isolated dark frame -> candidate only, NOT black_frame_detected
    isolated = analyzer.analyze_frame(black, ts0 + timedelta(seconds=2))
    assert isolated.black_frame_candidate is True
    assert isolated.black_frame_detected is False
    assert REASON_CAMERA_BLACK_FRAME not in isolated.reason_codes

    # Normal recovery resets streak
    assert analyzer.analyze_frame(normal, ts0 + timedelta(seconds=4)).health_status == "HEALTHY"

    # 3 consecutive black frames -> sustained CAMERA_BLACK_FRAME
    o1 = analyzer.analyze_frame(black, ts0 + timedelta(seconds=6))
    o2 = analyzer.analyze_frame(black, ts0 + timedelta(seconds=8))
    o3 = analyzer.analyze_frame(black, ts0 + timedelta(seconds=10))
    assert o1.black_frame_detected is False
    assert o2.black_frame_detected is False
    assert o3.black_frame_detected is True
    assert o3.mean_luminance == 0.0
    assert o3.dark_pixel_ratio == 1.0
    assert REASON_CAMERA_BLACK_FRAME in o3.reason_codes


def test_blurred_frames_detected_conservatively_without_false_obstruction_on_mild_blur() -> None:
    """Heavily blurred frames require sustained repetition and distinguish texture from flat cover."""
    analyzer = CameraHealthAnalyzer(
        CameraHealthThresholds(sustained_blur_frames=3, obstruction_texture_std_threshold=10.0)
    )
    normal = _make_textured_classroom_frame(seed=3)
    # Apply heavy Gaussian blur to high-contrast scene (retains overall contrast std > 15 while losing sharp edges)
    blurred = cv2.GaussianBlur(normal, (35, 35), 12.0)
    ts0 = datetime(2026, 12, 15, 9, 5, 0, tzinfo=UTC)

    analyzer.analyze_frame(normal, ts0)
    b1 = analyzer.analyze_frame(blurred, ts0 + timedelta(seconds=2))
    b2 = analyzer.analyze_frame(blurred, ts0 + timedelta(seconds=4))
    b3 = analyzer.analyze_frame(blurred, ts0 + timedelta(seconds=6))

    assert b1.blurred_detected is False
    assert b2.blurred_detected is False
    assert b3.blurred_detected is True
    assert b3.texture_std > 10.0
    assert b3.obstruction_suspected is False
    assert REASON_CAMERA_BLURRED in b3.reason_codes


def test_sustained_uniform_obstruction_triggers_obstructed_flag() -> None:
    """Uniform gray cardboard/cloth over lens produces sustained CAMERA_OBSTRUCTED."""
    analyzer = CameraHealthAnalyzer(CameraHealthThresholds(sustained_obstruction_frames=3))
    normal = _make_textured_classroom_frame(seed=4)
    covered = np.full((240, 320, 3), 115, dtype=np.uint8)
    ts0 = datetime(2026, 12, 15, 9, 10, 0, tzinfo=UTC)

    analyzer.analyze_frame(normal, ts0)
    c1 = analyzer.analyze_frame(covered, ts0 + timedelta(seconds=2))
    c2 = analyzer.analyze_frame(covered, ts0 + timedelta(seconds=4))
    c3 = analyzer.analyze_frame(covered, ts0 + timedelta(seconds=6))

    assert c1.obstruction_suspected is False
    assert c2.obstruction_suspected is False
    assert c3.obstruction_suspected is True
    assert c3.texture_std < 5.0
    assert REASON_CAMERA_OBSTRUCTED in c3.reason_codes


def test_temporary_lighting_change_ignored_while_genuine_scene_change_triggers() -> None:
    """Global lighting shifts stay immune; sustained re-aimed scene raises CAMERA_SCENE_CHANGED."""
    base = _make_textured_classroom_frame(seed=5)
    # Simulate overhead lights dimming/brightening substantially without moving camera
    dimmed = np.clip(base.astype(np.float32) * 0.55, 0, 255).astype(np.uint8)
    brightened = np.clip(base.astype(np.float32) * 1.35 + 25, 0, 255).astype(np.uint8)
    moved_view = _make_distinct_scene_frame(variant=2)

    analyzer = CameraHealthAnalyzer(
        CameraHealthThresholds(scene_change_threshold=0.45, sustained_scene_change_frames=3),
        reference_frame=base,
    )
    ts0 = datetime(2026, 12, 15, 9, 15, 0, tzinfo=UTC)

    for idx, lit_frame in enumerate((dimmed, dimmed, dimmed, brightened, brightened, brightened)):
        obs = analyzer.analyze_frame(lit_frame, ts0 + timedelta(seconds=idx * 2))
        assert obs.scene_change_score < 0.20
        assert obs.scene_change_detected is False
        assert REASON_CAMERA_SCENE_CHANGED not in obs.reason_codes

    # Genuine persistent camera repositioning / new scene
    s1 = analyzer.analyze_frame(moved_view, ts0 + timedelta(seconds=20))
    s2 = analyzer.analyze_frame(moved_view, ts0 + timedelta(seconds=22))
    s3 = analyzer.analyze_frame(moved_view, ts0 + timedelta(seconds=24))
    assert s1.scene_change_score >= 0.45
    assert s1.scene_change_detected is False
    assert s2.scene_change_detected is False
    assert s3.scene_change_detected is True
    assert REASON_CAMERA_SCENE_CHANGED in s3.reason_codes


def test_loop_detection_catches_prerecorded_cycle_without_false_static_alarm() -> None:
    """Multi-frame periodic replay loops trigger CAMERA_LOOP_SUSPECTED; static classrooms stay HEALTHY."""
    thresholds = CameraHealthThresholds(
        scene_change_threshold=0.99,  # Isolate loop detection check
        loop_window_size=12,
        loop_max_period=5,
        loop_min_distinct_states=2,
        loop_min_matches_floor=4,
    )
    ts0 = datetime(2026, 12, 15, 9, 20, 0, tzinfo=UTC)

    # 1. Static classroom with mild sensor noise over 10 frames -> MUST NOT raise loop_suspected
    static_analyzer = CameraHealthAnalyzer(thresholds=thresholds)
    base_static = _make_textured_classroom_frame(seed=10)
    for i in range(10):
        obs = static_analyzer.analyze_frame(base_static, ts0 + timedelta(seconds=i * 2))
        assert obs.loop_suspected is False
        assert REASON_CAMERA_LOOP_SUSPECTED not in obs.reason_codes

    # 2. Prerecorded 3-frame motion loop [A, B, C, A, B, C, A, B, C] -> MUST trigger loop_suspected
    loop_analyzer = CameraHealthAnalyzer(thresholds=thresholds)
    f_a = _make_distinct_scene_frame(1)
    f_b = _make_distinct_scene_frame(2)
    f_c = _make_distinct_scene_frame(3)
    sequence = [f_a, f_b, f_c] * 3
    results = [
        loop_analyzer.analyze_frame(frm, ts0 + timedelta(seconds=i * 2))
        for i, frm in enumerate(sequence)
    ]
    assert results[-1].loop_suspected is True
    assert results[-1].repeated_frame_count >= 4
    assert results[-1].details["loop_period"] == 3
    assert REASON_CAMERA_LOOP_SUSPECTED in results[-1].reason_codes


def test_none_frame_unavailable_and_timestamp_handling(tmp_path: Path) -> None:
    """None/empty frame yields FEED_UNAVAILABLE; missing timestamps normalize to UTC ISO; invalid queue payloads reject."""
    analyzer = CameraHealthAnalyzer()
    unavail = analyzer.analyze_frame(None, timestamp=None)
    assert unavail.frame_captured is False
    assert unavail.health_status == "FEED_UNAVAILABLE"
    assert REASON_FEED_UNAVAILABLE in unavail.reason_codes
    assert unavail.timestamp.endswith("Z")

    naive_dt = datetime(2026, 12, 15, 9, 30, 0)
    direct_unavail = build_unavailable_health_observation(timestamp=naive_dt, detail_reason="Stream dropped")
    assert direct_unavail.timestamp == "2026-12-15T09:30:00Z"

    # Empty/malformed payload missing timestamp must fail OfflineReadingQueue validation
    q = OfflineReadingQueue(db_path=str(tmp_path / "invalid_test.db"))
    with pytest.raises(ValueError):
        q.enqueue(
            {
                "schema_version": "1.0",
                "centre_id": TEST_CENTRE_ID,
                "camera_id": TEST_CAMERA_ID,
                "timestamp": "",
                "health_status": "HEALTHY",
                "frame_quality": 0.9,
                "brightness_score": 0.9,
                "sharpness_score": 0.9,
            },
            payload_kind="camera_health",
        )
    q.close()


def test_offline_queue_persists_and_recovers_camera_health_telemetry(tmp_path: Path) -> None:
    """Camera health payloads survive outage & restart via SQLite spool and deliver to /camera-health."""
    db_path = tmp_path / "health_spool.db"
    analyzer = CameraHealthAnalyzer()
    black = np.zeros((160, 200, 3), dtype=np.uint8)
    capture_ts = datetime(2026, 12, 15, 9, 45, 12, tzinfo=UTC)

    # Trigger sustained black observation on 3rd black frame
    for i in range(3):
        obs = analyzer.analyze_frame(black, capture_ts + timedelta(seconds=i * 2))
    payload = obs.to_payload(centre_id=TEST_CENTRE_ID, camera_id=TEST_CAMERA_ID)
    assert payload["schema_version"] == "1.0"
    assert payload["black_frame_detected"] is True

    # Phase 1: Outage (503) -> persists PENDING in SQLite with exact timestamp and metrics
    sess_down = MagicMock()
    resp_503 = MagicMock(status_code=503, text="Backend unavailable")
    sess_down.post.return_value = resp_503
    client1 = EdgeBackendClient(
        backend_url="http://localhost:8000/api/v1/readings",
        device_key="devkey_secret",
        centre_id=TEST_CENTRE_ID,
        camera_id=TEST_CAMERA_ID,
        session=sess_down,
    )
    assert client1.health_url == "http://localhost:8000/api/v1/camera-health"

    q1 = OfflineReadingQueue(db_path=str(db_path))
    w1 = EdgeDeliveryWorker(client=client1, queue=q1, initial_backoff_sec=0.05, max_backoff_sec=0.1)
    enq = w1.enqueue_health(payload, reading_uid="health-uid-1")
    assert enq.accepted is True
    assert w1.drain_available() == 1
    assert q1.get_status().pending_count == 1
    q1.close()

    # Phase 2: Simulated process restart & backend recovery (201 Created to /api/v1/camera-health)
    posted_urls: list[str] = []
    posted_bodies: list[dict] = []
    sess_up = MagicMock()

    def _ok_post(url, json=None, timeout=None):
        posted_urls.append(url)
        if json is not None:
            posted_bodies.append(json)
        return MagicMock(status_code=201, json=lambda: {"id": "srv-1"}, text="created")

    sess_up.post.side_effect = _ok_post
    client2 = EdgeBackendClient(
        backend_url="http://localhost:8000/api/v1/readings",
        device_key="devkey_secret",
        centre_id=TEST_CENTRE_ID,
        camera_id=TEST_CAMERA_ID,
        session=sess_up,
    )
    q2 = OfflineReadingQueue(db_path=str(db_path))
    w2 = EdgeDeliveryWorker(client=client2, queue=q2, initial_backoff_sec=0.05, max_backoff_sec=0.1)
    assert q2.get_status().pending_count == 1
    assert w2.drain_available(now_epoch=datetime(2030, 1, 1, tzinfo=UTC).timestamp()) == 1
    assert q2.get_status().pending_count == 0
    assert q2.get_status().sent_count == 1
    assert posted_urls == ["http://localhost:8000/api/v1/camera-health"]
    assert posted_bodies[0]["timestamp"] == payload["timestamp"]
    assert posted_bodies[0]["reason_codes"] == payload["reason_codes"]
    q2.close()
