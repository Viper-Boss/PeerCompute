"""Looking for one's orders, or acting on them, from a folder that is wrong or incomplete.

Every command runs as a program of its own. `pytest -rP` prints what it answered.
"""

import json
import os
import shutil
import socket
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from conftest import DEPLOYER, PRICE, START, URL
from test_buyer_status import CLI, PROMPT
from test_saved_answers import record, tree

from peercompute import devchain

ACTIONS = ("fetch", "confirm", "reject", "refund")
FUNDED, UNPAID, PAID = (START - PRICE, 0, PRICE), (START, 0, 0), (START - PRICE, PRICE, 0)


@pytest.fixture
def run(world):
    world.deployment.save(world.tmp / "deployment.json")

    def command(*args, home=None, rpc=world.rpc, deployment=world.tmp / "deployment.json"):
        done = subprocess.run(
            [*CLI, "buyer", *args, "--rpc", rpc, "--deployment", str(deployment), "--home",
             str(home or world.buyer_home)],
            capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=60, cwd=world.tmp)
        said = done.stdout + done.stderr
        for private in (PROMPT, (world.buyer_home / "test-key").read_text(), "Traceback"):
            assert private not in said
        print("RECOVERY", args[0], "exit", done.returncode, "|", " ".join(done.stdout.split())[:90], "|",
              done.stderr.strip()[:90])
        return done

    return command


@pytest.fixture
def seller_calls():
    """Stands where the seller would be, and notes whether anybody calls."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.send_error(503)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", calls
    server.shutdown()
    server.server_close()


@pytest.fixture
def empty_chain(world):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = devchain.start_anvil(port)
    assert devchain.deploy(f"http://127.0.0.1:{port}", deployer=DEPLOYER) == world.deployment
    yield f"http://127.0.0.1:{port}"
    devchain.stop_anvil(process)


def nonces(world):
    return [world.chain.w3.eth.get_transaction_count(a) for a in (world.buyer_address, world.seller)]


def without_key(world, *purchases):
    home = world.tmp / "restored"
    (home / "orders").mkdir(parents=True)
    for purchase in purchases:
        shutil.copy2(record(world, purchase.order_id), home / "orders")
    return home


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("folder", ["records only", "missing", "empty"])
def test_nothing_is_created_or_contacted_without_the_key(world, run, seller_calls, folder, action):
    url, calls = seller_calls
    purchase = world.buy(PROMPT)
    path = record(world, purchase.order_id)
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "url": url}), encoding="utf-8")
    home = world.tmp / "nowhere"
    if folder == "records only":
        home = without_key(world, purchase)
    elif folder == "empty":
        home.mkdir()
    before, sent = tree(home), nonces(world)
    # Not even the chain is asked: with an unreachable one, the missing key is still what gets reported.
    for rpc in (world.rpc, "http://127.0.0.1:9"):
        done = run(action, purchase.order_id, home=home, rpc=rpc)
        assert done.returncode == 1 and done.stdout == ""
        assert "no test key" in done.stderr and "original buyer" in done.stderr and "empty folder" not in done.stderr
    assert tree(home) == before and (home.exists() is (folder != "missing"))
    assert calls == [] and nonces(world) == sent and world.balances() == FUNDED and world.backend.calls == 0


def test_damaged_key_is_not_replaced(world, run):
    purchase = world.buy(PROMPT)
    home = without_key(world, purchase)
    (home / "test-key").write_text("0x12", encoding="utf-8")
    before = tree(home)
    for action in ACTIONS:
        done = run(action, purchase.order_id, home=home)
        assert done.returncode == 1 and "damaged" in done.stderr and "0x12" not in done.stderr
    assert tree(home) == before


def test_orders_can_be_read_without_the_key(world, run):
    purchase = world.buy(PROMPT)
    home = without_key(world, purchase)
    before = tree(home)
    done = run("orders", home=home)
    assert done.returncode == 0 and "no test key" in done.stderr
    assert json.loads(done.stdout) == [{"order": purchase.order_id, "state": "Funded", "amount": PRICE}]
    assert tree(home) == before


def test_orders_does_not_create_a_folder(world, run):
    nowhere = world.tmp / "nowhere"
    done = run("orders", home=nowhere)
    assert done.returncode == 1 and done.stdout == "" and "is --home right?" in done.stderr
    assert not nowhere.exists()
    home = world.tmp / "new"
    subprocess.run([*CLI, "buyer", "address", "--home", str(home)], check=True, capture_output=True, timeout=60)
    before = tree(home)
    done = run("orders", home=home)
    assert (done.returncode, json.loads(done.stdout)) == (0, []) and tree(home) == before


def test_one_bad_file_hides_no_order(world, run):
    paid, other = world.buy(PROMPT), world.buy(PROMPT + " 2")
    orders, before = world.buyer_home / "orders", tree(world.buyer_home)
    normal = [{"order": i, "state": "Funded", "amount": PRICE} for i in sorted((paid.order_id, other.order_id))]
    done = run("orders")
    assert (done.returncode, json.loads(done.stdout), done.stderr) == (0, normal, "")
    assert tree(world.buyer_home) == before
    shutil.copyfile(record(world, paid.order_id), orders / f"{paid.order_id} (1).json")
    done = run("orders")
    assert (done.returncode, json.loads(done.stdout)) == (0, normal)

    record(world, other.order_id).write_text(PROMPT, encoding="utf-8")
    done = run("orders")
    found = {entry["order"]: entry for entry in json.loads(done.stdout)}
    assert done.returncode == 0, "the chain still knows it"
    assert found[paid.order_id] == {"order": paid.order_id, "state": "Funded", "amount": PRICE}
    damaged = found[other.order_id]
    assert (damaged["state"], damaged["amount"], damaged["verified"]) == ("Funded", PRICE, True)
    assert "damaged" in damaged["problem"]

    invented = "0x" + "ab" * 32
    shutil.copyfile(record(world, paid.order_id), orders / f"{invented}.json")
    done = run("orders")
    found = {entry["order"]: entry for entry in json.loads(done.stdout)}
    assert done.returncode == 1 and found[paid.order_id]["state"] == "Funded" and len(found) == 3
    assert found[invented]["verified"] is False and found[invented]["amount"] is None
    assert "another order" in found[invented]["problem"]


def test_recorded_payment_on_another_chain(world, run, empty_chain):
    purchase = world.buy(PROMPT)
    unpaid = world.buyer.request_offer(URL, PRICE)
    before = tree(world.buyer_home)
    done, status = run("orders", rpc=empty_chain), run("status", purchase.order_id, rpc=empty_chain)
    [entry], view = json.loads(done.stdout), json.loads(status.stdout)
    assert done.returncode == status.returncode == 1 and unpaid
    assert {k: entry[k] for k in ("state", "amount", "verified")} == {k: view[k] for k in ("state", "amount", "verified")}
    assert entry["state"] is None and entry["amount"] == PRICE and entry["verified"] is False
    assert view["meaning"] in entry["problem"] and "do not assume" in entry["problem"]
    assert tree(world.buyer_home) == before


def test_unpaid_order_is_reported_as_before(world, run, monkeypatch):
    """Recorded, but the payment never happened: that the chain does not know it is the right answer."""
    offer = world.buyer.request_offer(URL, PRICE)
    with monkeypatch.context() as patch:
        patch.setattr(world.buyer, "_pay", lambda *_: None)
        purchase = world.buyer.fund(URL, offer, PROMPT, 32)
    done = run("orders")
    assert done.returncode == 0
    assert json.loads(done.stdout) == [{"order": purchase.order_id, "state": "None", "amount": 0}]


def test_orders_without_a_chain(world, run):
    world.buy(PROMPT)
    before = tree(world.buyer_home)
    for where in ({"rpc": "http://127.0.0.1:9/access-key"}, {"deployment": world.tmp / "none.json"}):
        done = run("orders", **where)
        assert done.returncode == 1 and "orders --offline" in done.stderr and "access-key" not in done.stderr
    assert tree(world.buyer_home) == before


@pytest.mark.parametrize("action", ["confirm", "reject", "refund"])
def test_key_without_record_can_still_close(world, run, action):
    purchase = world.buy(PROMPT)
    if action == "refund":
        world.advance(65)
    else:
        assert world.buyer.collect(purchase, wait=5).ok
    record(world, purchase.order_id).unlink()
    before, sent = tree(world.buyer_home), nonces(world)
    assert run(action, purchase.order_id).returncode == 0
    assert tree(world.buyer_home) == before
    half = PRICE // 2
    assert world.balances() == {
        "confirm": PAID, "refund": UNPAID, "reject": (START - half, half, 0)}[action]
    assert nonces(world) == [sent[0] + 1, sent[1]] and world.backend.calls == (0 if action == "refund" else 1)


def test_restored_key_works_again(world, run):
    purchase = world.buy(PROMPT)
    home = without_key(world, purchase)
    assert run("refund", purchase.order_id, home=home).returncode == 1
    shutil.copy2(world.buyer_home / "test-key", home)
    world.advance(65)
    assert run("refund", purchase.order_id, home=home).returncode == 0
    if os.name != "nt":
        assert home.stat().st_mode & 0o077 == 0, "a folder in use is still closed to others"
    assert world.balances() == UNPAID
