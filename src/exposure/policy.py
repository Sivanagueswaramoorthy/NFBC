"""Policy loader and defaults for Multi-Lending Exposure Check."""

from __future__ import annotations

import json
from pathlib import Path

from .models import PolicyConfig

DEFAULT_POLICY_PATH = Path(__file__).resolve().parents[2] / "data" / "policy.json"


def load_policy(path: str | Path | None = None) -> PolicyConfig:
    target = Path(path) if path else DEFAULT_POLICY_PATH
    if not target.exists():
        return PolicyConfig()
    raw = json.loads(target.read_text(encoding="utf-8"))
    return PolicyConfig(
        policy_version=str(raw.get("policy_version", "sample-v1")),
        max_total_debt=float(raw.get("max_total_debt", 500000)),
        max_emi_share_pct=float(raw.get("max_emi_share_pct", 50.0)),
        max_active_loans=int(raw.get("max_active_loans", 3)),
        max_dpd_allowed=int(raw.get("max_dpd_allowed", 30)),
        overdue_gt_limit_flag=str(raw.get("overdue_gt_limit_flag", "Refer")),
        missing_emi_flag=str(raw.get("missing_emi_flag", "Refer")),
        fuzzy_name_threshold=float(raw.get("fuzzy_name_threshold", 0.80)),
        masked_amount_tolerance_pct=float(raw.get("masked_amount_tolerance_pct", 0.05)),
        lender_aliases={str(k).lower(): str(v).lower() for k, v in raw.get("lender_aliases", {}).items()},
    )
