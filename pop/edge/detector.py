"""Person and equipment detection engine wrapping YOLO nano with swappable detector interface."""

import logging
from abc import ABC, abstractmethod
from typing import Any

import numpy as np

logger = logging.getLogger("pop.edge.detector")

# Type alias: (x1_norm, y1_norm, x2_norm, y2_norm, confidence)
# All coordinates are normalized in range [0.0, 1.0] relative to frame dimensions.
NormalizedBBox = tuple[float, float, float, float, float]


class BasePersonDetector(ABC):
    """Abstract interface for edge person detectors.

    Enables drop-in replacement with ONNX Runtime, TensorRT, or OpenVINO in future phases.
    """

    @abstractmethod
    def detect(self, frame: np.ndarray) -> list[NormalizedBBox]:
        """Detect persons in the given video frame.

        Args:
            frame: OpenCV BGR image array.

        Returns:
            List[NormalizedBBox]: List of normalized person bounding boxes
            `(x1, y1, x2, y2, confidence)` with values in [0.0, 1.0].
        """
        pass


class YOLO11nDetector(BasePersonDetector):
    """Ultralytics YOLO11 nano model wrapper supporting person and multi-class COCO detection."""

    def __init__(
        self,
        model_path: str = "yolo11n.pt",
        confidence_threshold: float = 0.35,
        target_class_id: int = 0,
    ) -> None:
        """Initialize YOLO11n detector.

        Args:
            model_path: Path to weights file or Ultralytics model tag.
            confidence_threshold: Minimum detection confidence score.
            target_class_id: Class ID to filter (0 = 'person' in standard COCO).
        """
        self.model_path = model_path
        self.confidence_threshold = confidence_threshold
        self.target_class_id = target_class_id
        self._model: Any = None
        self._load_model()

    def _load_model(self) -> None:
        """Load YOLO model weights into memory."""
        try:
            from ultralytics import YOLO

            logger.info(f"Loading YOLO model from: {self.model_path}")
            self._model = YOLO(self.model_path)
            logger.info("YOLO model successfully loaded.")
        except Exception as exc:
            logger.error(f"Failed to load YOLO model: {exc}")
            raise

    def detect_multi_class(
        self,
        frame: np.ndarray,
        class_ids: list[int],
        confidence_threshold: float | None = None,
    ) -> dict[int, list[NormalizedBBox]]:
        """Execute a single YOLO inference pass for multiple COCO class IDs.

        Args:
            frame: OpenCV BGR image array.
            class_ids: List of COCO class indices to detect.
            confidence_threshold: Optional confidence floor override.

        Returns:
            Mapping from class_id to normalized bounding boxes `(x1, y1, x2, y2, conf)`.
        """
        grouped: dict[int, list[NormalizedBBox]] = {cid: [] for cid in class_ids}
        if not class_ids or frame is None or frame.size == 0:
            return grouped

        h, w = frame.shape[:2]
        if h == 0 or w == 0:
            return grouped

        conf_floor = self.confidence_threshold if confidence_threshold is None else confidence_threshold
        results = self._model(
            frame,
            conf=conf_floor,
            classes=class_ids,
            verbose=False,
        )

        if not results or len(results) == 0:
            return grouped

        boxes = results[0].boxes
        if boxes is None or len(boxes) == 0:
            return grouped

        coords = boxes.xyxy.cpu().numpy()
        confs = boxes.conf.cpu().numpy()
        cls_ids = boxes.cls.cpu().numpy() if boxes.cls is not None else [self.target_class_id] * len(coords)

        for (x1, y1, x2, y2), conf, raw_cls in zip(coords, confs, cls_ids, strict=False):
            cid = int(raw_cls)
            if cid not in grouped:
                continue
            x1_norm = max(0.0, min(1.0, float(x1) / w))
            y1_norm = max(0.0, min(1.0, float(y1) / h))
            x2_norm = max(0.0, min(1.0, float(x2) / w))
            y2_norm = max(0.0, min(1.0, float(y2) / h))
            grouped[cid].append((x1_norm, y1_norm, x2_norm, y2_norm, float(conf)))

        return grouped

    def detect(self, frame: np.ndarray) -> list[NormalizedBBox]:
        """Execute inference on frame and extract normalized person bounding boxes."""
        multi = self.detect_multi_class(
            frame=frame,
            class_ids=[self.target_class_id],
            confidence_threshold=self.confidence_threshold,
        )
        return multi.get(self.target_class_id, [])
