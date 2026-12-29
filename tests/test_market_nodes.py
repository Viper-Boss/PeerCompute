"""The acceptance run of the market as a user starts it."""

import json
import os
from pathlib import Path

import market_nodes
from test_two_nodes import finish, start

SCRIPT = Path(market_nodes.__file__)


def test_market_run(tmp_path):
    report = finish(start(tmp_path, SCRIPT, "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("MARKET_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert report["books"]["fees_booked"] == 3 * market_nodes.FEE + 1_250


def test_abandoned_run_cleans_up(tmp_path):
    report = finish(start(tmp_path, SCRIPT, "--timeout", 6), tmp_path, 90)
    assert not report["passed"] and report["error"]["category"] == "timeout"
    assert report["cleanup"]["ports_still_open"] == 0
