"""Borrower identity matching with exact rules + local fuzzy name suggestions.

Note: Never sends raw names/PAN/DOB/phone to any external LLM.
Uses rapidfuzz if installed, otherwise a built-in initials-aware matcher.
"""

from __future__ import annotations

from difflib import SequenceMatcher

from .models import Application, LoanRecord
from .normalize import normalize_dob, normalize_name, normalize_pan, normalize_phone

try:
    from rapidfuzz import fuzz as _rapidfuzz  # type: ignore
except ImportError:  # pragma: no cover - fallback on clean Python 3.15
    _rapidfuzz = None


def fuzzy_name_similarity(name_a: str, name_b: str) -> float:
    """Return similarity in [0.0, 1.0], handling initials like 'R. Kumar' vs 'Ravi Kumar'."""
    a = normalize_name(name_a)
    b = normalize_name(name_b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    tokens_a = a.split()
    tokens_b = b.split()

    # Check initials + surname pattern (e.g., "K. Karthik" vs "Karthik Subramanian"
    # or "R. Kumar" vs "Ravi Kumar")
    if len(tokens_a) >= 2 and len(tokens_b) >= 2:
        initial_pair_match = False
        # Exact surname match + matching first initial
        if tokens_a[-1] == tokens_b[-1] and tokens_a[0][0] == tokens_b[0][0]:
            initial_pair_match = True
        # Reversed initial + given name (e.g., "K Karthik" vs "Karthik Subramanian")
        elif (
            len(tokens_a[0]) == 1 and tokens_a[1] in tokens_b
        ) or (
            len(tokens_b[0]) == 1 and tokens_b[1] in tokens_a
        ):
            initial_pair_match = True
        # Single-token overlap where the short token is an initial of the other's surname/first
        if initial_pair_match:
            return 0.88

    if _rapidfuzz is not None:
        return max(
            _rapidfuzz.token_set_ratio(a, b) / 100.0,
            _rapidfuzz.ratio(a, b) / 100.0,
        )

    # Pure-Python fallback: blend sorted-token ratio + plain SequenceMatcher
    seq = SequenceMatcher(None, a, b).ratio()
    sorted_seq = SequenceMatcher(None, " ".join(sorted(tokens_a)), " ".join(sorted(tokens_b))).ratio()
    return max(seq, sorted_seq)


def match_record_to_applicant(
    app: Application,
    record: LoanRecord,
    fuzzy_threshold: float = 0.80,
) -> tuple[str, float]:
    """Return (match_method, score).

    match_method:
      - "pan"        -> Confirmed match
      - "phone_dob"  -> Confirmed match
      - "fuzzy_name" -> Name-only suggestion (NOT counted; manual review + Refer)
      - "none"       -> Not this borrower (skipped)
    """
    app_pan = normalize_pan(app.pan)
    rec_pan = normalize_pan(record.pan)
    if app_pan and rec_pan and app_pan == rec_pan:
        return ("pan", 1.0)

    app_phone = normalize_phone(app.phone)
    rec_phone = normalize_phone(record.phone)
    app_dob = normalize_dob(app.dob)
    rec_dob = normalize_dob(record.dob)
    if app_phone and rec_phone and app_dob and rec_dob and app_phone == rec_phone and app_dob == rec_dob:
        return ("phone_dob", 1.0)

    # If both PANs exist and are DIFFERENT, never treat as same person solely by name
    # (avoids false manual reviews when two distinct PAN holders share a name).
    if app_pan and rec_pan and app_pan != rec_pan:
        return ("none", 0.0)

    sim = fuzzy_name_similarity(app.full_name, record.name)
    if sim >= fuzzy_threshold:
        return ("fuzzy_name", sim)

    return ("none", sim)
