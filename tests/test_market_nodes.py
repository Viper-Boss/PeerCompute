"""The acceptance run of the market as a user starts it."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import market_nodes
import pytest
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


@pytest.mark.parametrize(("refusals", "sent", "asked", "bought"), [
    (["provider unreachable: ReadTimeout"], 0, 2, True),  # it was only slow
    (["provider unreachable: ReadTimeout"] * 5, 0, 3, False),
    (["provider unreachable: ReadTimeout"], 1, 1, False),  # something was sent, so it is not certain that nothing was paid
    (["provider unreachable: ConnectError"], 0, 1, False),  # it is gone
    (["the listing changed before payment;"], 0, 1, False),
])
def test_only_a_silent_seller_is_asked_again_and_only_if_nothing_was_sent(monkeypatch, refusals, sent, asked, bought):
    calls, numbers = [], iter([0] + [sent] * 9)

    def cli(self, node, *parts, code=0):
        calls.append(parts)
        if len(calls) <= len(refusals):
            raise market_nodes.Failed("wrong exit code", "market buy", reason=refusals[len(calls) - 1])
        return "bought"

    monkeypatch.setattr(market_nodes.Run, "cli", cli)
    run = object.__new__(market_nodes.MarketRun)
    run.parties, run.results = {"buyer": "0x1"}, [{}]
    run.plain = SimpleNamespace(w3=SimpleNamespace(eth=SimpleNamespace(get_transaction_count=lambda *_: next(numbers))))
    if bought:
        assert run.cli("buyer", "market", "buy", "x") == "bought" and run.results == [{"ordered_again": 1}]
    else:
        with pytest.raises(market_nodes.Failed):
            run.cli("buyer", "market", "buy", "x")
    assert len(calls) == asked
    calls.clear()
    with pytest.raises(market_nodes.Failed):  # a refusal that is expected is never tried again
        run.cli("buyer", "market", "buy", "x", code=1)
    assert len(calls) == 1
