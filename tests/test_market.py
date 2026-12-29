"""The market: two sellers, one buyer, the notice board, 1% maintenance, and books rebuilt from the chain."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import CONFIG, PRICE, START, CountingBackend
from eth_utils import keccak
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from peercompute import cli, devchain
from peercompute import market as trading
from peercompute.buyer import BuyerError, BuyerService
from peercompute.chain import Chain, ChainError, Deployment, MarketChain
from peercompute.config import ProviderConfig
from peercompute.local import load_or_create_key
from peercompute.nodes import register
from peercompute.protocol import ProtocolError
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

ALICE, BOB = 9001, 9002  # ports, which nobody really listens on
FEE, NET = 2_500, 247_501


class Router:
    """Stands in for the network: one test client for each port. Counts the requests by path."""

    def __init__(self):
        self.apps, self.paths = {}, []

    def stream(self, method, url, **options):
        port, path = re.fullmatch(r"http://127\.0\.0\.1:(\d+)(/.*)", url).groups()
        self.paths.append(path.split("/")[2])
        if int(port) not in self.apps:
            raise ConnectionError("provider unreachable")
        return self.apps[int(port)].stream(method, path, **options)


@pytest.fixture
def fair(rpc, tmp_path):
    deployment, router = devchain.deploy(rpc), Router()
    key = load_or_create_key(tmp_path / "buyer")
    devchain.faucet(rpc, deployment, key.address, START)

    def seller(name, port, node=None, **offer):
        key = load_or_create_key(tmp_path / name)
        chain = Chain(rpc, deployment, key)
        chain = chain.node_market() if node else chain.market()
        config = ProviderConfig.model_validate({
            **CONFIG, "node": node, "offer": {**CONFIG["offer"], **offer}, "server": {"public_port": port, "requests_per_minute": 1000}})
        if node:
            register(chain, config)
        backend = CountingBackend()
        service = ProviderService(config, chain, backend, Store(tmp_path / name / f"orders-{port}.sqlite"))
        router.apps[port] = TestClient(public_app(service), base_url="http://127.0.0.1")

        def publish(lifetime=3600, name="chat", **changes):
            listing = trading.listing_from(config, name, chain).model_copy(update=changes)
            return trading.publish(chain, listing, lifetime)

        return SimpleNamespace(address=key.address, chain=chain, service=service, backend=backend, publish=publish,
                               config=config, home=tmp_path / name)

    for name in ("alice", "bob"):
        devchain.faucet(rpc, deployment, load_or_create_key(tmp_path / name).address, 0)
    chain = Chain(rpc, deployment, key).market()
    f = SimpleNamespace(
        rpc=rpc, deployment=deployment, chain=chain, router=router, home=tmp_path / "buyer", tmp=tmp_path,
        alice=seller("alice", ALICE), bob=seller("bob", BOB, price=PRICE - 1), seller=seller,
        buyer=BuyerService(chain, tmp_path / "buyer", client=router), address=key.address,
    )
    f.board = lambda: trading.read_board(chain)
    f.found = lambda **wanted: [e.ref for e in trading.choose(f.board()[0], **wanted)]
    f.balances = lambda: tuple(chain.balance(a) for a in (
        key.address, f.alice.address, f.bob.address, chain.maintenance, deployment.market, deployment.escrow))

    def advance(seconds):
        chain.w3.provider.make_request("evm_increaseTime", [seconds])
        chain.w3.provider.make_request("evm_mine", [])

    def buy(entry):
        offer = f.buyer.request_offer(entry.listing.url, PRICE, entry.seller)
        trading.check_against_listing(offer, entry)
        return f.buyer.fund(entry.listing.url, offer, "hello", 32)

    f.advance, f.buy = advance, buy
    return f


def entry(fair, ref):
    return trading.find(fair.board()[0], ref)


# -- finding sellers --------------------------------------------------------------------------------
def test_board_is_rebuilt_filtered_and_sorted(fair):
    fair.alice.publish()
    fair.bob.publish()
    a, b = f"{fair.alice.address}/chat", f"{fair.bob.address}/chat"
    assert fair.found() == [b, a], "cheapest first"
    fair.bob.publish(price=PRICE)
    assert fair.found() == sorted([a, b], key=str.lower), "same price: the same order for everybody"
    assert fair.found(max_price=PRICE - 1) == [] and fair.found(model="SIMUL") and fair.found(model="other") == []
    assert fair.found(seller=fair.alice.address.lower()) == [a]
    assert fair.board() == fair.board(), "reading again changes nothing"
    assert fair.router.paths == [] and fair.alice.service.store.open_count() == 0, "no seller was asked"


def test_repeated_or_shuffled_events_change_nothing(fair, monkeypatch):
    fair.alice.publish()
    fair.alice.publish(price=PRICE + 1)
    fair.bob.publish()
    expected, logs = fair.board(), fair.chain.logs
    monkeypatch.setattr(fair.chain, "logs", lambda *args: [e for e in reversed(logs(*args)) for _ in range(2)])
    found, replaced = fair.board()
    assert (sorted(found, key=lambda e: e.seller), replaced) == (sorted(expected[0], key=lambda e: e.seller), expected[1])


def test_withdrawn_expired_renewed_and_replaced(fair):
    fair.alice.publish(lifetime=60)
    ref, chain = f"{fair.alice.address}/chat", fair.alice.chain
    fair.advance(65)
    assert fair.found() == [] and [e.state for e in fair.board()[0]] == ["expired"]
    with pytest.raises(BuyerError, match="expired"):
        entry(fair, ref)
    old = trading.own_listing(chain, "chat")
    assert trading.publish(chain, old.listing, 60)["revision"] == 2 and fair.found() == [ref]
    chain.withdraw(old.service, 3)
    assert fair.found() == [] and fair.board()[1] == 2
    with pytest.raises(BuyerError, match="withdrawn"):
        entry(fair, ref)
    with pytest.raises(ChainError, match="WrongRevision"):  # an older announcement cannot be played again
        chain.publish(old.service, 1, chain.block_time() + 60, old.listing.to_bytes())
    assert fair.found() == []


def test_hostile_listings_hide_nobody(fair):
    fair.alice.publish()
    good = trading.listing_from(fair.bob.config, "chat", fair.bob.chain)
    raw = json.loads(good.to_bytes())
    bad = {
        "text": b"\xff\xfe", "deep": b"[" * 2000, "null": b"null", "number": b"1e999", "empty": b"{}",
        "elsewhere": {**raw, "url": "http://192.168.0.1:80"}, "name": {**raw, "url": "http://localhost.evil.example:80"},
        "path": {**raw, "url": "http://127.0.0.1:80/admin"}, "user": {**raw, "url": "http://a@127.0.0.1:80"},
        "port": {**raw, "url": "http://127.0.0.1:70000"}, "nofee": {**raw, "market": fair.deployment.escrow},
        "free": {**raw, "price": 0}, "huge": {**raw, "price": 10**400}, "true": {**raw, "price": True},
        "extra": {**raw, "note": "x"}, "version": {**raw, "version": 2}, "other": {**raw, "name": "something-else"},
    }
    for name, data in bad.items():
        data = json.dumps({**data, "name": data["name"] if name == "other" else name}).encode() if isinstance(data, dict) else data
        fair.bob.chain.publish(keccak(text=name), 1, fair.chain.block_time() + 600, data)
    entries, _ = fair.board()
    assert fair.found() == [f"{fair.alice.address}/chat"]
    assert sum(e.state == "invalid" for e in entries) == len(bad)
    # The newest word counts: an unusable revision does not bring back the one before.
    fair.bob.publish()
    fair.bob.chain.publish(keccak(text="chat"), 2, fair.chain.block_time() + 600, b"?")
    assert fair.found() == [f"{fair.alice.address}/chat"]


def test_nobody_lists_for_somebody_else(fair):
    fair.alice.publish()
    fair.bob.publish(price=1)
    assert [(e.seller, e.listing.price) for e in trading.choose(fair.board()[0])] == [
        (fair.bob.address, 1), (fair.alice.address, PRICE)]


def test_availability_takes_no_place(fair):
    fair.alice.publish()
    e = entry(fair, f"{fair.alice.address}/chat")

    def now():
        return trading.availability(fair.buyer, e)

    assert now() == "available"
    fair.alice.service.pause()
    assert now() == "paused"
    fair.alice.service.resume()
    fair.alice.service.config.offer.max_open_orders = 1
    fair.buyer.request_offer(e.listing.url, PRICE)
    assert now() == "full" and fair.alice.service.store.open_count() == 1
    fair.alice.publish(price=PRICE - 5)
    e = entry(fair, e.ref)
    assert now() == "differs from listing"
    del fair.router.apps[ALICE]
    assert now() == "unreachable"
    assert fair.router.paths.count("quotes") == 1


# -- buying -----------------------------------------------------------------------------------------
def test_changed_conditions_are_never_paid(fair):
    fair.alice.publish()
    ref = f"{fair.alice.address}/chat"
    for change in ({"price": PRICE - 1}, {"price": PRICE + 1}, {"review_window": 61}, {"delivery_window": 61},
                   {"terms": fair.alice.config.terms.model_copy(update={"revision": "other"})}):
        fair.alice.publish(**change)
        with pytest.raises(ProtocolError, match="differ|above"):
            fair.buy(entry(fair, ref))
    fair.bob.publish(url=f"http://127.0.0.1:{ALICE}", price=PRICE)  # somebody else's address
    with pytest.raises(ProtocolError, match="unexpected seller"):
        fair.buy(entry(fair, f"{fair.bob.address}/chat"))
    assert fair.balances()[0] == START and fair.chain.allowance() == 0
    assert fair.chain.w3.eth.get_transaction_count(fair.address) == 0


def test_the_two_ways_do_not_mix(fair, tmp_path):
    direct = BuyerService(Chain(fair.rpc, fair.deployment, fair.chain.account), fair.home, client=fair.router)
    with pytest.raises(ProtocolError, match="unknown escrow"):
        direct.request_offer(f"http://127.0.0.1:{ALICE}", PRICE)
    other = Chain(fair.rpc, fair.deployment, fair.alice.chain.account)
    fair.alice.service.store.close()
    with pytest.raises(ChainError, match="the other way"):  # the quote above is still open in the seller's journal
        ProviderService(fair.alice.config, other, fair.alice.backend, Store(fair.alice.home / f"orders-{ALICE}.sqlite"))
    service = ProviderService(fair.bob.config, Chain(fair.rpc, fair.deployment, fair.bob.chain.account),
                              fair.bob.backend, Store(tmp_path / "direct.sqlite"))
    fair.router.apps[BOB] = TestClient(public_app(service), base_url="http://127.0.0.1")
    with pytest.raises(ProtocolError, match="unknown escrow"):
        fair.buyer.request_offer(f"http://127.0.0.1:{BOB}", PRICE)


def test_wrong_fee_rules_are_refused(fair):
    d = fair.deployment
    for wrong, reason in (
        (replace(d, maintenance=fair.alice.address), "fee rules"),
        (replace(d, market=d.escrow), "not that of PeerComputeMarket"),
        (replace(d, market=None), "names no market"),
        (replace(d, listings=fair.address), "notice board"),
        (replace(d, token=d.market), "coin at the configured address"),
    ):
        with pytest.raises(ChainError, match=reason):
            MarketChain(fair.rpc, wrong)
    old = fair.tmp / "old.json"
    old.write_text(json.dumps({"chain_id": d.chain_id, "escrow": d.escrow, "token": d.token}), encoding="utf-8")
    assert Chain(fair.rpc, Deployment.load(old)).deployment.market is None, "files of earlier versions still load"


# -- settling and books -----------------------------------------------------------------------------
@pytest.mark.parametrize("ending", ["confirm", "claim", "reject", "refund"])
def test_every_ending(fair, ending):
    fair.alice.publish()
    purchase = fair.buy(entry(fair, f"{fair.alice.address}/chat"))
    order, i = fair.chain.order(purchase.order_id), purchase.order_id
    assert (order.state, order.fee_bps, order.seller) == ("Funded", 100, fair.alice.address)
    locked = trading.ledger(fair.chain)
    assert locked["orders"][0]["estimate_if_settled"] == {"seller_net": NET, "maintenance_fee": FEE}
    assert "booked" not in locked["orders"][0] and locked["whole_market"]["maintenance_fees_booked"] == 0
    assert fair.balances() == (START - PRICE, 0, 0, 0, PRICE, 0)
    if ending == "refund":
        fair.advance(65)
        fair.alice.service.sweep()
    else:
        assert fair.buyer.collect(purchase, wait=5).ok
        if ending == "claim":
            fair.advance(65)
            fair.alice.service.sweep()
        else:
            fair.buyer.close(ending, i)
            with pytest.raises(ChainError, match="WrongState"):
                fair.buyer.close(ending, i)
    back, net, fee = {"refund": (PRICE, 0, 0), "reject": (125_001, 123_750, 1_250)}.get(ending, (0, NET, FEE))
    assert fair.balances() == (START - PRICE + back, net, 0, fee, 0, 0) and back + net + fee == PRICE
    fair.alice.service.sweep()
    books = trading.ledger(fair.chain, i)
    assert books["orders"][0]["booked"] == {"back_to_buyer": back, "seller_net": net, "maintenance_fee": fee}
    assert books["books_agree"] and books["whole_market"]["maintenance_fees_booked"] == fee
    assert "locked" not in books["orders"][0] and books == trading.ledger(fair.chain, i)
    assert fair.alice.backend.calls == (ending != "refund")


def test_everybody_settles_at_the_same_moment(fair):
    fair.alice.publish()
    purchase = fair.buy(entry(fair, f"{fair.alice.address}/chat"))
    assert fair.buyer.collect(purchase, wait=5).ok
    fair.advance(65)
    parties = [(fair.chain.account, "confirm"), (fair.alice.chain.account, "claim"), (fair.bob.chain.account, "claim")]

    def settle(party):
        try:
            return MarketChain(fair.rpc, fair.deployment, party[0]).close(party[1], purchase.order_id)
        except ChainError:
            return None

    with ThreadPoolExecutor() as pool:
        assert sum(tx is not None for tx in pool.map(settle, parties)) == 1
    assert fair.balances() == (START - PRICE, NET, 0, FEE, 0, 0)


def test_books_of_several_orders(fair):
    fair.alice.publish()
    fair.bob.publish()
    a, b = (entry(fair, f"{s.address}/chat") for s in (fair.alice, fair.bob))
    settled, rejected, waiting = fair.buy(a), fair.buy(b), fair.buy(a)
    for purchase, action in ((settled, "confirm"), (rejected, "reject")):
        assert fair.buyer.collect(purchase, wait=5).ok
        fair.buyer.close(action, purchase.order_id)
    fair.chain._send(fair.chain.token.functions.transfer(fair.deployment.market, 7))  # a stray gift
    books = trading.ledger(fair.chain)
    assert books["books_agree"] and books["whole_market"] == {
        "orders": {"Settled": 1, "Rejected": 1, "Funded": 1}, "locked": PRICE, "kept_after_failed_payments": 0, "held_by_contract": PRICE + 7,
        "maintenance_fees_booked": FEE + 1_250, "balance_of_maintenance_address": FEE + 1_250}
    assert len(trading.ledger(fair.chain, party=fair.bob.address)["orders"]) == 1
    assert trading.ledger(fair.chain, waiting.order_id)["orders"][0]["locked"] == PRICE
    with pytest.raises(BuyerError, match="no payment"):
        trading.ledger(fair.chain, "0x" + "ab" * 32)


@pytest.mark.parametrize("net", [0, -1])  # -1: buyer and total still look right
def test_books_that_do_not_add_up_are_reported(fair, monkeypatch, net):
    fair.alice.publish()
    purchase = fair.buy(entry(fair, f"{fair.alice.address}/chat"))
    fair.buyer.collect(purchase, wait=5)
    fair.buyer.close("confirm", purchase.order_id)
    read = trading.read_books

    def tampered(*args):
        books = read(*args)
        books[purchase.order_id].fee += 1
        books[purchase.order_id].seller_net += net
        return books

    monkeypatch.setattr(trading, "read_books", tampered)
    books = trading.ledger(fair.chain)
    assert not books["books_agree"] and books["orders_that_do_not_add_up"] == [purchase.order_id]


# -- command line -----------------------------------------------------------------------------------
def test_ordinary_buyer_commands_find_the_right_contract(fair):
    """One folder with a direct order and one of the market; with and without records."""
    fair.alice.publish()
    through_market = fair.buy(entry(fair, f"{fair.alice.address}/chat"))
    service = ProviderService(fair.bob.config, Chain(fair.rpc, fair.deployment, fair.bob.chain.account),
                              fair.bob.backend, Store(fair.tmp / "direct.sqlite"))
    fair.router.apps[BOB] = TestClient(public_app(service), base_url="http://127.0.0.1")
    direct = BuyerService(Chain(fair.rpc, fair.deployment, fair.chain.account), fair.home, client=fair.router)
    url = f"http://127.0.0.1:{BOB}"
    plain = direct.fund(url, direct.request_offer(url, PRICE), "hello", 32)
    assert fair.buyer.collect(through_market, wait=5).ok and direct.collect(plain, wait=5).ok

    fair.deployment.save(fair.tmp / "deployment.json")
    options = ["--rpc", fair.rpc, "--deployment", str(fair.tmp / "deployment.json"), "--home", str(fair.home)]

    def run(*args):
        return CliRunner().invoke(cli.app, ["buyer", *args, *options])

    listed = run("orders")
    assert listed.exit_code == 0 and {(o["order"], o["state"], o["amount"]) for o in json.loads(listed.stdout)} == {
        (through_market.order_id, "Delivered", PRICE), (plain.order_id, "Delivered", PRICE - 1)}
    effects = {s["command"].split()[1]: s["effect"]
               for s in json.loads(run("status", through_market.order_id).stdout)["next_steps"]}
    assert "247501 to the seller and 2500 as maintenance fee" in effects["confirm"]
    assert "125001 to you" in effects["reject"] and "123750 to the seller and 1250" in effects["reject"]
    assert "maintenance" not in run("status", plain.order_id).stdout
    for purchase in (through_market, plain):
        (fair.home / "orders" / f"{purchase.order_id}.json").unlink()
        assert run("confirm", purchase.order_id).exit_code == 0
    assert fair.balances() == (START - 2 * PRICE + 1, NET, PRICE - 1, FEE, 0, 0)


def test_market_commands(fair, monkeypatch):
    fair.deployment.save(fair.tmp / "deployment.json")
    chain = ["--rpc", fair.rpc, "--deployment", str(fair.tmp / "deployment.json")]
    config = fair.tmp / "seller.toml"
    offer = "\n".join(f"{k} = {v}" for k, v in CONFIG["offer"].items())
    terms = "\n".join(f"{k} = {json.dumps(v)}" for k, v in CONFIG["terms"].items())
    config.write_text(f"[server]\npublic_port = {ALICE}\n[offer]\n{offer}\n[terms]\n{terms}\n", encoding="utf-8")
    monkeypatch.setattr(cli.httpx, "Client", lambda **_: fair.router)

    def run(*args, code=0, answer=None):
        done = CliRunner().invoke(cli.app, ["market", *args, *chain], input=answer)
        assert done.exit_code == code, done.output
        return done

    home = ["--home", str(fair.alice.home)]
    published = json.loads(run("publish", str(config), "chat", *home).stdout)
    ref = f"{fair.alice.address}/chat"
    assert (published["listing"], published["revision"]) == (ref, 1)
    listed = json.loads(run("list", "--available").stdout)
    assert [(e["listing"], e["now"]) for e in listed["listings"]] == [(ref, "available")]
    quote = json.loads(run("quote", ref).stdout)
    assert (quote["estimate"]["buyer_pays_in_total"], quote["estimate"]["seller_net"]) == (PRICE, NET)
    assert quote["estimate"]["maintenance_address"] == fair.chain.maintenance
    assert fair.alice.service.store.open_count() == 0, "a preview takes no place"

    buy = ["buy", ref, "--max-spend", str(PRICE), "--prompt", "hello", "--max-tokens", "32", "--home", str(fair.home)]
    done = CliRunner().invoke(cli.app, ["market", *buy, "--revision", "1", *chain], input="n\n")
    assert done.exit_code == 1 and '"seller_net": 247501' in done.stdout and fair.balances()[0] == START
    run("renew", "chat", *home)
    stale = CliRunner().invoke(cli.app, ["market", *buy, "--revision", "1", "--yes", *chain])
    assert stale.exit_code == 1 and "the listing changed" in str(stale.exception) and fair.balances()[0] == START
    run(*buy, "--revision", "2", "--yes")
    assert fair.balances() == (START - PRICE, NET, 0, FEE, 0, 0)
    books = json.loads(run("ledger", "--party", fair.address).stdout)
    assert books["books_agree"] and len(books["orders"]) == 1
    fair.alice.service.pause()
    listed = json.loads(run("list", "--available").stdout)
    assert listed["listings"] == [] and listed["not_taking_orders"] == [{"listing": ref, "now": "paused"}]
    run("withdraw", "chat", *home)
    assert json.loads(run("list").stdout)["ignored"]["withdrawn"] == 1
