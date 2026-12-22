"""Zero-dependency REST API & static file server for UC7 Multi-Lending Exposure Check."""

from __future__ import annotations

import json
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .audit import AuditStore
from .engine import load_applications, load_loans, run_exposure_check
from .llm import answer_underwriter_question, detect_active_provider, generate_exposure_memo
from .models import Application
from .normalize import mask_pan, mask_phone
from .policy import load_policy

ROOT_DIR = Path(__file__).resolve().parents[2]
WEB_DIR = ROOT_DIR / "web"


class ExposureService:
    """In-memory state holding loaded policy, dummy datasets, and audit store."""

    def __init__(self) -> None:
        self.policy = load_policy()
        self.applications = load_applications()
        self.apps_by_id = {a.applicant_id: a for a in self.applications}
        self.bureau_loans, self.internal_loans = load_loans()
        self.audit = AuditStore()

    def build_applicant_list(self) -> list[dict[str, Any]]:
        decisions = self.audit.get_latest_decisions()
        items = []
        for app in self.applications:
            res = run_exposure_check(app, self.bureau_loans, self.internal_loans, self.policy)
            items.append(
                {
                    **app.to_masked_dict(mask_pan, mask_phone),
                    "flag": res.flag,
                    "existing_active_loans": res.metrics["existing_active_loans"],
                    "duplicates_removed": res.metrics["duplicates_removed"],
                    "manual_review_count": res.metrics["records_for_manual_review"],
                    "emi_share_pct": res.metrics["emi_share_pct"],
                    "latest_decision": decisions.get(app.applicant_id),
                }
            )
        return items

    def compute_kpis(self) -> dict[str, Any]:
        total = len(self.applications)
        flagged = 0
        eligible = 0
        refer = 0
        not_eligible = 0
        duplicates_caught = 0
        manual_review_files = 0
        for app in self.applications:
            res = run_exposure_check(app, self.bureau_loans, self.internal_loans, self.policy)
            if res.flag == "Eligible":
                eligible += 1
            elif res.flag == "Refer":
                refer += 1
                flagged += 1
            else:
                not_eligible += 1
                flagged += 1
            duplicates_caught += res.metrics["duplicates_removed"]
            if res.metrics["records_for_manual_review"] > 0:
                manual_review_files += 1

        audit_stats = self.audit.get_decision_stats()
        return {
            "total_applications": total,
            "eligible_count": eligible,
            "refer_count": refer,
            "not_eligible_count": not_eligible,
            "flag_rate_pct": round((flagged / total * 100.0), 1) if total else 0.0,
            "duplicates_caught": duplicates_caught,
            "manual_review_files": manual_review_files,
            "manual_review_rate_pct": round((manual_review_files / total * 100.0), 1) if total else 0.0,
            "llm_provider": detect_active_provider(),
            **audit_stats,
            "recent_decisions": self.audit.get_recent_events(limit=15),
        }

    def check_application(
        self,
        payload: dict[str, Any],
        log_audit: bool = True,
    ) -> dict[str, Any]:
        app_id = str(payload.get("applicant_id", "")).strip()
        custom = payload.get("application")
        if custom and isinstance(custom, dict):
            app = Application(
                applicant_id=str(custom.get("applicant_id", "CUSTOM-001")),
                full_name=str(custom.get("full_name", "Custom Applicant")),
                dob=str(custom.get("dob", "")),
                pan=str(custom.get("pan", "")),
                phone=str(custom.get("phone", "")),
                monthly_income=(
                    float(custom["monthly_income"])
                    if custom.get("monthly_income") not in (None, "")
                    else None
                ),
                loan_amount=float(custom.get("loan_amount", 0)),
                tenure_months=int(custom.get("tenure_months", 0)),
                interest_rate_pct=float(custom.get("interest_rate_pct", 0)),
                product_requested=str(custom.get("product_requested", "Personal Loan")),
                scenario_tag="External UC1 API payload",
            )
        elif app_id in self.apps_by_id:
            app = self.apps_by_id[app_id]
        else:
            raise KeyError(f"Unknown applicant_id: {app_id}")

        overrides = payload.get("policy_overrides")
        use_llm = bool(payload.get("use_llm", True))
        res = run_exposure_check(
            app,
            self.bureau_loans,
            self.internal_loans,
            self.policy,
            policy_overrides=overrides if isinstance(overrides, dict) else None,
        )
        res_dict = res.to_dict()
        res_dict["llm_memo"] = generate_exposure_memo(res_dict, use_llm=use_llm)
        if log_audit:
            self.audit.log_check(res_dict)
        latest_decisions = self.audit.get_latest_decisions()
        res_dict["latest_decision"] = latest_decisions.get(app.applicant_id)
        return res_dict

    def chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        question = str(payload.get("question", "")).strip()
        if not question:
            raise ValueError("Question cannot be empty.")
        res_dict = self.check_application(
            {
                "applicant_id": payload.get("applicant_id", ""),
                "application": payload.get("application"),
                "policy_overrides": payload.get("policy_overrides"),
                "use_llm": False,
            },
            log_audit=False,
        )
        use_llm = bool(payload.get("use_llm", True))
        qa = answer_underwriter_question(question, res_dict, use_llm=use_llm)
        return {"application_id": res_dict["application_id"], "question": question, **qa}


def create_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    service = ExposureService()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep terminal output clean

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/health":
                self._send_json(
                    {
                        "status": "ok",
                        "module": "uc7_multi_lending",
                        "llm_provider": detect_active_provider(),
                        "applicants_loaded": len(service.applications),
                        "bureau_loans_loaded": len(service.bureau_loans),
                        "internal_loans_loaded": len(service.internal_loans),
                    }
                )
                return

            if path == "/api/policy":
                self._send_json(service.policy.to_dict())
                return

            if path == "/api/applicants":
                self._send_json({"applicants": service.build_applicant_list()})
                return

            if path == "/api/kpis":
                self._send_json(service.compute_kpis())
                return

            if path.startswith("/api/export/"):
                app_id = path.removeprefix("/api/export/").strip("/")
                try:
                    data = service.check_application(
                        {"applicant_id": app_id, "use_llm": False},
                        log_audit=False,
                    )
                    self._send_json(data)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
                return

            # Static files from web/
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            candidate = (WEB_DIR / rel).resolve()
            if not str(candidate).startswith(str(WEB_DIR.resolve())) or not candidate.is_file():
                candidate = WEB_DIR / "index.html"
            if candidate.is_file():
                mime, _ = mimetypes.guess_type(str(candidate))
                content = candidate.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON payload"}, status=HTTPStatus.BAD_REQUEST)
                return

            try:
                if path == "/api/check":
                    result = service.check_application(body, log_audit=True)
                    self._send_json(result)
                    return

                if path == "/api/chat":
                    reply = service.chat(body)
                    self._send_json(reply)
                    return

                if path == "/api/decision":
                    app_id = str(body.get("applicant_id", "")).strip()
                    module_flag = str(body.get("module_flag", "")).strip()
                    decision = str(body.get("decision", "")).strip()
                    reviewer = str(body.get("reviewer", "Underwriter")).strip()
                    notes = str(body.get("notes", "")).strip()
                    if decision not in ("Approve", "Refer", "Reject"):
                        self._send_json(
                            {"error": "decision must be Approve, Refer, or Reject"},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    rec = service.audit.log_decision(
                        application_id=app_id,
                        module_flag=module_flag,
                        underwriter_decision=decision,
                        reviewer=reviewer,
                        notes=notes,
                    )
                    self._send_json({"saved": True, "decision": rec, "kpis": service.compute_kpis()})
                    return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return ThreadingHTTPServer((host, port), Handler)
