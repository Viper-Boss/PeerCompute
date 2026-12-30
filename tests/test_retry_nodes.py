"""A payment whose end is unknown, between separate programs: found, never made twice. And that the drill would notice."""

import json
import os
import shutil
from pathlib import Path

import retry_nodes
from limit_nodes import PRICE, charge
from retry_nodes import CAP
from test_two_nodes import finish, start

import peercompute
from peercompute.devchain import find_anvil

SCRIPT = Path(retry_nodes.__file__)


def test_nobody_pays_twice(tmp_path):
    report = finish(start(tmp_path, SCRIPT, "--timeout", 550, "--json"), tmp_path, 600)
    assert report["passed"], json.dumps(report, indent=2)
    assert list(report["parts"]) == [r.title for r in retry_nodes.RUNS]
    for title, part in report["parts"].items():
        orders = [o for p in part["scenarios"] for o in p["orders"]]
        assert orders and all(o["locked"] in (CAP, PRICE, charge(len(retry_nodes.QUESTION) + 2, retry_nodes.MOST)) for o in orders)
        for order in orders:
            gross = order["locked"] - order["back"]
            assert (order["fee"], order["net"]) == ((fee := 0 if title.startswith("direct") else gross // 100), gross - fee), order
            # Allowance, payment and decision, or without the first if there was one left. Never one more.
            assert order.get("transactions") in (2, 3, None), order


def test_an_order_too_many_is_noticed(tmp_path, monkeypatch):
    """The same drill with programs that make a new order while the payment of another one is unknown, as earlier versions did."""
    tmp_path, copy = tmp_path / "run", tmp_path / "src"
    tmp_path.mkdir()
    shutil.copytree(Path(peercompute.__file__).parent, copy / "peercompute", ignore=shutil.ignore_patterns("__pycache__"))
    payment, asked = copy / "peercompute/payment.py", "while found := unclear(chain, home, folders):"
    text = payment.read_text(encoding="utf-8")
    assert text.count(asked) == 1
    payment.write_text(text.replace(asked, asked.replace("unclear(chain, home, folders)", "None")), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(copy))
    monkeypatch.setenv("PATH", str(Path(find_anvil()).parent), prepend=os.pathsep)
    report = finish(start(tmp_path, SCRIPT, "--only", "MarketBySteps", "--timeout", 300, "--json"), tmp_path, 350)
    [part] = report["parts"].values()
    assert part["error"]["scenario"] == "killed while the payment waits for its block", part["error"]
    assert part["error"]["step"].endswith("no new order, question 1"), part["error"]
