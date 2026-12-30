#!/usr/bin/env python3
"""Unit and integration tests for tools/seller-delivery-check/check_delivery.py."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import check_delivery  # noqa: E402

HEX_ID_RE = re.compile(r"0x[0-9a-fA-F]{16,}")


def _reject_constant(_token: str) -> None:
    raise ValueError("non-finite JSON constant")


class SellerDeliveryCheckTests(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HERE / "check_delivery.py"), *args],
            capture_output=True,
            text=True,
        )

    def _assert_sanitized(self, text: str) -> None:
        self.assertIsNone(HEX_ID_RE.search(text), "output must not expose hex addresses, order IDs, tx hashes, or signatures")
        self.assertNotIn("Traceback", text)
        self.assertNotIn(str(HERE), text)
        bad = [c for c in text if (ord(c) < 0x20 and c != "\n") or (0x7F <= ord(c) <= 0x9F)]
        self.assertEqual(bad, [], f"unexpected control chars: {bad!r}")

    def test_no_assert_statements_in_check_delivery_module(self) -> None:
        tree = ast.parse((HERE / "check_delivery.py").read_text(encoding="utf-8"))
        asserts = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
        self.assertEqual(asserts, [], "check_delivery.py must use unconditional runtime checks, not assert")

    def test_serial_control_passes_market_and_direct(self) -> None:
        res = self._run_cli("--mode", "serial", "--way", "both", "--rounds", "1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stderr, "")
        self._assert_sanitized(res.stdout)
        payload = json.loads(res.stdout, parse_constant=_reject_constant)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["simulated"])
        self.assertTrue(payload["local_anvil_only"])
        self.assertFalse(payload["auto_retry_used"])
        self.assertEqual(len(payload["results"]), 2)
        by_way = {r["way"]: r for r in payload["results"]}

        # Fixed 250_001 (fee 2_500, net 247_501) + metered (5*100_003 + 7*400_033)//1000 = 2_900 (fee 29, net 2_871)
        m = by_way["market"]
        self.assertTrue(m["ok"])
        self.assertTrue(m["inferences_per_order_exact"])
        self.assertTrue(m["no_extra_payments"])
        self.assertEqual(m["warnings"], {"delivery_not_committed": 0, "delivery_pending": 0})
        self.assertEqual(m["accounting"]["total_buyer_spend"], "252901")
        self.assertEqual(m["accounting"]["total_seller_net"], "250372")
        self.assertEqual(m["accounting"]["total_fee"], "2529")
        self.assertEqual(m["accounting"]["expected_fee"], "2529")
        self.assertEqual(m["accounting"]["escrow_remaining"], "0")
        self.assertTrue(m["accounting"]["exact_conservation"])

        d = by_way["direct"]
        self.assertTrue(d["ok"])
        self.assertEqual(d["accounting"]["total_buyer_spend"], "252901")
        self.assertEqual(d["accounting"]["total_seller_net"], "252901")
        self.assertEqual(d["accounting"]["total_fee"], "0")
        self.assertEqual(d["accounting"]["expected_fee"], "0")
        self.assertEqual(d["accounting"]["escrow_remaining"], "0")
        self.assertTrue(d["accounting"]["exact_conservation"])

    def test_report_sanitization_and_exit_code_contract(self) -> None:
        res_json = self._run_cli("--mode", "all", "--way", "market", "--rounds", "1", "--json")
        self.assertEqual(res_json.stderr, "")
        self._assert_sanitized(res_json.stdout)
        payload = json.loads(res_json.stdout, parse_constant=_reject_constant)
        self.assertEqual(res_json.returncode, 0 if payload["ok"] else 1)
        self.assertEqual(
            [r["mode"] for r in payload["results"]],
            ["serial_control", "natural_parallel", "synthetic_barrier_stress"],
        )

        res_zh = self._run_cli("--mode", "all", "--way", "market", "--rounds", "1")
        self.assertEqual(res_zh.stderr, "")
        self._assert_sanitized(res_zh.stdout)
        self.assertIn("卖家并行交付验收报告", res_zh.stdout)
        self.assertIn("serial_control", res_zh.stdout)
        self.assertIn("natural_parallel", res_zh.stdout)
        self.assertIn("synthetic_barrier_stress", res_zh.stdout)

    def test_failed_round_forces_nonzero_exit_without_masking(self) -> None:
        bad_round = check_delivery.evaluate_round_outcome(
            fixed_result={"ok": False, "error": "http_503_chain_unavailable"},
            metered_result={"ok": False, "error": "missing_deliver_tx"},
            fixed_runs=2,
            stream_runs=1,
            funded_delta=3,
            fixed_delivered=False,
            metered_delivered=False,
            fixed_settled=False,
            metered_settled=False,
            warnings_delta={"delivery_not_committed": 1, "delivery_pending": 1},
            balances_conserved=False,
            fees_exact=False,
        )
        self.assertFalse(bad_round["passed"])
        self.assertIn("fixed_http_503_chain_unavailable", bad_round["failure_reasons"])
        self.assertIn("metered_missing_deliver_tx", bad_round["failure_reasons"])
        self.assertIn("warning_delivery_not_committed", bad_round["failure_reasons"])
        self.assertIn("warning_delivery_pending", bad_round["failure_reasons"])
        self.assertIn("fixed_inference_count_mismatch", bad_round["failure_reasons"])
        self.assertIn("payment_count_mismatch", bad_round["failure_reasons"])
        self.assertIn("balance_conservation_mismatch", bad_round["failure_reasons"])
        self.assertIn("fee_rounding_mismatch", bad_round["failure_reasons"])

        fake_failed = {
            "ok": False,
            "simulated": True,
            "local_anvil_only": True,
            "auto_retry_used": False,
            "rounds_per_mode": 1,
            "results": [
                check_delivery.aggregate_mode_results(
                    "natural_parallel",
                    "market",
                    [bad_round],
                    {
                        "fixed_runs": 2,
                        "stream_runs": 1,
                        "funded_events": 3,
                        "warn_not_committed": 1,
                        "warn_pending": 1,
                        "buyer_spend": 0,
                        "seller_net": 0,
                        "fee": 0,
                        "expected_fee": 2529,
                        "escrow_remaining": 100,
                        "conservation_ok": 0,
                    },
                )
            ],
            "boundaries": [],
        }
        with mock.patch.object(check_delivery, "run_acceptance", return_value=fake_failed):
            with mock.patch("builtins.print") as printed:
                rc = check_delivery.main(["--mode", "natural", "--rounds", "1", "--json"])
                self.assertEqual(rc, 1)
                emitted = json.loads(printed.call_args.args[0], parse_constant=_reject_constant)
                self.assertFalse(emitted["ok"])

    def test_cli_invalid_args_sanitized(self) -> None:
        sentinel = "SECRET_DELIVERY_SENTINEL"
        ctrl = "\x1b[31m\x07"
        for want_json in (False, True):
            args = [f"--bogus-{sentinel}{ctrl}", *(["--json"] if want_json else [])]
            res = self._run_cli(*args)
            self.assertEqual(res.returncode, 1)
            combined = res.stdout + res.stderr
            self._assert_sanitized(combined)
            self.assertNotIn(sentinel, combined)
            if want_json:
                self.assertEqual(res.stderr, "")
                self.assertFalse(json.loads(res.stdout, parse_constant=_reject_constant)["ok"])
            else:
                self.assertEqual(res.stdout, "")


if __name__ == "__main__":
    unittest.main()
