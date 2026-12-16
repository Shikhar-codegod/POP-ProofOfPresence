"""Pydantic schemas for Module 2.8 centre compliance scoring and risk ranking."""

import enum
import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.models.flag import FlagSeverity, FlagStatus


class ComplianceRiskLevel(str, enum.Enum):
    """Advisory compliance score category for human inspection prioritization."""

    LOW_RISK = "LOW_RISK"
    MODERATE_RISK = "MODERATE_RISK"
    HIGH_RISK = "HIGH_RISK"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class CentreEvidenceStatus(str, enum.Enum):
    """Availability and verification state of monitoring evidence at a centre."""

    VERIFIED_EVIDENCE_PRESENT = "VERIFIED_EVIDENCE_PRESENT"
    UNVERIFIED_COVERAGE = "UNVERIFIED_COVERAGE"
    NO_EVIDENCE = "NO_EVIDENCE"


class ComplianceFlagContribution(BaseModel):
    """Explainable breakdown for one active unresolved flag contributing to a score deduction."""

    flag_id: uuid.UUID
    flag_type: str
    severity: FlagSeverity
    status: FlagStatus
    date: date
    age_days: int
    recency_bucket: str
    base_weight: float
    recency_weight: float
    penalty_points: float


class CentreComplianceScoreResponse(BaseModel):
    """Complete deterministic compliance score and explanation for one skilling centre."""

    centre_id: uuid.UUID
    centre_code: str
    centre_name: str
    state: str
    district: str
    is_active: bool
    compliance_score: float
    risk_level: ComplianceRiskLevel
    evidence_status: CentreEvidenceStatus
    active_flag_count: int
    excluded_closed_flag_count: int
    total_penalty_applied: float
    severity_breakdown: dict[str, int] = Field(default_factory=dict)
    contributing_flags: list[ComplianceFlagContribution] = Field(default_factory=list)
    explanation: str
    disclaimer: str = (
        "Advisory prioritization score derived from active unresolved flags for human review; "
        "not proof of fraud or wrongdoing."
    )
    as_of_date: date
    scored_at: datetime


class CentreComplianceListResponse(BaseModel):
    """Sorted and paginated centre compliance ranking response."""

    items: list[CentreComplianceScoreResponse] = Field(default_factory=list)
    total: int
    sort_order: Literal["asc", "desc"]
    as_of_date: date
