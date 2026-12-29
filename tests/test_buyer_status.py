"""`buyer status`: a new program tells the buyer where an order stands, and changes nothing.

`pytest -rP` prints each state with its deadlines and next steps.
"""

import json
import os
import re
import socket
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
import requests
from conftest import CONFIG, DEPLOYER, PRICE, START, URL
from typer.testing import CliRunner

from peercompute import cli, devchain
from peercompute.advice import advise, as_text
from peercompute.chain import ChainError, Order, explain

PROMPT = "private prompt 6b1f"
CLI = [sys.executable, "-c", "from peercompute.cli import main; main()"]
D = 1_800_000_000
FUNDED = Order("0xB", "0xS", 250_001, D, 60, 0, "Funded", "0x")
DELIVERED = replace(FUNDED, review_by=D, state="Delivered")


def steps(advice):
    return [c.split()[1] for c, _ in advice.now], [c.split()[1] for c, _ in advice.later]


# -- the rules --------------------------------------------------------------------------------------
@pytest.mark.parametrize(("order", "at", "now", "later"), [
    (FUNDED, D - 1, ["fetch"], ["refund"]),
    (FUNDED, D, ["fetch"], ["refund"]),
    (FUNDED, D + 1, ["refund"], []),
    (DELIVERED, D - 1, ["fetch", "confirm", "reject"], []),
    (DELIVERED, D, ["fetch", "confirm", "reject"], []),
    (DELIVERED, D + 1, ["fetch", "confirm"], []),
    (replace(DELIVERED, state="Settled"), D + 1, ["fetch"], []),
    (replace(DELIVERED, state="Rejected"), D + 1, [], []),
    (replace(FUNDED, state="Refunded"), D + 1, [], []),
])
def test_rules(order, at, now, later):
    assert steps(advise(order, at)) == (now, later)
    assert "fetch" not in steps(advise(order, at, recorded=False))[0]
    text = as_text("0x1", order, at, advise(order, at))
    assert [name for name in ("fetch", "confirm", "reject", "refund") if f"buyer {name} 0x1" in text] == [*now, *later]


def test_amounts():
    assert dict(advise(DELIVERED, D).now)["buyer reject"] == "125001 to you, 125000 to the seller"
    rejected = advise(replace(DELIVERED, state="Rejected"), D).meaning
    assert "125001 went back to you and 125000 to the seller" in rejected
    assert "the seller received 250001" in advise(replace(DELIVERED, state="Settled"), D).meaning
    assert "all 250001 went back to you" in advise(replace(FUNDED, state="Refunded"), D).meaning


# -- a new program against the chain ----------------------------------------------------------------
@pytest.fixture
def ask(world):
    """Runs `buyer status` as a program of its own. No provider listens anywhere it could reach."""
    world.deployment.save(world.tmp / "deployment.json")

    def run(order_id, home=None, rpc=world.rpc, deployment=world.tmp / "deployment.json"):
        done = subprocess.run(
            [*CLI, "buyer", "status", order_id, "--rpc", rpc, "--deployment", str(deployment),
             "--home", str(home or world.buyer_home)],
            capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)
        said = done.stdout + done.stderr
        assert "Traceback" not in said, said
        for private in (PROMPT, "simulated", (world.buyer_home / "test-key").read_text(), URL):
            assert private not in said
        view = json.loads(done.stdout) if done.stdout else None
        if view:
            assert done.returncode == (0 if view["verified"] else 1)
            print("STATUS", view["state"], view["amount"], {n: d["passed"] for n, d in view["deadlines"].items()},
                  [s["command"].split()[1] for s in view["next_steps"]], "|", view["meaning"])
        return view if view else said

    return run


def commands(view, key="next_steps"):
    order_id = view["order"]
    assert all(step["command"].endswith(" " + order_id) for step in view[key])
    return [step["command"].split()[1] for step in view[key]]


def everything(world, order_id):
    """All that a query must leave alone."""
    files = {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
             for p in [world.buyer_home, *world.buyer_home.rglob("*")]}
    return (files, world.balances(), world.chain.order(order_id), world.backend.calls, world.provider.store.counts(),
            world.chain.w3.eth.get_transaction_count(world.buyer_address))


def test_whole_life_of_an_order(world, ask):
    purchase = world.buy(PROMPT)
    order_id = purchase.order_id

    def look():
        before = everything(world, order_id)
        view = ask(order_id)
        assert everything(world, order_id) == before, "the query changed something"
        assert view["amount"] == PRICE and view["verified"]
        return view

    view = look()
    assert view["state"] == "Funded" and commands(view) == ["fetch"] and commands(view, "later_steps") == ["refund"]
    assert view["local_record"] == {"payment_noted": True, "result_received": False}
    order = world.chain.order(order_id)
    assert view["deadlines"]["delivery"]["unix"] == order.deliver_by and not view["deadlines"]["delivery"]["passed"]
    assert any("time of the block" in note for note in view["notes"])

    assert world.buyer.collect(purchase, wait=5).ok
    view = look()
    assert view["state"] == "Delivered" and commands(view) == ["fetch", "confirm", "reject"]
    assert view["local_record"]["result_received"] is True

    world.buyer.close("confirm", order_id)
    view = look()
    assert view["state"] == "Settled" and commands(view) == ["fetch"] and "seller received 250001" in view["meaning"]
    assert world.balances() == (START - PRICE, PRICE, 0) and world.backend.calls == 1


@pytest.mark.parametrize("action", ["reject", "refund"])
def test_other_endings(world, ask, action):
    purchase = world.buy(PROMPT)
    if action == "reject":
        assert world.buyer.collect(purchase, wait=5).ok
        promised = {s["command"].split()[1]: s["effect"] for s in ask(purchase.order_id)["next_steps"]}["reject"]
        assert promised == "125001 to you, 125000 to the seller"
    else:
        world.advance(CONFIG["offer"]["delivery_window"] + 1)
        assert commands(ask(purchase.order_id)) == ["refund"]
    world.buyer.close(action, purchase.order_id)
    view = ask(purchase.order_id)
    assert view["next_steps"] == view["later_steps"] == []
    if action == "reject":
        assert view["state"] == "Rejected" and world.balances() == (START - 125_000, 125_000, 0)
    else:
        assert view["state"] == "Refunded" and world.balances() == (START, 0, 0)


def test_expired_review_is_shown_the_same_everywhere(world, ask, monkeypatch):
    purchase = world.buy(PROMPT)
    assert world.buyer.collect(purchase, wait=5).ok
    world.advance(CONFIG["offer"]["review_window"] + 10)
    view = ask(purchase.order_id)
    assert view["state"] == "Delivered" and view["deadlines"]["review"]["passed"]
    assert commands(view) == ["fetch", "confirm"] and "can no longer be rejected" in view["meaning"]
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    refused = CliRunner().invoke(cli.app, ["buyer", "reject", purchase.order_id])
    assert refused.exit_code == 1 and "TooLate" in refused.output
    assert "(passed)" in refused.output and "can no longer be rejected" in refused.output
    assert "buyer reject" not in refused.output and "buyer confirm 0x" in refused.output
    assert world.chain.order(purchase.order_id).state == "Delivered"


@pytest.mark.parametrize("offset", [0, 1])
@pytest.mark.parametrize("deadline", ["delivery", "review"])
def test_exact_deadline_agrees_with_the_contract(world, ask, deadline, offset):
    """The offered steps are tried in a block with exactly the time that `buyer status` went by."""
    purchase = world.buy(PROMPT)
    if deadline == "review":
        assert world.buyer.collect(purchase, wait=5).ok
    order, rpc = world.chain.order(purchase.order_id), world.chain.w3.provider.make_request
    assert "error" not in rpc("evm_setIntervalMining", [0])  # from here on only this test makes blocks
    at = (order.deliver_by if deadline == "delivery" else order.review_by) + offset
    assert "error" not in rpc("evm_setNextBlockTimestamp", [at])
    rpc("evm_mine", [])
    view = ask(purchase.order_id)
    assert view["chain_time"]["unix"] == at and view["deadlines"][deadline]["passed"] is (offset == 1)
    assert view["deadlines"][deadline]["seconds_left"] == 0
    action = "refund" if deadline == "delivery" else "reject"
    call = world.chain.escrow.functions[action](purchase.order_id)
    allowed = action in commands(view)
    assert allowed is (offset == (1 if action == "refund" else 0))
    try:
        call.call({"from": world.buyer_address}, block_identifier="latest")
        accepted = True
    except Exception as error:
        accepted = False
        assert ("TooEarly" if action == "refund" else "TooLate") in explain(error)
    assert accepted is allowed
    assert world.chain.block_time() == at


# -- what cannot be verified ------------------------------------------------------------------------
def test_chain_unreachable(world, ask):
    purchase = world.buy(PROMPT)
    before = everything(world, purchase.order_id)
    view = ask(purchase.order_id, rpc="http://someone:pass-word@127.0.0.1:9/access-key-77")
    assert not view["verified"] and view["state"] is None and view["amount"] == PRICE
    assert re.fullmatch(r"cannot be verified: cannot reach test chain at 127\.0\.0\.1:9 \(ConnectionError \[(Errno|WinError) \d+\]\)", view["meaning"])
    assert view["next_steps"] == [] and view["deadlines"] == {}
    assert "do not assume that it was paid, delivered or refunded" in view["notes"]
    assert not any(secret in json.dumps(view) for secret in ("pass-word", "access-key-77", "someone"))
    assert everything(world, purchase.order_id) == before


def test_chain_lost_during_a_command(world, monkeypatch, capsys):
    purchase = world.buy(PROMPT)

    def lost(*_):
        raise requests.ConnectionError("HTTPConnectionPool: Max retries exceeded with url: /access-key-77")

    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    monkeypatch.setattr(world.chain, "order", lost)
    monkeypatch.setattr(world.chain, "close", lambda *_: (_ for _ in ()).throw(ChainError("test chain unreachable")))
    shown = CliRunner().invoke(cli.app, ["buyer", "confirm", purchase.order_id])
    assert shown.exit_code == 1 and "is unknown" in shown.output and "Do not assume" in shown.output
    assert "access-key" not in shown.output
    monkeypatch.setattr(cli, "app", lost)  # any command
    monkeypatch.setattr(cli, "interrupt_on_termination", lambda: None)
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(reconfigure=lambda **_: None))
    monkeypatch.setattr(sys.stderr, "reconfigure", lambda **_: None, raising=False)
    with pytest.raises(SystemExit):
        cli.main()
    said = capsys.readouterr().err
    assert "test chain unreachable" in said and "access-key" not in said


def test_missing_and_damaged_records(world, ask):
    purchase = world.buy(PROMPT)
    path = world.buyer_home / f"orders/{purchase.order_id}.json"
    good = path.read_text(encoding="utf-8")
    raw = json.loads(good)
    raw["sent"]["prompt"] = [PROMPT]  # the reason given by the parser would quote it
    for damaged in (good[:-40], json.dumps(raw), "[]", "{}"):
        path.write_text(damaged, encoding="utf-8")
        view = ask(purchase.order_id)
        assert view["state"] == "Funded" and view["verified"] and view["local_record"] is None
        assert "is damaged" in view["notes"][0] and commands(view) == []
        assert path.read_text(encoding="utf-8") == damaged
    path.unlink()
    view = ask(purchase.order_id)
    assert view["state"] == "Funded" and "no record" in view["notes"][0] and commands(view, "later_steps") == ["refund"]
    assert not path.exists(), "a record was made up"
    unknown = ask("0x" + "ab" * 32)
    assert not unknown["verified"] and unknown["amount"] is None and "does not know this order" in unknown["meaning"]
    assert "not an order id" in ask("../../etc/passwd")


def test_folder_without_buyer_is_not_created(world, ask):
    order_id, home = world.buy(PROMPT).order_id, world.tmp / "nobody"
    view = ask(order_id, home=home)
    assert view["state"] == "Funded" and view["next_steps"] == [] and "no test key" in " ".join(view["notes"])
    assert not home.exists()
    other = ask(order_id, home=world.tmp / "seller")
    assert "belongs to another buyer" in other["meaning"] and other["next_steps"] == other["later_steps"] == []


def test_unpaid_order(world, ask, monkeypatch):
    offer = world.buyer.request_offer(URL, PRICE)
    monkeypatch.setattr(world.chain, "approve", lambda *_: (_ for _ in ()).throw(ChainError("stopped here")))
    with pytest.raises(ChainError):
        world.buyer.fund(URL, offer, PROMPT, 32)
    order_id, = world.buyer.list_ids()
    view = ask(order_id)
    assert view["verified"] and view["state"] == "None" and view["meaning"].startswith("not paid")
    assert not view["deadlines"]["payment"]["passed"] and view["next_steps"] == []
    world.advance(CONFIG["offer"]["quote_ttl"] + 1)
    view = ask(order_id)
    assert view["deadlines"]["payment"]["passed"] and "expired" in view["meaning"]
    assert world.balances() == (START, 0, 0)


def test_paid_order_is_not_called_unpaid_on_another_chain(world, ask):
    purchase = world.buy(PROMPT)
    second = devchain.deploy(world.rpc)
    second.save(world.tmp / "second.json")
    view = ask(purchase.order_id, deployment=world.tmp / "second.json")
    assert not view["verified"] and view["state"] is None and "another escrow contract" in view["meaning"]
    assert "cannot be read" in ask(purchase.order_id, deployment=world.tmp / "missing.json")["meaning"]


def test_paid_order_is_not_called_unpaid_after_a_chain_restart(world, ask):
    """A restarted test chain has the same addresses and none of the orders."""
    purchase = world.buy(PROMPT)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    fresh = devchain.start_anvil(port)
    try:
        assert devchain.deploy(f"http://127.0.0.1:{port}", deployer=DEPLOYER) == world.deployment
        view = ask(purchase.order_id, rpc=f"http://127.0.0.1:{port}")
    finally:
        devchain.stop_anvil(fresh)
    assert not view["verified"] and view["state"] is None and view["record_status"] == "ok"
    assert "a payment is recorded here, but this test chain does not know it" in view["meaning"]
    assert "do not assume that it was paid, delivered or refunded" in view["notes"] and view["next_steps"] == []
    assert ask(purchase.order_id)["state"] == "Funded"


def test_orders_output_is_unchanged(world, monkeypatch):
    purchase = world.buy(PROMPT)
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    listed = CliRunner().invoke(cli.app, ["buyer", "orders"])
    assert json.loads(listed.output) == [{"order": purchase.order_id, "state": "Funded", "amount": PRICE}]
