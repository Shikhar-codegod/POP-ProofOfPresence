"""Conservative edge-side camera health & anti-tampering signal analyzer (Module 2.9).

Computes explainable telemetry indicators from decoded CCTV frames without transmitting
raw video or storing unblurred frame images. Supports recorded-video testing cleanly;
live RTSP stream supervision remains explicitly out-of-scope / unverified.
"""

from __future__ import annotations

import hashlib
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import cv2
import numpy as np

from quality import compute_frame_quality

CAMERA_HEALTH_SCHEMA_VERSION = "1.0"

REASON_FEED_UNAVAILABLE = "FEED_UNAVAILABLE"
REASON_CAMERA_BLACK_FRAME = "CAMERA_BLACK_FRAME"
REASON_CAMERA_BLURRED = "CAMERA_BLURRED"
REASON_CAMERA_OBSTRUCTED = "CAMERA_OBSTRUCTED"
REASON_CAMERA_SCENE_CHANGED = "CAMERA_SCENE_CHANGED"
REASON_CAMERA_LOOP_SUSPECTED = "CAMERA_LOOP_SUSPECTED"


@dataclass(frozen=True)
class CameraHealthThresholds:
    """Configurable thresholds and sustained-frame hysteresis counts for edge health checks."""

    black_luma_threshold: float = 18.0
    black_pixel_intensity: int = 20
    black_pixel_ratio_threshold: float = 0.92
    sustained_black_frames: int = 3

    blur_sharpness_threshold: float = 0.15
    sustained_blur_frames: int = 3

    obstruction_texture_std_threshold: float = 10.0
    sustained_obstruction_frames: int = 3

    scene_change_threshold: float = 0.45
    sustained_scene_change_frames: int = 3
    min_scene_warmup_quality: float = 0.20

    loop_window_size: int = 12
    loop_max_period: int = 6
    loop_hamming_tolerance: int = 2
    loop_min_distinct_states: int = 2
    loop_min_matches_floor: int = 4


@dataclass(frozen=True)
class CameraHealthObservation:
    """Structured edge telemetry observation summarizing camera frame integrity."""

    schema_version: str
    timestamp: str
    frame_captured: bool
    health_status: str
    frame_quality: float
    brightness_score: float
    mean_luminance: float
    sharpness_score: float
    laplacian_variance: float
    dark_pixel_ratio: float
    texture_std: float
    black_frame_candidate: bool
    black_frame_detected: bool
    blurred_candidate: bool
    blurred_detected: bool
    obstruction_candidate: bool
    obstruction_suspected: bool
    scene_change_score: float
    scene_change_candidate: bool
    scene_change_detected: bool
    frame_fingerprint: str | None
    perceptual_hash: str | None
    repeated_frame_count: int
    loop_suspected: bool
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    details: dict[str, Any] = field(default_factory=dict)

    def to_payload(self, centre_id: str, camera_id: str) -> dict[str, Any]:
        """Serialize observation into the versioned backend `POST /api/v1/camera-health` payload."""
        return {
            "schema_version": self.schema_version,
            "centre_id": centre_id.strip(),
            "camera_id": camera_id.strip(),
            "timestamp": self.timestamp,
            "frame_captured": self.frame_captured,
            "health_status": self.health_status,
            "frame_quality": self.frame_quality,
            "brightness_score": self.brightness_score,
            "mean_luminance": self.mean_luminance,
            "sharpness_score": self.sharpness_score,
            "laplacian_variance": self.laplacian_variance,
            "dark_pixel_ratio": self.dark_pixel_ratio,
            "texture_std": self.texture_std,
            "black_frame_detected": self.black_frame_detected,
            "blurred_detected": self.blurred_detected,
            "obstruction_suspected": self.obstruction_suspected,
            "scene_change_score": self.scene_change_score,
            "scene_change_detected": self.scene_change_detected,
            "frame_fingerprint": self.frame_fingerprint,
            "perceptual_hash": self.perceptual_hash,
            "repeated_frame_count": self.repeated_frame_count,
            "loop_suspected": self.loop_suspected,
            "reason_codes": list(self.reason_codes),
            "details": dict(self.details),
        }


def _to_utc_iso(timestamp: datetime | None) -> str:
    if timestamp is None:
        dt = datetime.now(UTC)
    elif timestamp.tzinfo is None:
        dt = timestamp.replace(tzinfo=UTC)
    else:
        dt = timestamp.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_dhash64(gray: np.ndarray) -> int:
    """Compute a compact 64-bit difference hash (dHash) invariant to uniform brightness offsets."""
    resized = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    diff = resized[:, 1:] > resized[:, :-1]
    bits = 0
    for val in diff.flatten():
        bits = (bits << 1) | int(bool(val))
    return bits


def hamming_distance64(a: int, b: int) -> int:
    """Return bit-level Hamming distance between two 64-bit hashes."""
    return (a ^ b).bit_count()


def compute_structural_signature(gray: np.ndarray) -> np.ndarray:
    """Compute blurred 32x32 float64 structural patch for zero-mean NCC comparison."""
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float64)
    return cv2.GaussianBlur(small, (5, 5), 0.0)


def compute_scene_divergence(ref_sig: np.ndarray, cur_sig: np.ndarray) -> float:
    """Compute lighting-tolerant structural divergence in [0.0, 1.0] using ZNCC.

    Uniform lighting/contrast shifts leave zero-mean correlation high (~0.9+), keeping divergence near 0.
    Physical camera rotation or framing changes drop structural correlation sharply toward 1.0.
    """
    ref_zero = ref_sig - float(np.mean(ref_sig))
    cur_zero = cur_sig - float(np.mean(cur_sig))
    ref_norm = float(np.linalg.norm(ref_zero))
    cur_norm = float(np.linalg.norm(cur_zero))

    if ref_norm < 1e-6 and cur_norm < 1e-6:
        return 0.0
    if ref_norm < 1e-6 or cur_norm < 1e-6:
        # One frame became completely flat/uniform relative to textured baseline
        return 1.0

    zncc = float(np.sum(ref_zero * cur_zero) / (ref_norm * cur_norm))
    zncc_clamped = max(-1.0, min(1.0, zncc))
    return round(1.0 - max(0.0, zncc_clamped), 4)


def build_unavailable_health_observation(
    timestamp: datetime | None = None,
    detail_reason: str = "Camera capture failed or yielded no frames.",
) -> CameraHealthObservation:
    """Build a FEED_UNAVAILABLE telemetry observation when video/stream capture fails."""
    ts_str = _to_utc_iso(timestamp)
    return CameraHealthObservation(
        schema_version=CAMERA_HEALTH_SCHEMA_VERSION,
        timestamp=ts_str,
        frame_captured=False,
        health_status="FEED_UNAVAILABLE",
        frame_quality=0.0,
        brightness_score=0.0,
        mean_luminance=0.0,
        sharpness_score=0.0,
        laplacian_variance=0.0,
        dark_pixel_ratio=0.0,
        texture_std=0.0,
        black_frame_candidate=False,
        black_frame_detected=False,
        blurred_candidate=False,
        blurred_detected=False,
        obstruction_candidate=False,
        obstruction_suspected=False,
        scene_change_score=0.0,
        scene_change_candidate=False,
        scene_change_detected=False,
        frame_fingerprint=None,
        perceptual_hash=None,
        repeated_frame_count=0,
        loop_suspected=False,
        reason_codes=(REASON_FEED_UNAVAILABLE,),
        details={"detail": detail_reason},
    )


class CameraHealthAnalyzer:
    """Stateful conservative tamper and frame-health analyzer for edge video feeds."""

    def __init__(
        self,
        thresholds: CameraHealthThresholds | None = None,
        reference_frame: np.ndarray | None = None,
    ) -> None:
        self.thresholds = thresholds or CameraHealthThresholds()
        self._reference_sig: np.ndarray | None = None
        if reference_frame is not None and reference_frame.size > 0:
            self.set_reference_frame(reference_frame)

        self._black_streak = 0
        self._blur_streak = 0
        self._obstruction_streak = 0
        self._scene_change_streak = 0
        self._hash_history: deque[int] = deque(maxlen=max(4, self.thresholds.loop_window_size))
        self._frames_analyzed = 0

    def set_reference_frame(self, frame: np.ndarray) -> None:
        """Set or reset the baseline reference scene signature from a BGR image."""
        if frame is None or frame.size == 0:
            raise ValueError("Reference frame must be non-empty.")
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        self._reference_sig = compute_structural_signature(gray)

    def _detect_periodic_loop(self) -> tuple[bool, int, int | None, int]:
        """Detect cyclic multi-frame replay loops while staying immune to static classrooms."""
        history = list(self._hash_history)
        n = len(history)
        th = self.thresholds
        if n < max(4, th.loop_min_matches_floor):
            return False, 0, None, 0

        max_p = min(th.loop_max_period, n // 2)
        for period in range(2, max_p + 1):
            cycle = history[-period:]
            # Deduplicate perceptually near-identical states inside the candidate cycle:
            # a genuinely static scene (all frames within Hamming <= tolerance) has only 1 state.
            clusters: list[int] = []
            for h_val in cycle:
                if all(hamming_distance64(h_val, rep) > th.loop_hamming_tolerance for rep in clusters):
                    clusters.append(h_val)
            distinct_states = len(clusters)
            if distinct_states < th.loop_min_distinct_states:
                continue

            trailing_matches = 0
            for offset in range(1, n - period + 1):
                if hamming_distance64(history[-offset], history[-offset - period]) <= th.loop_hamming_tolerance:
                    trailing_matches += 1
                else:
                    break

            required_matches = max(th.loop_min_matches_floor, period)
            if trailing_matches >= required_matches:
                return True, trailing_matches, period, distinct_states

        return False, 0, None, 1

    def analyze_frame(
        self,
        frame: np.ndarray | None,
        timestamp: datetime | None = None,
    ) -> CameraHealthObservation:
        """Evaluate one sampled video frame and return conservative health & tamper metrics."""
        ts_str = _to_utc_iso(timestamp)
        if frame is None or frame.size == 0:
            self._frames_analyzed += 1
            return build_unavailable_health_observation(
                timestamp=timestamp,
                detail_reason="Decoded frame is None or empty.",
            )

        self._frames_analyzed += 1
        th = self.thresholds
        composite_quality, brightness_score, sharpness_score = compute_frame_quality(frame)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        mean_luminance = round(float(np.mean(gray)), 3)
        texture_std = round(float(np.std(gray)), 3)
        dark_pixel_ratio = round(float(np.mean(gray < th.black_pixel_intensity)), 4)
        laplacian_variance = round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 3)

        # Compact structural fingerprint (non-identifying 32x32 downsampled SHA-256 + 64-bit dHash)
        sig = compute_structural_signature(gray)
        quantized_patch = np.clip(sig, 0, 255).astype(np.uint8).tobytes()
        frame_fingerprint = hashlib.sha256(quantized_patch).hexdigest()[:32]
        dhash_val = compute_dhash64(gray)
        perceptual_hash = f"{dhash_val:016x}"

        # 1. Black frame evaluation (sustained hysteresis ignores isolated dark frames)
        black_candidate = (
            mean_luminance <= th.black_luma_threshold and dark_pixel_ratio >= th.black_pixel_ratio_threshold
        )
        self._black_streak = self._black_streak + 1 if black_candidate else 0
        black_detected = self._black_streak >= th.sustained_black_frames

        # 2. Blur evaluation (exclude pitch-black frames where Laplacian is trivially ~0)
        blur_candidate = (not black_candidate) and (sharpness_score < th.blur_sharpness_threshold)
        self._blur_streak = self._blur_streak + 1 if blur_candidate else 0
        blurred_detected = self._blur_streak >= th.sustained_blur_frames

        # 3. Potential obstruction: sustained black OR sustained low-sharpness + uniform flat cover
        uniform_cover_candidate = (not black_candidate) and blur_candidate and (
            texture_std <= th.obstruction_texture_std_threshold
        )
        obstruction_candidate = black_candidate or uniform_cover_candidate
        self._obstruction_streak = self._obstruction_streak + 1 if obstruction_candidate else 0
        obstruction_suspected = self._obstruction_streak >= th.sustained_obstruction_frames

        # 4. Reference scene establishment & lighting-tolerant persistent scene-change detection
        if (
            self._reference_sig is None
            and not black_candidate
            and not blur_candidate
            and composite_quality >= th.min_scene_warmup_quality
        ):
            self._reference_sig = sig

        scene_change_score = 0.0
        scene_change_candidate = False
        if self._reference_sig is not None and not obstruction_candidate:
            scene_change_score = compute_scene_divergence(self._reference_sig, sig)
            scene_change_candidate = scene_change_score >= th.scene_change_threshold

        self._scene_change_streak = self._scene_change_streak + 1 if scene_change_candidate else 0
        scene_change_detected = self._scene_change_streak >= th.sustained_scene_change_frames

        # 5. Periodic loop detection (skip occluded/black frames)
        loop_period: int | None = None
        distinct_loop_states = 0
        if not black_candidate:
            self._hash_history.append(dhash_val)
            loop_suspected, repeated_frame_count, loop_period, distinct_loop_states = (
                self._detect_periodic_loop()
            )
        else:
            loop_suspected = False
            repeated_frame_count = 0

        reasons: list[str] = []
        if black_detected:
            reasons.append(REASON_CAMERA_BLACK_FRAME)
        if blurred_detected:
            reasons.append(REASON_CAMERA_BLURRED)
        if obstruction_suspected:
            reasons.append(REASON_CAMERA_OBSTRUCTED)
        if scene_change_detected:
            reasons.append(REASON_CAMERA_SCENE_CHANGED)
        if loop_suspected:
            reasons.append(REASON_CAMERA_LOOP_SUSPECTED)

        if reasons:
            health_status = "DEGRADED"
        elif black_candidate or blur_candidate or scene_change_candidate:
            health_status = "WARNING"
        else:
            health_status = "HEALTHY"

        return CameraHealthObservation(
            schema_version=CAMERA_HEALTH_SCHEMA_VERSION,
            timestamp=ts_str,
            frame_captured=True,
            health_status=health_status,
            frame_quality=composite_quality,
            brightness_score=round(brightness_score, 4),
            mean_luminance=mean_luminance,
            sharpness_score=round(sharpness_score, 4),
            laplacian_variance=laplacian_variance,
            dark_pixel_ratio=dark_pixel_ratio,
            texture_std=texture_std,
            black_frame_candidate=black_candidate,
            black_frame_detected=black_detected,
            blurred_candidate=blur_candidate,
            blurred_detected=blurred_detected,
            obstruction_candidate=obstruction_candidate,
            obstruction_suspected=obstruction_suspected,
            scene_change_score=scene_change_score,
            scene_change_candidate=scene_change_candidate,
            scene_change_detected=scene_change_detected,
            frame_fingerprint=frame_fingerprint,
            perceptual_hash=perceptual_hash,
            repeated_frame_count=repeated_frame_count,
            loop_suspected=loop_suspected,
            reason_codes=tuple(reasons),
            details={
                "frames_analyzed": self._frames_analyzed,
                "black_streak": self._black_streak,
                "blur_streak": self._blur_streak,
                "obstruction_streak": self._obstruction_streak,
                "scene_change_streak": self._scene_change_streak,
                "loop_period": loop_period,
                "distinct_loop_states": distinct_loop_states,
                "reference_initialized": self._reference_sig is not None,
            },
        )
