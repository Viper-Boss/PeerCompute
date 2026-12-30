"""Acceptance checks for seller history in the fee-paying escrow."""

import json

import pytest
from test_market import entry
from test_market import fair as market_fixture
from typer.testing import CliRunner

from peercompute import cli
from peercompute.insights import read_escrow, seller_summary

fair = market_fixture


def test_fee_replay_and_seller_boundaries(fair):
    f = fair
    alice, bob = f.alice, f.bob
    a = alice.publish()["listing"]
    b = bob.publish()["listing"]
    for ref, action in [(a, "confirm"), (a, "reject"), (a, "refund"), (b, "confirm")]:
        p = f.buy(entry(f, ref))
        if action == "refund":
            f.advance(65)
        else:
            assert f.buyer.collect(p).ok
        f.buyer.close(action, p.order_id)
    f.buy(entry(f, a))
    history = seller_summary(f.chain, alice.address)
    assert [e["state"] for e in history["adverse_events"]] == ["Rejected", "Refunded"]
    rows, _, _ = read_escrow(f.chain, alice.address, history["block"])
    assert len(rows) == 3 and all(t.gross == alice.config.offer.price for t in rows)
    assert history["score"] is not None and history["last_week_base_units"] is None
    assert seller_summary(f.chain, bob.address)["adverse_events"] == []
    f.deployment.save(f.tmp / "test.json")
    args = ["buyer", "history", alice.address, "--deployment", str(f.tmp / "test.json"), "--rpc", f.rpc]
    run = CliRunner().invoke(cli.app, args + ["--market"])
    assert run.exit_code == 0, run.output
    result = json.loads(run.output)
    assert result["adverse_events"] == history["adverse_events"]
    assert f.address not in run.output and b not in run.output
    direct = json.loads(CliRunner().invoke(cli.app, args).output)
    assert direct["score"] is None and direct["adverse_events"] == []


def test_history_refuses_missing_fee(fair, monkeypatch):
    f = fair
    a = f.alice.publish()["listing"]
    p = f.buy(entry(f, a))
    f.buyer.collect(p)
    f.buyer.close("confirm", p.order_id)
    monkeypatch.setattr(f.chain.escrow.events.FeePaid, "get_logs", lambda **kw: [])
    with pytest.raises(ValueError, match="fee event mismatch"):
        seller_summary(f.chain, f.alice.address)


def test_snapshot_reorg(fair, monkeypatch):
    chain = fair.chain
    original = chain.w3.eth.get_block
    calls = []

    def change(at):
        calls.append(at)
        obj = original(at)
        if len(calls) > 1:
            return {**obj, "hash": b"changed"}
        return obj

    monkeypatch.setattr(chain.w3.eth, "get_block", change)
    with pytest.raises(ValueError, match="chain changed"):
        seller_summary(chain, fair.alice.address)
