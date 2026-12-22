"""Guarded deduplication with internal-first priority.

Handles:
1. Exact key: normalized_lender + normalized_account_number
2. Masked account numbers (e.g., XXXX4321): requires corroborating loan_type + amount/EMI
   tolerance OR opening_date; otherwise flags manual_review_duplicate instead of silent merge.
3. Missing account numbers: fallback key lender + opening_date + amount/EMI tolerance.
4. Priority: internal records win over bureau records, and newer as_of_date wins on ties.
"""

from __future__ import annotations

from .models import EvaluatedLoan, LoanRecord, PolicyConfig
from .normalize import account_last4, normalize_account, normalize_lender


def _within_tolerance(a: float | None, b: float | None, tol: float) -> bool:
    if a is None or b is None:
        return False
    base = max(abs(a), abs(b), 1.0)
    return abs(a - b) / base <= tol


def _priority_sort_key(item: EvaluatedLoan) -> tuple[int, str, str]:
    # Internal records first (0) before bureau (1); newer as_of_date first via reversed str
    source_rank = 0 if item.record.source == "internal" else 1
    # Lexicographically invert ISO date digits cleanly by negating YYYYMMDD integer
    date_num = 0
    if item.record.as_of_date:
        digits = "".join(ch for ch in item.record.as_of_date if ch.isdigit())
        if len(digits) >= 8:
            date_num = int(digits[:8])
    return (source_rank, f"{99999999 - date_num:08d}", item.record.row_id)


def _corroborates(a: LoanRecord, b: LoanRecord, tol: float) -> bool:
    type_match = a.loan_type.strip().lower() == b.loan_type.strip().lower()
    date_match = bool(a.opening_date and b.opening_date and a.opening_date == b.opening_date)
    bal_match = _within_tolerance(a.outstanding_amount, b.outstanding_amount, tol)
    emi_match = _within_tolerance(a.monthly_emi, b.monthly_emi, tol)
    sanc_match = _within_tolerance(a.sanctioned_amount, b.sanctioned_amount, tol)
    return type_match and (date_match or bal_match or emi_match or sanc_match)


def deduplicate_active_loans(
    items: list[EvaluatedLoan],
    policy: PolicyConfig,
) -> list[EvaluatedLoan]:
    """Classify each confirmed active/overdue loan as counted, duplicate_not_counted, or manual_review_duplicate."""
    ordered = sorted(items, key=_priority_sort_key)
    accepted: list[EvaluatedLoan] = []

    for item in ordered:
        rec = item.record
        lender_norm = normalize_lender(rec.lender_name, policy.lender_aliases)
        acct_norm, is_masked = normalize_account(rec.account_number)
        last4 = account_last4(rec.account_number)
        item.dedup_key = f"{lender_norm}|{acct_norm or 'MISSING'}"

        matched_dup: EvaluatedLoan | None = None
        dup_reason = ""
        ambiguous_match: EvaluatedLoan | None = None
        ambiguous_reason = ""

        for kept in accepted:
            krec = kept.record
            klender = normalize_lender(krec.lender_name, policy.lender_aliases)
            if lender_norm != klender:
                continue

            kacct, k_masked = normalize_account(krec.account_number)
            klast4 = account_last4(krec.account_number)

            # 1. Exact full account match (when neither is missing/masked)
            if acct_norm and kacct and not is_masked and not k_masked and acct_norm == kacct:
                matched_dup = kept
                dup_reason = f"Exact lender + account match ({lender_norm} / {acct_norm})"
                break

            # 2. Masked account comparison (requires corroboration to avoid false merges!)
            if (is_masked or k_masked) and last4 and klast4 and last4 == klast4:
                if _corroborates(rec, krec, policy.masked_amount_tolerance_pct):
                    matched_dup = kept
                    dup_reason = f"Masked account last-4 ({last4}) corroborated by type/amount/date"
                    break
                ambiguous_match = kept
                ambiguous_reason = (
                    f"Same lender ({lender_norm}) and last 4 digits ({last4}) "
                    "but loan type/amount/date differ — sent to manual review"
                )
                break

            # 3. Missing account fallback
            if (not acct_norm or not kacct) and _corroborates(
                rec, krec, policy.masked_amount_tolerance_pct
            ):
                date_ok = bool(rec.opening_date and krec.opening_date and rec.opening_date == krec.opening_date)
                amt_ok = _within_tolerance(rec.outstanding_amount, krec.outstanding_amount, policy.masked_amount_tolerance_pct)
                emi_ok = _within_tolerance(rec.monthly_emi, krec.monthly_emi, policy.masked_amount_tolerance_pct)
                if date_ok and amt_ok and emi_ok:
                    matched_dup = kept
                    dup_reason = "Missing account matched by lender + opening date + balance + EMI"
                    break

        if matched_dup is not None:
            item.disposition = "duplicate_not_counted"
            item.dedup_reason = dup_reason
            item.duplicate_of = matched_dup.record.row_id
        elif ambiguous_match is not None:
            item.disposition = "manual_review_duplicate"
            item.dedup_reason = ambiguous_reason
            item.duplicate_of = ambiguous_match.record.row_id
        else:
            item.disposition = "counted"
            item.dedup_reason = "Unique active loan counted"
            accepted.append(item)

    return ordered
