"""Automated test suite covering all 10 PDF test cases, edge cases, and LLM guardrails."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exposure.audit import AuditStore
from exposure.calculator import calc_emi, calc_max_loan_for_emi
from exposure.engine import load_applications, load_loans, run_exposure_check
from exposure.llm import (
    answer_underwriter_question,
    build_safe_llm_context,
    redact_pii_text,
    verify_numeric_faithfulness,
)
from exposure.policy import load_policy


class TestExposureEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.policy = load_policy()
        cls.apps = {a.applicant_id: a for a in load_applications()}
        cls.bureau, cls.internal = load_loans()

    def _run(self, app_id: str, overrides: dict | None = None):
        return run_exposure_check(
            self.apps[app_id],
            self.bureau,
            self.internal,
            self.policy,
            policy_overrides=overrides,
        )

    def test_01_meena_no_existing_loans_eligible(self) -> None:
        res = self._run("APP001")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["existing_active_loans"], 0)
        self.assertTrue(res.metrics["is_new_to_credit"])

    def test_02_ravi_too_many_active_loans_refer(self) -> None:
        res = self._run("APP002")
        self.assertEqual(res.flag, "Refer")
        self.assertAlmostEqual(res.metrics["existing_outstanding"], 290000.0, places=2)
        self.assertAlmostEqual(res.metrics["existing_emi"], 14000.0, places=2)
        self.assertAlmostEqual(res.metrics["new_emi"], 10574.22, places=2)
        self.assertAlmostEqual(res.metrics["emi_share_pct"], 49.15, places=2)
        self.assertEqual(res.metrics["existing_active_loans"], 3)
        self.assertEqual(res.metrics["active_loans_after_loan"], 4)
        self.assertIn("ACTIVE_LOAN_LIMIT_EXCEEDED", res.reason_codes)

    def test_02b_ravi_policy_override_flips_to_eligible(self) -> None:
        res = self._run("APP002", overrides={"max_active_loans": 4})
        self.assertEqual(res.flag, "Eligible")

    def test_03_arjun_debt_and_emi_over_limit_not_eligible(self) -> None:
        res = self._run("APP003")
        self.assertEqual(res.flag, "Not eligible")
        self.assertAlmostEqual(res.metrics["total_debt_after_loan"], 750000.0, places=2)
        self.assertAlmostEqual(res.metrics["emi_share_pct"], 70.72, places=2)
        self.assertIn("TOTAL_DEBT_LIMIT_EXCEEDED", res.reason_codes)
        self.assertIn("EMI_SHARE_LIMIT_EXCEEDED", res.reason_codes)

    def test_04_priya_duplicate_across_bureau_and_internal_counted_once(self) -> None:
        res = self._run("APP004")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["duplicates_removed"], 1)
        self.assertAlmostEqual(res.metrics["existing_outstanding"], 90000.0, places=2)
        self.assertEqual(res.metrics["existing_active_loans"], 1)

    def test_05_suresh_name_typo_matched_by_pan(self) -> None:
        res = self._run("APP006")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["existing_active_loans"], 1)
        self.assertEqual(res.loans[0]["match_method"], "pan")

    def test_06_07_karthik_phone_dob_match_and_name_only_manual_review(self) -> None:
        res = self._run("APP005")
        self.assertEqual(res.flag, "Refer")
        self.assertEqual(res.metrics["existing_active_loans"], 1)
        self.assertAlmostEqual(res.metrics["existing_outstanding"], 70000.0, places=2)
        self.assertEqual(res.metrics["records_for_manual_review"], 1)
        self.assertIn("NAME_ONLY_MATCH_REVIEW", res.reason_codes)

    def test_08_kavita_closed_loans_ignored(self) -> None:
        res = self._run("APP007")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["existing_active_loans"], 1)
        self.assertEqual(res.metrics["closed_ignored"], 2)

    def test_08b_deepak_closed_name_only_loan_does_not_trigger_refer(self) -> None:
        res = self._run("APP008")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["records_for_manual_review"], 0)
        self.assertEqual(res.metrics["closed_ignored"], 1)

    def test_09_rohan_overdue_loan_gt_30_dpd_not_dropped(self) -> None:
        res = self._run("APP009")
        self.assertEqual(res.flag, "Refer")
        self.assertEqual(res.metrics["existing_active_loans"], 1)
        self.assertEqual(res.metrics["overdue_loans"], 1)
        self.assertEqual(res.metrics["overdue_gt_limit_loans"], 1)
        self.assertIn("OVERDUE_DPD_EXCEEDED", res.reason_codes)

        res_hard = self._run("APP009", overrides={"overdue_gt_limit_flag": "Not eligible"})
        self.assertEqual(res_hard.flag, "Not eligible")

    def test_09b_ananya_mild_overdue_warning_still_eligible(self) -> None:
        res = self._run("APP010")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["overdue_loans"], 1)
        self.assertEqual(res.metrics["overdue_gt_limit_loans"], 0)
        self.assertTrue(any("mild delinquency" in w.lower() for w in res.warnings))

    def test_10_vikram_zero_income_not_eligible(self) -> None:
        res = self._run("APP011")
        self.assertEqual(res.flag, "Not eligible")
        self.assertEqual(res.status, "invalid_input")
        self.assertIn("INCOME_ZERO_OR_MISSING", res.reason_codes)

    def test_11_neha_zero_interest_promo_no_division_by_zero(self) -> None:
        res = self._run("APP012")
        self.assertEqual(res.flag, "Eligible")
        self.assertAlmostEqual(res.metrics["new_emi"], 5000.0, places=2)
        self.assertAlmostEqual(calc_emi(60000, 0, 12), 5000.0, places=2)

    def test_12_imran_masked_account_duplicate_corroborated(self) -> None:
        res = self._run("APP013")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["duplicates_removed"], 1)
        self.assertEqual(res.metrics["existing_active_loans"], 1)

    def test_13_sunita_masked_account_collision_manual_review(self) -> None:
        res = self._run("APP014")
        self.assertEqual(res.flag, "Refer")
        self.assertEqual(res.metrics["duplicates_removed"], 0)
        self.assertEqual(res.metrics["records_for_manual_review"], 1)
        self.assertIn("AMBIGUOUS_DUPLICATE_REVIEW", res.reason_codes)

    def test_14_manoj_missing_account_fallback_dedup(self) -> None:
        res = self._run("APP015")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["duplicates_removed"], 1)
        self.assertEqual(res.metrics["existing_active_loans"], 1)

    def test_15_pooja_internal_balance_wins_over_stale_bureau(self) -> None:
        res = self._run("APP016")
        self.assertEqual(res.flag, "Eligible")
        self.assertEqual(res.metrics["duplicates_removed"], 1)
        self.assertAlmostEqual(res.metrics["existing_outstanding"], 70000.0, places=2)

    def test_16_aravind_precedence_not_eligible_wins_and_all_reasons_returned(self) -> None:
        res = self._run("APP017")
        self.assertEqual(res.flag, "Not eligible")
        self.assertIn("TOTAL_DEBT_LIMIT_EXCEEDED", res.reason_codes)
        self.assertIn("EMI_SHARE_LIMIT_EXCEEDED", res.reason_codes)
        self.assertIn("ACTIVE_LOAN_LIMIT_EXCEEDED", res.reason_codes)
        self.assertIn("NAME_ONLY_MATCH_REVIEW", res.reason_codes)

    def test_17_divya_exact_boundary_limits_pass(self) -> None:
        res = self._run("APP018")
        self.assertEqual(res.flag, "Eligible")
        self.assertAlmostEqual(res.metrics["total_debt_after_loan"], 500000.0, places=2)
        self.assertAlmostEqual(res.metrics["emi_share_pct"], 50.0, places=2)
        self.assertEqual(res.metrics["active_loans_after_loan"], 3)

    def test_18_sanjay_multi_branch_internal_loans_counted(self) -> None:
        res = self._run("APP019")
        self.assertEqual(res.flag, "Refer")
        self.assertEqual(res.metrics["existing_active_loans"], 3)
        self.assertEqual(res.metrics["active_loans_after_loan"], 4)

    def test_19_farah_missing_emi_and_settled_history(self) -> None:
        res = self._run("APP020")
        self.assertEqual(res.flag, "Refer")
        self.assertEqual(res.metrics["missing_emi_loans"], 1)
        self.assertEqual(res.metrics["derogatory_closed"], 1)
        self.assertIn("MISSING_EMI_DATA", res.reason_codes)

    def test_20_pii_redaction_and_safe_llm_context(self) -> None:
        res = self._run("APP002").to_dict()
        ctx_text = json.dumps(build_safe_llm_context(res))
        self.assertNotIn("ABCDE1002B", ctx_text)
        self.assertNotIn("9876500002", ctx_text)
        self.assertNotIn("1990-06-12", ctx_text)
        scrubbed = redact_pii_text("PAN ABCDE1002B and phone +91-9876500002")
        self.assertNotIn("ABCDE1002B", scrubbed)
        self.assertNotIn("9876500002", scrubbed)

    def test_21_numeric_faithfulness_verifier(self) -> None:
        res = self._run("APP002").to_dict()
        good_text = res["llm_memo"]["text"]
        ok, flagged = verify_numeric_faithfulness(good_text, res)
        self.assertTrue(ok, f"Unexpected flagged numbers: {flagged}")

        hallucinated = "Total debt is ₹9,99,999 and EMI share is 88.8%."
        ok2, flagged2 = verify_numeric_faithfulness(hallucinated, res)
        self.assertFalse(ok2)
        self.assertIn("₹9,99,999", flagged2)
        self.assertIn("88.8%", flagged2)

    def test_22_max_affordable_loan_simulator_and_offline_qa(self) -> None:
        res = self._run("APP002").to_dict()
        # Ravi: income 50k -> 50% cap = 25k total EMI, existing 14k -> 11k headroom
        expected_max_by_emi = calc_max_loan_for_emi(11000.0, 24.0, 24)
        self.assertAlmostEqual(res["metrics"]["max_affordable_loan"], expected_max_by_emi, places=0)
        reply = answer_underwriter_question("What max loan keeps EMI under 50%?", res, use_llm=False)
        self.assertTrue(reply["numeric_check_passed"])
        self.assertIn("₹", reply["answer"])

    def test_23_audit_store_logs_and_override_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = AuditStore(data_dir=tmp)
            res = self._run("APP002").to_dict()
            store.log_check(res)
            rec = store.log_decision("APP002", "Refer", "Approve", reviewer="TestUW", notes="Exception")
            self.assertTrue(rec["is_override"])
            stats = store.get_decision_stats()
            self.assertEqual(stats["total_decisions"], 1)
            self.assertEqual(stats["override_count"], 1)
            self.assertEqual(stats["agreement_rate_pct"], 0.0)


if __name__ == "__main__":
    unittest.main()
