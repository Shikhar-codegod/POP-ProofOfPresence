"""Main edge video analytics execution loop for ProofOfPresence (POP).

Processes video files, executes YOLO person detection, applies trainer exclusion,
computes smoothed rolling median headcount, measures image quality scores,
writes telemetry logs, and generates timeline visualizations.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from typing import Any

import cv2
import numpy as np
import yaml

from camera_health import (
    CameraHealthAnalyzer,
    CameraHealthThresholds,
    build_unavailable_health_observation,
)
from capture import sample_video_frames
from client import EdgeBackendClient
from counter import RollingMedianFilter, compute_headcount, get_box_center, is_point_in_zone
from delivery import EdgeDeliveryWorker
from detector import YOLO11nDetector
from equipment import (
    DEFAULT_COCO_EQUIPMENT_CLASSES,
    DEFAULT_MUTUALLY_EXCLUSIVE_GROUPS,
    EquipmentTracker,
)
from offline_queue import OfflineReadingQueue
from quality import compute_frame_quality

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("pop.edge.runner")

EDGE_DIR = os.path.dirname(os.path.abspath(__file__))
POP_DIR = os.path.dirname(EDGE_DIR)
REPO_ROOT = os.path.dirname(POP_DIR)
DEFAULT_CONFIG_PATH = os.path.join(EDGE_DIR, "config.yaml")


def load_config(config_path: str) -> dict[str, Any]:
    """Load and validate YAML edge configuration file."""
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Configuration file not found at: {config_path}")
    with open(config_path, encoding="utf-8") as f:
        loaded = yaml.safe_load(f)
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Configuration file '{config_path}' must decode to a YAML mapping.")
    logger.info(f"Loaded edge configuration from: {config_path}")
    return loaded


def _resolve_config_path(raw_path: str, config_path: str) -> str:
    """Resolve relative paths consistently without depending on caller working directory."""
    if os.path.isabs(raw_path):
        return os.path.abspath(raw_path)
    normalized = raw_path.replace("\\", "/")
    if normalized.startswith("pop/"):
        return os.path.abspath(os.path.join(REPO_ROOT, normalized))
    config_dir = os.path.dirname(os.path.abspath(config_path))
    return os.path.abspath(os.path.join(config_dir, raw_path))


def _resolve_model_path(raw_model_path: str, config_path: str) -> str:
    """Resolve local YOLO weights relative to config directory or EDGE_DIR when present."""
    if os.path.isabs(raw_model_path):
        return raw_model_path
    cfg_candidate = _resolve_config_path(raw_model_path, config_path)
    if os.path.exists(cfg_candidate):
        return cfg_candidate
    edge_candidate = os.path.abspath(os.path.join(EDGE_DIR, raw_model_path))
    if os.path.exists(edge_candidate):
        return edge_candidate
    return raw_model_path


def generate_timeline_plot(
    records: list[dict[str, Any]],
    output_path: str,
) -> None:
    """Generate and save matplotlib timeline plot comparing raw vs rolling median headcount."""
    if not records:
        logger.warning("No telemetry samples to plot.")
        return

    import matplotlib.pyplot as plt

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

    times = [r["video_time_sec"] for r in records]
    raw_counts = [r["raw_count"] for r in records]
    stable_counts = [r["stable_count"] for r in records]

    plt.figure(figsize=(10, 5), dpi=150)
    plt.plot(times, raw_counts, label="Raw Detection Count", color="#94a3b8", linestyle="--", marker="o", alpha=0.7)
    plt.plot(times, stable_counts, label="Stable Median Count", color="#2563eb", linewidth=2.5, marker="s")

    plt.title("POP Edge Attendance Verification Timeline", fontsize=14, fontweight="bold", pad=12)
    plt.xlabel("Video Timeline (Seconds)", fontsize=11)
    plt.ylabel("Observed Persons", fontsize=11)
    plt.grid(True, linestyle=":", alpha=0.6)
    plt.legend(loc="upper right", frameon=True)
    plt.tight_layout()

    plt.savefig(output_path)
    plt.close()
    logger.info(f"Generated headcount timeline plot saved to: '{output_path}'")


def write_readings_csv(
    records: list[dict[str, Any]],
    output_path: str,
) -> None:
    """Write telemetry samples to CSV file."""
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    fields = ["timestamp", "video_time_sec", "raw_count", "stable_count", "frame_quality"]

    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for r in records:
            ts_val = r["timestamp"]
            ts_str = ts_val.isoformat() if hasattr(ts_val, "isoformat") else str(ts_val)
            writer.writerow(
                {
                    "timestamp": ts_str,
                    "video_time_sec": round(float(r["video_time_sec"]), 2),
                    "raw_count": r["raw_count"],
                    "stable_count": r["stable_count"],
                    "frame_quality": r["frame_quality"],
                }
            )

    logger.info(f"Wrote {len(records)} telemetry records to CSV: '{output_path}'")


def annotate_frame(
    frame: np.ndarray,
    boxes: list[Any],
    zone: dict[str, float] | None,
    raw_count: int,
    stable_count: int,
    quality_score: float,
    video_sec: float,
) -> np.ndarray:
    """Render detection boxes, trainer exclusion zone, and counts onto frame image."""
    annotated = frame.copy()
    h, w = annotated.shape[:2]
    if h == 0 or w == 0:
        return annotated

    # Draw trainer exclusion zone if configured
    if zone:
        zx1, zy1 = int(zone["x_min"] * w), int(zone["y_min"] * h)
        zx2, zy2 = int(zone["x_max"] * w), int(zone["y_max"] * h)
        cv2.rectangle(annotated, (zx1, zy1), (zx2, zy2), (0, 200, 255), 2)
        cv2.putText(
            annotated,
            "TRAINER EXCLUSION ZONE",
            (zx1 + 8, max(15, zy1 + 20)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (0, 200, 255),
            1,
        )

    # Draw person bounding boxes
    for b in boxes:
        x1, y1, x2, y2, conf = b
        px1, py1 = int(x1 * w), int(y1 * h)
        px2, py2 = int(x2 * w), int(y2 * h)
        cx, cy = get_box_center(b)
        in_zone = zone is not None and is_point_in_zone((cx, cy), zone)

        color = (0, 165, 255) if in_zone else (0, 220, 0)
        label = f"Trainer ({conf:.2f})" if in_zone else f"Person ({conf:.2f})"

        cv2.rectangle(annotated, (px1, py1), (px2, py2), color, 2)
        cv2.putText(annotated, label, (px1, max(15, py1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1)

    # Overlay stats HUD bar safely even on low-height test frames
    hud_h = min(70, h)
    hud_bg = np.zeros((hud_h, w, 3), dtype=np.uint8)
    annotated[0:hud_h, 0:w] = cv2.addWeighted(annotated[0:hud_h, 0:w], 0.3, hud_bg, 0.7, 0)

    hud_text = (
        f"POP EDGE | Time: {video_sec:05.1f}s | Raw: {raw_count} | "
        f"Stable: {stable_count} | Quality: {quality_score:.2f}"
    )
    font_scale = 0.65 if hud_h >= 60 else 0.45
    text_y = 42 if hud_h >= 60 else max(15, hud_h - 8)
    cv2.putText(annotated, hud_text, (15, text_y), cv2.FONT_HERSHEY_SIMPLEX, font_scale, (255, 255, 255), 2)

    return annotated


def _resolve_queue_db_path(config: dict[str, Any], config_path: str) -> str:
    """Resolve SQLite queue DB path inside project directory without modifying OS env."""
    q_cfg = config.get("offline_queue", {})
    raw_path = str(q_cfg.get("db_path", "output/edge_spool.db"))
    return _resolve_config_path(raw_path, config_path)


def _build_offline_queue(config: dict[str, Any], config_path: str) -> OfflineReadingQueue:
    """Construct OfflineReadingQueue from edge YAML config."""
    q_cfg = config.get("offline_queue", {})
    return OfflineReadingQueue(
        db_path=_resolve_queue_db_path(config, config_path),
        max_queue_size=int(q_cfg.get("max_queue_size", 10000)),
        warning_threshold_ratio=float(q_cfg.get("warning_threshold_ratio", 0.80)),
    )


def _build_backend_client(config: dict[str, Any]) -> EdgeBackendClient:
    """Construct EdgeBackendClient from edge YAML config."""
    b_cfg = config.get("backend", {})
    q_cfg = config.get("offline_queue", {})
    ch_cfg = config.get("camera_health", {})
    raw_health_url = ch_cfg.get("health_url") if isinstance(ch_cfg, dict) else None
    return EdgeBackendClient(
        backend_url=str(b_cfg.get("url", "http://localhost:8000/api/v1/readings")),
        device_key=str(b_cfg.get("device_key", "")),
        centre_id=str(b_cfg.get("centre_id", "")),
        camera_id=str(b_cfg.get("camera_id", "")),
        max_retries=int(b_cfg.get("max_retries", 4)),
        backoff_factor=float(b_cfg.get("backoff_factor", 1.5)),
        max_backoff_sec=float(q_cfg.get("max_backoff_sec", 60.0)),
        timeout_sec=float(b_cfg.get("timeout_sec", 8.0)),
        health_url=str(raw_health_url) if raw_health_url else None,
    )


def _build_health_analyzer(config: dict[str, Any]) -> CameraHealthAnalyzer:
    """Construct CameraHealthAnalyzer from edge YAML configuration."""
    ch_cfg = config.get("camera_health", {})
    defaults = CameraHealthThresholds()
    thresholds = CameraHealthThresholds(
        black_luma_threshold=float(ch_cfg.get("black_luma_threshold", defaults.black_luma_threshold)),
        black_pixel_intensity=int(ch_cfg.get("black_pixel_intensity", defaults.black_pixel_intensity)),
        black_pixel_ratio_threshold=float(
            ch_cfg.get("black_pixel_ratio_threshold", defaults.black_pixel_ratio_threshold)
        ),
        sustained_black_frames=int(ch_cfg.get("sustained_black_frames", defaults.sustained_black_frames)),
        blur_sharpness_threshold=float(
            ch_cfg.get("blur_sharpness_threshold", defaults.blur_sharpness_threshold)
        ),
        sustained_blur_frames=int(ch_cfg.get("sustained_blur_frames", defaults.sustained_blur_frames)),
        obstruction_texture_std_threshold=float(
            ch_cfg.get("obstruction_texture_std_threshold", defaults.obstruction_texture_std_threshold)
        ),
        sustained_obstruction_frames=int(
            ch_cfg.get("sustained_obstruction_frames", defaults.sustained_obstruction_frames)
        ),
        scene_change_threshold=float(ch_cfg.get("scene_change_threshold", defaults.scene_change_threshold)),
        sustained_scene_change_frames=int(
            ch_cfg.get("sustained_scene_change_frames", defaults.sustained_scene_change_frames)
        ),
        loop_window_size=int(ch_cfg.get("loop_window_size", defaults.loop_window_size)),
        loop_max_period=int(ch_cfg.get("loop_max_period", defaults.loop_max_period)),
        loop_hamming_tolerance=int(ch_cfg.get("loop_hamming_tolerance", defaults.loop_hamming_tolerance)),
        loop_min_distinct_states=int(
            ch_cfg.get("loop_min_distinct_states", defaults.loop_min_distinct_states)
        ),
        loop_min_matches_floor=int(ch_cfg.get("loop_min_matches_floor", defaults.loop_min_matches_floor)),
    )
    return CameraHealthAnalyzer(thresholds=thresholds)


def _build_delivery_worker(
    config: dict[str, Any],
    client: EdgeBackendClient,
    queue: OfflineReadingQueue,
) -> EdgeDeliveryWorker:
    """Construct non-blocking background delivery worker from YAML config."""
    q_cfg = config.get("offline_queue", {})
    return EdgeDeliveryWorker(
        client=client,
        queue=queue,
        initial_backoff_sec=float(q_cfg.get("initial_backoff_sec", 1.0)),
        backoff_factor=float(q_cfg.get("backoff_factor", 2.0)),
        max_backoff_sec=float(q_cfg.get("max_backoff_sec", 60.0)),
        poll_interval_sec=float(q_cfg.get("poll_interval_sec", 1.0)),
    )


def _close_client_session(client: Any) -> None:
    """Safely close underlying HTTP session on shutdown when present."""
    sess = getattr(client, "_session", None)
    if sess is not None and hasattr(sess, "close"):
        sess.close()


def print_queue_status(config_path: str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Read and print local diagnostic queue status without exposing any secrets."""
    config = load_config(config_path)
    queue = _build_offline_queue(config, config_path)
    try:
        snapshot = queue.get_status().to_dict()
        print(json.dumps(snapshot, indent=2))
        return snapshot
    finally:
        queue.close()


def drain_offline_queue(
    config_path: str = DEFAULT_CONFIG_PATH,
    retry_failed: bool = False,
) -> dict[str, Any]:
    """Manually requeue recoverable FAILED items (optional) and drain due PENDING items."""
    config = load_config(config_path)
    queue = _build_offline_queue(config, config_path)
    client = _build_backend_client(config)
    worker = _build_delivery_worker(config, client=client, queue=queue)
    try:
        if retry_failed:
            requeued = worker.requeue_failed()
            logger.info(f"Manual recovery requeued {requeued} FAILED reading(s) back to PENDING.")
        processed = worker.drain_available()
        snapshot = worker.get_status().to_dict()
        logger.info(
            f"Queue drain attempted {processed} item(s). Status: "
            f"pending={snapshot['pending_count']}, sent={snapshot['sent_count']}, "
            f"failed={snapshot['failed_count']}, retry_attempts={snapshot['retry_attempts']}"
        )
        return snapshot
    finally:
        _close_client_session(client)
        queue.close()


def _ensure_synthetic_video(video_path: str) -> None:
    """Generate synthetic classroom clip cleanly regardless of caller CWD."""
    logger.info(f"Input video '{video_path}' does not exist. Auto-generating synthetic test clip...")
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)
    from pop.ml.generate_test_video import generate_classroom_clip

    generate_classroom_clip(output_path=video_path, duration_sec=14)


def run_pipeline(
    config_path: str = DEFAULT_CONFIG_PATH,
    video_path: str | None = None,
    no_post: bool = True,
    save_video_override: bool | None = None,
) -> list[dict[str, Any]]:
    """Execute complete edge person detection and counting pipeline.

    Args:
        config_path: YAML configuration file path.
        video_path: Input video file path (overrides config if provided).
        no_post: If True, skips HTTP POST ingestion to backend.
        save_video_override: Optional override for saving annotated preview video.

    Returns:
        List[Dict[str, Any]]: Array of processed sample records.
    """
    config = load_config(config_path)

    # Resolve video path relative to repo/config cleanly
    if not video_path:
        video_path = _resolve_config_path(
            str(config.get("video_path", "pop/ml/sample_classroom.mp4")),
            config_path,
        )

    if not os.path.exists(video_path):
        _ensure_synthetic_video(video_path)

    # Initialize YOLO detector
    det_cfg = config.get("detection", {})
    model_path = _resolve_model_path(str(det_cfg.get("model_path", "yolo11n.pt")), config_path)
    person_conf_threshold = float(det_cfg.get("confidence_threshold", 0.35))
    target_class_id = int(det_cfg.get("target_class_id", 0))
    detector = YOLO11nDetector(
        model_path=model_path,
        confidence_threshold=person_conf_threshold,
        target_class_id=target_class_id,
    )

    # Initialize Equipment Tracker (Module 2.5A)
    eq_cfg = config.get("equipment", {})
    equipment_enabled = bool(eq_cfg.get("enabled", False))
    equipment_tracker: EquipmentTracker | None = None
    all_target_class_ids: list[int] = [target_class_id]
    inference_conf_floor = person_conf_threshold

    # Initialize Counter and Rolling Filter
    cnt_cfg = config.get("counting", {})
    window_k = int(cnt_cfg.get("rolling_window_k", 5))
    exclusion_mode = str(cnt_cfg.get("trainer_exclusion_mode", "zone"))
    trainer_zone = cnt_cfg.get("trainer_zone", None)
    median_filter = RollingMedianFilter(window_k=window_k)

    if equipment_enabled:
        raw_class_map = eq_cfg.get("classes", DEFAULT_COCO_EQUIPMENT_CLASSES)
        parsed_class_map = {int(k): str(v).strip() for k, v in raw_class_map.items()}
        low_conf_floor = float(eq_cfg.get("low_confidence_floor", 0.25))
        equipment_tracker = EquipmentTracker(
            class_map=parsed_class_map,
            window_k=window_k,
            min_confidence=float(eq_cfg.get("min_confidence", 0.45)),
            low_confidence_floor=low_conf_floor,
            cross_class_iou_threshold=float(eq_cfg.get("cross_class_iou_threshold", 0.50)),
            mutually_exclusive_groups=eq_cfg.get(
                "mutually_exclusive_groups", DEFAULT_MUTUALLY_EXCLUSIVE_GROUPS
            ),
            model_name=model_path,
            model_version=str(eq_cfg.get("model_version", "coco-80-v1")),
        )
        all_target_class_ids = sorted({target_class_id, *equipment_tracker.target_class_ids})
        inference_conf_floor = min(person_conf_threshold, low_conf_floor)

    # Sampling setup
    smp_cfg = config.get("sampling", {})
    interval_sec = float(smp_cfg.get("interval_sec", 2.0))
    if interval_sec <= 0:
        raise ValueError(f"sampling.interval_sec must be > 0 (got {interval_sec}).")
    max_frames = smp_cfg.get("max_frames", None)

    # Output paths resolved cleanly relative to config file directory
    out_cfg = config.get("output", {})
    csv_path = _resolve_config_path(str(out_cfg.get("csv_path", "output/readings.csv")), config_path)
    plot_path = _resolve_config_path(str(out_cfg.get("plot_path", "output/count_timeline.png")), config_path)
    save_video = (
        save_video_override
        if save_video_override is not None
        else bool(out_cfg.get("save_annotated_video", False))
    )
    annotated_path = _resolve_config_path(
        str(out_cfg.get("annotated_video_path", "output/annotated_detection.mp4")),
        config_path,
    )

    # Backend client + non-blocking offline queue worker setup
    q_cfg = config.get("offline_queue", {})
    queue_enabled = bool(q_cfg.get("enabled", True))
    drain_timeout_sec = float(q_cfg.get("shutdown_drain_timeout_sec", 5.0))

    backend_client: EdgeBackendClient | None = None
    offline_queue: OfflineReadingQueue | None = None
    delivery_worker: EdgeDeliveryWorker | None = None

    if not no_post:
        backend_client = _build_backend_client(config)
        logger.info(f"Initialized EdgeBackendClient pointing to: {backend_client.backend_url}")
        if queue_enabled and hasattr(backend_client, "post_payload_once"):
            offline_queue = _build_offline_queue(config, config_path)
            delivery_worker = _build_delivery_worker(config, client=backend_client, queue=offline_queue)
            delivery_worker.start()

    video_writer = None
    processed_records: list[dict[str, Any]] = []
    queue_full_rejections = 0

    ch_cfg = config.get("camera_health", {})
    health_enabled = bool(ch_cfg.get("enabled", True))
    health_analyzer: CameraHealthAnalyzer | None = _build_health_analyzer(config) if health_enabled else None
    b_cfg_ids = config.get("backend", {})
    cfg_centre_id = str(b_cfg_ids.get("centre_id", "")).strip()
    cfg_camera_id = str(b_cfg_ids.get("camera_id", "")).strip()

    logger.info("==========================================================")
    logger.info(" STARTING POP EDGE COUNTING PIPELINE")
    logger.info(f" - Video Source     : {video_path}")
    logger.info(f" - Sampling Interval: {interval_sec}s")
    logger.info(f" - Rolling Window K : {window_k}")
    logger.info(f" - Trainer Policy   : {exclusion_mode}")
    logger.info(f" - Ingest to Backend: {'Disabled (--no-post)' if no_post else 'Enabled'}")
    if not no_post:
        logger.info(
            " - Offline Queue    : "
            + (
                "Enabled (SQLite non-blocking)"
                if delivery_worker is not None
                else "Disabled (direct sync)"
            )
        )
    logger.info("==========================================================")

    try:
        for sample_time, frame, video_sec in sample_video_frames(
            video_path=video_path,
            interval_sec=interval_sec,
            max_frames=max_frames,
        ):
            # 1. Compute frame quality metrics & edge camera-health telemetry
            quality_score, brightness, sharpness = compute_frame_quality(frame)
            health_payload: dict[str, Any] | None = None
            if health_analyzer is not None:
                health_obs = health_analyzer.analyze_frame(frame, timestamp=sample_time)
                if cfg_centre_id and cfg_camera_id:
                    health_payload = health_obs.to_payload(centre_id=cfg_centre_id, camera_id=cfg_camera_id)
                if health_obs.reason_codes:
                    logger.warning(
                        f"Camera health alert @ {video_sec:05.1f}s | Status: {health_obs.health_status} | "
                        f"Reasons: {list(health_obs.reason_codes)}"
                    )

            # 2. Run YOLO detection (single-pass multi-class when equipment detection is enabled)
            equipment_payload: dict[str, Any] = {}
            if equipment_tracker is not None:
                multi_dets = detector.detect_multi_class(
                    frame,
                    class_ids=all_target_class_ids,
                    confidence_threshold=inference_conf_floor,
                )
                boxes = [
                    b for b in multi_dets.get(target_class_id, []) if b[4] >= person_conf_threshold
                ]
                equipment_payload = equipment_tracker.process_frame(multi_dets)
            else:
                boxes = detector.detect(frame)

            raw_count = len(boxes)

            # 3. Apply trainer exclusion policy
            effective_count = compute_headcount(boxes, mode=exclusion_mode, zone=trainer_zone)

            # 4. Smooth count via rolling median filter
            stable_count = median_filter.update(effective_count)

            logger.info(
                f"Frame @ {video_sec:05.1f}s | Raw Detections: {raw_count:2d} | "
                f"After Exclusion: {effective_count:2d} | Stable Count: {stable_count:2d} | "
                f"Quality: {quality_score:.2f}"
            )

            # 5. Enqueue non-blockingly (or post directly when offline queue is disabled)
            posted_reading = None
            queued_for_delivery = False
            reading_uid = None
            queue_full = False
            if delivery_worker is not None:
                enq = delivery_worker.enqueue_reading(
                    timestamp=sample_time,
                    raw_count=raw_count,
                    stable_count=stable_count,
                    frame_quality=quality_score,
                    equipment=equipment_payload,
                )
                queued_for_delivery = enq.accepted
                reading_uid = enq.reading_uid
                queue_full = enq.queue_full
                if queue_full:
                    queue_full_rejections += 1
                if health_payload is not None:
                    h_enq = delivery_worker.enqueue_health(health_payload)
                    if h_enq.queue_full:
                        queue_full_rejections += 1
            elif backend_client is not None:
                posted_reading = backend_client.post_reading(
                    timestamp=sample_time,
                    raw_count=raw_count,
                    stable_count=stable_count,
                    frame_quality=quality_score,
                    equipment=equipment_payload,
                )
                if health_payload is not None and hasattr(backend_client, "post_health"):
                    backend_client.post_health(health_payload)

            record = {
                "timestamp": sample_time,
                "video_time_sec": video_sec,
                "raw_count": raw_count,
                "effective_count": effective_count,
                "stable_count": stable_count,
                "equipment": equipment_payload,
                "camera_health": health_payload,
                "frame_quality": quality_score,
                "brightness": brightness,
                "sharpness": sharpness,
                "posted_to_backend": bool(posted_reading),
                "queued_for_delivery": queued_for_delivery,
                "reading_uid": reading_uid,
                "queue_full": queue_full,
            }
            processed_records.append(record)

            # 6. Handle video annotation output
            if save_video:
                h, w = frame.shape[:2]
                if video_writer is None:
                    os.makedirs(os.path.dirname(os.path.abspath(annotated_path)), exist_ok=True)
                    fourcc = cv2.VideoWriter.fourcc(*"mp4v")
                    fps = max(1, round(1.0 / interval_sec)) if interval_sec <= 1.0 else 2
                    video_writer = cv2.VideoWriter(annotated_path, fourcc, fps, (w, h))

                annotated = annotate_frame(
                    frame=frame,
                    boxes=boxes,
                    zone=trainer_zone if exclusion_mode == "zone" else None,
                    raw_count=raw_count,
                    stable_count=stable_count,
                    quality_score=quality_score,
                    video_sec=video_sec,
                )
                video_writer.write(annotated)

        if not processed_records and health_analyzer is not None and cfg_centre_id and cfg_camera_id:
            unavail_obs = build_unavailable_health_observation(
                detail_reason=f"No frames decoded from video source '{video_path}'."
            )
            unavail_payload = unavail_obs.to_payload(centre_id=cfg_centre_id, camera_id=cfg_camera_id)
            logger.warning(f"Feed yielded 0 frames; emitting FEED_UNAVAILABLE health observation for {cfg_camera_id}.")
            if delivery_worker is not None:
                h_enq = delivery_worker.enqueue_health(unavail_payload)
                if h_enq.queue_full:
                    queue_full_rejections += 1
            elif backend_client is not None and hasattr(backend_client, "post_health"):
                backend_client.post_health(unavail_payload)
    finally:
        if video_writer is not None:
            video_writer.release()
            logger.info(f"Saved annotated preview video to: '{annotated_path}'")

        if delivery_worker is not None:
            final_snap = delivery_worker.stop(drain_timeout_sec=drain_timeout_sec)
            logger.info(
                f"Offline Queue Summary | Pending: {final_snap.pending_count} | "
                f"Sent: {final_snap.sent_count} | Failed: {final_snap.failed_count} | "
                f"Retries: {final_snap.retry_attempts} | "
                f"Oldest Pending: {final_snap.oldest_pending_timestamp} | "
                f"Last Delivered: {final_snap.last_successful_delivery_at}"
            )
            if queue_full_rejections > 0:
                logger.error(
                    f"CRITICAL: Offline queue hit capacity during run; {queue_full_rejections} "
                    "new reading(s) could not be buffered without exceeding max_queue_size."
                )

        if backend_client is not None:
            _close_client_session(backend_client)

        if offline_queue is not None:
            offline_queue.close()

    # Write output artifacts
    write_readings_csv(processed_records, csv_path)
    generate_timeline_plot(processed_records, plot_path)

    logger.info("==========================================================")
    logger.info(f" PIPELINE COMPLETE: Processed {len(processed_records)} frames successfully.")
    logger.info("==========================================================")

    return processed_records


def main() -> None:
    """CLI entrypoint for run_edge.py."""
    parser = argparse.ArgumentParser(description="ProofOfPresence (POP) Edge Analytics Runner")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to config.yaml")
    parser.add_argument("--video", default=None, help="Input video file path")
    parser.add_argument(
        "--no-post",
        action="store_true",
        default=False,
        help="Disable backend HTTP ingestion (offline mode)",
    )
    parser.add_argument(
        "--save-video",
        action="store_true",
        default=None,
        help="Render annotated output video (defaults to config output.save_annotated_video)",
    )
    parser.add_argument(
        "--queue-status",
        action="store_true",
        default=False,
        help="Print local offline queue diagnostics (JSON, no secrets) and exit",
    )
    parser.add_argument(
        "--drain-queue",
        action="store_true",
        default=False,
        help="Attempt immediate delivery of due PENDING readings in local queue and exit",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        default=False,
        help="Safely re-queue recoverable FAILED readings back to PENDING and drain",
    )

    args = parser.parse_args()
    if args.queue_status:
        print_queue_status(config_path=args.config)
        return
    if args.drain_queue or args.retry_failed:
        drain_offline_queue(config_path=args.config, retry_failed=args.retry_failed)
        return

    run_pipeline(
        config_path=args.config,
        video_path=args.video,
        no_post=args.no_post,
        save_video_override=args.save_video,
    )


if __name__ == "__main__":
    main()
