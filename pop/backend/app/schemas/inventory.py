"""Pydantic schemas for UNVERIFIED-safe equipment inventory audits and flag evaluation."""

import enum
import uuid
from datetime import date, datetime

from pydantic import BaseModel, Field

from app.schemas.flag import FlagDetailResponse


class InventoryAuditStatus(str, enum.Enum):
    """Inventory audit verification statuses for sanctioned equipment items."""

    VERIFIED = "VERIFIED"
    POTENTIAL_MISMATCH = "POTENTIAL_MISMATCH"
    INCOMPLETE = "INCOMPLETE"
    UNVERIFIED = "UNVERIFIED"


class InventoryItemAuditResponse(BaseModel):
    """Audit result for a single sanctioned inventory item at a centre."""

    item_type: str
    sanctioned_quantity: int
    detected_active_quantity: int | None = None
    compliance_ratio: float | None = None
    confidence_mean: float | None = None
    status: InventoryAuditStatus
    reason: str


class InventoryAuditResponse(BaseModel):
    """Read-only inventory audit summary conforming to Module 2.5C safeguards."""

    centre_id: uuid.UUID
    audit_date: date
    overall_status: InventoryAuditStatus
    coverage_verified: bool
    representative_method: str = "median"
    disclaimer: str = (
        "Inventory audit results are advisory evidence for human review (camera blind spots, "
        "occlusion, and COCO visual proxy limits apply) and are not proof of missing assets or fraud."
    )
    items: list[InventoryItemAuditResponse] = Field(default_factory=list)


class InventoryEvaluationResponse(BaseModel):
    """Response returned after explicitly evaluating inventory mismatches for flag generation."""

    centre_id: uuid.UUID
    audit_date: date
    eligible_mismatch_count: int
    flag_created: bool
    flag_refreshed: bool
    flag: FlagDetailResponse | None = None
    audit: InventoryAuditResponse
    evaluated_at: datetime
