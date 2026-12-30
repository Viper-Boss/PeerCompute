#!/usr/bin/env python3
"""Unit and CLI tests for tools/load-calibration/calibrate.py."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import calibrate  # noqa: E402


def _reject_constant(_token: str) -> None:
    raise ValueError("non-finite JSON constant")


def _parse_finite_float(raw: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError("non-finite float")
    return val


class LoadCalibrationTests(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HERE / "calibrate.py"), *args],
            capture_output=True,
            text=True,
        )

    def _assert_no_control_chars(self, text: str) -> None:
        bad = [c for c in text if (ord(c) < 0x20 and c != "\n") or (0x7F <= ord(c) <= 0x9F)]
        self.assertEqual(bad, [], f"unexpected control chars: {bad!r}")

    def test_deterministic_and_temporal_split(self) -> None:
        first = calibrate.run_calibration()
        second = calibrate.run_calibration()
        self.assertEqual(calibrate._dumps_strict_json(first), calibrate._dumps_strict_json(second))
        self.assertTrue(first["simulated"])
        self.assertFalse(first["real_queue"])
        self.assertFalse(first["guarantee"])
        self.assertFalse(first["future_samples_used"])
        self.assertTrue(first["queued_always_zero"])
        self.assertTrue(first["estimated_wait_always_null"])
        for sc in first["scenarios"]:
            self.assertEqual(sc["training_window_s"], [0, 60])
            self.assertLess(sc["training_end_s"], 60)
            self.assertEqual(sc["validation_window_s"], [60, 120])
            self.assertGreaterEqual(sc["validation_span_s"][0], 60)
            self.assertLess(sc["validation_span_s"][1], 120)
            self.assertFalse(sc["future_samples_used"])
            self.assertTrue(sc["queued_always_zero"])
            self.assertTrue(sc["estimated_wait_always_null"])

    def test_all_scenarios_conservation_and_expected_properties(self) -> None:
        report = calibrate.run_calibration()
        by_name = {s["scenario"]: s for s in report["scenarios"]}
        self.assertEqual(
            set(by_name),
            {"stable", "degrading", "jitter", "insufficient_samples", "reserved_unknown"},
        )

        # Every category conserves valid_predictions + unknown_count == total_probes.
        for name, sc in by_name.items():
            for cat in calibrate.CATEGORY_ORDER:
                m = sc["metrics"][cat]
                self.assertEqual(m["valid_predictions"] + m["unknown_count"], m["total_probes"], f"{name}.{cat}")
                self.assertEqual(m["valid_predictions"], m["slow_prediction_denominator"], f"{name}.{cat}")

        # Stable: 0 unknowns, zero slow exceedances, small errors.
        for cat in calibrate.CATEGORY_ORDER:
            m = by_name["stable"]["metrics"][cat]
            self.assertEqual(m["unknown_count"], 0)
            self.assertEqual(m["exceeded_slow_ratio"], 0.0)
            self.assertLessEqual(m["typical_abs_error_p95_s"], 1.0)

        # Degrading: valid predictions exceed slow; overdue busy probe is suppressed as unknown.
        deg_avail = by_name["degrading"]["metrics"]["available_finish"]
        self.assertGreater(deg_avail["exceeded_slow_count"], 0)
        self.assertGreater(deg_avail["exceeded_slow_ratio"], 0.0)
        deg_retry = by_name["degrading"]["metrics"]["busy_first_retry"]
        self.assertEqual(deg_retry["unknown_count"], 1)
        self.assertEqual(deg_retry["sample_states"].get("descriptive"), 1)
        self.assertGreater(deg_retry["exceeded_slow_count"], 0)
        deg_finish = by_name["degrading"]["metrics"]["busy_finish_after_retry"]
        self.assertEqual(deg_finish["unknown_count"], 1)
        self.assertGreater(deg_finish["exceeded_slow_count"], 0)

        # Jitter: larger P95 error than stable; tail spikes exceed slow forecast.
        for cat in calibrate.CATEGORY_ORDER:
            jit = by_name["jitter"]["metrics"][cat]
            stb = by_name["stable"]["metrics"][cat]
            self.assertEqual(jit["unknown_count"], 0)
            self.assertGreater(jit["typical_abs_error_p95_s"], stb["typical_abs_error_p95_s"])
            self.assertGreater(jit["exceeded_slow_ratio"], 0.0)
            self.assertLess(jit["exceeded_slow_ratio"], 1.0)

        # Insufficient samples: all unknown, all errors/ratios strictly None.
        insuff = by_name["insufficient_samples"]
        self.assertLess(insuff["training_samples"], calibrate.MIN_SAMPLES)
        for cat in calibrate.CATEGORY_ORDER:
            m = insuff["metrics"][cat]
            self.assertEqual(m["valid_predictions"], 0)
            self.assertEqual(m["unknown_count"], m["total_probes"])
            self.assertEqual(m["sample_states"], {"insufficient": m["total_probes"]})
            self.assertIsNone(m["typical_abs_error_median_s"])
            self.assertIsNone(m["typical_abs_error_p95_s"])
            self.assertEqual(m["slow_prediction_denominator"], 0)
            self.assertIsNone(m["exceeded_slow_ratio"])

        # Reserved unknown: descriptive only, all estimates None, free_within_s bound observed on busy probes.
        resv = by_name["reserved_unknown"]
        self.assertGreaterEqual(resv["training_samples"], calibrate.MIN_SAMPLES)
        for cat in calibrate.CATEGORY_ORDER:
            m = resv["metrics"][cat]
            self.assertEqual(m["valid_predictions"], 0)
            self.assertEqual(m["unknown_count"], m["total_probes"])
            self.assertEqual(m["sample_states"], {"descriptive": m["total_probes"]})
            self.assertIsNone(m["typical_abs_error_median_s"])
            self.assertIsNone(m["typical_abs_error_p95_s"])
            self.assertEqual(m["slow_prediction_denominator"], 0)
            self.assertIsNone(m["exceeded_slow_ratio"])
        self.assertEqual(resv["metrics"]["available_finish"]["free_within_bound_observed_count"], 0)
        self.assertEqual(
            resv["metrics"]["busy_first_retry"]["free_within_bound_observed_count"],
            resv["metrics"]["busy_first_retry"]["total_probes"],
        )

    def test_cli_outputs_privacy_and_sanitized_errors(self) -> None:
        lst = self._run_cli("--list-scenarios", "--json")
        self.assertEqual(lst.returncode, 0, lst.stderr)
        lst_data = json.loads(lst.stdout, parse_constant=_reject_constant, parse_float=_parse_finite_float)
        self.assertTrue(lst_data["ok"])
        self.assertEqual(len(lst_data["scenarios"]), 5)

        zh = self._run_cli()
        self.assertEqual(zh.returncode, 0, zh.stderr)
        self.assertEqual(zh.stderr, "")
        self._assert_no_control_chars(zh.stdout)
        self.assertIn("非真实排队/非保证", zh.stdout)
        self.assertIn("可立即接单完成", zh.stdout)
        self.assertIn("满载后首次可重试", zh.stdout)
        self.assertIn("满载假设立即重试成功后的完成", zh.stdout)
        self.assertNotIn(calibrate.OPAQUE_PROFILE, zh.stdout)

        js = self._run_cli("--json")
        self.assertEqual(js.returncode, 0, js.stderr)
        self.assertEqual(js.stderr, "")
        self._assert_no_control_chars(js.stdout)
        parsed = json.loads(js.stdout, parse_constant=_reject_constant, parse_float=_parse_finite_float)
        self.assertTrue(parsed["ok"])
        self.assertNotIn(calibrate.OPAQUE_PROFILE, js.stdout)
        self.assertNotIn("ticket", js.stdout)
        self.assertNotIn("order_id", js.stdout)

        single = self._run_cli("--scenario", "stable", "--json")
        self.assertEqual(single.returncode, 0, single.stderr)
        single_data = json.loads(single.stdout, parse_constant=_reject_constant, parse_float=_parse_finite_float)
        self.assertEqual([s["scenario"] for s in single_data["scenarios"]], ["stable"])

        sentinel = "SECRET_CALIB_SENTINEL"
        ctrl = "\x1b[31m\x07"
        for want_json in (False, True):
            args = [f"--bogus-{sentinel}{ctrl}", *(["--json"] if want_json else [])]
            bad = self._run_cli(*args)
            self.assertEqual(bad.returncode, 1)
            combined = bad.stdout + bad.stderr
            self._assert_no_control_chars(combined)
            self.assertNotIn(sentinel, combined)
            self.assertNotIn("Traceback", combined)
            if want_json:
                self.assertEqual(bad.stderr, "")
                self.assertFalse(json.loads(bad.stdout, parse_constant=_reject_constant)["ok"])
            else:
                self.assertEqual(bad.stdout, "")


if __name__ == "__main__":
    unittest.main()
