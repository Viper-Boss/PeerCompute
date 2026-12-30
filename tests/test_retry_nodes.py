"""A payment whose end is unknown, between separate programs: found, never made twice. And that the drill would notice."""

import json
import shutil
from pathlib import Path

import pytest
import retry_nodes
from limit_nodes import PRICE, charge
from retry_nodes import CAP
from test_two_nodes import finish, start

import peercompute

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


@pytest.mark.parametrize(("file", "old", "new", "noticed"), [
    ("api.py", "payment.require_certain(self.chain, self.home, Blocked)", "None", "killed: "),
])
def test_an_order_too_many_is_noticed(tmp_path, monkeypatch, file, old, new, noticed):
    """The same drill with programs that lack one of the checks."""
    tmp_path, copy = tmp_path / "run", tmp_path / "src"
    tmp_path.mkdir()
    shutil.copytree(Path(peercompute.__file__).parent, copy / "peercompute", ignore=shutil.ignore_patterns("__pycache__"))
    changed = copy / "peercompute" / file
    text = changed.read_text(encoding="utf-8")
    assert old in text
    changed.write_text(text.replace(old, new), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(copy))
    report = finish(start(tmp_path, SCRIPT, "--only", "MarketBySteps", "--timeout", 300, "--json"), tmp_path, 350)
    [part] = report["parts"].values()
    assert noticed in part["error"]["step"], part["error"]
