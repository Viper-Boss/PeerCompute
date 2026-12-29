"""The real programs of earlier versions open what this version wrote: they read all of it, or stop and change nothing."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from conftest import PRICE, URL
from metered_world import make_world

from peercompute import devchain, store, upgrade
from peercompute.buyer import BuyerService
from peercompute.chain import FORMATS
from peercompute.store import Store

ROOT = Path(__file__).resolve().parents[1]
FORMAT = {"709e59c": 3, "af4d387": 4}  # the newest deployment file that each of them reads
READS = """
import json, sys
from pathlib import Path
from peercompute.buyer import recorded_orders, stored_purchase
from peercompute.chain import Chain, Deployment
from peercompute.store import Store
rpc, file, seller, buyer = sys.argv[1:]
chain = Chain(rpc, Deployment.load(Path(file)))
store = Store(Path(seller) / "orders.sqlite")
rows = {i: dict(store.get(i)) for i in json.load(sys.stdin)}
counts = store.counts()
store.close()
bought = {}
for i in recorded_orders(Path(buyer))[0]:
    p = stored_purchase(Path(buyer), i)
    bought[i] = [p.sent.prompt, p.delivery and p.delivery.output, chain.order(i).state]
print(json.dumps({"rows": rows, "counts": counts, "bought": bought, "from": sys.modules["peercompute"].__file__}))
"""


@pytest.fixture(params=FORMAT)
def earlier(request, tmp_path):
    """Runs a script with the source of an earlier version, taken from the history of this repository."""
    made = subprocess.run(["git", "archive", "--format=tar", request.param, "src"], cwd=ROOT, capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(made.stdout)) as tar:
        tar.extractall(tmp_path / "earlier", filter="data")

    def run(script, *parts, said=""):
        return subprocess.run([sys.executable, "-c", script, *map(str, parts)], input=said, capture_output=True, encoding="utf-8",
                              timeout=60, env=os.environ | {"PYTHONPATH": str(tmp_path / "earlier" / "src"), "PYTHONUTF8": "1"})

    run.revision, run.source = request.param, tmp_path / "earlier"
    return run


def rows(path, table="orders"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        return {r["id"]: dict(r) for r in db.execute(f"SELECT * FROM {table}")}
    finally:
        db.close()


def files(home):
    return {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}


def test_a_new_deployment_file_stops_it_before_anything_is_touched(earlier, world):
    done = world.buy("hello")
    world.provider.store.close()
    world.deployment.save(world.tmp / "new.json")
    assert max(FORMATS) > FORMAT[earlier.revision]
    before = files(world.tmp / "seller"), files(world.buyer_home), world.balances()
    said = earlier(READS, world.rpc, world.tmp / "new.json", world.tmp / "seller", world.buyer_home, said=json.dumps([done.order_id]))
    assert said.returncode and "Deployment" in said.stderr and not said.stdout
    assert (files(world.tmp / "seller"), files(world.buyer_home), world.balances()) == before


def test_orders_of_this_version_are_read_with_the_file_that_rollback_writes(earlier, world):
    """Settled, rejected, delivered and only paid; written by this version from the start, not migrated."""
    w = world
    w.deployment.save(w.tmp / "new.json")
    orders = {}
    for how in ("settled", "rejected", "delivered", "paid"):
        orders[how] = w.buy(how)
        if how != "paid":
            w.buyer.collect(orders[how], wait=5)
        if how in ("settled", "rejected"):
            w.buyer.chain.close({"settled": "confirm", "rejected": "reject"}[how], orders[how].order_id)
    w.provider.sweep()
    w.provider.store.close()
    seller = w.tmp / "seller"
    assert upgrade._format(seller) == store.FORMAT
    upgrade.rollback(seller, w.provider.chain, w.tmp / "new.json", FORMAT[earlier.revision], w.tmp / "old.json")
    before, money = rows(seller / "orders.sqlite"), w.balances()
    said = earlier(READS, w.rpc, w.tmp / "old.json", seller, w.buyer_home, said=json.dumps(sorted(before)))
    assert said.returncode == 0, said.stderr
    found = json.loads(said.stdout)
    assert str(earlier.source) in found["from"]
    assert found["rows"] == {i: {k: v for k, v in r.items() if k in found["rows"][i]} for i, r in before.items()}
    assert {"id", "state", "offer", "delivery", "pay_by"} <= set(next(iter(found["rows"].values())))
    assert {how: found["bought"][p.order_id][2] for how, p in orders.items()} == {
        "settled": "Settled", "rejected": "Rejected", "delivered": "Delivered", "paid": "Funded"}
    for how, p in orders.items():
        assert found["bought"][p.order_id][:2] == [how, p.delivery and p.delivery.output]
    assert w.balances() == money
    # And this version goes on with what the earlier one leaves behind.
    w.restart()
    assert rows(seller / "orders.sqlite") == before and w.backend.calls == 3
    w.buyer.collect(orders["paid"], wait=5)
    assert w.backend.calls == 4 and upgrade._format(seller) == store.FORMAT


def test_orders_by_use_in_the_same_database_survive_it(earlier, rpc, tmp_path):
    """The earlier version does not know that table. It must neither fail because of it nor change it."""
    deployment = devchain.deploy(rpc)
    deployment.save(tmp_path / "new.json")
    w = make_world(rpc, tmp_path, deployment)
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer.run(stream, wait=10)
    buyer.chain.close("confirm", stream.order_id)
    fixed = BuyerService(w.service.chain.__class__(rpc, deployment, buyer.chain.account), tmp_path / "buyer")
    bought = fixed.fund(w.url, fixed.request_offer(w.url, PRICE), "hello", 32)
    fixed.collect(bought, wait=5)
    seller_chain = w.service.chain
    w.close()
    path = tmp_path / "seller" / "orders.sqlite"
    upgrade.rollback(tmp_path / "seller", seller_chain, tmp_path / "new.json", FORMAT[earlier.revision], tmp_path / "old.json")
    before, record = rows(path, "streams"), (tmp_path / "buyer" / "streams" / f"{stream.order_id}.json").read_bytes()
    said = earlier(READS, rpc, tmp_path / "old.json", tmp_path / "seller", tmp_path / "buyer", said=json.dumps([bought.order_id]))
    assert said.returncode == 0, said.stderr
    found = json.loads(said.stdout)
    assert set(found["bought"]) == {bought.order_id} and found["rows"][bought.order_id]["state"] == "done"
    assert rows(path, "streams") == before and set(before) == {stream.order_id}
    assert (tmp_path / "buyer" / "streams" / f"{stream.order_id}.json").read_bytes() == record
    Store(path).close()
    assert rows(path, "streams") == before


def test_a_new_seller_is_understood(earlier, world):
    """`capabilities` is a new field of /v0/info, and an offer must still have exactly the fields of before."""
    info, offer = world.buyer.info(URL), world.buyer.request_offer(URL, PRICE)
    world.deployment.save(world.tmp / "old.json", FORMAT[earlier.revision])
    script = """
import json, sys
from pathlib import Path
from peercompute.chain import Chain, Deployment
from peercompute.buyer import BuyerService
from peercompute.local import load_or_create_key
from peercompute.protocol import Offer, Terms
said = json.load(sys.stdin)
chain = Chain(sys.argv[1], Deployment.load(Path(sys.argv[2])), load_or_create_key(Path(sys.argv[3])))
BuyerService(chain, Path(sys.argv[3])).check_offer(Offer.model_validate(said["offer"]), int(sys.argv[4]))
Terms.model_validate(said["info"]["terms"])
print("understood")
"""
    assert "capabilities" in info
    said = earlier(script, world.rpc, world.tmp / "old.json", world.buyer_home, PRICE,
                   said=json.dumps({"info": info, "offer": offer.model_dump()}))
    assert said.returncode == 0 and "understood" in said.stdout, said.stderr
