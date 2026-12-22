"""Typed data models and shared UC1 ModuleResult envelope."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class PolicyConfig:
    policy_version: str = "sample-v1"
    max_total_debt: float = 500000.0
    max_emi_share_pct: float = 50.0
    max_active_loans: int = 3
    max_dpd_allowed: int = 30
    overdue_gt_limit_flag: str = "Refer"  # "Refer" or "Not eligible"
    missing_emi_flag: str = "Refer"
    fuzzy_name_threshold: float = 0.80
    masked_amount_tolerance_pct: float = 0.05
    lender_aliases: dict[str, str] = field(default_factory=dict)

    def with_overrides(self, overrides: dict[str, Any] | None) -> "PolicyConfig":
        if not overrides:
            return self
        return PolicyConfig(
            policy_version=f"{self.policy_version}-custom" if overrides else self.policy_version,
            max_total_debt=float(overrides.get("max_total_debt", self.max_total_debt)),
            max_emi_share_pct=float(overrides.get("max_emi_share_pct", self.max_emi_share_pct)),
            max_active_loans=int(overrides.get("max_active_loans", self.max_active_loans)),
            max_dpd_allowed=int(overrides.get("max_dpd_allowed", self.max_dpd_allowed)),
            overdue_gt_limit_flag=str(
                overrides.get("overdue_gt_limit_flag", self.overdue_gt_limit_flag)
            ),
            missing_emi_flag=str(overrides.get("missing_emi_flag", self.missing_emi_flag)),
            fuzzy_name_threshold=float(
                overrides.get("fuzzy_name_threshold", self.fuzzy_name_threshold)
            ),
            masked_amount_tolerance_pct=float(
                overrides.get("masked_amount_tolerance_pct", self.masked_amount_tolerance_pct)
            ),
            lender_aliases=dict(self.lender_aliases),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Application:
    applicant_id: str
    full_name: str
    dob: str
    pan: str
    phone: str
    monthly_income: float | None
    loan_amount: float
    tenure_months: int
    interest_rate_pct: float
    product_requested: str = "Personal Loan"
    is_showcase: bool = False
    scenario_tag: str = ""

    def to_masked_dict(self, pan_mask_fn: Any, phone_mask_fn: Any) -> dict[str, Any]:
        return {
            "applicant_id": self.applicant_id,
            "full_name": self.full_name,
            "dob": self.dob[:4] + "-**-**" if self.dob else "",
            "pan_masked": pan_mask_fn(self.pan),
            "phone_masked": phone_mask_fn(self.phone),
            "monthly_income": self.monthly_income,
            "loan_amount": self.loan_amount,
            "tenure_months": self.tenure_months,
            "interest_rate_pct": self.interest_rate_pct,
            "product_requested": self.product_requested,
            "is_showcase": self.is_showcase,
            "scenario_tag": self.scenario_tag,
        }


@dataclass(frozen=True)
class LoanRecord:
    source: str  # "internal" | "bureau"
    name: str
    pan: str
    phone: str
    dob: str
    lender_name: str
    account_number: str
    loan_type: str
    sanctioned_amount: float
    outstanding_amount: float
    monthly_emi: float | None
    loan_status: str  # active | overdue | closed | settled | written_off
    days_past_due: int
    opening_date: str = ""
    as_of_date: str = ""
    branch: str = ""
    product: str = ""
    row_id: str = ""


@dataclass
class EvaluatedLoan:
    record: LoanRecord
    match_method: str  # pan | phone_dob | fuzzy_name | none
    match_score: float
    disposition: str  # counted | duplicate_not_counted | manual_review_name | manual_review_duplicate | closed_ignored | derogatory_note
    dedup_key: str = ""
    dedup_reason: str = ""
    duplicate_of: str = ""

    def to_public_dict(self, account_mask_fn: Any) -> dict[str, Any]:
        r = self.record
        return {
            "row_id": r.row_id,
            "source": r.source,
            "lender_name": r.lender_name,
            "account_masked": account_mask_fn(r.account_number),
            "loan_type": r.loan_type,
            "branch": r.branch,
            "product": r.product,
            "sanctioned_amount": round(r.sanctioned_amount, 2),
            "outstanding_amount": round(r.outstanding_amount, 2),
            "monthly_emi": round(r.monthly_emi, 2) if r.monthly_emi is not None else None,
            "loan_status": r.loan_status,
            "days_past_due": r.days_past_due,
            "opening_date": r.opening_date,
            "as_of_date": r.as_of_date,
            "record_name": r.name,
            "match_method": self.match_method,
            "match_score": round(self.match_score, 3),
            "disposition": self.disposition,
            "dedup_key": self.dedup_key,
            "dedup_reason": self.dedup_reason,
            "duplicate_of": self.duplicate_of,
        }


@dataclass
class ModuleResult:
    """Shared JSON contract consumable by Team 04 UC1 Main Agent & Dashboard."""

    module: str
    application_id: str
    status: str  # "ok" | "invalid_input"
    flag: str  # "Eligible" | "Refer" | "Not eligible"
    applicant: dict[str, Any]
    policy_version: str
    limits_applied: dict[str, Any]
    metrics: dict[str, Any]
    checks: list[dict[str, Any]]
    reason_codes: list[str]
    reasons: list[str]
    warnings: list[str]
    manual_review_items: list[dict[str, Any]]
    loans: list[dict[str, Any]]
    workflow_trace: list[dict[str, Any]]
    llm_memo: dict[str, Any]
    input_hash: str
    timestamp: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
