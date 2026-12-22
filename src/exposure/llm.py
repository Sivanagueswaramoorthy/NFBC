"""Pluggable LLM explanation & Underwriter Q&A layer with strict safety guardrails.

Design rules:
  1. Code decides, AI explains. The LLM never computes or overrides a number.
  2. PII Redaction Gate: Raw PAN, Aadhaar, phone, DOB, and full account numbers
     are NEVER included in any prompt sent to an LLM.
  3. Numeric Faithfulness Verifier: Every currency amount (₹...) and percentage (...%)
     written by the LLM is checked against the allowed deterministic JSON numbers.
     If any ungrounded number appears, it falls back to the verified offline template.
  4. Auto provider order: GEMINI_API_KEY -> OLLAMA_HOST -> OPENAI_API_KEY -> offline_verified.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

from .engine import build_verified_template_memo, fmt_inr

_INR_NUM_RE = re.compile(r"₹\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
_PCT_NUM_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%")
_RAW_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_RAW_PHONE_RE = re.compile(r"\b(?:\+91[-\s]?)?[6-9][0-9]{9}\b")


def detect_active_provider() -> str:
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("OLLAMA_HOST") or os.environ.get("OLLAMA_MODEL"):
        return "ollama"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    return "offline_verified"


def redact_pii_text(text: str) -> str:
    """Defense-in-depth scrub to ensure raw PAN or phone numbers never leak to an LLM."""
    scrubbed = _RAW_PAN_RE.sub("[REDACTED_PAN]", text)
    scrubbed = _RAW_PHONE_RE.sub("[REDACTED_PHONE]", scrubbed)
    return scrubbed


def build_safe_llm_context(result_dict: dict[str, Any]) -> dict[str, Any]:
    """Return strictly non-PII exposure summary suitable for external LLM prompts."""
    app = result_dict["applicant"]
    loans_summary = [
        {
            "source": ln["source"],
            "lender": ln["lender_name"],
            "loan_type": ln["loan_type"],
            "status": ln["loan_status"],
            "dpd": ln["days_past_due"],
            "outstanding": ln["outstanding_amount"],
            "emi": ln["monthly_emi"],
            "match_method": ln["match_method"],
            "disposition": ln["disposition"],
            "reason": ln["dedup_reason"],
        }
        for ln in result_dict.get("loans", [])
    ]
    return {
        "application_id": result_dict["application_id"],
        "applicant_label": app.get("full_name", "Applicant"),
        "product_requested": app.get("product_requested", "Personal Loan"),
        "monthly_income": app.get("monthly_income"),
        "loan_amount": app.get("loan_amount"),
        "tenure_months": app.get("tenure_months"),
        "interest_rate_pct": app.get("interest_rate_pct"),
        "flag": result_dict["flag"],
        "policy_version": result_dict["policy_version"],
        "limits_applied": {
            "max_total_debt": result_dict["limits_applied"]["max_total_debt"],
            "max_emi_share_pct": result_dict["limits_applied"]["max_emi_share_pct"],
            "max_active_loans": result_dict["limits_applied"]["max_active_loans"],
            "max_dpd_allowed": result_dict["limits_applied"]["max_dpd_allowed"],
        },
        "metrics": result_dict["metrics"],
        "checks": result_dict["checks"],
        "reason_codes": result_dict["reason_codes"],
        "reasons": result_dict["reasons"],
        "warnings": result_dict["warnings"],
        "loans": loans_summary,
    }


def _collect_allowed_numbers(result_dict: dict[str, Any]) -> tuple[list[float], list[float]]:
    """Collect allowed currency numbers and percentage numbers from deterministic JSON."""
    currency_nums: list[float] = []
    pct_nums: list[float] = []

    app = result_dict.get("applicant", {})
    m = result_dict.get("metrics", {})
    lim = result_dict.get("limits_applied", {})

    for val in (
        app.get("monthly_income"),
        app.get("loan_amount"),
        m.get("existing_outstanding"),
        m.get("existing_emi"),
        m.get("new_emi"),
        m.get("total_debt_after_loan"),
        m.get("total_emi_after_loan"),
        m.get("max_affordable_loan"),
        m.get("debt_headroom"),
        m.get("emi_headroom"),
        lim.get("max_total_debt"),
    ):
        if isinstance(val, (int, float)):
            currency_nums.append(float(val))
            currency_nums.append(float(round(val)))

    for ln in result_dict.get("loans", []):
        for key in ("outstanding_amount", "sanctioned_amount", "monthly_emi"):
            val = ln.get(key)
            if isinstance(val, (int, float)):
                currency_nums.append(float(val))
                currency_nums.append(float(round(val)))

    for val in (
        app.get("interest_rate_pct"),
        m.get("emi_share_pct"),
        lim.get("max_emi_share_pct"),
    ):
        if isinstance(val, (int, float)):
            pct_nums.append(float(val))
            pct_nums.append(round(float(val), 1))

    # Allow fuzzy match percentages shown in loan notes (e.g. 88%)
    for ln in result_dict.get("loans", []):
        score = ln.get("match_score")
        if isinstance(score, (int, float)):
            pct_nums.append(round(float(score) * 100.0))

    return currency_nums, pct_nums


def verify_numeric_faithfulness(text: str, result_dict: dict[str, Any]) -> tuple[bool, list[str]]:
    """Verify every ₹ amount and % value in LLM output matches deterministic JSON."""
    allowed_inr, allowed_pct = _collect_allowed_numbers(result_dict)
    flagged: list[str] = []

    for raw in _INR_NUM_RE.findall(text):
        num = float(raw.replace(",", ""))
        if not any(abs(num - a) <= max(1.0, 0.005 * abs(a)) for a in allowed_inr):
            flagged.append(f"₹{raw}")

    for raw in _PCT_NUM_RE.findall(text):
        num = float(raw)
        if not any(abs(num - a) <= 0.15 for a in allowed_pct):
            flagged.append(f"{raw}%")

    return (len(flagged) == 0, flagged)


def _call_http_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int = 20) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _generate_with_provider(provider: str, system_prompt: str, user_prompt: str) -> str:
    safe_user = redact_pii_text(user_prompt)
    if provider == "gemini":
        api_key = os.environ["GEMINI_API_KEY"]
        model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        data = _call_http_json(
            url,
            {
                "system_instruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": safe_user}]}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 350},
            },
            headers={},
        )
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()

    if provider == "ollama":
        host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
        model = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
        data = _call_http_json(
            f"{host}/api/generate",
            {
                "model": model,
                "system": system_prompt,
                "prompt": safe_user,
                "stream": False,
                "options": {"temperature": 0.1},
            },
            headers={},
            timeout=30,
        )
        return str(data.get("response", "")).strip()

    if provider == "openai":
        api_key = os.environ["OPENAI_API_KEY"]
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
        data = _call_http_json(
            f"{base_url}/chat/completions",
            {
                "model": model,
                "temperature": 0.1,
                "max_tokens": 350,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": safe_user},
                ],
            },
            headers={"Authorization": f"Bearer {api_key}"},
        )
        return data["choices"][0]["message"]["content"].strip()

    raise ValueError(f"Unsupported provider: {provider}")


_SYSTEM_MEMO_PROMPT = (
    "You are a concise NBFC credit underwriting assistant for Team 04's Multi-Lending Exposure Check. "
    "STRICT RULES: "
    "1. Use ONLY the exact numbers from the provided JSON; never invent or recalculate numbers. "
    "2. Write 3-4 clear, neutral, plain-language sentences summarizing the recommendation, key debt/EMI/loan counts, "
    "duplicates removed or manual reviews, and the reason(s). "
    "3. Always end by stating that final approval remains with the human underwriter."
)


def generate_exposure_memo(
    result_dict: dict[str, Any],
    use_llm: bool = True,
) -> dict[str, Any]:
    """Generate plain-language memo using active LLM provider with numeric verification & offline fallback."""
    template_text = build_verified_template_memo(result_dict)
    provider = detect_active_provider() if use_llm else "offline_verified"

    if provider == "offline_verified":
        return {
            "provider": "offline_verified",
            "text": template_text,
            "numeric_check_passed": True,
            "flagged_numbers": [],
            "fallback_used": False,
        }

    ctx = build_safe_llm_context(result_dict)
    user_prompt = f"Write the underwriting exposure summary from this verified JSON:\n{json.dumps(ctx, indent=2)}"
    try:
        llm_text = _generate_with_provider(provider, _SYSTEM_MEMO_PROMPT, user_prompt)
        passed, flagged = verify_numeric_faithfulness(llm_text, result_dict)
        if not passed or not llm_text:
            return {
                "provider": provider,
                "text": template_text,
                "numeric_check_passed": False,
                "flagged_numbers": flagged,
                "fallback_used": True,
            }
        return {
            "provider": provider,
            "text": llm_text,
            "numeric_check_passed": True,
            "flagged_numbers": [],
            "fallback_used": False,
        }
    except (urllib.error.URLError, KeyError, TimeoutError, ValueError, OSError):
        return {
            "provider": "offline_verified",
            "text": template_text,
            "numeric_check_passed": True,
            "flagged_numbers": [],
            "fallback_used": True,
        }


def _build_offline_qa_answer(question: str, result_dict: dict[str, Any]) -> str:
    """Deterministic tool-backed Q&A responder covering common underwriter questions."""
    q = question.lower()
    app = result_dict["applicant"]
    m = result_dict["metrics"]
    lim = result_dict["limits_applied"]
    loans = result_dict.get("loans", [])

    if any(k in q for k in ("max loan", "maximum loan", "afford", "under 50", "how much can", "eligible amount")):
        if m.get("max_affordable_loan", 0) <= 0:
            return (
                f"Under the current policy ({fmt_inr(lim['max_total_debt'])} debt cap and "
                f"{lim['max_emi_share_pct']:.1f}% EMI share cap), there is no positive loan headroom "
                f"(debt headroom: {fmt_inr(m.get('debt_headroom', 0))}, monthly EMI headroom: {fmt_inr(m.get('emi_headroom', 0))})."
            )
        return (
            f"Keeping total debt ≤ {fmt_inr(lim['max_total_debt'])} (headroom {fmt_inr(m['debt_headroom'])}) "
            f"and EMI share ≤ {lim['max_emi_share_pct']:.1f}% (monthly EMI headroom {fmt_inr(m['emi_headroom'])}), "
            f"the maximum affordable new loan at {app['interest_rate_pct']:g}% for {app['tenure_months']} months "
            f"is {fmt_inr(m['max_affordable_loan'])}."
        )

    if any(k in q for k in ("duplicate", "dedup", "counted once", "same loan")):
        dups = [ln for ln in loans if ln["disposition"] == "duplicate_not_counted"]
        amb = [ln for ln in loans if ln["disposition"] == "manual_review_duplicate"]
        if not dups and not amb:
            return f"No duplicate loans were detected for {app['full_name']}."
        lines = []
        for d in dups:
            lines.append(
                f"Duplicate skipped: {d['lender_name']} ({d['account_masked']}, {fmt_inr(d['outstanding_amount'])}, "
                f"source: {d['source']}) — {d['dedup_reason']}."
            )
        for a in amb:
            lines.append(
                f"Manual review duplicate: {a['lender_name']} ({a['account_masked']}, {fmt_inr(a['outstanding_amount'])}) "
                f"— {a['dedup_reason']}."
            )
        return " ".join(lines)

    if any(k in q for k in ("manual", "fuzzy", "name", "review")):
        items = result_dict.get("manual_review_items", [])
        if not items:
            return f"There are 0 records requiring manual review for {app['full_name']}."
        details = [
            f"{it['lender_name']} ({it['record_name']}, {fmt_inr(it['outstanding_amount'])}, "
            f"match: {it['match_method']} {round(it['match_score'] * 100)}%) — {it['dedup_reason']}"
            for it in items
        ]
        return f"{len(items)} record(s) require manual review and were NOT counted: " + "; ".join(details) + "."

    if any(k in q for k in ("overdue", "dpd", "late", "default", "settled", "written")):
        late = [ln for ln in loans if ln["days_past_due"] > 0 or ln["loan_status"] == "overdue"]
        derog = [ln for ln in loans if ln["disposition"] == "derogatory_note"]
        if not late and not derog:
            return f"No overdue or derogatory accounts were found for {app['full_name']}."
        parts = []
        for ln in late:
            parts.append(f"{ln['lender_name']} ({ln['loan_status']}, {ln['days_past_due']} DPD, {fmt_inr(ln['outstanding_amount'])})")
        for ln in derog:
            parts.append(f"Historical {ln['loan_status']} at {ln['lender_name']}")
        return f"Delinquency / historical notes: {'; '.join(parts)}."

    if any(k in q for k in ("why", "flag", "refer", "reject", "not eligible", "eligible", "reason")):
        return (
            f"Decision is {result_dict['flag']} for {app['full_name']}. "
            f"Reasons: {'; '.join(result_dict['reasons'])} "
            f"(Debt: {fmt_inr(m['total_debt_after_loan'])} vs {fmt_inr(lim['max_total_debt'])}, "
            f"EMI share: {m['emi_share_pct']:.1f}% vs {lim['max_emi_share_pct']:.1f}%, "
            f"Active loans: {m['active_loans_after_loan']} vs {lim['max_active_loans']})."
        )

    return build_verified_template_memo(result_dict)


def answer_underwriter_question(
    question: str,
    result_dict: dict[str, Any],
    use_llm: bool = True,
) -> dict[str, Any]:
    """Answer an underwriter's question grounded strictly in deterministic UC7 output."""
    offline_answer = _build_offline_qa_answer(question, result_dict)
    provider = detect_active_provider() if use_llm else "offline_verified"

    if provider == "offline_verified":
        return {
            "provider": "offline_verified",
            "answer": offline_answer,
            "numeric_check_passed": True,
            "flagged_numbers": [],
            "fallback_used": False,
        }

    ctx = build_safe_llm_context(result_dict)
    system_prompt = (
        "You are an NBFC Underwriting Co-Pilot answering a human underwriter's question about "
        "Multi-Lending Exposure Check results. Use ONLY numbers present in the JSON context. "
        "Do not recalculate or invent numbers. Be concise (2-4 sentences). "
        "Remind the user that final decisions belong to the human underwriter when relevant."
    )
    user_prompt = (
        f"Verified exposure JSON:\n{json.dumps(ctx, indent=2)}\n\n"
        f"Deterministic helper note:\n{offline_answer}\n\n"
        f"Underwriter question: {question}"
    )
    try:
        llm_answer = _generate_with_provider(provider, system_prompt, user_prompt)
        passed, flagged = verify_numeric_faithfulness(llm_answer, result_dict)
        if not passed or not llm_answer:
            return {
                "provider": provider,
                "answer": offline_answer,
                "numeric_check_passed": False,
                "flagged_numbers": flagged,
                "fallback_used": True,
            }
        return {
            "provider": provider,
            "answer": llm_answer,
            "numeric_check_passed": True,
            "flagged_numbers": [],
            "fallback_used": False,
        }
    except (urllib.error.URLError, KeyError, TimeoutError, ValueError, OSError):
        return {
            "provider": "offline_verified",
            "answer": offline_answer,
            "numeric_check_passed": True,
            "flagged_numbers": [],
            "fallback_used": True,
        }
