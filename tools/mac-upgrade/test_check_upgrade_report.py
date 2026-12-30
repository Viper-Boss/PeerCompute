#!/usr/bin/env python3
"""Unit tests and synthetic API/CLI counterexamples for check_upgrade_report.py."""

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
    def _run_cli(self, report_path: Path, *extra_args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HERE / "check_upgrade_report.py"), str(report_path), *extra_args],
            capture_output=True,
            text=True,
        )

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
        ok, errors, summary = checker.check_report(report, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertEqual(summary, {})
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
        r1 = make_valid_report("709e59c")
        r1["scenarios"][0]["balance_changes"]["maintenance"] += 1
        ok, errors, _ = checker.check_report(r1, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("do not sum to 0" in e for e in errors))

        r2 = make_valid_report("709e59c")
        r2["scenarios"][1]["balance_changes"]["new-buyer"] -= 10
        r2["scenarios"][1]["balance_changes"]["new-seller"] += 10
        ok, errors, _ = checker.check_report(r2, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("do not match expected values" in e for e in errors))

        r3 = make_valid_report("709e59c")
        r3["scenarios"][2]["balance_changes"]["contracts"] = 1
        ok, errors, _ = checker.check_report(r3, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("contracts" in e for e in errors))

        r4 = make_valid_report("709e59c")
        r4["scenarios"][0]["balance_changes"]["maintenance"] = float(
            r4["scenarios"][0]["balance_changes"]["maintenance"]
        )
        ok, errors, _ = checker.check_report(r4, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertTrue(any("strict int" in e for e in errors))

    def test_api_unhashable_earlier_version_and_scenario_name_do_not_crash(self) -> None:
        for bad_ver in (["709e59c"], {"version": "709e59c"}, True, 123, None):
            report = make_valid_report("709e59c")
            report["earlier_version"] = bad_ver
            ok, errors, summary = checker.check_report(report, expected_old="709e59c")
            self.assertFalse(ok)
            self.assertEqual(summary, {})
            self.assertTrue(any("earlier_version must be a string" in e for e in errors))

        for bad_name in (["four pairs, fixed price"], {"name": "four pairs"}, 42, None):
            report = make_valid_report("709e59c")
            report["scenarios"][0]["name"] = bad_name
            ok, errors, summary = checker.check_report(report, expected_old="709e59c")
            self.assertFalse(ok)
            self.assertEqual(summary, {})
            self.assertTrue(any("scenario[0].name must be a string" in e for e in errors))

    def test_api_cleanup_strict_types_reject_coercion(self) -> None:
        bad_cleanups = [
            {"programs_that_had_to_be_killed": False, "ports_still_open": 0, "temporary_folder_removed": True},
            {"programs_that_had_to_be_killed": 0.0, "ports_still_open": 0, "temporary_folder_removed": True},
            {"programs_that_had_to_be_killed": 0, "ports_still_open": False, "temporary_folder_removed": True},
            {"programs_that_had_to_be_killed": 0, "ports_still_open": 0.0, "temporary_folder_removed": True},
            {"programs_that_had_to_be_killed": 0, "ports_still_open": 0, "temporary_folder_removed": 1},
            {"programs_that_had_to_be_killed": 0, "ports_still_open": 0, "temporary_folder_removed": 1.0},
            {"programs_that_had_to_be_killed": 0, "ports_still_open": 0, "temporary_folder_removed": False},
            {"programs_that_had_to_be_killed": 0, "ports_still_open": 0},
            {
                "programs_that_had_to_be_killed": 0,
                "ports_still_open": 0,
                "temporary_folder_removed": True,
                "extra": "nope",
            },
            [],
        ]
        for bad in bad_cleanups:
            report = make_valid_report("709e59c")
            report["cleanup"] = bad
            ok, errors, summary = checker.check_report(report, expected_old="709e59c")
            self.assertFalse(ok, f"expected cleanup={bad!r} to fail")
            self.assertEqual(summary, {})
            self.assertTrue(any("cleanup" in e for e in errors), errors)

    def test_api_does_not_leak_private_sentinel_values(self) -> None:
        sentinel = "SECRET_SENTINEL_999"
        report = make_valid_report("709e59c")
        report["error"] = {"detail": sentinel}
        report["earlier_version"] = sentinel
        report["scenarios"][0]["name"] = sentinel
        report["scenarios"][1]["checks"]["no order was paid twice"] = sentinel
        report["scenarios"][2]["balance_changes"][sentinel] = 1
        report["cleanup"] = {"programs_that_had_to_be_killed": sentinel, "ports_still_open": 0, "temporary_folder_removed": True}
        ok, errors, summary = checker.check_report(report, expected_old="709e59c")
        self.assertFalse(ok)
        self.assertEqual(summary, {})
        combined = json.dumps({"errors": errors, "summary": summary})
        self.assertNotIn(sentinel, combined)

    def test_counterexample_dirty_logs_and_version_mismatch_fail(self) -> None:
        r1 = make_valid_report("709e59c")
        r1["logs_are_clean"] = False
        self.assertFalse(checker.check_report(r1)[0])

        r2 = make_valid_report("709e59c")
        self.assertFalse(checker.check_report(r2, expected_old="af4d387")[0])

    def test_cli_json_sanitized_errors_and_exit_codes(self) -> None:
        sentinel = "SECRET_CLI_LEAK_CHECK"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # Valid report passes
            good = tmp_dir / "good.json"
            good.write_text(json.dumps(make_valid_report("709e59c")), encoding="utf-8")
            res_good = self._run_cli(good, "--expected-old", "709e59c", "--json")
            self.assertEqual(res_good.returncode, 0, res_good.stderr)
            self.assertEqual(res_good.stderr, "")
            self.assertTrue(json.loads(res_good.stdout)["ok"])

            # Missing file: exit 1, structured JSON, no local path leak
            missing = tmp_dir / "does-not-exist-secret.json"
            res_missing = self._run_cli(missing, "--json")
            self.assertEqual(res_missing.returncode, 1)
            self.assertEqual(res_missing.stderr, "")
            payload = json.loads(res_missing.stdout)
            self.assertFalse(payload["ok"])
            self.assertNotIn(str(missing), res_missing.stdout)
            self.assertNotIn("Traceback", res_missing.stdout)

            # Invalid UTF-8, invalid JSON, NaN, overly long int, unhashable fields, type-coerced cleanup, sentinel value
            raw_cases = [
                ("bad-utf8.json", b"\xff\xfe\x80" + sentinel.encode("ascii")),
                ("bad-syntax.json", f'{{"passed": true, "{sentinel}":'.encode("utf-8")),
                ("bad-nan.json", b'{"passed": true, "price": NaN}'),
                ("huge-int.json", (b'{"price": ' + b"9" * 5000 + b"}")),
                (
                    "unhashable.json",
                    json.dumps({
                        **make_valid_report("709e59c"),
                        "earlier_version": [],
                        "scenarios": [{**make_valid_report("709e59c")["scenarios"][0], "name": {}}],
                    }).encode("utf-8"),
                ),
                (
                    "cleanup-coerce.json",
                    json.dumps({
                        **make_valid_report("709e59c"),
                        "cleanup": {
                            "programs_that_had_to_be_killed": False,
                            "ports_still_open": 0.0,
                            "temporary_folder_removed": 1,
                        },
                    }).encode("utf-8"),
                ),
                (
                    "sentinel.json",
                    json.dumps({
                        **make_valid_report("709e59c"),
                        "error": sentinel,
                        "earlier_version": sentinel,
                    }).encode("utf-8"),
                ),
            ]
            for filename, content in raw_cases:
                target = tmp_dir / filename
                target.write_bytes(content)
                res = self._run_cli(target, "--json")
                self.assertEqual(res.returncode, 1, f"{filename} should exit 1")
                self.assertEqual(res.stderr, "", f"{filename} should not print stderr in --json mode")
                parsed = json.loads(res.stdout)
                self.assertFalse(parsed["ok"], f"{filename} should fail")
                self.assertEqual(parsed["summary"], {}, f"{filename} summary should be empty")
                self.assertTrue(parsed["errors"], f"{filename} should include error reason")
                self.assertNotIn("Traceback", res.stdout)
                self.assertNotIn(str(target), res.stdout)
                self.assertNotIn(str(tmp_dir), res.stdout)
                self.assertNotIn(sentinel, res.stdout)


if __name__ == "__main__":
    unittest.main()
