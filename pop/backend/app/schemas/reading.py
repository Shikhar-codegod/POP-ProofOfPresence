"""Schemas for edge reading telemetry ingestion, equipment validation, and serialization."""

import enum
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator


def _reject_bool_int(value: Any) -> Any:
    """Reject Python booleans before int validation (since bool is a subclass of int)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("Value must be an integer, not a boolean or non-integer type.")
    return value


def _reject_bool_float(value: Any) -> Any:
    """Reject Python booleans and strings before float confidence validation."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("Confidence value must be a numeric float between 0.0 and 1.0.")
    return float(value)


StrictNonNegInt = Annotated[int, BeforeValidator(_reject_bool_int), Field(ge=0)]
ConfidenceFloat = Annotated[float, BeforeValidator(_reject_bool_float), Field(ge=0.0, le=1.0)]


class EquipmentDetectionStatus(str, enum.Enum):
    """Per-class detection certainty status emitted by the edge equipment extractor."""

    DETECTED_CONFIDENT = "DETECTED_CONFIDENT"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    NONE_DETECTED = "NONE_DETECTED"


class EquipmentClassObservation(BaseModel):
    """Validated observation summary for a single raw equipment class (e.g. chair, tv, laptop)."""

    model_config = {"extra": "forbid"}

    coco_class_id: StrictNonNegInt | None = None
    count: StrictNonNegInt
    raw_count: StrictNonNegInt
    mean_confidence: ConfidenceFloat | None = None
    min_confidence: ConfidenceFloat | None = None
    low_confidence_count: StrictNonNegInt = 0
    detection_status: EquipmentDetectionStatus

    @model_validator(mode="after")
    def validate_confidence_consistency(self) -> "EquipmentClassObservation":
        """Enforce consistency between counts, confidence bounds, and detection_status."""
        if (
            self.mean_confidence is not None
            and self.min_confidence is not None
            and self.min_confidence > self.mean_confidence
        ):
            raise ValueError("min_confidence cannot exceed mean_confidence.")

        if self.detection_status == EquipmentDetectionStatus.NONE_DETECTED:
            if self.raw_count > 0 or self.low_confidence_count > 0:
                raise ValueError("NONE_DETECTED status requires raw_count == 0 and low_confidence_count == 0.")
        elif self.detection_status == EquipmentDetectionStatus.DETECTED_CONFIDENT:
            if self.raw_count == 0 or self.mean_confidence is None:
                raise ValueError(
                    "DETECTED_CONFIDENT status requires raw_count > 0 and non-null mean_confidence."
                )
        elif self.detection_status == EquipmentDetectionStatus.LOW_CONFIDENCE:
            if self.low_confidence_count == 0 or self.mean_confidence is None:
                raise ValueError(
                    "LOW_CONFIDENCE status requires low_confidence_count > 0 and non-null mean_confidence."
                )

        if (self.raw_count > 0 or self.low_confidence_count > 0) and self.mean_confidence is None:
            raise ValueError("Non-zero equipment detections require non-null mean_confidence.")

        return self


class StructuredEquipmentPayload(BaseModel):
    """Structured Module 2.5A equipment telemetry payload (`schema_version: '2.0'`)."""

    model_config = {"extra": "forbid"}

    schema_version: Literal["2.0"]
    model_name: str = Field(..., min_length=1, max_length=128)
    model_version: str = Field(..., min_length=1, max_length=64)
    confidence_threshold: ConfidenceFloat
    low_confidence_floor: ConfidenceFloat
    duplicates_suppressed: StrictNonNegInt = 0
    observations: dict[str, EquipmentClassObservation]

    @field_validator("model_name", "model_version")
    @classmethod
    def _strip_non_empty_meta(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Field cannot be empty or whitespace-only.")
        return cleaned

    @model_validator(mode="after")
    def validate_thresholds_and_keys(self) -> "StructuredEquipmentPayload":
        """Verify threshold ordering and preserve clean non-empty raw class names."""
        if self.low_confidence_floor > self.confidence_threshold:
            raise ValueError("low_confidence_floor cannot exceed confidence_threshold.")

        normalized: dict[str, EquipmentClassObservation] = {}
        for raw_key, obs in self.observations.items():
            clean_key = raw_key.strip() if isinstance(raw_key, str) else ""
            if not clean_key or len(clean_key) > 64:
                raise ValueError("Equipment class name must be a non-empty string up to 64 characters.")
            if clean_key in normalized:
                raise ValueError(f"Duplicate normalized equipment class key: '{clean_key}'.")
            normalized[clean_key] = obs
        self.observations = normalized
        return self


def _validate_legacy_equipment_map(raw_dict: dict[Any, Any]) -> dict[str, int]:
    """Validate legacy flat `{item_name: non_negative_int}` payloads without fabricating confidence."""
    validated: dict[str, int] = {}
    for raw_key, raw_val in raw_dict.items():
        if not isinstance(raw_key, str) or not raw_key.strip() or len(raw_key.strip()) > 64:
            raise ValueError("Legacy equipment keys must be non-empty strings up to 64 characters.")
        if isinstance(raw_val, bool) or not isinstance(raw_val, int) or raw_val < 0:
            raise ValueError(
                f"Legacy equipment count for '{raw_key}' must be a non-negative integer (no booleans/floats)."
            )
        clean_key = raw_key.strip()
        if clean_key in validated:
            raise ValueError(f"Duplicate legacy equipment key: '{clean_key}'.")
        validated[clean_key] = raw_val
    return validated


class ReadingBase(BaseModel):
    """Base telemetry reading fields."""

    centre_id: uuid.UUID = Field(..., description="Target skilling centre UUID")
    camera_id: uuid.UUID = Field(..., description="Target CCTV camera UUID")
    timestamp: datetime = Field(..., description="UTC ISO 8601 timestamp of sampled video frame")
    raw_count: StrictNonNegInt = Field(..., description="Raw detected person bounding boxes")
    stable_count: StrictNonNegInt = Field(
        ..., description="Rolling median filtered headcount after trainer exclusion"
    )
    equipment: dict[str, Any] = Field(default_factory=dict, description="Active infrastructure breakdown")
    frame_quality: ConfidenceFloat = Field(..., description="Normalized image quality metric (0.0 to 1.0)")


class ReadingCreate(ReadingBase):
    """Payload sent by edge device client, validating v2.0 structured or legacy flat equipment."""

    @field_validator("equipment", mode="before")
    @classmethod
    def validate_equipment_payload(cls, value: Any) -> dict[str, Any]:
        """Accept structured v2.0 equipment payloads or legacy flat `{str: int}` maps."""
        if not isinstance(value, dict):
            raise ValueError("equipment must be a JSON object.")

        if not value:
            return {}

        if "schema_version" in value or "observations" in value:
            structured = StructuredEquipmentPayload.model_validate(value)
            return structured.model_dump(mode="json")

        return _validate_legacy_equipment_map(value)


class ReadingResponse(BaseModel):
    """Serialized stored reading entity."""

    id: uuid.UUID
    centre_id: uuid.UUID
    camera_id: uuid.UUID
    timestamp: datetime
    raw_count: int
    stable_count: int
    equipment: dict[str, Any] = Field(default_factory=dict)
    frame_quality: float
    created_at: datetime

    model_config = {"from_attributes": True}


class LatestReadingSummary(BaseModel):
    """Compact summary of the latest reading for a camera or centre."""

    camera_id: uuid.UUID
    timestamp: datetime
    raw_count: int
    stable_count: int
    frame_quality: float
    equipment: dict[str, Any] = Field(default_factory=dict)

    model_config = {"from_attributes": True}
