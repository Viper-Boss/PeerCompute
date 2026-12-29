"""Independent buyer acceptance tests on simulated listings and a fresh test chain."""

import pytest
from test_market import PRICE
from test_market import fair as market_fixture
from typer.testing import CliRunner

from peercompute import cli, market

fair = market_fixture


@pytest.mark.parametrize("change", ["revision", "withdrawal", "expiry", "paused", "busy"])
def test_freeze_before_lock(fair, monkeypatch, change):
    f = fair
    ref = f.alice.publish(lifetime=10)["listing"]
    f.deployment.save(f.tmp / "test.json")
    before = f.balances()
    changes = []

    def decision(message, **kwargs):
        if not changes:
            changes.append(change)
            if change == "revision":
                f.alice.publish(price=PRICE + 1)
            elif change == "withdrawal":
                f.alice.chain.withdraw(market.service_id("chat"), 2)
            elif change == "expiry":
                f.advance(12)
            elif change == "busy":
                assert f.alice.service._slots.acquire()
            else:
                f.alice.service.pause()
        return True

    monkeypatch.setattr(cli.typer, "confirm", decision)
    monkeypatch.setattr(cli.httpx, "Client", lambda **kw: f.router)
    seq = f.chain.w3.eth.get_transaction_count(f.address)
    cmd = [
        "market",
        "buy",
        ref,
        "--revision",
        "1",
        "--max-spend",
        str(PRICE),
        "--prompt",
        "review",
        "--max-tokens",
        "16",
        "--home",
        str(f.home),
        "--deployment",
        str(f.tmp / "test.json"),
        "--rpc",
        f.rpc,
    ]
    res = CliRunner().invoke(cli.app, cmd)
    count = f.chain.w3.eth.get_transaction_count(f.address) - seq
    print(
        "REVIEW",
        change,
        "exit",
        res.exit_code,
        "buyer tx",
        count,
        "balance delta",
        f.balances()[0] - before[0],
        "model",
        f.alice.backend.calls,
    )
    assert changes == [change]
    assert res.exit_code == 1 and isinstance(res.exception, cli.BuyerError)
    assert count == 0 and before == f.balances() and f.alice.backend.calls == 0


def test_own_quote_can_take_last_place(fair, monkeypatch):
    f = fair
    f.alice.service.config.offer.max_open_orders = 1
    ref = f.alice.publish()["listing"]
    f.deployment.save(f.tmp / "test.json")
    monkeypatch.setattr(cli.httpx, "Client", lambda **kw: f.router)
    cmd = [
        "market",
        "buy",
        ref,
        "--revision",
        "1",
        "--max-spend",
        str(PRICE),
        "--prompt",
        "review",
        "--yes",
        "--max-tokens",
        "16",
        "--home",
        str(f.home),
        "--deployment",
        str(f.tmp / "test.json"),
        "--rpc",
        f.rpc,
    ]
    res = CliRunner().invoke(cli.app, cmd)
    assert res.exit_code == 0, res.output
    assert f.alice.backend.calls == 1


def test_withdrawal_after_approval(fair, monkeypatch):
    f = fair
    ref = f.alice.publish()["listing"]
    f.deployment.save(f.tmp / "test.json")
    monkeypatch.setattr(cli.httpx, "Client", lambda **kw: f.router)
    original = cli.MarketChain.approve

    def approve(chain, amount):
        result = original(chain, amount)
        f.alice.chain.withdraw(market.service_id("chat"), 2)
        return result

    monkeypatch.setattr(cli.MarketChain, "approve", approve)
    before = f.balances()
    cmd = [
        "market",
        "buy",
        ref,
        "--revision",
        "1",
        "--max-spend",
        str(PRICE),
        "--prompt",
        "review",
        "--yes",
        "--max-tokens",
        "16",
        "--home",
        str(f.home),
        "--deployment",
        str(f.tmp / "test.json"),
        "--rpc",
        f.rpc,
    ]
    res = CliRunner().invoke(cli.app, cmd)
    assert res.exit_code == 1 and "allowance can remain" in str(res.exception)
    assert f.balances() == before and f.alice.backend.calls == 0
    assert f.chain.allowance() == PRICE and f.chain.w3.eth.get_transaction_count(f.address) == 1


def test_busy_not_in_available(fair):
    f = fair
    ref = f.alice.publish()["listing"]
    service = f.alice.service
    assert service._slots.acquire()
    try:
        e = market.find(f.board()[0], ref)
        result = market.availability(f.buyer, e)
        print("REVIEW one slot full advertised as", result)
        assert result != "available"
    finally:
        service._slots.release()
