"""Main deterministic orchestration engine for Use Case 7 (Multi-Lending Exposure Check).

Follows the exact 10-step workflow flowchart:
  1. Application received / Read applicant details
  2. Fetch bureau and internal loans
  3. Match records to borrower (PAN -> phone+DOB -> fuzzy name suggestion)
  4. Keep active/overdue loans only (skip closed before name-only manual review)
  5. Remove duplicates (internal-first priority, guarded masked/missing keys)
  6. Calculate existing exposure (outstanding, EMI, active count, overdue count)
  7. Calculate new EMI and after-loan totals
  8. Check policy limits with explicit precedence (Not eligible > Refer > Eligible)
  9. Generate verified explanation memo (template or LLM with faithfulness guard)
 10. Package ModuleResult for UC1 Main Agent and Underwriter Workbench
"""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .calculator import calc_emi, calc_max_loan_for_emi
from .dedup import deduplicate_active_loans
from .matching import match_record_to_applicant
from .models import Application, EvaluatedLoan, LoanRecord, ModuleResult, PolicyConfig
from .normalize import mask_account, mask_pan, mask_phone, normalize_status
from .policy import load_policy

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
APPLICATIONS_CSV = DATA_DIR / "applications.csv"
BUREAU_CSV = DATA_DIR / "bureau_loans.csv"
INTERNAL_CSV = DATA_DIR / "internal_loans.csv"

_ACTIVE_STATUSES = {"active", "overdue"}
_DEROGATORY_CLOSED_STATUSES = {"settled", "written_off", "write_off", "suit_filed"}
_FLAG_SEVERITY = {"Eligible": 0, "Refer": 1, "Not eligible": 2}


def _to_float_or_none(val: str | None) -> float | None:
    if val is None or str(val).strip() == "":
        return None
    return float(str(val).strip())


def load_applications(path: str | Path | None = None) -> list[Application]:
    target = Path(path) if path else APPLICATIONS_CSV
    apps: list[Application] = []
    with target.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            apps.append(
                Application(
                    applicant_id=row["applicant_id"].strip(),
                    full_name=row["full_name"].strip(),
                    dob=row.get("dob", "").strip(),
                    pan=row.get("pan", "").strip(),
                    phone=row.get("phone", "").strip(),
                    monthly_income=_to_float_or_none(row.get("monthly_income")),
                    loan_amount=float(row.get("loan_amount") or 0),
                    tenure_months=int(row.get("tenure_months") or 0),
                    interest_rate_pct=float(row.get("interest_rate_pct") or 0),
                    product_requested=row.get("product_requested", "Personal Loan").strip(),
                    is_showcase=row.get("is_showcase", "").strip().lower() == "true",
                    scenario_tag=row.get("scenario_tag", "").strip(),
                )
            )
    return apps


def load_loans(
    bureau_path: str | Path | None = None,
    internal_path: str | Path | None = None,
) -> tuple[list[LoanRecord], list[LoanRecord]]:
    def _read(path: Path, source: str) -> list[LoanRecord]:
        records: list[LoanRecord] = []
        with path.open("r", encoding="utf-8", newline="") as fh:
            for idx, row in enumerate(csv.DictReader(fh), start=1):
                records.append(
                    LoanRecord(
                        source=source,
                        name=row.get("name", "").strip(),
                        pan=row.get("pan", "").strip(),
                        phone=row.get("phone", "").strip(),
                        dob=row.get("dob", "").strip(),
                        lender_name=row.get("lender_name", "").strip(),
                        account_number=row.get("account_number", "").strip(),
                        loan_type=row.get("loan_type", "").strip(),
                        sanctioned_amount=float(row.get("sanctioned_amount") or 0),
                        outstanding_amount=float(row.get("outstanding_amount") or 0),
                        monthly_emi=_to_float_or_none(row.get("monthly_emi")),
                        loan_status=normalize_status(row.get("loan_status")),
                        days_past_due=int(row.get("days_past_due") or 0),
                        opening_date=row.get("opening_date", "").strip(),
                        as_of_date=row.get("as_of_date", "").strip(),
                        branch=row.get("branch", "").strip(),
                        product=row.get("product", "").strip(),
                        row_id=f"{'INT' if source == 'internal' else 'BUR'}-{idx:03d}",
                    )
                )
        return records

    b_path = Path(bureau_path) if bureau_path else BUREAU_CSV
    i_path = Path(internal_path) if internal_path else INTERNAL_CSV
    return _read(b_path, "bureau"), _read(i_path, "internal")


def _compute_input_hash(app: Application, policy: PolicyConfig) -> str:
    payload = json.dumps(
        {
            "applicant_id": app.applicant_id,
            "loan_amount": app.loan_amount,
            "tenure_months": app.tenure_months,
            "interest_rate_pct": app.interest_rate_pct,
            "monthly_income": app.monthly_income,
            "policy": policy.to_dict(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _bump_flag(current: str, candidate: str) -> str:
    if _FLAG_SEVERITY.get(candidate, 0) > _FLAG_SEVERITY.get(current, 0):
        return candidate
    return current


def fmt_inr(amount: float) -> str:
    """Format number in Indian grouping style (e.g., ₹2,90,000)."""
    rounded = round(amount)
    sign = "-" if rounded < 0 else ""
    s = str(abs(rounded))
    if len(s) <= 3:
        return f"{sign}₹{s}"
    last3 = s[-3:]
    rest = s[:-3]
    groups = []
    while len(rest) > 2:
        groups.insert(0, rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.insert(0, rest)
    return f"{sign}₹{','.join(groups)},{last3}"


def build_verified_template_memo(result_dict: dict[str, Any]) -> str:
    app = result_dict["applicant"]
    m = result_dict["metrics"]
    limits = result_dict["limits_applied"]
    flag = result_dict["flag"]
    reasons = result_dict["reasons"]

    if result_dict["status"] != "ok":
        return (
            f"Recommendation: {flag}. {app['full_name']}'s application could not pass "
            f"exposure checks: {' '.join(reasons)}"
        )

    parts = [
        f"Recommendation: {flag} for {app['full_name']} ({app['applicant_id']}).",
        (
            f"Found {m['existing_active_loans']} unique active loan(s) totaling "
            f"{fmt_inr(m['existing_outstanding'])} with existing EMIs of {fmt_inr(m['existing_emi'])}/month"
        ),
    ]
    if m["duplicates_removed"] > 0:
        parts[-1] += f" ({m['duplicates_removed']} duplicate loan removed)."
    else:
        parts[-1] += "."

    parts.append(
        f"With the new loan ({fmt_inr(app['loan_amount'])} at {app['interest_rate_pct']:g}% for "
        f"{app['tenure_months']} months, new EMI {fmt_inr(m['new_emi'])}), total debt reaches "
        f"{fmt_inr(m['total_debt_after_loan'])} (limit {fmt_inr(limits['max_total_debt'])}), "
        f"EMI share is {m['emi_share_pct']:.1f}% (limit {limits['max_emi_share_pct']:.1f}%), "
        f"and active loans become {m['active_loans_after_loan']} (limit {limits['max_active_loans']})."
    )
    if m["records_for_manual_review"] > 0:
        parts.append(
            f"{m['records_for_manual_review']} record(s) require manual review and were excluded from totals."
        )
    parts.append(f"Reasons: {'; '.join(reasons)}.")
    parts.append("Final approval remains with the human underwriter.")
    return " ".join(parts)


def simulate_max_affordable_loan(
    app: Application,
    existing_emi: float,
    existing_outstanding: float,
    policy: PolicyConfig,
) -> dict[str, Any]:
    """Deterministic helper: compute max new loan under both debt and EMI share caps."""
    debt_headroom = max(0.0, policy.max_total_debt - existing_outstanding)
    if app.monthly_income is None or app.monthly_income <= 0:
        return {
            "debt_headroom": round(debt_headroom, 2),
            "emi_headroom": 0.0,
            "max_new_loan_by_emi": 0.0,
            "recommended_max_loan": 0.0,
        }
    max_total_emi = app.monthly_income * (policy.max_emi_share_pct / 100.0)
    emi_headroom = max(0.0, max_total_emi - existing_emi)
    max_by_emi = calc_max_loan_for_emi(emi_headroom, app.interest_rate_pct, app.tenure_months)
    return {
        "debt_headroom": round(debt_headroom, 2),
        "emi_headroom": round(emi_headroom, 2),
        "max_new_loan_by_emi": round(max_by_emi, 2),
        "recommended_max_loan": round(min(debt_headroom, max_by_emi), 2),
    }


def run_exposure_check(
    app: Application,
    bureau_loans: list[LoanRecord] | None = None,
    internal_loans: list[LoanRecord] | None = None,
    policy: PolicyConfig | None = None,
    policy_overrides: dict[str, Any] | None = None,
) -> ModuleResult:
    base_policy = policy if policy is not None else load_policy()
    active_policy = base_policy.with_overrides(policy_overrides)
    if bureau_loans is None or internal_loans is None:
        loaded_bureau, loaded_internal = load_loans()
        bureau_loans = loaded_bureau if bureau_loans is None else bureau_loans
        internal_loans = loaded_internal if internal_loans is None else internal_loans

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    input_hash = _compute_input_hash(app, active_policy)
    workflow_trace: list[dict[str, Any]] = []
    reason_codes: list[str] = []
    reasons: list[str] = []
    warnings: list[str] = []
    checks: list[dict[str, Any]] = []

    # Step 1: Read applicant details & validate core numeric inputs
    workflow_trace.append(
        {
            "step_id": "read_applicant",
            "label": "Read applicant details",
            "status": "done",
            "detail": f"{app.full_name} ({app.applicant_id}) applying for {fmt_inr(app.loan_amount)}",
        }
    )

    validation_errors: list[str] = []
    if app.monthly_income is None or app.monthly_income <= 0:
        reason_codes.append("INCOME_ZERO_OR_MISSING")
        validation_errors.append("Monthly income is zero or missing; EMI share cannot be computed.")
    if app.loan_amount <= 0 or app.tenure_months <= 0 or app.interest_rate_pct < 0:
        reason_codes.append("INVALID_LOAN_TERMS")
        validation_errors.append("Requested loan amount, tenure, or interest rate is invalid.")

    if validation_errors:
        workflow_trace.append(
            {
                "step_id": "validation_stop",
                "label": "Input validation failed",
                "status": "fail",
                "detail": "; ".join(validation_errors),
            }
        )
        res = ModuleResult(
            module="uc7_multi_lending",
            application_id=app.applicant_id,
            status="invalid_input",
            flag="Not eligible",
            applicant=app.to_masked_dict(mask_pan, mask_phone),
            policy_version=active_policy.policy_version,
            limits_applied=active_policy.to_dict(),
            metrics={
                "existing_outstanding": 0.0,
                "existing_emi": 0.0,
                "existing_active_loans": 0,
                "overdue_loans": 0,
                "overdue_gt_limit_loans": 0,
                "duplicates_removed": 0,
                "records_for_manual_review": 0,
                "new_emi": 0.0,
                "total_debt_after_loan": round(app.loan_amount, 2),
                "total_emi_after_loan": 0.0,
                "emi_share_pct": 0.0,
                "active_loans_after_loan": 1,
                "is_new_to_credit": False,
                "missing_emi_loans": 0,
                "closed_ignored": 0,
                "derogatory_closed": 0,
                "max_affordable_loan": 0.0,
            },
            checks=[
                {
                    "name": "Income & loan inputs",
                    "value": "Missing / Invalid",
                    "limit": "Positive income & terms",
                    "result": "Fail",
                }
            ],
            reason_codes=reason_codes,
            reasons=validation_errors,
            warnings=[],
            manual_review_items=[],
            loans=[],
            workflow_trace=workflow_trace,
            llm_memo={},
            input_hash=input_hash,
            timestamp=now_iso,
        )
        memo_text = build_verified_template_memo(res.to_dict())
        res.llm_memo = {
            "provider": "offline_verified",
            "text": memo_text,
            "numeric_check_passed": True,
            "flagged_numbers": [],
        }
        return res

    # Step 2: Fetch bureau and internal loans
    all_records = [*internal_loans, *bureau_loans]
    workflow_trace.append(
        {
            "step_id": "fetch_loans",
            "label": "Fetch bureau and own loans",
            "status": "done",
            "detail": f"Loaded {len(bureau_loans)} bureau and {len(internal_loans)} internal records",
        }
    )

    # Step 3 & 4: Match records & keep active/overdue loans only (ignore closed BEFORE name-only review)
    confirmed_active: list[EvaluatedLoan] = []
    manual_name_reviews: list[EvaluatedLoan] = []
    closed_ignored: list[EvaluatedLoan] = []
    derogatory_closed: list[EvaluatedLoan] = []

    for rec in all_records:
        method, score = match_record_to_applicant(
            app, rec, fuzzy_threshold=active_policy.fuzzy_name_threshold
        )
        if method == "none":
            continue

        if rec.loan_status == "closed":
            closed_ignored.append(
                EvaluatedLoan(
                    record=rec,
                    match_method=method,
                    match_score=score,
                    disposition="closed_ignored",
                    dedup_reason="Closed loan excluded from exposure totals",
                )
            )
            continue

        if rec.loan_status in _DEROGATORY_CLOSED_STATUSES:
            derogatory_closed.append(
                EvaluatedLoan(
                    record=rec,
                    match_method=method,
                    match_score=score,
                    disposition="derogatory_note",
                    dedup_reason=f"Historical {rec.loan_status.replace('_', ' ')} account surfaced for underwriter",
                )
            )
            continue

        if method == "fuzzy_name":
            manual_name_reviews.append(
                EvaluatedLoan(
                    record=rec,
                    match_method=method,
                    match_score=score,
                    disposition="manual_review_name",
                    dedup_reason=f"Name-only fuzzy match ({int(score * 100)}%) without PAN or phone+DOB",
                )
            )
            continue

        if rec.loan_status in _ACTIVE_STATUSES:
            confirmed_active.append(
                EvaluatedLoan(
                    record=rec,
                    match_method=method,
                    match_score=score,
                    disposition="counted",
                )
            )

    workflow_trace.append(
        {
            "step_id": "match_records",
            "label": "Match records to borrower",
            "status": "done",
            "detail": f"{len(confirmed_active)} confirmed active/overdue, {len(manual_name_reviews)} name-only",
        }
    )
    workflow_trace.append(
        {
            "step_id": "match_confirmed",
            "label": "Match confirmed?",
            "status": "warn" if manual_name_reviews else "done",
            "detail": (
                f"{len(manual_name_reviews)} routed to manual review (Refer)"
                if manual_name_reviews
                else "All relevant matches confirmed"
            ),
        }
    )
    workflow_trace.append(
        {
            "step_id": "keep_active",
            "label": "Keep active & overdue loans",
            "status": "done",
            "detail": f"Kept {len(confirmed_active)}; ignored {len(closed_ignored)} closed",
        }
    )

    # Step 5: Remove duplicates (internal-first + guarded masked/missing keys)
    deduped = deduplicate_active_loans(confirmed_active, active_policy)
    counted = [x for x in deduped if x.disposition == "counted"]
    duplicates = [x for x in deduped if x.disposition == "duplicate_not_counted"]
    dup_reviews = [x for x in deduped if x.disposition == "manual_review_duplicate"]

    workflow_trace.append(
        {
            "step_id": "deduplicate",
            "label": "Lender and account seen?",
            "status": "warn" if dup_reviews else "done",
            "detail": (
                f"{len(duplicates)} duplicate(s) skipped, {len(dup_reviews)} unclear sent to manual review"
                if (duplicates or dup_reviews)
                else "No duplicate loans detected"
            ),
        }
    )

    # Step 6: Calculate existing exposure
    existing_outstanding = sum(x.record.outstanding_amount for x in counted)
    existing_emi = sum(x.record.monthly_emi or 0.0 for x in counted)
    missing_emi_loans = sum(1 for x in counted if x.record.monthly_emi is None)
    existing_active_loans = len(counted)
    overdue_loans = sum(
        1 for x in counted if x.record.loan_status == "overdue" or x.record.days_past_due > 0
    )
    overdue_gt_limit = sum(
        1 for x in counted if x.record.days_past_due > active_policy.max_dpd_allowed
    )
    overdue_mild = overdue_loans - overdue_gt_limit
    is_new_to_credit = existing_active_loans == 0 and len(closed_ignored) == 0 and len(derogatory_closed) == 0

    workflow_trace.append(
        {
            "step_id": "count_loans",
            "label": "Count unique active loans",
            "status": "done",
            "detail": f"Counted {existing_active_loans} loan(s): {fmt_inr(existing_outstanding)}, EMI {fmt_inr(existing_emi)}",
        }
    )

    # Step 7: Add the new loan
    new_emi = calc_emi(app.loan_amount, app.interest_rate_pct, app.tenure_months)
    total_debt_after = existing_outstanding + app.loan_amount
    total_emi_after = existing_emi + new_emi
    emi_share_pct = (total_emi_after / float(app.monthly_income)) * 100.0
    active_loans_after = existing_active_loans + 1
    affordability = simulate_max_affordable_loan(
        app, existing_emi, existing_outstanding, active_policy
    )

    workflow_trace.append(
        {
            "step_id": "calculate_totals",
            "label": "Calculate totals & new EMI",
            "status": "done",
            "detail": f"New EMI {fmt_inr(new_emi)} | Total debt {fmt_inr(total_debt_after)} | Share {emi_share_pct:.1f}%",
        }
    )

    # Step 8: Check policy limits with explicit precedence: Not eligible > Refer > Eligible
    flag = "Eligible"

    # Hard limits (Not eligible)
    debt_pass = total_debt_after <= active_policy.max_total_debt
    checks.append(
        {
            "name": "Total debt after loan",
            "value": fmt_inr(total_debt_after),
            "limit": fmt_inr(active_policy.max_total_debt),
            "result": "Pass" if debt_pass else "Fail",
        }
    )
    if not debt_pass:
        flag = _bump_flag(flag, "Not eligible")
        reason_codes.append("TOTAL_DEBT_LIMIT_EXCEEDED")
        reasons.append(
            f"Total debt after new loan ({fmt_inr(total_debt_after)}) exceeds limit of {fmt_inr(active_policy.max_total_debt)}."
        )

    emi_pass = emi_share_pct <= active_policy.max_emi_share_pct
    checks.append(
        {
            "name": "EMI share of income",
            "value": f"{emi_share_pct:.1f}%",
            "limit": f"{active_policy.max_emi_share_pct:.1f}%",
            "result": "Pass" if emi_pass else "Fail",
        }
    )
    if not emi_pass:
        flag = _bump_flag(flag, "Not eligible")
        reason_codes.append("EMI_SHARE_LIMIT_EXCEEDED")
        reasons.append(
            f"EMI share of income ({emi_share_pct:.1f}%) exceeds limit of {active_policy.max_emi_share_pct:.1f}%."
        )

    # Count limit (Refer)
    count_pass = active_loans_after <= active_policy.max_active_loans
    checks.append(
        {
            "name": "Active loans after loan",
            "value": str(active_loans_after),
            "limit": str(active_policy.max_active_loans),
            "result": "Pass" if count_pass else "Fail",
        }
    )
    if not count_pass:
        flag = _bump_flag(flag, "Refer")
        reason_codes.append("ACTIVE_LOAN_LIMIT_EXCEEDED")
        reasons.append(
            f"Active loans after new loan ({active_loans_after}) exceed limit of {active_policy.max_active_loans}."
        )

    # Overdue check
    overdue_pass = overdue_gt_limit == 0
    checks.append(
        {
            "name": f"Overdue > {active_policy.max_dpd_allowed} DPD",
            "value": str(overdue_gt_limit),
            "limit": "0",
            "result": "Pass" if overdue_pass else "Fail",
        }
    )
    if not overdue_pass:
        flag = _bump_flag(flag, active_policy.overdue_gt_limit_flag)
        reason_codes.append("OVERDUE_DPD_EXCEEDED")
        reasons.append(
            f"{overdue_gt_limit} active loan(s) are overdue beyond {active_policy.max_dpd_allowed} days past due."
        )
    elif overdue_mild > 0:
        warnings.append(
            f"{overdue_mild} loan(s) have mild delinquency (1-{active_policy.max_dpd_allowed} DPD) — review repayment trend."
        )

    # Manual review triggers
    if manual_name_reviews:
        flag = _bump_flag(flag, "Refer")
        reason_codes.append("NAME_ONLY_MATCH_REVIEW")
        reasons.append(
            f"{len(manual_name_reviews)} record(s) matched by name only and need manual verification (not counted)."
        )

    if dup_reviews:
        flag = _bump_flag(flag, "Refer")
        reason_codes.append("AMBIGUOUS_DUPLICATE_REVIEW")
        reasons.append(
            f"{len(dup_reviews)} masked-account record(s) share last 4 digits with differing details — manual dedup check required."
        )

    if missing_emi_loans > 0:
        flag = _bump_flag(flag, active_policy.missing_emi_flag)
        reason_codes.append("MISSING_EMI_DATA")
        reasons.append(
            f"{missing_emi_loans} active account(s) (e.g., credit card/revolving line) have no fixed EMI — EMI share may be understated."
        )

    if derogatory_closed:
        warnings.append(
            f"{len(derogatory_closed)} historical settled/written-off account(s) found — excluded from active debt but flagged for underwriter."
        )
    if is_new_to_credit:
        warnings.append(
            "New-to-credit profile: zero bureau/internal loan history found. Route to UC4 Alt-Data Scoring."
        )

    if not reasons:
        reasons.append("All exposure, debt, EMI share, active-loan, and overdue checks passed.")

    workflow_trace.append(
        {
            "step_id": "check_limits",
            "label": "Check policy limits",
            "status": "pass" if flag == "Eligible" else ("warn" if flag == "Refer" else "fail"),
            "detail": f"Decision: {flag}",
        }
    )
    workflow_trace.append(
        {
            "step_id": "decision",
            "label": flag,
            "status": "pass" if flag == "Eligible" else ("warn" if flag == "Refer" else "fail"),
            "detail": reasons[0],
        }
    )
    workflow_trace.append(
        {
            "step_id": "output",
            "label": "Send to underwriter & main agent",
            "status": "done",
            "detail": "Structured JSON envelope ready with audit hash",
        }
    )

    all_evaluated = [*deduped, *manual_name_reviews, *derogatory_closed, *closed_ignored]
    public_loans = [item.to_public_dict(mask_account) for item in all_evaluated]
    manual_review_items = [
        item.to_public_dict(mask_account) for item in [*manual_name_reviews, *dup_reviews]
    ]

    result = ModuleResult(
        module="uc7_multi_lending",
        application_id=app.applicant_id,
        status="ok",
        flag=flag,
        applicant=app.to_masked_dict(mask_pan, mask_phone),
        policy_version=active_policy.policy_version,
        limits_applied=active_policy.to_dict(),
        metrics={
            "existing_outstanding": round(existing_outstanding, 2),
            "existing_emi": round(existing_emi, 2),
            "existing_active_loans": existing_active_loans,
            "overdue_loans": overdue_loans,
            "overdue_gt_limit_loans": overdue_gt_limit,
            "duplicates_removed": len(duplicates),
            "records_for_manual_review": len(manual_review_items),
            "new_emi": round(new_emi, 2),
            "total_debt_after_loan": round(total_debt_after, 2),
            "total_emi_after_loan": round(total_emi_after, 2),
            "emi_share_pct": round(emi_share_pct, 2),
            "active_loans_after_loan": active_loans_after,
            "is_new_to_credit": is_new_to_credit,
            "missing_emi_loans": missing_emi_loans,
            "closed_ignored": len(closed_ignored),
            "derogatory_closed": len(derogatory_closed),
            "max_affordable_loan": affordability["recommended_max_loan"],
            "debt_headroom": affordability["debt_headroom"],
            "emi_headroom": affordability["emi_headroom"],
        },
        checks=checks,
        reason_codes=reason_codes,
        reasons=reasons,
        warnings=warnings,
        manual_review_items=manual_review_items,
        loans=public_loans,
        workflow_trace=workflow_trace,
        llm_memo={},
        input_hash=input_hash,
        timestamp=now_iso,
    )
    memo_text = build_verified_template_memo(result.to_dict())
    result.llm_memo = {
        "provider": "offline_verified",
        "text": memo_text,
        "numeric_check_passed": True,
        "flagged_numbers": [],
    }
    return result
