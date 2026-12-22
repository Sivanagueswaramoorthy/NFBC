"""Normalization and PII masking helpers (keeps raw PII out of UI/LLM/logs)."""

from __future__ import annotations

import re
from datetime import datetime

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(ltd|limited|pvt|private|llp|inc|corp|corporation|co|nbfc|finserv)\b\.?",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]")
_MULTI_SPACE_RE = re.compile(r"\s+")
_MASKED_ACCT_RE = re.compile(r"[xX*#]+")


def normalize_pan(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", "", str(value)).upper()


def normalize_phone(value: str | None) -> str:
    if not value:
        return ""
    digits = re.sub(r"\D", "", str(value))
    if len(digits) >= 10:
        return digits[-10:]
    return digits


def normalize_dob(value: str | None) -> str:
    if not value:
        return ""
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text


def normalize_name(value: str | None) -> str:
    if not value:
        return ""
    cleaned = str(value).lower().replace(".", " ")
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned)
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def normalize_lender(value: str | None, aliases: dict[str, str] | None = None) -> str:
    if not value:
        return ""
    raw_clean = _MULTI_SPACE_RE.sub(" ", _NON_ALNUM_RE.sub(" ", str(value).lower())).strip()
    if aliases and raw_clean in aliases:
        return aliases[raw_clean]
    stripped = _LEGAL_SUFFIX_RE.sub(" ", raw_clean)
    stripped = _MULTI_SPACE_RE.sub(" ", stripped).strip()
    if aliases and stripped in aliases:
        return aliases[stripped]
    return stripped


def normalize_status(value: str | None) -> str:
    if not value:
        return "active"
    s = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if s in {"active", "open", "current", "standard"}:
        return "active"
    if s in {"overdue", "delinquent", "dpd", "npa"}:
        return "overdue"
    if s in {"closed", "paid", "paid_off"}:
        return "closed"
    if s in {"settled", "written_off", "write_off", "suit_filed"}:
        return s
    return s


def normalize_account(value: str | None) -> tuple[str, bool]:
    """Return (normalized_value, is_masked). Blank returns ('', False)."""
    if not value:
        return ("", False)
    text = str(value).strip().upper().replace(" ", "").replace("-", "")
    if not text:
        return ("", False)
    is_masked = bool(_MASKED_ACCT_RE.search(text))
    return (text, is_masked)


def account_last4(value: str | None) -> str:
    if not value:
        return ""
    alnum = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    alnum_unmasked = re.sub(r"^[X*#]+", "", alnum)
    if len(alnum_unmasked) >= 4:
        return alnum_unmasked[-4:]
    return ""


def mask_pan(value: str | None) -> str:
    pan = normalize_pan(value)
    if not pan:
        return "MISSING"
    if len(pan) <= 4:
        return "*" * len(pan)
    return f"{pan[:5]}{'*' * max(1, len(pan) - 6)}{pan[-1]}"


def mask_phone(value: str | None) -> str:
    phone = normalize_phone(value)
    if not phone:
        return "MISSING"
    if len(phone) <= 4:
        return "*" * len(phone)
    return f"{'*' * (len(phone) - 4)}{phone[-4:]}"


def mask_account(value: str | None) -> str:
    if not value or not str(value).strip():
        return "MISSING"
    text = str(value).strip().upper()
    if len(text) <= 4:
        return text
    return f"{'X' * min(4, len(text) - 4)}{text[-4:]}"
