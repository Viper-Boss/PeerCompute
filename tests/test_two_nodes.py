"""The acceptance run of two nodes as a user starts it, and that it fails and cleans up when it should."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import two_nodes

from peercompute.procs import WINDOWS, spawn, stop

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/two_nodes.py"


def start(tmp_path, *command) -> subprocess.Popen:
    place = {name: str(tmp_path) for name in ("TMPDIR", "TEMP", "TMP")}
    paths = os.pathsep.join([str(SCRIPT.parent), os.environ.get("PYTHONPATH", "")])
    # A caller's own settings must not lead the nodes to other keys or another chain.
    foreign = {"PEERCOMPUTE_RPC": "http://127.0.0.1:9", "PEERCOMPUTE_DEPLOYMENT": "missing.json"}
    return spawn([sys.executable, *map(str, command)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                 encoding="utf-8", env={**os.environ, **place, **foreign, "PYTHONUTF8": "1", "PYTHONPATH": paths})


def finish(process, tmp_path, seconds) -> dict:
    try:
        out, err = process.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        stop(process)
        raise
    print(out, err)
    assert "Traceback" not in err
    report = json.loads(out)
    assert process.returncode == (0 if report["passed"] else 1)
    assert report["cleanup"] == {"programs_that_had_to_be_killed": 0, "ports_still_open": 0,
                                 "temporary_folder_removed": True}
    assert not list(tmp_path.iterdir()), "files were left behind"
    assert two_nodes.PROMPT not in out and two_nodes.ANSWER not in out
    return report


def changed(tmp_path, change: str) -> dict:
    """The same run with one thing altered, so that it has to fail."""
    code = f"import sys, two_nodes\nfrom two_nodes import *\n{change}\nsys.exit(two_nodes.main())"
    return finish(start(tmp_path, "-c", code), tmp_path, 100)


def test_two_nodes_trade_and_recover(tmp_path):
    report = finish(start(tmp_path, SCRIPT), tmp_path, 400)
    if path := os.environ.get("TWO_NODES_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"] and report["nodes_are_separate"] and report["seller_log_has_no_secrets"]
    price = two_nodes.PRICE
    paid, unchanged = (-price, price, 0), (0, 0, 0)
    assert [(r["name"], r["state"], tuple(r["balance_changes"].values()), r["payments"], r["inferences"],
             r["closings"]) for r in report["scenarios"]] == [
        ("purchase", "Settled", paid, 1, 1, 1),
        ("wrong seller", None, unchanged, 0, 0, 0),
        ("limit below the price", None, unchanged, 0, 0, 0),
        ("buyer killed during inference", "Settled", paid, 1, 1, 1),
        ("seller killed during inference", "Refunded", unchanged, 1, 1, 1),
        ("purchase after the seller's restart", "Settled", paid, 1, 1, 1),
    ]


def test_wrong_balance_fails_the_run(tmp_path):
    report = changed(tmp_path, "two_nodes.PAID = {**PAID, 'seller': PRICE - 1}")
    assert not report["passed"] and report["error"] == "Failed: check failed: balance changes"
    assert [r["passed"] for r in report["scenarios"]] == [False]


def test_failure_during_inference_is_cleaned_up_without_private_data(tmp_path):
    report = changed(tmp_path, """
def broken(self, check, new_order):
    self.model.hold()
    buyer = self.start("buyer", *self.buy())
    self.wait_for(buyer, self.model.entered.is_set, "buyer")
    raise Failed(" ".join(self.secrets()))
Run.purchase = broken""")
    assert not report["passed"] and report["scenarios"][0]["payments"] == 1
    assert report["error"] == "Failed: " + " ".join(["[removed]"] * 5)


def test_missing_scenario_fails_the_run(tmp_path):
    report = changed(tmp_path, "Run.run_all = lambda self: self.set_up()")
    assert report["error"] is None and report["scenarios"] == [] and not report["passed"]


@pytest.mark.parametrize("limit", [0.5, 6])
def test_timeout_fails_the_run(tmp_path, limit):
    report = finish(start(tmp_path, SCRIPT, "--timeout", limit), tmp_path, 100)
    assert not report["passed"] and f"not done after {limit:g} seconds" in report["error"]


def test_interrupted_run_is_cleaned_up(tmp_path):
    process = start(tmp_path, SCRIPT)
    stop_at = time.monotonic() + 60
    while not list(tmp_path.glob("*/operator/deployment.json")):  # the test chain is up
        assert process.poll() is None and time.monotonic() < stop_at
        time.sleep(0.1)
    if WINDOWS:
        import signal

        process.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        process.terminate()
    assert finish(process, tmp_path, 60)["error"] == "interrupted"
