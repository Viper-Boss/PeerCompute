"""Cross-checks the seller console idle hours preview against Python's IdleConfig and idle.in_hours."""

import json
import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest
from pydantic import ValidationError

from peercompute import idle
from peercompute.config import IdleConfig

BASE_IDLE = {
    "enabled": True,
    "signals_file": "signals.json",
    "min_idle_seconds": 600,
    "min_vram_gb": 8,
    "max_power_w": 200,
    "max_temperature_c": 70,
    "settle_seconds": 60,
}

VALID_CASES = [
    "",
    "   ",
    "09:00-17:30",
    "00:00-00:01",
    "00:00-23:59",
    "23:58-23:59",
    "22:00-08:00",
    "22:00-00:00",
    "23:59-00:01",
    "00:01-00:00",
    "00:00-00:00",
    "08:00-08:00",
    "23:59-23:59",
    "08:00-12:00, 12:00-14:00",
    "08:00-12:00, 10:00-15:30",
    "08:00-12:00，08:00-12:00",
    "22:00-06:00, 06:00-14:00, 14:00-22:00",
    "22:00-08:00, 23:00-09:00, 07:30-10:00",
    "00:00-01:00, 02:00-03:00, 04:00-05:00, 06:00-07:00, 08:00-09:00, 10:00-11:00, 12:00-13:00, 14:00-15:00, 16:00-17:00, 18:00-19:00",
    "  01:15-02:45 ,  13:00-14:30  ",
    "20:00-02:00, 01:00-03:00, 19:00-21:00",
]

INVALID_CASES = [
    ",",
    "，",
    " , ",
    "22:00-08:00,",
    ",22:00-08:00",
    "08:00-10:00,,12:00-14:00",
    "24:00-01:00",
    "22:00-24:00",
    "8:00-12:00",
    "08:0-12:00",
    "12:00-12:60",
    "12:00 - 13:00",
    "12:00–13:00",
    "12:00~13:00",
    "abc",
    "00:00-01:00, 01:00-02:00, 02:00-03:00, 03:00-04:00, 04:00-05:00, 05:00-06:00, 06:00-07:00, 07:00-08:00, 08:00-09:00, 09:00-10:00, 10:00-11:00",
]


def _eval_js(inputs: list[str]) -> list[dict]:
    script = Path(__file__).with_name("test_idle_hours_preview.cjs")
    done = subprocess.run(
        [shutil.which("node"), str(script), str(files("peercompute") / "web"), "--eval"],
        input=json.dumps(inputs),
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_node_unit_self_test():
    script = Path(__file__).with_name("test_idle_hours_preview.cjs")
    done = subprocess.run(
        [shutil.which("node"), str(script), str(files("peercompute") / "web")],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr


def test_no_two_scripts_of_the_console_use_the_same_name():
    """They share one scope: a collision would stop the console script from running at all."""
    web = files("peercompute") / "web"
    scripts = re.findall(r"/static/([\w-]+\.js)", (web / "console.html").read_text(encoding="utf-8"))
    names = [
        name
        for script in scripts
        for name in re.findall(r"^(?:const|let|class|function|async function) +(\w+)",
                               (web / script).read_text(encoding="utf-8"), re.M)
    ]
    assert "console.js" in scripts and sorted(names) == sorted(set(names))


def test_minute_by_minute_equivalence_with_python_idle_rules():
    valid_results = _eval_js(VALID_CASES)
    for raw, js in zip(VALID_CASES, valid_results, strict=True):
        assert js["ok"] is True, f"expected valid for {raw!r}, got {js}"
        spans = js["spans"]
        config = IdleConfig.model_validate({**BASE_IDLE, "hours": spans})
        segments = js["segments"]
        # Segments must be sorted, disjoint, non-adjacent, and inside [0, 1440].
        for idx, (start, end) in enumerate(segments):
            assert 0 <= start < end <= 1440, (raw, segments)
            if idx:
                assert start > segments[idx - 1][1], (raw, segments)
        expected_total = 0
        for minute in range(1440):
            py_in = idle.in_hours(config.hours, minute)
            js_in = any(start <= minute < end for start, end in segments)
            assert js_in is py_in, f"mismatch for {raw!r} at minute {minute}: py={py_in} js={js_in}"
            if py_in:
                expected_total += 1
        assert js["totalMinutes"] == expected_total, (raw, js["totalMinutes"], expected_total)
        assert js["allDay"] is (expected_total == 1440)

    invalid_results = _eval_js(INVALID_CASES)
    for raw, js in zip(INVALID_CASES, invalid_results, strict=True):
        assert js["ok"] is False, f"expected invalid for {raw!r}, got {js}"
        assert "allDay" not in js, f"invalid input must not report allDay: {raw!r}"
        raw_parts = [part.strip() for part in re.split(r"[,，]", raw)]
        with pytest.raises(ValidationError):
            IdleConfig.model_validate({**BASE_IDLE, "hours": raw_parts})


def test_preview_helpers_do_not_use_client_clock():
    source = (files("peercompute") / "web" / "console.js").read_text(encoding="utf-8")
    start = source.index("const IDLE_HOUR_SPAN =")
    end = source.index("function showIdle(")
    helpers = source[start:end]
    for forbidden in ("Date", "Date.now", "setInterval", "setTimeout", "localStorage", "sessionStorage", "fetch(", "api("):
        assert forbidden not in helpers, f"unexpected {forbidden} in idle preview helpers"
