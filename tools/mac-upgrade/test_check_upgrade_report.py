#!/usr/bin/env python3
"""Unit tests and synthetic counterexamples for check_upgrade_report.py."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import check_upgrade_report as checker  # noqa: E402


def make_valid_report(earlier_version: str = "709e59c", price: int = 250_001) -> dict:
    reserves = checker.SUPPORTED_REVISIONS[earlier_version]["reserves"]
    spec = checker._expected_spec(price, reserves)
    scenarios = []
    for name in checker.EXPECTED_SCENARIO_ORDER:
        item = spec[name]
        scenarios.append({
            "name": name,
            "passed": True,
            "checks": {key: True for key in item["checks"]},
            "balance_changes": dict(item["balance_changes"]),
            "payments": item["payments"],
            "inferences": item["inferences"],
            "seconds": 1.0,
        })
    return {
        "scope": "synthetic test report",
        "earlier_version": earlier_version,
        "price": price,
        "fee_percent": 1,
        "passed": True,
        "error": None,
        "scenarios": scenarios,
        "logs_are_clean": True,
        "cleanup": {
            "programs_that_had_to_be_killed": 0,
            "ports_still_open": 0,
            "temporary_folder_removed": True,
        },
    }


class CheckUpgradeReportTests(unittest.TestCase):
    def test_valid_709e59c_passes_with_exact_conservation(self) -> None:
        report = make_valid_report("709e59c", price=250_001)
        ok, errors, summary = checker.check_report(report, expected_old="709e59c")
        self.assertTrue(ok, errors)
        self.assertEqual(errors, [])
        self.assertEqual(summary["total_payments"], 15)
        self.assertEqual(summary["total_inferences"], 15)
        self.assertEqual(summary["buyer_spend"], 2_897_011)
        self.assertEqual(summary["seller_net"], 2_878_041)
        self.assertEqual(summary["maintenance_fee"], 18_970)
        self.assertEqual(summary["zero_sum_delta"], 0)

    def test_valid_af4d387_passes_with_exact_conservation(self) -> None:
        report = make_valid_report("af4d387", price=250_000)
        ok, errors, summary = checker.check_report(report, expected_old="af4d387")
        self.assertTrue(ok, errors)
        self.assertEqual(summary["total_payments"], 17)
        self.assertEqual(summary["total_inferences"], 17)
        self.assertEqual(summary["zero_sum_delta"], 0)

    def test_counterexample_missing_pair_check_fails(self) -> None:
        report = make_valid_report("709e59c")
        del report["scenarios"][0]["checks"]["old-buyer got the answer of new-direct"]
        ok, errors, _ = checker.check_report(report, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("old-buyer got the answer of new-direct" in e for e in errors))

    def test_counterexample_failed_pair_check_with_forged_passed_fails(self) -> None:
        report = make_valid_report("709e59c")
        report["scenarios"][0]["checks"]["new-buyer got the answer of new-seller"] = False
        ok, errors, _ = checker.check_report(report, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("new-buyer got the answer of new-seller" in e for e in errors))

    def test_counterexample_missing_scenario_fails(self) -> None:
        report = make_valid_report("709e59c")
        report["scenarios"] = report["scenarios"][:-1]
        ok, errors, _ = checker.check_report(report, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("scenario list/order mismatch" in e for e in errors))

    def test_counterexample_duplicate_settlement_fails(self) -> None:
        for mutate in (
            lambda r: r["scenarios"][2]["checks"].__setitem__("no order was paid twice", False),
            lambda r: r["scenarios"][4]["checks"].__setitem__("each of them was paid once", False),
            lambda r: r["scenarios"][2].__setitem__("payments", 6),
            lambda r: r["scenarios"][4].__setitem__("payments", 1),
            lambda r: r["scenarios"][2]["checks"].__setitem__(
                "work that was interrupted is not repeated but refunded", False
            ),
        ):
            report = copy.deepcopy(make_valid_report("709e59c"))
            mutate(report)
            ok, errors, _ = checker.check_report(report, expected_old="709e59c")
            self.assertFalse(ok, "expected duplicate/re-execution counterexample to fail")
            self.assertTrue(errors)

    def test_counterexample_wrong_totals_and_locked_contracts_fail(self) -> None:
        # 1. Non-zero sum (maintenance off by +1)
        r1 = make_valid_report("709e59c")
        r1["scenarios"][0]["balance_changes"]["maintenance"] += 1
        ok, errors, _ = checker.check_report(r1, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("do not sum to 0" in e for e in errors))

        # 2. Zero-sum preserved, but wrong buyer/seller amount
        r2 = make_valid_report("709e59c")
        r2["scenarios"][1]["balance_changes"]["new-buyer"] -= 10
        r2["scenarios"][1]["balance_changes"]["new-seller"] += 10
        ok, errors, _ = checker.check_report(r2, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("balance_changes mismatch" in e for e in errors))

        # 3. Non-zero locked contracts delta
        r3 = make_valid_report("709e59c")
        r3["scenarios"][2]["balance_changes"]["contracts"] = 1
        ok, errors, _ = checker.check_report(r3, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("contracts" in e for e in errors))

        # 4. Bool / float masquerading as int
        r4 = make_valid_report("709e59c")
        r4["scenarios"][0]["balance_changes"]["maintenance"] = float(
            r4["scenarios"][0]["balance_changes"]["maintenance"]
        )
        ok, errors, _ = checker.check_report(r4, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("strict int" in e for e in errors))

    def test_counterexample_dirty_cleanup_logs_and_version_mismatch_fail(self) -> None:
        r1 = make_valid_report("709e59c")
        r1["cleanup"]["ports_still_open"] = 1
        self.assertFalse(checker.check_report(r1)[0])

        r2 = make_valid_report("709e59c")
        r2["logs_are_clean"] = False
        self.assertFalse(checker.check_report(r2)[0])

        r3 = make_valid_report("709e59c")
        r3["error"] = {"category": "boom"}
        self.assertFalse(checker.check_report(r3)[0])

        r4 = make_valid_report("709e59c")
        self.assertFalse(checker.check_report(r4, expected_old="af4d387")[0])

    def test_cli_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.json"
            bad = Path(tmp) / "bad.json"
            good.write_text(json.dumps(make_valid_report("709e59c")), encoding="utf-8")
            tampered = make_valid_report("709e59c")
            tampered["scenarios"][4]["payments"] = 1
            bad.write_text(json.dumps(tampered), encoding="utf-8")

            res_good = subprocess.run(
                [sys.executable, str(HERE / "check_upgrade_report.py"), str(good), "--expected-old", "709e59c"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_good.returncode, 0, res_good.stderr)
            self.assertIn("PASS:", res_good.stdout)

            res_bad = subprocess.run(
                [sys.executable, str(HERE / "check_upgrade_report.py"), str(bad), "--expected-old", "709e59c"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_bad.returncode, 1)
            self.assertIn("FAIL", res_bad.stderr)


if __name__ == "__main__":
    unittest.main()
