# Team 04 · Use Case 7: Multi-Lending Exposure Check

Hybrid **deterministic rules engine + pluggable LLM explanation & Q&A layer** for Team 04's NBFC **Smart Underwriting Co-Pilot**.

Follows the core rule: ***"Code decides, AI explains."***
All identity matching, duplicate detection, EMI formulas, totals, and policy flags are executed deterministically in Python. The LLM layer only writes plain-language memos and answers underwriter questions strictly from the verified JSON output—with **PII redaction** and a **numeric faithfulness verifier**.

---

## Quick Start

```powershell
python run.py
```

Open **http://127.0.0.1:8000** in your browser.

Zero extra packages are required—runs cleanly on standard Python (verified on Python 3.15.3).

### Run Automated Tests

```powershell
python -m unittest discover -s tests -v
```

---

## LLM Provider Configuration (Optional)

The system automatically picks the first configured provider in this order:

1. **Gemini API** — set `GEMINI_API_KEY` (optional `GEMINI_MODEL`, default `gemini-2.5-flash`)
2. **Local Ollama** — set `OLLAMA_HOST=http://localhost:11434` (optional `OLLAMA_MODEL`, default `llama3.2:3b`)
3. **OpenAI-compatible API** — set `OPENAI_API_KEY` (optional `OPENAI_BASE_URL`, `OPENAI_MODEL`)
4. **Offline Verified Template** (default when no keys are set — always works!)

Every LLM response is checked by `verify_numeric_faithfulness()`. If an LLM alters or invents any `₹` figure or `%` value, the engine automatically rejects it and falls back to the verified template. Raw PAN, phone, DOB, and full account numbers are never sent to external LLMs.

---

## Project Structure

- `data/` — `policy.json`, `applications.csv` (20 borrowers), `bureau_loans.csv`, `internal_loans.csv`, plus generated `audit.db` & `audit_log.jsonl`
- `src/exposure/`
  - `models.py` — typed dataclasses & shared UC1 `ModuleResult` JSON envelope
  - `policy.py` — configurable credit limits & lender alias normalization
  - `normalize.py` — PAN/phone/DOB/lender/account normalization & PII masking
  - `matching.py` — exact PAN / phone+DOB + local fuzzy name matcher (`rapidfuzz` optional)
  - `dedup.py` — internal-first deduplication + guarded masked/missing account keys
  - `calculator.py` — EMI (with `0%` rate guard) + max affordable loan simulator
  - `engine.py` — 10-step workflow orchestrator + trace generator
  - `llm.py` — pluggable LLM memo & Q&A co-pilot + PII redaction + numeric verifier
  - `audit.py` — immutable SQLite + JSONL audit store & KPI stats
  - `server.py` — REST API + static UI server
- `web/` — interactive Underwriter Workbench (`index.html`, `styles.css`, `app.js`)
- `tests/test_exposure.py` — 25 automated tests covering all 10 PDF cases, edge cases & guardrails

---

## Team 04 UC1 Main Agent Integration

### Option A: Python function call
```python
from exposure import load_applications, run_exposure_check
result = run_exposure_check(application).to_dict()
```

### Option B: REST API
- `GET  /api/health`
- `GET  /api/policy`
- `GET  /api/applicants`
- `POST /api/check` — accepts `{ "applicant_id": "APP002" }` OR `{ "application": { ... }, "policy_overrides": { ... }, "use_llm": true }`
- `POST /api/chat` — `{ "applicant_id": "APP002", "question": "What max loan keeps EMI under 50%?" }`
- `POST /api/decision` — `{ "applicant_id": "APP002", "module_flag": "Refer", "decision": "Approve", "reviewer": "Anita", "notes": "..." }`
- `GET  /api/kpis`
- `GET  /api/export/{applicant_id}`
