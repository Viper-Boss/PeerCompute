"""Nodes: ids that last, configurations bound to orders, forged bindings, and hardware shared by several listings."""

import json
import subprocess
import sys
import time

import pytest
from conftest import PRICE, START
from test_market import ALICE, BOB, FEE, NET, fair  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, nodes
from peercompute import comparison
from peercompute import market as trading
from peercompute.buyer import BuyerService
from peercompute.chain import Chain, ChainError
from peercompute.config import ProviderConfig
from peercompute.load_report import LoadReport
from peercompute.protocol import Binding, Offer, ProtocolError, sign
from peercompute.provider import ProviderService
from peercompute.store import Store

CARD = {"id": "node-1", "pool": "rig-1", "gpu": "Example GPU", "gpu_count": 2, "vram_gb": 48, "engine": "llama.cpp",
        "pool_concurrency": 1}


@pytest.fixture
def farm(fair):  # noqa: F811
    fair.node = fair.seller("alice", 9011, node=CARD)
    fair.nodes = fair.chain.node_market()
    fair.id = fair.node.service.binding.node
    fair.node_buyer = BuyerService(fair.nodes, fair.home, client=fair.router)

    def buy(name="chat"):
        entry = trading.find(fair.board()[0], f"{fair.alice.address}/{name}")
        offer = fair.node_buyer.request_offer(entry.listing.url, PRICE, entry.seller)
        trading.check_against_listing(offer, entry)
        return fair.node_buyer.fund(entry.listing.url, offer, "hello", 32)

    def reconfigure(**changes):
        config = fair.node.config.model_copy(update={"node": fair.node.config.node.model_copy(update=changes)})
        nodes.register(fair.node.chain, config)
        return config

    fair.buy_node, fair.reconfigure = buy, reconfigure
    return fair


def test_order_is_bound_and_settles_with_the_same_fee(farm):
    farm.node.publish()
    purchase = farm.buy_node()
    assert nodes.read_bindings(farm.nodes) == {purchase.order_id: (Binding(node=farm.id, version=1),
                                                                  nodes.read_nodes(farm.nodes)[farm.id][0].pool)}
    assert farm.node_buyer.collect(purchase, wait=5).ok
    farm.node_buyer.close("confirm", purchase.order_id)
    b = farm.chain.balance
    assert (b(farm.address), b(farm.alice.address), b(farm.chain.maintenance)) == (START - PRICE, NET, FEE)
    # The stored record resumes and verifies like any other.
    assert farm.node_buyer.load(purchase.order_id).offer.binding == Binding(node=farm.id, version=1)


def test_history_survives_new_names_and_old_orders_get_no_node(farm):
    farm.alice.publish(name="old")  # through the first market contract, which knows no nodes
    farm.node.publish()
    old = trading.find(farm.board()[0], f"{farm.alice.address}/old")
    for service, purchase in ((farm.buyer, farm.buy(old)), (farm.node_buyer, farm.buy_node())):
        assert service.collect(purchase, wait=5).ok
        service.close("confirm", purchase.order_id)
    farm.node.chain.withdraw(trading.service_id("chat"), 2)
    farm.node.publish(name="a-better-name")
    config = farm.reconfigure(gpu="Another GPU")
    trading.publish(farm.node.chain, trading.listing_from(config, "a-better-name", farm.node.chain), 3600)
    assert sorted(farm.found()) == sorted(f"{farm.alice.address}/{name}" for name in ("old", "a-better-name"))
    found = comparison.History(farm.chain, farm.chain.height())
    assert [t.state for t in found.trades[farm.id]] == ["Settled"], "a new name and configuration keep the history"
    assert len(found.trades[farm.alice.address]) == 2, "the order without a node counts for the seller only"
    assert [len(found.countable(e)) for e in farm.board()[0] if e.state == "active"] == [1, 1]


def test_configurations_have_intervals_that_do_not_overlap(farm):
    farm.advance(100)
    farm.reconfigure(gpu_count=4)
    farm.advance(100)
    farm.reconfigure(gpu_count=1)
    versions = nodes.read_nodes(farm.nodes)[farm.id]
    assert [(v.version, v.hardware.gpu_count) for v in versions] == [(1, 2), (2, 4), (3, 1)]
    assert [v.until for v in versions] == [versions[1].since, versions[2].since, None]
    assert versions[0].since < versions[1].since < versions[2].since
    assert nodes.register(farm.node.chain, farm.reconfigure(gpu_count=1))["changed"] is False
    assert nodes.read_nodes(farm.chain.node_market()) == nodes.read_nodes(farm.nodes), "same for everybody"


def test_configuration_has_gas_to_spare(farm):
    """Estimated in the same second as the version before, it would otherwise run out of gas in the next one."""
    config = farm.node.config.model_copy(update={"node": farm.node.config.node.model_copy(update={"gpu_count": 7})})
    tx, eth = nodes.register(farm.node.chain, config)["tx"], farm.chain.w3.eth
    assert eth.get_transaction(tx)["gas"] - eth.get_transaction_receipt(tx)["gasUsed"] > 5_000


def test_changed_configuration_stops_old_quotes_and_listings(farm):
    farm.node.publish()
    entry = trading.find(farm.board()[0], f"{farm.alice.address}/chat")
    offer = farm.node_buyer.request_offer(entry.listing.url, PRICE, entry.seller)
    farm.reconfigure(gpu_count=1)
    with pytest.raises(ProtocolError, match="another configuration"):
        farm.node_buyer.request_offer(entry.listing.url, PRICE, entry.seller)
    farm.nodes.approve(PRICE)
    with pytest.raises(ChainError, match="InvalidQuote"):  # even a buyer that skips the check cannot pay it
        farm.nodes.fund_offer(offer)
    assert farm.found() == [] and farm.chain.balance(farm.address) == START
    with pytest.raises(ChainError, match="market register"):  # nor does the seller start with an outdated file
        farm.seller_again = ProviderService(farm.node.config, farm.node.chain, farm.node.backend,
                                            Store(farm.tmp / "again.sqlite"))


def test_paid_order_survives_a_change_and_a_restart(farm):
    """Delivered work stays valid. Work that never began is not done with other hardware than was sold."""
    farm.node.publish()
    done, waiting = farm.buy_node(), farm.buy_node()
    assert farm.node_buyer.collect(done, wait=5).ok
    config = farm.reconfigure(gpu_count=1)
    farm.node.service.store.close()
    service = ProviderService(config, farm.node.chain, farm.node.backend, Store(farm.node.home / "orders-9011.sqlite"))
    from fastapi.testclient import TestClient

    from peercompute.provider import public_app

    farm.router.apps[9011] = TestClient(public_app(service), base_url="http://127.0.0.1")
    assert farm.node_buyer.collect(done, wait=5).ok
    with pytest.raises(Exception, match="refunded"):
        farm.node_buyer.collect(waiting, wait=5)
    assert farm.nodes.order(waiting.order_id).state == "Refunded" and farm.node.backend.calls == 1
    farm.node_buyer.close("confirm", done.order_id)
    assert farm.chain.balance(farm.address) == START - PRICE


@pytest.mark.parametrize("forged", ["node of another seller", "no node", "other version", "node added to a plain offer"])
def test_forged_bindings_are_refused(farm, forged):
    farm.node.publish()
    other = farm.seller("bob", 9012, node=CARD)
    assert other.service.binding.node != farm.id, "the same name is another node for another seller"
    offer = farm.node.service.quote(farm.address)
    if forged == "node added to a plain offer":
        plain = farm.alice.service.quote(farm.address)
        fake = plain.model_copy(update={"binding": offer.binding})
        with pytest.raises(ProtocolError):
            farm.buyer.check_offer(fake, PRICE)
        return
    binding = {"node of another seller": other.service.binding, "no node": None,
               "other version": Binding(node=farm.id, version=2)}[forged]
    fake = offer.model_copy(update={"binding": binding})
    with pytest.raises(ProtocolError, match="terms do not match"):
        farm.node_buyer.check_offer(fake, PRICE)
    # Signed properly by the seller, but for a node that is not theirs or not current.
    quote = offer.quote.model_copy(update={"termsHash": fake.terms_hash()})
    fake = fake.model_copy(update={"quote": quote, "signature": sign(quote, farm.nodes.deployment.escrow, farm.node.chain.account)})
    with pytest.raises(ProtocolError, match="somebody else|another configuration|must name a node"):
        farm.node_buyer.check_offer(fake, PRICE)
    farm.nodes.approve(PRICE)
    with pytest.raises(ChainError):
        farm.nodes.fund_offer(fake)
    assert farm.chain.balance(farm.address) == START


def test_listing_for_a_foreign_node_is_ignored(farm):
    farm.node.publish()
    farm.bob.publish(name="chat", version=2, market=farm.deployment.node_market,
                     binding=Binding(node=farm.id, version=1))
    assert farm.found() == [f"{farm.alice.address}/chat"]


def test_offers_without_a_node_look_as_before(farm):
    raw = json.loads(farm.alice.service.quote(farm.address).model_dump_json())
    assert set(raw) == {"protocol", "chain_id", "escrow", "terms", "quote", "signature"}
    assert Offer.model_validate(raw).terms_hash() == raw["quote"]["termsHash"]


@pytest.mark.parametrize("wrong", [{"id": "Node 1"}, {"gpu": "x\n"}, {"gpu_count": -1}, {"pool_concurrency": 0},
                                   {"serial_number": "123"}, {"engine": "http://10.0.0.1/"}])
def test_wrong_node_settings_are_refused(farm, wrong):
    raw = farm.node.config.model_dump()
    with pytest.raises(ValueError):
        ProviderConfig.model_validate({**raw, "node": {**raw["node"], **wrong}})


def test_more_inferences_than_the_pool_can_do_are_refused(farm):
    raw = farm.node.config.model_dump()
    with pytest.raises(ValueError, match="pool_concurrency"):
        ProviderConfig.model_validate({**raw, "offer": {**raw["offer"], "max_concurrency": 2}})


def test_shared_hardware_is_never_used_twice(tmp_path):
    """Two providers and a third program with one pool of two. A program that dies gives its place back."""
    one, two = (LoadReport(2, pool=nodes.Pool(tmp_path / "pool", 2)) for _ in range(2))
    assert one.acquire() and two.acquire()
    assert not one.acquire() and not two.acquire() and (one.used, two.used) == (1, 1)
    assert not one.pool_free() and one.pool.used() == 2
    two.release()
    code = ("import sys; from pathlib import Path; from peercompute.nodes import Pool\n"
            "print(Pool(Path(sys.argv[1]), 2).acquire() is not None, flush=True); sys.stdin.read()")
    process = subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "pool")], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == "True" and not two.acquire()
    process.kill()
    process.wait()
    for _ in range(100):  # Windows gives the locks of a killed program back a moment later
        if place := two.acquire():
            break
        time.sleep(0.1)
    assert place
    one.release()
    two.release()


def test_two_listings_on_one_card(farm, tmp_path):
    """The second node answers `busy` while the first one uses the only place of the pool."""
    shared = {**CARD, "pool_folder": str(tmp_path / "pool")}
    a = farm.seller("alice", 9013, node=shared)
    b = farm.seller("alice", 9014, node={**shared, "id": "node-2"})
    versions = nodes.read_nodes(farm.nodes)
    assert versions[a.service.binding.node][-1].pool == versions[b.service.binding.node][-1].pool
    offer = farm.node_buyer.request_offer("http://127.0.0.1:9014", PRICE)
    purchase = farm.node_buyer.fund("http://127.0.0.1:9014", offer, "hello", 32)
    assert a.service._slots.acquire()
    with pytest.raises(Exception, match="busy"):
        farm.node_buyer.collect(purchase, wait=1)
    a.service._slots.release()
    assert farm.node_buyer.collect(purchase, wait=5).ok and (a.backend.calls, b.backend.calls) == (0, 1)


def test_commands_for_nodes(farm):
    farm.node.publish()
    purchase = farm.buy_node()
    farm.deployment.save(farm.tmp / "deployment.json")
    options = ["--rpc", farm.rpc, "--deployment", str(farm.tmp / "deployment.json")]

    def run(*args):
        done = CliRunner().invoke(cli.app, [*args, *options])
        assert done.exit_code == 0, done.output
        return json.loads(done.stdout) if done.stdout[0] in "[{" else done.stdout

    view = run("market", "node", farm.id)
    assert view["record"]["this_node"] == {"settled": None, "refunded": 0, "rejected": 0}, "small numbers stay hidden"
    assert view["adverse_events"] == [] and purchase.order_id not in json.dumps(view)
    assert view["configurations"][0]["declared_hardware"]["gpu"] == "Example GPU"
    [listed] = run("market", "list", "--unchecked")["listings"]
    assert listed["node"]["id"] == farm.id and listed["operator_check"]["status"] == "not certified"
    books = run("market", "ledger")
    assert books["books_agree"] and books["whole_market"]["locked"] == PRICE
    [order] = books["orders"]
    assert (order["contract"], order["node"], order["configuration"]) == (farm.deployment.node_market, farm.id, 1)
    assert farm.address not in json.dumps(books), "no list of customers"
    assert run("market", "ledger", "--order", purchase.order_id)["orders"][0]["buyer"] == farm.address
    (farm.home / "orders" / f"{purchase.order_id}.json").unlink()  # found by asking each contract
    assert run("buyer", "status", purchase.order_id, "--home", str(farm.home))["state"] == "Funded"
    assert Chain(farm.rpc, farm.deployment).settling("0x" + "0" * 40) is None and BOB != ALICE
