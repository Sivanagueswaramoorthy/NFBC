"""Deterministic financial calculations (EMI, totals, FOIR, max loan simulator)."""

from __future__ import annotations


def calc_emi(principal: float, annual_rate_pct: float, tenure_months: int) -> float:
    """Standard reducing-balance EMI with explicit 0% interest guard."""
    if principal <= 0:
        raise ValueError("Loan amount must be positive.")
    if tenure_months <= 0:
        raise ValueError("Tenure must be greater than zero months.")
    if annual_rate_pct < 0:
        raise ValueError("Interest rate cannot be negative.")
    if annual_rate_pct == 0:
        return principal / tenure_months

    r = annual_rate_pct / 12.0 / 100.0
    factor = (1.0 + r) ** tenure_months
    return principal * r * factor / (factor - 1.0)


def calc_max_loan_for_emi(max_emi: float, annual_rate_pct: float, tenure_months: int) -> float:
    """Inverse EMI formula: maximum principal affordable for a target monthly EMI."""
    if max_emi <= 0 or tenure_months <= 0:
        return 0.0
    if annual_rate_pct == 0:
        return max_emi * tenure_months
    r = annual_rate_pct / 12.0 / 100.0
    factor = (1.0 + r) ** tenure_months
    return max_emi * (factor - 1.0) / (r * factor)
