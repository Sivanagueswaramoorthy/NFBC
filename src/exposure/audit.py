"""Immutable audit store (SQLite + append-only JSONL) and live KPI computation."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"


class AuditStore:
    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "audit.db"
        self.jsonl_path = self.data_dir / "audit_log.jsonl"
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS checks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    application_id TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    flag TEXT NOT NULL,
                    reason_codes_json TEXT NOT NULL,
                    duplicates_removed INTEGER NOT NULL,
                    manual_review_count INTEGER NOT NULL,
                    llm_provider TEXT NOT NULL,
                    numeric_check_passed INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    application_id TEXT NOT NULL,
                    module_flag TEXT NOT NULL,
                    underwriter_decision TEXT NOT NULL,
                    reviewer TEXT NOT NULL,
                    notes TEXT NOT NULL,
                    is_override INTEGER NOT NULL
                )
                """
            )
            conn.commit()

    def _append_jsonl(self, event_type: str, payload: dict[str, Any]) -> None:
        record = {"event": event_type, **payload}
        with self.jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def log_check(self, result_dict: dict[str, Any]) -> None:
        m = result_dict["metrics"]
        memo = result_dict.get("llm_memo", {})
        ts = result_dict.get("timestamp") or datetime.now(timezone.utc).isoformat(timespec="seconds")
        row = {
            "timestamp": ts,
            "application_id": result_dict["application_id"],
            "policy_version": result_dict["policy_version"],
            "input_hash": result_dict["input_hash"],
            "flag": result_dict["flag"],
            "reason_codes": result_dict["reason_codes"],
            "duplicates_removed": int(m.get("duplicates_removed", 0)),
            "manual_review_count": int(m.get("records_for_manual_review", 0)),
            "llm_provider": str(memo.get("provider", "offline_verified")),
            "numeric_check_passed": bool(memo.get("numeric_check_passed", True)),
        }
        with self._lock:
            with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute(
                    """
                    INSERT INTO checks (
                        timestamp, application_id, policy_version, input_hash, flag,
                        reason_codes_json, duplicates_removed, manual_review_count,
                        llm_provider, numeric_check_passed
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["timestamp"],
                        row["application_id"],
                        row["policy_version"],
                        row["input_hash"],
                        row["flag"],
                        json.dumps(row["reason_codes"]),
                        row["duplicates_removed"],
                        row["manual_review_count"],
                        row["llm_provider"],
                        1 if row["numeric_check_passed"] else 0,
                    ),
                )
                conn.commit()
            self._append_jsonl("exposure_check", row)

    def log_decision(
        self,
        application_id: str,
        module_flag: str,
        underwriter_decision: str,
        reviewer: str = "Underwriter",
        notes: str = "",
    ) -> dict[str, Any]:
        expected_map = {
            "Eligible": "Approve",
            "Refer": "Refer",
            "Not eligible": "Reject",
        }
        is_override = expected_map.get(module_flag) != underwriter_decision
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        record = {
            "timestamp": ts,
            "application_id": application_id,
            "module_flag": module_flag,
            "underwriter_decision": underwriter_decision,
            "reviewer": reviewer.strip() or "Underwriter",
            "notes": notes.strip(),
            "is_override": is_override,
        }
        with self._lock:
            with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute(
                    """
                    INSERT INTO decisions (
                        timestamp, application_id, module_flag, underwriter_decision,
                        reviewer, notes, is_override
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["timestamp"],
                        record["application_id"],
                        record["module_flag"],
                        record["underwriter_decision"],
                        record["reviewer"],
                        record["notes"],
                        1 if is_override else 0,
                    ),
                )
                conn.commit()
            self._append_jsonl("underwriter_decision", record)
        return record

    def get_latest_decisions(self) -> dict[str, dict[str, Any]]:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT * FROM decisions
                WHERE id IN (SELECT MAX(id) FROM decisions GROUP BY application_id)
                ORDER BY timestamp DESC
                """
            ).fetchall()
        return {
            r["application_id"]: {
                "timestamp": r["timestamp"],
                "application_id": r["application_id"],
                "module_flag": r["module_flag"],
                "underwriter_decision": r["underwriter_decision"],
                "reviewer": r["reviewer"],
                "notes": r["notes"],
                "is_override": bool(r["is_override"]),
            }
            for r in rows
        }

    def get_recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM decisions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "timestamp": r["timestamp"],
                "application_id": r["application_id"],
                "module_flag": r["module_flag"],
                "underwriter_decision": r["underwriter_decision"],
                "reviewer": r["reviewer"],
                "notes": r["notes"],
                "is_override": bool(r["is_override"]),
            }
            for r in rows
        ]

    def get_decision_stats(self) -> dict[str, Any]:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            total_dec = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
            overrides = conn.execute("SELECT COUNT(*) FROM decisions WHERE is_override = 1").fetchone()[0]
            total_checks = conn.execute("SELECT COUNT(*) FROM checks").fetchone()[0]
            passed_checks = conn.execute(
                "SELECT COUNT(*) FROM checks WHERE numeric_check_passed = 1"
            ).fetchone()[0]
        agreement_rate = ((total_dec - overrides) / total_dec * 100.0) if total_dec else None
        faithfulness = (passed_checks / total_checks * 100.0) if total_checks else 100.0
        return {
            "total_decisions": total_dec,
            "override_count": overrides,
            "agreement_rate_pct": round(agreement_rate, 1) if agreement_rate is not None else None,
            "total_logged_checks": total_checks,
            "numeric_faithfulness_pct": round(faithfulness, 1),
        }
