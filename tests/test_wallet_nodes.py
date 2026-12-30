"""One wallet and several separate programs: every payment counted on the chain. And that the drill would notice."""

import json
import os
import shutil
from pathlib import Path

import wallet_nodes
from limit_nodes import MOST, PRICE, charge
from test_two_nodes import finish, start

import peercompute
from peercompute.devchain import find_anvil

SCRIPT = Path(wallet_nodes.__file__)


def test_every_order_is_paid_once_or_certainly_not(tmp_path):
    report = finish(start(tmp_path, SCRIPT, "--timeout", 270, "--json"), tmp_path, 600)
    assert report["passed"], json.dumps(report, indent=2)
    assert list(report["parts"]) == [r.title for r in wallet_nodes.RUNS if r is not wallet_nodes.EarlierB]  # which needs --all
    for title, part in report["parts"].items():
        parts = {p["name"]: p for p in part["scenarios"]}
        for order in (o for p in parts.values() for o in p["orders"]):
            gross = order["locked"] - order["back"]
            assert order["locked"] in {PRICE, *(charge(len(q), MOST) for q in wallet_nodes.QUESTIONS), wallet_nodes.retry_nodes.CAP}
            assert (order["fee"], order["net"]) == ((fee := 0 if title.startswith("direct") else gross // 100), gross - fee), order
        for name in ("the same number, the second one is turned away", "the payment is displaced by a dearer transaction",
                     "next to this version at the same moment"):
            assert name not in parts or parts[name]["met"]  # else it would have shown nothing


def test_programs_that_do_not_take_turns_are_noticed(tmp_path, monkeypatch):
    tmp_path, copy = tmp_path / "run", tmp_path / "src"
    tmp_path.mkdir()
    shutil.copytree(Path(peercompute.__file__).parent, copy / "peercompute", ignore=shutil.ignore_patterns("__pycache__"))
    desk = copy / "peercompute/desk.py"
    text, taken = desk.read_text(encoding="utf-8"), "return hold_lock("
    assert text.count(taken) == 1
    desk.write_text(text.replace(taken, "return None and hold_lock("), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(copy))
    monkeypatch.setenv("PATH", str(Path(find_anvil()).parent), prepend=os.pathsep)
    report = finish(start(tmp_path, SCRIPT, "--only", "Direct", "--timeout", 200, "--json"), tmp_path, 250)
    [part] = report["parts"].values()
    assert not report["passed"] and part["error"] is None, json.dumps(report, indent=2)
    first = part["scenarios"][0]
    assert first["met"] and first["failed"]["step"].endswith("both are paid"), first
    assert len([s for s in first["said"] if s["paid"]]) == 1  # refused, and still no harm
