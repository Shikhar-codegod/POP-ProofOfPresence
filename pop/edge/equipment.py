"""Edge equipment extraction, cross-class duplicate suppression, and temporal smoothing.

Preserves raw COCO class identities (e.g. 'chair', 'tv', 'laptop') separately as
visual proxies without merging 'tv' and 'laptop' into assumed 'desktop_computer'.
"""

from collections.abc import Sequence
from typing import Any

from counter import RollingMedianFilter
from detector import NormalizedBBox

# Verified pretrained COCO classes present in yolo11n.pt
DEFAULT_COCO_EQUIPMENT_CLASSES: dict[int, str] = {
    56: "chair",
    62: "tv",
    63: "laptop",
}

DEFAULT_MUTUALLY_EXCLUSIVE_GROUPS: tuple[tuple[str, ...], ...] = (("tv", "laptop"),)


def compute_iou(box_a: NormalizedBBox, box_b: NormalizedBBox) -> float:
    """Calculate Intersection-over-Union (IoU) between two normalized bounding boxes."""
    ax1, ay1, ax2, ay2, _ = box_a
    bx1, by1, bx2, by2, _ = box_b

    inter_x1 = max(ax1, bx1)
    inter_y1 = max(ay1, by1)
    inter_x2 = min(ax2, bx2)
    inter_y2 = min(ay2, by2)

    inter_w = max(0.0, inter_x2 - inter_x1)
    inter_h = max(0.0, inter_y2 - inter_y1)
    inter_area = inter_w * inter_h
    if inter_area <= 0.0:
        return 0.0

    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union_area = area_a + area_b - inter_area
    if union_area <= 0.0:
        return 0.0

    return inter_area / union_area


def suppress_cross_class_duplicates(
    detections_by_label: dict[str, list[NormalizedBBox]],
    mutually_exclusive_groups: Sequence[Sequence[str]] = DEFAULT_MUTUALLY_EXCLUSIVE_GROUPS,
    iou_threshold: float = 0.50,
) -> tuple[dict[str, list[NormalizedBBox]], int]:
    """Suppress lower-confidence overlapping detections across mutually exclusive class labels.

    Example: Prevents a single monitor detected simultaneously as both 'tv' and 'laptop'
    from counting once under each label while still preserving 'tv' and 'laptop' separately.
    """
    cleaned: dict[str, list[NormalizedBBox]] = {label: list(boxes) for label, boxes in detections_by_label.items()}
    suppressed_count = 0

    for group in mutually_exclusive_groups:
        candidates: list[tuple[str, NormalizedBBox]] = []
        for label in group:
            for box in cleaned.get(label, []):
                candidates.append((label, box))

        if len(candidates) <= 1:
            continue

        # Sort strictly highest-confidence first (deterministic tie-break on label and coords)
        candidates.sort(key=lambda item: (-item[1][4], item[0], item[1][0], item[1][1]))

        kept_per_label: dict[str, list[NormalizedBBox]] = {label: [] for label in group if label in cleaned}
        accepted_in_group: list[tuple[str, NormalizedBBox]] = []

        for label, box in candidates:
            overlaps_other_class = any(
                other_label != label and compute_iou(box, other_box) >= iou_threshold
                for other_label, other_box in accepted_in_group
            )
            if overlaps_other_class:
                suppressed_count += 1
                continue
            accepted_in_group.append((label, box))
            kept_per_label[label].append(box)

        for label, boxes in kept_per_label.items():
            cleaned[label] = boxes

    return cleaned, suppressed_count


def summarize_class_detections(
    boxes: Sequence[NormalizedBBox],
    min_confidence: float = 0.45,
    low_confidence_floor: float = 0.25,
) -> dict[str, Any]:
    """Aggregate raw confident count, low-confidence count, and confidence statistics for one class."""
    valid_boxes = [b for b in boxes if b[4] >= low_confidence_floor]
    confident_boxes = [b for b in valid_boxes if b[4] >= min_confidence]
    uncertain_boxes = [b for b in valid_boxes if low_confidence_floor <= b[4] < min_confidence]

    raw_count = len(confident_boxes)
    low_conf_count = len(uncertain_boxes)

    if valid_boxes:
        confs = [b[4] for b in confident_boxes] if confident_boxes else [b[4] for b in uncertain_boxes]
        mean_conf = round(sum(confs) / len(confs), 3)
        min_conf = round(min(confs), 3)
    else:
        mean_conf = None
        min_conf = None

    if raw_count > 0 and mean_conf is not None and mean_conf >= min_confidence:
        det_status = "DETECTED_CONFIDENT"
    elif low_conf_count > 0:
        det_status = "LOW_CONFIDENCE"
    else:
        det_status = "NONE_DETECTED"

    return {
        "raw_count": raw_count,
        "low_confidence_count": low_conf_count,
        "mean_confidence": mean_conf,
        "min_confidence": min_conf,
        "detection_status": det_status,
    }


class EquipmentTracker:
    """Stateful per-class equipment counter applying cross-class dedup and rolling median smoothing."""

    def __init__(
        self,
        class_map: dict[int, str] | None = None,
        window_k: int = 5,
        min_confidence: float = 0.45,
        low_confidence_floor: float = 0.25,
        cross_class_iou_threshold: float = 0.50,
        mutually_exclusive_groups: Sequence[Sequence[str]] = DEFAULT_MUTUALLY_EXCLUSIVE_GROUPS,
        model_name: str = "yolo11n.pt",
        model_version: str = "coco-80-v1",
    ) -> None:
        self.class_map = {k: v.strip() for k, v in (class_map or DEFAULT_COCO_EQUIPMENT_CLASSES).items()}
        self.window_k = window_k
        self.min_confidence = min_confidence
        self.low_confidence_floor = low_confidence_floor
        self.cross_class_iou_threshold = cross_class_iou_threshold
        self.mutually_exclusive_groups = tuple(tuple(g) for g in mutually_exclusive_groups)
        self.model_name = model_name
        self.model_version = model_version

        self._label_to_coco_id: dict[str, int] = {label: cid for cid, label in self.class_map.items()}
        self._filters: dict[str, RollingMedianFilter] = {
            label: RollingMedianFilter(window_k=window_k) for label in self._label_to_coco_id
        }

    @property
    def target_class_ids(self) -> list[int]:
        """Return sorted COCO class IDs tracked for equipment extraction."""
        return sorted(self.class_map.keys())

    def reset(self) -> None:
        """Reset all per-class rolling median buffers."""
        for median_filter in self._filters.values():
            median_filter.reset()

    def process_frame(self, detections_by_class_id: dict[int, list[NormalizedBBox]]) -> dict[str, Any]:
        """Process raw multi-class YOLO detections into a structured Module 2.5 equipment payload."""
        raw_by_label: dict[str, list[NormalizedBBox]] = {
            label: list(detections_by_class_id.get(cid, []))
            for cid, label in self.class_map.items()
        }

        deduped_by_label, suppressed_count = suppress_cross_class_duplicates(
            detections_by_label=raw_by_label,
            mutually_exclusive_groups=self.mutually_exclusive_groups,
            iou_threshold=self.cross_class_iou_threshold,
        )

        observations: dict[str, dict[str, Any]] = {}
        for label in sorted(self._label_to_coco_id.keys()):
            coco_id = self._label_to_coco_id[label]
            boxes = deduped_by_label.get(label, [])
            summary = summarize_class_detections(
                boxes=boxes,
                min_confidence=self.min_confidence,
                low_confidence_floor=self.low_confidence_floor,
            )
            stable_count = self._filters[label].update(summary["raw_count"])
            observations[label] = {
                "coco_class_id": coco_id,
                "count": stable_count,
                "raw_count": summary["raw_count"],
                "mean_confidence": summary["mean_confidence"],
                "min_confidence": summary["min_confidence"],
                "low_confidence_count": summary["low_confidence_count"],
                "detection_status": summary["detection_status"],
            }

        return {
            "schema_version": "2.0",
            "model_name": self.model_name,
            "model_version": self.model_version,
            "confidence_threshold": self.min_confidence,
            "low_confidence_floor": self.low_confidence_floor,
            "duplicates_suppressed": suppressed_count,
            "observations": observations,
        }
