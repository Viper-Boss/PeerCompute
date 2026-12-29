"""Order records put back by hand, wrongly or incompletely, must never lead to another order.

`pytest -rP` prints both orders before and after each command.
"""

import json
import shutil
import subprocess
import sys
import time

import pytest
from conftest import CONFIG, PRICE, START, URL
from test_buyer_status import PROMPT, ask, commands, everything  # noqa: F401  (`ask` is a fixture)
from typer.testing import CliRunner

from peercompute import cli, devchain
from peercompute.buyer import BuyerError, BuyerService, stored_purchase
from peercompute.chain import Chain
from peercompute.local import load_or_create_key, write_private

FUNDED = (START - 2 * PRICE, 0, 2 * PRICE)


@pytest.fixture
def run(world, monkeypatch):
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)

    def command(*args):
        done = CliRunner().invoke(cli.app, ["buyer", *args])
        assert done.exception is None or isinstance(done.exception, SystemExit | BuyerError), done.exception
        said = done.output + (str(done.exception) if isinstance(done.exception, BuyerError) else "")
        assert PROMPT not in said and URL not in said
        return done.exit_code, said

    return command


def record(world, order_id):
    return world.buyer_home / f"orders/{order_id}.json"


def two_orders(world):
    a, b = world.buy(PROMPT + " A"), world.buy(PROMPT + " B")
    return a, b


def snapshot(world, a, b, step):
    found = everything(world, a.order_id), everything(world, b.order_id)
    print(f"ORDERS {step}: A={found[0][2].state} B={found[1][2].state} balances={world.balances()}"
          f" runs={world.backend.calls} transactions={found[0][5]}")
    return found


def swap_whole(world, a, b):
    shutil.copyfile(record(world, b.order_id), record(world, a.order_id))


def swap_part(name):
    def swap(world, a, b):
        mine, other = (json.loads(record(world, p.order_id).read_text(encoding="utf-8")) for p in (a, b))
        mine[name] = other[name]
        record(world, a.order_id).write_text(json.dumps(mine), encoding="utf-8")

    return swap


@pytest.mark.parametrize("swap", [swap_whole, swap_part("offer"), swap_part("sent")], ids=["all", "offer", "request"])
def test_record_of_another_order_is_not_used(world, ask, run, swap):  # noqa: F811
    a, b = two_orders(world)
    swap(world, a, b)
    before = snapshot(world, a, b, "record of B under the name of A")
    view = ask(a.order_id)
    assert view["verified"] and view["state"] == "Funded" and view["amount"] == PRICE
    assert commands(view) == [] and commands(view, "later_steps") == ["refund"]
    assert view["record_status"] == "unusable" and view["local_record"] is None
    assert "belongs to another order" in view["notes"][0]
    with pytest.raises(BuyerError, match="belongs to another order"):
        world.buyer.load(a.order_id)
    code, said = run("fetch", a.order_id)
    assert code == 1 and "belongs to another order" in said
    with pytest.raises(BuyerError, match="belongs to another order"):
        world.buyer.fund(URL, a.offer, PROMPT + " A", 32)
    code, said = run("refund", a.order_id)
    assert code == 1 and "TooEarly" in said and "buyer fetch" not in said and "belongs to another order" in said
    assert snapshot(world, a, b, "after status, fetch, buy and refund") == before
    assert world.balances() == FUNDED and world.backend.calls == 0
    # B is untouched, and works.
    assert world.buyer.collect(world.buyer.load(b.order_id), wait=5).ok
    assert world.chain.order(a.order_id).state == "Funded" and world.chain.order(b.order_id).state == "Delivered"
    assert world.backend.calls == 1


def test_delivery_of_another_order_is_not_used(world, ask, run):  # noqa: F811
    a, b = two_orders(world)
    assert world.buyer.collect(b, wait=5).ok
    swap_part("delivery")(world, a, b)
    before = snapshot(world, a, b, "answer to B in the record of A")
    assert ask(a.order_id)["record_status"] == "unusable"
    assert run("fetch", a.order_id)[0] == 1
    assert snapshot(world, a, b, "after status and fetch") == before


def test_order_with_an_unusable_record_can_still_be_closed(world, ask, run):  # noqa: F811
    a, b = two_orders(world)
    assert world.buyer.collect(a, wait=5).ok
    swap_whole(world, a, b)
    view = ask(a.order_id)
    assert view["state"] == "Delivered" and commands(view) == ["confirm", "reject"]
    assert run("confirm", a.order_id)[0] == 0
    record(world, b.order_id).unlink()
    world.advance(CONFIG["offer"]["delivery_window"] + 1)
    assert commands(ask(b.order_id)) == ["refund"]
    assert run("refund", b.order_id)[0] == 0
    assert [world.chain.order(p.order_id).state for p in (a, b)] == ["Settled", "Refunded"]
    assert world.balances() == (START - PRICE, PRICE, 0) and world.backend.calls == 1
    assert ask(a.order_id)["next_steps"] == []


def test_without_a_record_no_fetch_is_suggested(world, ask, run):  # noqa: F811
    a, b = two_orders(world)
    path = record(world, a.order_id)
    path.rename(world.tmp / "elsewhere.json")
    view = ask(a.order_id)
    assert commands(view) == [] and view["record_status"] == "missing"
    code, said = run("refund", a.order_id)
    assert code == 1 and "TooEarly" in said and "is Funded" in said
    assert "buyer fetch" not in said and "no record of this order" in said
    (world.tmp / "elsewhere.json").rename(path)
    assert commands(ask(a.order_id)) == ["fetch"]
    assert "buyer fetch" in run("refund", a.order_id)[1]


def test_restored_folder_stays_as_it_is(world, ask):  # noqa: F811
    purchase = world.buy(PROMPT)
    home = world.tmp / "restored"
    (home / "orders").mkdir(parents=True)
    shutil.copy2(record(world, purchase.order_id), home / "orders")

    def files():
        return {str(p): p.stat().st_mtime_ns for p in [home, *home.rglob("*")]}

    before = files()
    view = ask(purchase.order_id, home=home)
    assert view["state"] == "Funded" and view["record_status"] == "ok" and view["next_steps"] == []
    assert "no test key" in " ".join(view["notes"])
    assert files() == before


def test_record_of_another_buyer_does_not_start_their_order(world, ask, monkeypatch):  # noqa: F811
    """A record holds a request that is already signed, so no key would be needed to send it."""
    purchase = world.buy(PROMPT)
    home = world.tmp / "second-buyer"
    key = load_or_create_key(home)
    (home / "orders").mkdir()
    shutil.copy2(record(world, purchase.order_id), home / "orders")
    second = BuyerService(Chain(world.rpc, world.deployment, key), home, client=world.http)
    with pytest.raises(BuyerError, match="another buyer"):
        second.load(purchase.order_id)
    monkeypatch.setattr(cli, "_buyer", lambda *_: second)
    for command in ("fetch", "refund"):
        done = CliRunner().invoke(cli.app, ["buyer", command, purchase.order_id])
        assert done.exit_code == 1 and "buyer fetch" not in done.output and "buyer refund" not in done.output
    assert "belongs to another buyer" in done.output
    assert world.chain.order(purchase.order_id).state == "Funded" and world.backend.calls == 0
    view = ask(purchase.order_id, home=home)
    assert view["next_steps"] == view["later_steps"] == [] and "another buyer" in view["meaning"]


def test_record_for_another_contract_is_not_sent(world):
    purchase = world.buy(PROMPT)
    second = BuyerService(Chain(world.rpc, devchain.deploy(world.rpc), world.chain.account), world.buyer_home, client=world.http)
    with pytest.raises(BuyerError, match="another escrow contract"):
        second.load(purchase.order_id)
    assert world.chain.order(purchase.order_id).state == "Funded" and world.backend.calls == 0


def test_reading_while_another_program_writes(world):
    """Reading takes no lock. On Windows, open files cannot be replaced, so both sides have to be patient."""
    purchase = world.buy(PROMPT)
    path, text = record(world, purchase.order_id), purchase.to_json()
    longer = json.dumps(json.loads(text), indent=4)
    (world.buyer_home / "orders/.lock").unlink()
    ready, stop, writes = world.tmp / "ready", world.tmp / "stop", 0
    code = ("import sys\nfrom pathlib import Path\nfrom peercompute.buyer import stored_purchase\n"
            "home, order, ready, stop = sys.argv[1:]\nreads = 0\nPath(ready).touch()\n"
            "while not Path(stop).exists():\n"
            "    assert stored_purchase(Path(home), order).order_id == order\n    reads += 1\nprint(reads)")
    reader = subprocess.Popen([sys.executable, "-c", code, str(world.buyer_home), purchase.order_id, str(ready),
                               str(stop)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        until = time.monotonic() + 30
        while not ready.exists():
            assert time.monotonic() < until and reader.poll() is None
            time.sleep(0.01)
        until = time.monotonic() + 3
        while time.monotonic() < until:
            write_private(path, longer if writes % 2 else text)
            writes += 1
    finally:
        stop.touch()
        out, err = reader.communicate(timeout=30)
    assert reader.returncode == 0, err
    print(f"CONCURRENT writes={writes} reads={out.strip()}")
    assert writes > 20 and int(out) > 20
    assert stored_purchase(world.buyer_home, purchase.order_id).sent == purchase.sent
    assert not list((world.buyer_home / "orders").glob(".0x*")), "temporary files were left behind"
