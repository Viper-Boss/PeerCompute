#!/usr/bin/env python3
"""Unit tests for tools/idle-replay/replay.py."""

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

import replay  # noqa: E402


class IdleReplayTests(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HERE / "replay.py"), *args],
            capture_output=True,
            text=True,
        )

    def test_event_driven_matches_naive_1s_tick_exactly(self) -> None:
        scenario = {
            "name": "equiv-check",
            "duration_seconds": 3600,
            "start_minute": 23 * 60 + 50,  # crosses midnight at t=600
            "consent_granted": True,
            "idle": {
                "enabled": True,
                "signal_timeout": 5,
                "listing": "idle",
                "min_idle_seconds": 120,
                "min_vram_gb": 8,
                "max_power_w": 200,
                "max_temperature_c": 70,
                "margin_percent": 10,
                "hours": ["23:55-00:35"],
                "settle_seconds": 30,
            },
            "segments": [
                replay._calm_segment(0, 600, "ramp-and-cross-midnight", idle_seconds=0, auto_increment_idle=True),
                replay._calm_segment(600, 900, "jitter-open", power_w=190, temperature_c=66),
                replay._calm_segment(900, 960, "spike", power_w=210, temperature_c=72),
                replay._calm_segment(960, 1200, "jitter-closed", power_w=190, temperature_c=66),
                replay._calm_segment(1200, 1320, "stale", mode="stale"),
                replay._calm_segment(1320, 1440, "corrupt", mode="corrupt"),
                replay._calm_segment(1440, 2400, "recover"),
                replay._calm_segment(2400, 3600, "outside-hours"),
            ],
        }
        fast = replay.replay_scenario(scenario, naive_1s=False)
        slow = replay.replay_scenario(scenario, naive_1s=True)
        self.assertEqual(fast["summary"], slow["summary"])
        self.assertEqual(fast["intervals"], slow["intervals"])

    def _assert_no_control_chars(self, text: str, context: str) -> None:
        bad = [c for c in text if (ord(c) < 0x20 and c != "\n") or (0x7F <= ord(c) <= 0x9F)]
        self.assertEqual(bad, [], f"unexpected control chars in {context}: {bad!r}")

    def _parse_strict_json(self, text: str) -> dict:
        return json.loads(
            text,
            parse_int=replay._parse_int,
            parse_float=replay._parse_float,
            parse_constant=replay._reject_constant,
        )

    def test_all_builtin_presets_conserve_duration_and_never_take_real_orders(self) -> None:
        expected = {
            "typical-overnight": (25506, 25206, 61194, 300, 9),
            "consent-missing": (0, 0, 86400, 0, 0),
            "manual-pause-or-pool": (86400, 72000, 14400, 60, 1),
        }
        for preset_name in replay.PRESETS:
            res = replay.replay_preset(preset_name)
            self.assertTrue(res["ok"], preset_name)
            self.assertTrue(res["simulated"], preset_name)
            self.assertFalse(res["real_orders_taken"], preset_name)
            self.assertEqual(res["scenario_name"], preset_name, preset_name)
            self.assertEqual(res["description"], replay.PRESETS[preset_name]["description"], preset_name)
            s = res["summary"]
            self.assertTrue(s["duration_conserved"], preset_name)
            self.assertEqual(s["guard_open_seconds"] + s["guard_paused_seconds"], 86400, preset_name)
            self.assertEqual(s["eligible_seconds"] + s["not_eligible_seconds"], 86400, preset_name)
            self.assertEqual(sum(iv["duration_s"] for iv in res["intervals"]), 86400, preset_name)
            self.assertEqual(
                sum(s["paused_seconds_by_primary_reason"].values()),
                s["guard_paused_seconds"],
                preset_name,
            )
            self.assertEqual(
                (
                    s["eligible_seconds"],
                    s["guard_open_seconds"],
                    s["guard_paused_seconds"],
                    s["steady_wait_seconds"],
                    s["total_transitions"],
                ),
                expected[preset_name],
                preset_name,
            )

    def test_typical_overnight_covers_all_required_behaviors(self) -> None:
        res = replay.replay_scenario(replay.PRESETS["typical-overnight"])
        ivs = res["intervals"]

        def state_at(sec: int) -> dict:
            for iv in ivs:
                if iv["start_s"] <= sec < iv["end_s"]:
                    return iv
            raise AssertionError(f"no interval at {sec}")

        # Initial settle wait [00:00:00, 00:01:00) then open at 00:01:00
        self.assertFalse(state_at(0)["guard_open"])
        self.assertTrue(state_at(0)["instant_eligible"])
        self.assertEqual(state_at(0)["reasons"], ["waiting for a steady state"])
        self.assertTrue(state_at(60)["guard_open"])

        # Hysteresis jitter: stays open at 02:00-02:30, closes at spike 02:30, stays closed at 02:45-03:15
        self.assertTrue(state_at(replay._h(2, 15))["guard_open"])
        self.assertFalse(state_at(replay._h(2, 35))["guard_open"])
        self.assertFalse(state_at(replay._h(3, 0))["guard_open"])
        self.assertIn("too much power", state_at(replay._h(3, 0))["reasons"])
        self.assertIn("too hot", state_at(replay._h(3, 0))["reasons"])

        # Cool recovery at 03:15 -> settle 60s -> open at 03:16:00
        self.assertFalse(state_at(replay._h(3, 15, 30))["guard_open"])
        self.assertTrue(state_at(replay._h(3, 16))["guard_open"])

        # Stale signal at 04:00:00: still fresh at +5s, expires at +6s
        self.assertTrue(state_at(replay._h(4, 0, 5))["guard_open"])
        self.assertFalse(state_at(replay._h(4, 0, 6))["guard_open"])
        self.assertEqual(state_at(replay._h(4, 0, 6))["reasons"], ["no fresh signal"])

        # Missing signal at 04:15 stays closed
        self.assertFalse(state_at(replay._h(4, 20))["guard_open"])
        self.assertEqual(state_at(replay._h(4, 20))["reasons"], ["no fresh signal"])

        # Recovery at 04:30 -> open at 04:31
        self.assertTrue(state_at(replay._h(4, 31))["guard_open"])

        # Sudden local busy at 05:30
        busy = state_at(replay._h(5, 35))
        self.assertFalse(busy["guard_open"])
        self.assertIn("owner is active", busy["reasons"])
        self.assertIn("other work on this computer", busy["reasons"])

        # Continuous idle ramp starting 06:00: idle >= 600s at 06:10, settle 60s -> open at 06:11
        self.assertFalse(state_at(replay._h(6, 9, 59))["guard_open"])
        self.assertEqual(state_at(replay._h(6, 9, 59))["reasons"], ["not idle for long enough"])
        self.assertFalse(state_at(replay._h(6, 10, 30))["guard_open"])
        self.assertEqual(state_at(replay._h(6, 10, 30))["reasons"], ["waiting for a steady state"])
        self.assertTrue(state_at(replay._h(6, 11))["guard_open"])

        # Cross-midnight window: closed at 07:00, settles at 22:00, opens at 22:01
        self.assertFalse(state_at(replay._h(7, 0))["guard_open"])
        self.assertEqual(state_at(replay._h(12, 0))["reasons"], ["outside the hours"])
        self.assertFalse(state_at(replay._h(22, 0, 30))["guard_open"])
        self.assertEqual(state_at(replay._h(22, 0, 30))["reasons"], ["waiting for a steady state"])
        self.assertTrue(state_at(replay._h(22, 1))["guard_open"])

    def test_distinguishes_eligible_vs_guard_open_on_consent_and_manual_pause(self) -> None:
        no_consent = replay.replay_scenario(replay.PRESETS["consent-missing"])
        self.assertEqual(no_consent["summary"]["guard_open_seconds"], 0)
        self.assertEqual(no_consent["summary"]["eligible_seconds"], 0)
        self.assertEqual(no_consent["summary"]["guard_paused_seconds"], 86400)

        paused = replay.replay_scenario(replay.PRESETS["manual-pause-or-pool"])
        s = paused["summary"]
        self.assertEqual(s["eligible_seconds"], 86400)
        self.assertGreater(s["eligible_seconds"], s["guard_open_seconds"])
        self.assertEqual(s["steady_wait_seconds"], 60)
        self.assertEqual(s["blocked_after_eligible_seconds"], 4 * 3600 - 60)
        self.assertIn("the shared hardware is in use", s["paused_seconds_by_primary_reason"])
        self.assertIn(
            "paused by the owner, or the chain cannot be reached",
            s["paused_seconds_by_primary_reason"],
        )

    def test_corrupt_signal_closes_guard_immediately(self) -> None:
        scenario = {
            "name": "corrupt-test",
            "duration_seconds": 300,
            "start_minute": 0,
            "consent_granted": True,
            "idle": {
                "enabled": True,
                "signal_timeout": 5,
                "listing": "idle",
                "min_idle_seconds": 0,
                "min_vram_gb": 8,
                "max_power_w": 200,
                "max_temperature_c": 70,
                "margin_percent": 10,
                "hours": [],
                "settle_seconds": 0,
            },
            "segments": [
                replay._calm_segment(0, 60, "open"),
                replay._calm_segment(60, 120, "corrupt", mode="corrupt"),
                replay._calm_segment(120, 300, "recover"),
            ],
        }
        res = replay.replay_scenario(scenario)
        self.assertEqual(res["summary"]["guard_open_seconds"], 240)
        self.assertEqual(res["summary"]["guard_paused_seconds"], 60)
        self.assertEqual(res["summary"]["paused_seconds_by_primary_reason"], {"no fresh signal": 60})

    def test_invalid_scenarios_rejected_safely(self) -> None:
        base = copy.deepcopy(replay.PRESETS["typical-overnight"])
        mutations = [
            lambda d: d["idle"].__setitem__("signals_file", "/etc/passwd"),
            lambda d: d["idle"].__setitem__("enabled", False),
            lambda d: d["idle"].__setitem__("enabled", "false"),
            lambda d: d["idle"].__setitem__("enabled", "true"),
            lambda d: d["idle"].__setitem__("enabled", 1),
            lambda d: d["idle"].__setitem__("enabled", 0),
            lambda d: d["idle"].__setitem__("min_vram_gb", float("inf")),
            lambda d: d["idle"].__setitem__("max_power_w", float("nan")),
            lambda d: d["idle"].__setitem__("max_power_w", 10**400),
            lambda d: d["idle"].__setitem__("max_temperature_c", float("-inf")),
            lambda d: d["idle"].__setitem__("signal_timeout", True),
            lambda d: d["idle"].__setitem__("signal_timeout", "5"),
            lambda d: d["idle"].__setitem__("extra_idle_key", "nope"),
            lambda d: d["idle"].__setitem__("hours", ["24:00-01:00"]),
            lambda d: d["idle"].__setitem__("min_vram_gb", 0),
            lambda d: d.__setitem__("duration_seconds", True),
            lambda d: d.__setitem__("segments", []),
            lambda d: d["segments"][0].__setitem__("end_s", d["segments"][0]["end_s"] - 1),
            lambda d: d["segments"][0].__setitem__("end_s", d["segments"][0]["end_s"] + 1),
            lambda d: d["segments"][0].__setitem__("power_w", 10**400),
            lambda d: d["segments"][0].__setitem__("mode", "real"),
            lambda d: d.__setitem__("unexpected", "bad"),
        ]
        for fn in mutations:
            bad = copy.deepcopy(base)
            fn(bad)
            with self.assertRaises(replay.ReplayError):
                replay.replay_scenario(bad)

    def test_custom_scenario_cannot_spoof_trusted_preset_name(self) -> None:
        spoofed = copy.deepcopy(replay.PRESETS["typical-overnight"])
        spoofed["description"] = "SECRET_SPOOFED_DESC"
        res = replay.replay_scenario(spoofed)
        self.assertEqual(res["scenario_name"], "custom")
        self.assertEqual(res["description"], "")
        self.assertNotIn("SECRET_SPOOFED_DESC", replay._dumps_strict_json(res))
        self.assertNotIn("typical-overnight", replay.render_zh(res))
        self.assertIn("自定义场景（已匿名）", replay.render_zh(res))

    def test_custom_scenario_success_anonymizes_and_strips_sentinels_and_control_chars(self) -> None:
        name_sentinel = "SECRET_NAME_SENTINEL"
        desc_sentinel = "SECRET_DESC_SENTINEL"
        label_sentinel = "SECRET_LABEL_SENTINEL"
        listing_sentinel = "secret-listing-sentinel-99"
        path_sentinel = "SECRET_PATH_SENTINEL"

        custom = copy.deepcopy(replay.PRESETS["consent-missing"])
        custom["name"] = f"{name_sentinel}\x1b[31m\x07\r\t"
        custom["description"] = f"{desc_sentinel}\x1b[32m\x00\x0b\t"
        custom["idle"]["listing"] = listing_sentinel
        custom["segments"][0]["label"] = f"{label_sentinel}\x1b[33m\x07"

        with tempfile.TemporaryDirectory(prefix=f"{path_sentinel}-") as tmp:
            tmp_dir = Path(tmp)
            scenario_file = tmp_dir / f"{path_sentinel}.json"
            scenario_file.write_text(json.dumps(custom), encoding="utf-8")

            res_zh = self._run_cli("--scenario", str(scenario_file))
            self.assertEqual(res_zh.returncode, 0, res_zh.stderr)
            self.assertEqual(res_zh.stderr, "")
            self.assertIn("自定义场景（已匿名）", res_zh.stdout)
            self.assertIn("时长守恒校验：通过（差额 0s）", res_zh.stdout)
            self._assert_no_control_chars(res_zh.stdout, "custom zh stdout")
            for secret in (name_sentinel, desc_sentinel, label_sentinel, listing_sentinel, path_sentinel, str(tmp_dir)):
                self.assertNotIn(secret, res_zh.stdout)

            res_json = self._run_cli("--scenario", str(scenario_file), "--json")
            self.assertEqual(res_json.returncode, 0, res_json.stderr)
            self.assertEqual(res_json.stderr, "")
            self._assert_no_control_chars(res_json.stdout, "custom json stdout")
            parsed = self._parse_strict_json(res_json.stdout)
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["scenario_name"], "custom")
            self.assertEqual(parsed["description"], "")
            self.assertTrue(parsed["summary"]["duration_conserved"])
            for secret in (name_sentinel, desc_sentinel, label_sentinel, listing_sentinel, path_sentinel, str(tmp_dir)):
                self.assertNotIn(secret, res_json.stdout)

    def test_custom_scenario_and_cli_failures_never_leak_sentinels_paths_or_control_chars(self) -> None:
        sentinel = "SECRET_IDLE_SENTINEL"
        ctrl = "\x1b[31m\x07"
        base = copy.deepcopy(replay.PRESETS["consent-missing"])
        base["name"] = f"{sentinel}{ctrl}"
        base["description"] = f"{sentinel}-desc{ctrl}"

        def mutated_bytes(**idle_overrides: object) -> bytes:
            obj = copy.deepcopy(base)
            obj["idle"].update(idle_overrides)
            return json.dumps(obj).encode("utf-8")

        def mutated_raw_float(field: str, raw_token: str, *, in_segment: bool = False) -> bytes:
            obj = copy.deepcopy(base)
            token = f"__TOKEN_{field}__"
            if in_segment:
                obj["segments"][0][field] = token
            else:
                obj["idle"][field] = token
            return json.dumps(obj).replace(f'"{token}"', raw_token).encode("utf-8")

        with tempfile.TemporaryDirectory(prefix=f"{sentinel}-dir-") as tmp:
            tmp_dir = Path(tmp)
            dir_path = tmp_dir / f"{sentinel}-subdir"
            dir_path.mkdir()

            bad_cases: list[tuple[str, bytes | None]] = [
                (f"missing-{sentinel}.json", None),
                (f"utf8-{sentinel}.json", b"\xff\xfe" + sentinel.encode("ascii") + b"\x1b[31m"),
                (f"syntax-{sentinel}.json", f'{{"name": "{sentinel}{ctrl}"'.encode("utf-8")),
                ("nan.json", mutated_raw_float("max_power_w", "NaN")),
                ("inf.json", mutated_raw_float("min_vram_gb", "Infinity")),
                ("neg-inf.json", mutated_raw_float("max_temperature_c", "-Infinity")),
                ("huge-int.json", b'{"duration_seconds": ' + b"9" * 5000 + b"}"),
                ("overflow-vram-1e400.json", mutated_raw_float("min_vram_gb", "1e400")),
                ("overflow-power-1e400.json", mutated_raw_float("max_power_w", "1e400")),
                ("overflow-temp-neg-1e400.json", mutated_raw_float("max_temperature_c", "-1e400")),
                ("overflow-seg-1e400.json", mutated_raw_float("power_w", "1e400", in_segment=True)),
                ("enabled-str-false.json", mutated_bytes(enabled="false")),
                ("enabled-str-true.json", mutated_bytes(enabled="true")),
                ("enabled-int-one.json", mutated_bytes(enabled=1)),
                ("enabled-bool-false.json", mutated_bytes(enabled=False)),
                ("vram-str-inf.json", mutated_bytes(min_vram_gb="inf")),
                ("power-str-1e400.json", mutated_bytes(max_power_w="1e400")),
                ("timeout-bool.json", mutated_bytes(signal_timeout=True)),
                ("timeout-str.json", mutated_bytes(signal_timeout="5")),
                ("signals-file.json", mutated_bytes(signals_file=f"/tmp/{sentinel}{ctrl}")),
            ]
            paths: list[tuple[str, Path]] = [("directory", dir_path)]
            for name, content in bad_cases:
                target = tmp_dir / name
                if content is not None:
                    target.write_bytes(content)
                paths.append((name, target))

            for label, target in paths:
                for want_json in (False, True):
                    args = ["--scenario", str(target), *(["--json"] if want_json else [])]
                    res = self._run_cli(*args)
                    self.assertEqual(res.returncode, 1, f"{label} json={want_json}")
                    combined = res.stdout + res.stderr
                    self._assert_no_control_chars(combined, f"{label} json={want_json}")
                    self.assertNotIn("Traceback", combined, label)
                    self.assertNotIn(str(tmp_dir), combined, label)
                    self.assertNotIn(sentinel, combined, label)
                    if want_json:
                        self.assertEqual(res.stderr, "", label)
                        err_payload = self._parse_strict_json(res.stdout)
                        self.assertFalse(err_payload["ok"], label)
                    else:
                        self.assertEqual(res.stdout, "", label)
                        self.assertTrue(res.stderr.startswith("FAIL: "), label)

            # Bad CLI flags containing sentinels/paths/control characters
            bad_cli = f"--bogus-{sentinel}-{tmp_dir}{ctrl}"
            for want_json in (False, True):
                args = [bad_cli, *(["--json"] if want_json else [])]
                res = self._run_cli(*args)
                self.assertEqual(res.returncode, 1)
                combined = res.stdout + res.stderr
                self._assert_no_control_chars(combined, f"bad_cli json={want_json}")
                self.assertNotIn(sentinel, combined)
                self.assertNotIn(str(tmp_dir), combined)
                if want_json:
                    self.assertEqual(res.stderr, "")
                    self.assertFalse(self._parse_strict_json(res.stdout)["ok"])
                else:
                    self.assertEqual(res.stdout, "")

    def test_cli_outputs_and_sanitized_errors(self) -> None:
        res_zh = self._run_cli("--preset", "typical-overnight")
        self.assertEqual(res_zh.returncode, 0, res_zh.stderr)
        self.assertIn("离线闲时策略预演", res_zh.stdout)
        self.assertIn("typical-overnight", res_zh.stdout)
        self.assertIn("时长守恒校验：通过（差额 0s）", res_zh.stdout)
        self.assertIn("未覆盖策略与限制", res_zh.stdout)
        self.assertNotIn("0x", res_zh.stdout)
        self._assert_no_control_chars(res_zh.stdout, "preset zh stdout")

        res_json = self._run_cli("--preset", "typical-overnight", "--json")
        self.assertEqual(res_json.returncode, 0, res_json.stderr)
        parsed = self._parse_strict_json(res_json.stdout)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["scenario_name"], "typical-overnight")
        self.assertTrue(parsed["summary"]["duration_conserved"])
        self.assertFalse(parsed["real_orders_taken"])


if __name__ == "__main__":
    unittest.main()
