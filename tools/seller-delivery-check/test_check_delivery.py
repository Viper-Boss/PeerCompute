#!/usr/bin/env python3
"""Unit and integration tests for tools/seller-delivery-check/check_delivery.py."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import time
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
        by_mode = {r["mode"]: r for r in payload["results"]}
        self.assertFalse(by_mode["serial_control"]["backend_sync"]["required"])
        self.assertIsNone(by_mode["serial_control"]["backend_sync"]["synchronized_rounds"])
        self.assertEqual(by_mode["natural_parallel"]["mode_kind"], "natural_parallel")
        self.assertFalse(by_mode["natural_parallel"]["backend_sync"]["required"])
        self.assertIsNone(by_mode["natural_parallel"]["backend_sync"]["synchronized_rounds"])
        self.assertEqual(by_mode["synthetic_barrier_stress"]["mode_kind"], "synthetic_stress")
        self.assertTrue(by_mode["synthetic_barrier_stress"]["backend_sync"]["required"])
        self.assertEqual(by_mode["synthetic_barrier_stress"]["backend_sync"]["synchronized_rounds"], 1)
        self.assertEqual(by_mode["synthetic_barrier_stress"]["backend_sync"]["failed_sync_rounds"], 0)

        res_zh = self._run_cli("--mode", "all", "--way", "market", "--rounds", "1")
        self.assertEqual(res_zh.stderr, "")
        self._assert_sanitized(res_zh.stdout)
        self.assertIn("卖家并行交付验收报告", res_zh.stdout)
        self.assertIn("serial_control", res_zh.stdout)
        self.assertIn("natural_parallel", res_zh.stdout)
        self.assertIn("synthetic_barrier_stress", res_zh.stdout)
        self.assertIn("后端同步成功 1/1 轮", res_zh.stdout)
        self.assertIn("普通并行，仅入口同步", res_zh.stdout)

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

    def test_sync_failure_states_always_fail_round_even_when_settled(self) -> None:
        base_ok = dict(
            fixed_result={"ok": True, "error": None},
            metered_result={"ok": True, "error": None},
            fixed_runs=1,
            stream_runs=1,
            funded_delta=2,
            fixed_delivered=True,
            metered_delivered=True,
            fixed_settled=True,
            metered_settled=True,
            warnings_delta={"delivery_not_committed": 0, "delivery_pending": 0},
            balances_conserved=True,
            fees_exact=True,
        )
        # Ordinary parallel does not require backend sync.
        nat = check_delivery.evaluate_round_outcome(
            **base_ok,
            sync_required=False,
            backend_sync={"required": False, "status": "not_applicable", "synchronized": None},
        )
        self.assertTrue(nat["passed"])
        self.assertEqual(nat["sync_status"], "not_applicable")
        self.assertIsNone(nat["sync_ok"])

        for bad_sync, expected_reason in (
            ({"required": True, "status": "broken", "synchronized": False}, "backend_sync_broken"),
            ({"required": True, "status": "timed_out", "synchronized": False}, "backend_sync_timed_out"),
            ({"required": True, "status": "incomplete_arrival", "synchronized": False}, "backend_sync_incomplete_arrival"),
            ({"required": True, "status": "unknown", "synchronized": False}, "backend_sync_unknown"),
            (None, "backend_sync_unknown"),
        ):
            outcome = check_delivery.evaluate_round_outcome(**base_ok, sync_required=True, backend_sync=bad_sync)
            self.assertFalse(outcome["passed"], expected_reason)
            self.assertFalse(outcome["sync_ok"], expected_reason)
            self.assertEqual(outcome["failure_reasons"], [expected_reason])

    def test_aborted_backend_sync_fails_nonzero_without_hanging_and_stays_sanitized(self) -> None:
        orig_wait = check_delivery._SyncEvidence.arrive_and_wait

        def abort_then_wait(self_sync, role: str) -> bool:
            if self_sync.required:
                self_sync.abort()
            return orig_wait(self_sync, role)

        captured: list[str] = []
        started = time.monotonic()
        with mock.patch.object(check_delivery._SyncEvidence, "arrive_and_wait", abort_then_wait):
            with mock.patch("builtins.print", side_effect=lambda s: captured.append(s)):
                rc = check_delivery.main(["--mode", "stress", "--way", "market", "--rounds", "1", "--json"])
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 15.0, "aborted backend sync must not hang")
        self.assertEqual(rc, 1)
        out = "\n".join(captured)
        self._assert_sanitized(out)
        payload = json.loads(out, parse_constant=_reject_constant)
        self.assertFalse(payload["ok"])
        [r] = payload["results"]
        self.assertEqual(r["mode"], "synthetic_barrier_stress")
        self.assertEqual(r["passed_rounds"], 0)
        self.assertEqual(r["failed_rounds"], 1)
        self.assertTrue(r["backend_sync"]["required"])
        self.assertEqual(r["backend_sync"]["synchronized_rounds"], 0)
        self.assertEqual(r["backend_sync"]["failed_sync_rounds"], 1)
        self.assertEqual(r["failure_reason_counts"], {"backend_sync_broken": 1})
        self.assertTrue(r["accounting"]["exact_conservation"])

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
