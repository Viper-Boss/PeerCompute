"""Two markets on one test chain, even with the same token. Quotes, receipts, listings and fees never mix."""

import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from conftest import CONFIG, PRICE, START
from metered_world import METERED, Served, Writer

from web3.exceptions import ContractCustomError

from peercompute import devchain, failover, upgrade
from peercompute import market as trading
from peercompute.api import Requests, Wish
from peercompute.buyer import BuyerService, ProviderRefused
from peercompute.chain import Chain, ChainError
from peercompute.config import ProviderConfig
from peercompute.fees import FeeIndex
from peercompute.local import load_or_create_key
from peercompute.metered import MeteredBuyer, OtherMarket, Tariff
from peercompute.protocol import ProtocolError, salted_digest
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

WRONG_SIGNATURE = b"signature".hex()  # the reason in InvalidQuote


@pytest.fixture
def two(rpc, tmp_path):
    """The same seller and the same buyer in two markets. Only the contracts differ."""
    first = devchain.deploy(rpc)
    of_a_market = dict.fromkeys(("market", "listings", "maintenance", "node_market", "nodes", "attestations", "disputes", "metered_market",
                                 "staged_market", "staged_disputes"))
    second = devchain.extend(rpc, replace(first, **of_a_market), "0x" + "5a" * 20)
    assert second.token == first.token and second.maintenance != first.maintenance and second.market != first.market
    config, made = ProviderConfig.model_validate(CONFIG | {"metered": METERED}), []
    for name, deployment in (("a", first), ("b", second)):
        seller, buyer = load_or_create_key(tmp_path / "seller"), load_or_create_key(tmp_path / "buyer")
        if name == "a":
            devchain.faucet(rpc, deployment, seller.address, 0)
            devchain.faucet(rpc, deployment, buyer.address, START)
        chain = Chain(rpc, deployment, seller).market()
        service = ProviderService(config, chain, Writer("你好，", "世界"), Store(tmp_path / f"orders-{name}" / "orders.sqlite"))
        served, paying = Served(public_app(service)), Chain(rpc, deployment, buyer).market()
        m = SimpleNamespace(name=name, deployment=deployment, service=service, served=served, url=served.url, seller=seller.address,
                            chain=paying, buyer=BuyerService(paying, tmp_path / "buyer"), seller_chain=chain,
                            by_use=MeteredBuyer(paying.metered(), tmp_path / "buyer", httpx.Client(trust_env=False)))
        trading.publish(chain, trading.listing_from(config, "chat", chain).model_copy(update={"url": served.url}), 86400)
        made.append(m)
    yield made
    for m in made:
        m.served.stop()
        for kind in m.service.by_use:
            kind.wait(5)
        m.service.store.close()


def finished(m, prompt="hello"):
    done = m.buyer.fund(m.url, m.buyer.request_offer(m.url, PRICE), prompt, 32)
    m.buyer.collect(done, wait=5)
    m.chain.close("confirm", done.order_id)
    return done


def test_quotes(two):
    a, b = two
    offer, by_use = a.buyer.request_offer(a.url, PRICE), a.by_use.quote(a.url, a.seller, 5, 50, 10**6)
    # A seller, or somebody in between, answers in the wrong market, or relabels the quote.
    with pytest.raises(ProtocolError, match="unknown escrow"):
        b.buyer.request_offer(a.url, PRICE)
    with pytest.raises(ProviderRefused, match="bad_signature"):  # even the question is signed for one market only
        b.by_use.quote(a.url, a.seller, 5, 50, 10**6)
    relabelled = offer.model_copy(update={"escrow": b.chain.deployment.escrow})
    b.chain.approve(PRICE)
    with pytest.raises(ContractCustomError) as said:
        b.chain.escrow.functions.fund(tuple(relabelled.quote.model_dump().values()), offer.signature).call({"from": b.buyer.address})
    assert WRONG_SIGNATURE in str(said.value.data)
    metered = b.chain.metered()
    metered.approve(by_use.cap)
    with pytest.raises(ContractCustomError) as said:
        metered.escrow.functions.fund(tuple(by_use.quote.model_dump().values()), by_use.signature).call({"from": b.buyer.address})
    assert WRONG_SIGNATURE in str(said.value.data)
    assert b.chain.balance(b.chain.account.address) == START


def test_receipts_and_orders(two):
    a, b = two
    done = finished(a)
    assert b.chain.order(done.order_id).state == "None" and b.chain.settling(done.offer.escrow) is None
    with pytest.raises(ChainError):
        b.seller_chain.deliver(done.order_id, done.delivery.receipt.outputDigest)
    assert done.delivery_ok and not b.buyer.verifier.check(done.offer, done.sent, done.delivery, b.chain.order(done.order_id)).ok
    with pytest.raises(failover.Blocked):
        failover.standing(b.chain, b.buyer.home, done.order_id)
    stream = a.by_use.run(a.by_use.buy(a.url, a.by_use.quote(a.url, a.seller, 5, 50, 10**6), "hello"), wait=10)
    with pytest.raises(OtherMarket):
        b.by_use.record(stream.order_id)
    metered = b.seller_chain.metered()
    assert metered.order(stream.order_id).state == "None"
    with pytest.raises(ChainError):
        metered.deliver_use(stream.order_id, stream.end.receipt.outputDigest, 1, 1)


def test_listings(two):
    a, b = two
    assert [e.listing.market for e in trading.read_board(b.chain)[0]] == [b.chain.deployment.escrow]
    foreign = trading.listing_from(a.service.config, "foreign", a.seller_chain).model_copy(update={"url": a.url})
    b.seller_chain.publish(trading.service_id("foreign"), 1, b.chain.block_time() + 1000, foreign.to_bytes())
    assert {e.state for e in trading.read_board(b.chain)[0]} == {"active", "invalid"}
    assert len([e for e in trading.read_board(b.chain)[0] if e.state == "active"]) == 1
    with pytest.raises(ProtocolError):  # terms by use of the other market
        Tariff.agreed(a.buyer.info(a.url), b.by_use.escrow)


def test_fees(two):
    a, b = two
    fee = PRICE // 100
    finished(a)
    books_a, books_b = FeeIndex(a.chain).view(), FeeIndex(b.chain).view()
    assert books_a["books_agree"] and books_b["books_agree"]
    assert a.chain.balance(a.deployment.maintenance) == fee and b.chain.balance(b.deployment.maintenance) == 0
    assert not b.chain.logs(b.chain.height(), b.chain.escrow.events.FeePaid)
    finished(b, "other question")
    finished(b, "and another")
    assert a.chain.balance(a.deployment.maintenance) == fee and b.chain.balance(b.deployment.maintenance) == 2 * fee
    totals = [json.dumps(FeeIndex(m.chain).view(), default=str) for m in (a, b)]
    assert b.deployment.maintenance not in totals[0] and a.deployment.maintenance not in totals[1]
    # Same token, different maintenance address: a sale without a fee belongs to neither.
    assert FeeIndex(a.chain).view()["books_agree"] and FeeIndex(b.chain).view()["books_agree"]


def test_records_of_both_markets_in_one_folder(two):
    """Allowed for a buyer. Each market sees the money of its own orders, and names the others as not its own."""
    a, b = two
    mine, other = finished(a), finished(b, "other question")
    for m, own, foreign in ((a, mine, other), (b, other, mine)):
        said = upgrade.account(m.buyer.home, m.chain)
        assert said["orders"][own.order_id]["state"] == "Settled" and said["orders"][foreign.order_id]["state"] == "other market"
        assert said["sums"]["maintenance_fee"] == PRICE // 100


def test_a_seller_folder_belongs_to_one_market(two, tmp_path):
    a, b = two
    a.buyer.request_offer(a.url, PRICE)
    a.served.stop()
    a.service.streams.wait(5)
    a.service.store.close()
    with pytest.raises(ChainError, match="another market"):
        ProviderService(a.service.config, b.seller_chain, Writer("x"), Store(tmp_path / "orders-a" / "orders.sqlite"))
    a.service.store = Store(tmp_path / "orders-a" / "orders.sqlite")  # for the end of the test


def test_appeals_know_only_their_own_market(two):
    a, b = two
    done = a.buyer.fund(a.url, a.buyer.request_offer(a.url, PRICE), "hello", 32)
    a.buyer.collect(done, wait=5)
    a.chain.close("reject", done.order_id)
    board = b.seller_chain.w3.eth.contract(b.deployment.disputes, abi=devchain.load_artifact("PeerComputeDisputes")["abi"])
    with pytest.raises(Exception):  # noqa: B017 - whatever the contract calls it
        board.functions.appeal(done.order_id, a.chain.deployment.escrow, salted_digest("0x" + "11" * 32, "x")).call(
            {"from": a.seller})


# -- no question is paid for in both ------------------------------------------------------------------
def in_turn(m, work):
    """The buyer's program for one market at a time, as after a start with another deployment file."""
    desk = Requests(m.chain, m.buyer.home, client=httpx.Client(trust_env=False))
    try:
        return work(desk)
    finally:
        desk.close()


@pytest.mark.parametrize("wish", [Wish("hello", max_spend=PRICE, max_chars=50), Wish("hello", max_spend=PRICE, max_tokens=32, billing="fixed")],
                         ids=["by use", "fixed price"])
def test_a_repeated_request_is_not_paid_again_in_the_other_market(two, wish):
    a, b = two

    def ask(desk):
        job = desk.begin("the same key", wish)
        assert job.done.wait(20) and not job.trouble, job.trouble
        return job.order

    order = in_turn(a, ask)
    paid = a.chain.balance(a.buyer.address)
    assert paid < START
    with pytest.raises((OtherMarket, failover.Blocked)):
        in_turn(b, ask)
    # What it may have cost still counts against the budget there, because that market cannot tell.
    assert int(in_turn(b, lambda desk: desk.used())["held"]) >= START - paid
    assert a.chain.balance(a.buyer.address) == paid and b.service.store.open_count() == 0
    assert in_turn(a, ask) == order and a.chain.balance(a.buyer.address) == paid


def buy(m, prompt, instead_of=None):
    offer = m.buyer.request_offer(m.url, PRICE)
    return m.buyer.fund(m.url, offer, prompt, 32, instead_of=instead_of,
                        guard=lambda new: failover.guard(m.chain, m.buyer.home, prompt, m.seller, new, instead_of))


def test_an_open_question_is_not_paid_for_in_the_other_market(two):
    a, b = two
    first = buy(a, "hello")
    paid = a.chain.balance(a.buyer.address)
    for instead_of in (None, first.order_id):
        with pytest.raises(failover.Blocked) as said:
            buy(b, " hello ", instead_of)
        assert said.value.order == first.order_id and said.value.code == ("no_record" if instead_of else "other_market")
    assert a.chain.balance(a.buyer.address) == paid and len(list((a.buyer.home / "orders").glob("0x*.json"))) == 1
    second = buy(b, "something else")  # another question is nobody's second payment
    a.buyer.collect(first, wait=5)
    with pytest.raises(failover.Blocked, match="other market"):
        buy(b, "hello")  # delivered, but not decided
    a.chain.close("confirm", first.order_id)
    third = buy(b, "hello")  # over: asking again is a new wish
    assert {b.chain.order(p.order_id).state for p in (second, third)} == {"Funded"}


def test_a_payment_with_an_unknown_end_in_one_market_blocks_the_same_question_in_the_other(two, monkeypatch):
    a, b = two
    monkeypatch.setattr(type(a.chain), "fund_offer", lambda *_: (_ for _ in ()).throw(ConnectionError("lost")))
    with pytest.raises(ConnectionError):
        buy(a, "hello")
    monkeypatch.undo()
    with pytest.raises(failover.Blocked, match="other market"):
        buy(b, "hello")
    b.chain.w3.provider.make_request("evm_increaseTime", [4000])
    b.chain.w3.provider.make_request("evm_mine", [])
    assert not failover.elsewhere_open(b.chain, failover.record(a.buyer.home, a.buyer.list_ids()[0]), b.chain.block_time())


def test_orders_of_a_chain_that_is_gone_block_nothing(two, monkeypatch):
    a, b = two
    buy(a, "hello")
    found = b.chain.w3.eth.get_code
    monkeypatch.setattr(b.chain.w3.eth, "get_code", lambda at: b"" if at == a.chain.deployment.escrow else found(at))
    assert buy(b, "hello").fund_tx
