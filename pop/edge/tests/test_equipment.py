"""Unit tests for Module 2.5A edge multi-class detection & equipment extraction."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import numpy as np
import pytest

import run_edge
from detector import YOLO11nDetector
from equipment import (
    EquipmentTracker,
    compute_iou,
    summarize_class_detections,
    suppress_cross_class_duplicates,
)


def _fake_yolo_result(detections: list[tuple[float, float, float, float, float, int]]):
    """Build a mock Ultralytics Results object for pixel coords (x1, y1, x2, y2, conf, cls)."""
    result = MagicMock()
    if not detections:
        result.boxes = []
        return [result]

    coords = np.array([[d[0], d[1], d[2], d[3]] for d in detections], dtype=np.float32)
    confs = np.array([d[4] for d in detections], dtype=np.float32)
    clss = np.array([d[5] for d in detections], dtype=np.float32)

    boxes = MagicMock()
    boxes.__len__ = lambda self: len(detections)
    boxes.xyxy.cpu.return_value.numpy.return_value = coords
    boxes.conf.cpu.return_value.numpy.return_value = confs
    boxes.cls.cpu.return_value.numpy.return_value = clss
    result.boxes = boxes
    return [result]


def test_detector_detect_and_multi_class_preserve_person_and_equipment():
    """YOLO11nDetector.detect_multi_class separates person and equipment while detect() preserves person-only."""
    det = YOLO11nDetector.__new__(YOLO11nDetector)
    det.model_path = "yolo11n.pt"
    det.confidence_threshold = 0.35
    det.target_class_id = 0

    fake_frame = np.zeros((480, 640, 3), dtype=np.uint8)
    mock_model = MagicMock()
    # One person (class 0), two chairs (class 56), one monitor tv (class 62)
    mock_model.return_value = _fake_yolo_result(
        [
            (64, 48, 128, 240, 0.90, 0),
            (320, 240, 384, 360, 0.80, 56),
            (400, 240, 464, 360, 0.72, 56),
            (320, 120, 448, 240, 0.85, 62),
        ]
    )
    det._model = mock_model

    multi = det.detect_multi_class(fake_frame, class_ids=[0, 56, 62, 63], confidence_threshold=0.25)
    assert len(multi[0]) == 1
    assert pytest.approx(multi[0][0][:4]) == (0.1, 0.1, 0.2, 0.5)
    assert len(multi[56]) == 2
    assert len(multi[62]) == 1
    assert len(multi[63]) == 0

    # Verify person-only detect() passes only [0] and preserves normalized bbox format
    mock_model.return_value = _fake_yolo_result([(64, 48, 128, 240, 0.90, 0)])
    person_boxes = det.detect(fake_frame)
    assert len(person_boxes) == 1
    assert pytest.approx(person_boxes[0][:4]) == (0.1, 0.1, 0.2, 0.5)
    assert det.detect_multi_class(np.array([]), class_ids=[0, 56]) == {0: [], 56: []}


def test_cross_class_iou_suppresses_overlapping_tv_and_laptop_only():
    """Overlapping tv and laptop box at same screen suppresses lower-conf duplicate, keeping separate objects intact."""
    overlapping_tv = (0.20, 0.20, 0.40, 0.40, 0.86)
    overlapping_laptop = (0.21, 0.21, 0.39, 0.39, 0.51)
    distinct_laptop = (0.60, 0.20, 0.80, 0.40, 0.78)
    chair = (0.22, 0.30, 0.38, 0.60, 0.75)  # Not mutually exclusive with tv/laptop

    assert compute_iou(overlapping_tv, overlapping_laptop) > 0.70

    deduped, suppressed = suppress_cross_class_duplicates(
        {
            "tv": [overlapping_tv],
            "laptop": [overlapping_laptop, distinct_laptop],
            "chair": [chair],
        },
        mutually_exclusive_groups=[("tv", "laptop")],
        iou_threshold=0.50,
    )
    assert suppressed == 1
    assert len(deduped["tv"]) == 1
    assert deduped["laptop"] == [distinct_laptop]
    assert deduped["chair"] == [chair]


def test_confidence_filtering_and_status_classification():
    """Confident (>=0.45), uncertain [0.25, 0.45), and sub-floor (<0.25) boxes yield exact metrics & statuses."""
    boxes_mixed = [
        (0.1, 0.1, 0.2, 0.2, 0.82),
        (0.3, 0.1, 0.4, 0.2, 0.60),
        (0.5, 0.1, 0.6, 0.2, 0.35),  # Uncertain
        (0.7, 0.1, 0.8, 0.2, 0.12),  # Below floor -> ignored
    ]
    res_confident = summarize_class_detections(boxes_mixed, min_confidence=0.45, low_confidence_floor=0.25)
    assert res_confident["raw_count"] == 2
    assert res_confident["low_confidence_count"] == 1
    assert res_confident["mean_confidence"] == pytest.approx(0.71, abs=1e-3)
    assert res_confident["min_confidence"] == pytest.approx(0.60, abs=1e-3)
    assert res_confident["detection_status"] == "DETECTED_CONFIDENT"

    boxes_uncertain = [(0.1, 0.1, 0.2, 0.2, 0.32), (0.3, 0.1, 0.4, 0.2, 0.40)]
    res_low = summarize_class_detections(boxes_uncertain, min_confidence=0.45, low_confidence_floor=0.25)
    assert res_low["raw_count"] == 0
    assert res_low["low_confidence_count"] == 2
    assert res_low["detection_status"] == "LOW_CONFIDENCE"

    res_none = summarize_class_detections([], min_confidence=0.45, low_confidence_floor=0.25)
    assert res_none["raw_count"] == 0
    assert res_none["mean_confidence"] is None
    assert res_none["detection_status"] == "NONE_DETECTED"


def test_equipment_tracker_preserves_raw_classes_and_smooths_spikes():
    """EquipmentTracker preserves tv/laptop separately (never merges into desktop_computer) and applies median filter."""
    tracker = EquipmentTracker(window_k=3, min_confidence=0.45, low_confidence_floor=0.25)

    chair_box_a = (0.4, 0.4, 0.5, 0.6, 0.80)
    chair_box_b = (0.6, 0.4, 0.7, 0.6, 0.78)
    chair_spike_1 = (0.75, 0.4, 0.85, 0.6, 0.70)
    chair_spike_2 = (0.85, 0.4, 0.95, 0.6, 0.68)

    # Frame 1: 2 chairs, 1 tv, 1 distinct laptop
    p1 = tracker.process_frame(
        {
            56: [chair_box_a, chair_box_b],
            62: [(0.1, 0.1, 0.2, 0.2, 0.88)],
            63: [(0.8, 0.1, 0.9, 0.2, 0.77)],
        }
    )
    assert p1["schema_version"] == "2.0"
    assert set(p1["observations"].keys()) == {"chair", "laptop", "tv"}
    assert "desktop_computer" not in p1["observations"]
    assert p1["observations"]["chair"]["count"] == 2
    assert p1["observations"]["tv"]["count"] == 1
    assert p1["observations"]["laptop"]["count"] == 1

    # Frame 2: transient hallucination spike to 4 chairs -> median([2, 4]) = 3
    tracker.process_frame({56: [chair_box_a, chair_box_b, chair_spike_1, chair_spike_2], 62: [], 63: []})
    # Frame 3: back to 2 chairs -> median([2, 4, 2]) = 2!
    p3 = tracker.process_frame({56: [chair_box_a, chair_box_b], 62: [], 63: []})
    assert p3["observations"]["chair"]["raw_count"] == 2
    assert p3["observations"]["chair"]["count"] == 2

    tracker.reset()


def test_run_pipeline_emits_equipment_and_preserves_person_counting(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """run_edge.run_pipeline passes structured equipment telemetry while preserving person counting."""
    cfg_path = tmp_path / "edge_cfg.yaml"
    csv_out = tmp_path / "readings.csv"
    plot_out = tmp_path / "timeline.png"
    cfg_path.write_text(
        f"""
detection:
  model_path: "yolo11n.pt"
  confidence_threshold: 0.35
  target_class_id: 0
sampling:
  interval_sec: 2
  max_frames: 2
counting:
  rolling_window_k: 3
  trainer_exclusion_mode: "zone"
  trainer_zone:
    x_min: 0.0
    y_min: 0.0
    x_max: 0.35
    y_max: 0.50
backend:
  url: "http://mock-backend/api/v1/readings"
  device_key: "devkey_test"
  centre_id: "a1000000-0000-4000-8000-000000000001"
  camera_id: "fd38f22b-3065-4f94-a354-0255739d54d0"
equipment:
  enabled: true
  model_version: "coco-80-v1"
  min_confidence: 0.45
  low_confidence_floor: 0.25
  cross_class_iou_threshold: 0.50
  classes:
    56: "chair"
    62: "tv"
    63: "laptop"
  mutually_exclusive_groups:
    - ["tv", "laptop"]
output:
  csv_path: "{csv_out.as_posix()}"
  plot_path: "{plot_out.as_posix()}"
  save_annotated_video: false
""",
        encoding="utf-8",
    )

    class _StubDetector:
        def __init__(self, **kwargs):
            pass

        def detect_multi_class(self, frame, class_ids, confidence_threshold=None):
            return {
                # 1 person inside trainer zone (0.15, 0.25), 2 students outside, 1 weak person (0.28 < 0.35)
                0: [
                    (0.10, 0.15, 0.20, 0.35, 0.90),
                    (0.50, 0.40, 0.60, 0.70, 0.85),
                    (0.70, 0.40, 0.80, 0.70, 0.80),
                    (0.85, 0.40, 0.95, 0.70, 0.28),
                ],
                56: [(0.50, 0.50, 0.58, 0.75, 0.72), (0.70, 0.50, 0.78, 0.75, 0.68)],
                62: [(0.52, 0.30, 0.60, 0.45, 0.81)],
                63: [],
            }

    posted_payloads = []

    class _StubClient:
        def __init__(self, **kwargs):
            self.backend_url = kwargs["backend_url"]

        def post_reading(self, **kwargs):
            posted_payloads.append(kwargs)
            return {"id": "stub-reading"}

    def _fake_sampler(**kwargs):
        frame = np.ones((120, 160, 3), dtype=np.uint8) * 128
        yield datetime(2026, 11, 21, 9, 0, 0, tzinfo=UTC), frame, 0.0
        yield datetime(2026, 11, 21, 9, 0, 2, tzinfo=UTC), frame, 2.0

    monkeypatch.setattr(run_edge, "YOLO11nDetector", _StubDetector)
    monkeypatch.setattr(run_edge, "EdgeBackendClient", _StubClient)
    monkeypatch.setattr(run_edge, "sample_video_frames", _fake_sampler)

    dummy_video = tmp_path / "dummy.mp4"
    dummy_video.write_bytes(b"placeholder")

    records = run_edge.run_pipeline(
        config_path=str(cfg_path),
        video_path=str(dummy_video),
        no_post=False,
        save_video_override=False,
    )

    assert len(records) == 2
    assert len(posted_payloads) == 2
    # Person counting untouched: 3 boxes >= 0.35 (1 trainer excluded -> stable 2)
    assert records[0]["raw_count"] == 3
    assert records[0]["stable_count"] == 2
    # Equipment telemetry posted cleanly with separate raw classes
    eq = posted_payloads[0]["equipment"]
    assert eq["schema_version"] == "2.0"
    assert eq["observations"]["chair"]["count"] == 2
    assert eq["observations"]["tv"]["count"] == 1
    assert eq["observations"]["laptop"]["count"] == 0
