"""Prices that follow finished orders: the arithmetic, tricks against it, and both sides reading a real test chain."""

import json
import random
from dataclasses import replace

import pytest
from conftest import CONFIG, PRICE, START
from eth_account import Account
from pydantic import ValidationError
from test_integration import check_page
from test_market import fair  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, comparison, devchain, negotiation
from peercompute import market as trading
from peercompute.buyer import BuyerError, ProviderRefused
from peercompute.chain import Chain, ChainError
from peercompute.config import PricingConfig, ProviderConfig
from peercompute.pricing import FULL, HOUR, PriceRule, Sale, Supply, price, reference, replay, utilisation
from peercompute.protocol import PricedOffer, ProtocolError, Quote, digest, new_salt, sign
from peercompute.tape import Tape, View

H = 1000  # some hour


def rule(**changes):
    return PriceRule(**{"mode": "market", "up_bps": 2000, "down_bps": 1000, "floor": 50, "cap": 1000, **changes})


def sale(seller, buyer, amount=100, hour=H - 1, took=600, n=0, service="s"):
    at = hour * HOUR + 100
    return Sale(f"{seller}{buyer}{hour}{n}{service}", buyer, seller, service, amount, at, at + took, at + took + 1)


def crowd(amount=100, hour=H - 1, took=600, sellers="ABC", buyers="uvwxy"):
    return [sale(s, b, amount, hour, took) for s in sellers for b in buyers]


def supply(sellers="ABC", slots=1):
    return [Supply(s, "", "s", slots, 0, 10**12) for s in sellers]


def at(sales, period=H, seller="me", offers=None):
    return replay(sales, supply() if offers is None else offers, seller, "s", period)


# -- the band ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("demand, expected", [(0, 100), (FULL, 120), (FULL // 2, 110), (-FULL, 90), (-1, 100), (-FULL // 2, 95)])
def test_up_and_down_are_separate(demand, expected):
    assert price(rule(), 100, demand) == expected


def test_floor_and_cap_are_absolute():
    assert price(rule(floor=95), 100, -FULL) == 95 and price(rule(cap=105), 100, FULL) == 105
    assert price(rule(), 10, 0) == 50 and price(rule(), 10**9, 0) == 1000
    assert price(rule(), None, 0) is None
    huge = 2**255
    assert price(rule(cap=2**256 - 1), huge, 1) == huge + huge * 2000 // 10**8, "whole numbers, no rounding by floats"


@pytest.mark.parametrize("wrong", [
    {"floor": 1001}, {"up_bps": 1.5}, {"up_bps": -1}, {"down_bps": FULL + 1}, {"anchor": 100}, {"mode": "anchor"},
    {"mode": "anchor", "anchor": 49}, {"mode": "anchor", "anchor": 1001}, {"floor": 0}, {"up_bps": True}, {"rule": 2}])
def test_impossible_rules(wrong):
    with pytest.raises(ValidationError):
        rule(**wrong)


def test_configuration_names_exactly_one_kind_of_price():
    offer = {k: v for k, v in CONFIG["offer"].items() if k != "price"}
    moving = {"mode": "anchor", "anchor": 100, "floor": 90, "cap": 110}
    assert ProviderConfig.model_validate({**CONFIG, "offer": offer, "pricing": moving}).pricing.rule().anchor == 100
    for wrong in ({**CONFIG, "pricing": moving}, {**CONFIG, "offer": offer}):
        with pytest.raises(ValidationError, match="not both"):
            ProviderConfig.model_validate(wrong)
    with pytest.raises(ValidationError):
        PricingConfig(**moving, negotiate_bps=0.5)


# -- the market -------------------------------------------------------------------------------------
def test_price_is_a_median_and_order_and_repetition_do_not_matter():
    sales = [sale(s, b, amount) for s, amount in zip("ABC", (90, 100, 130), strict=True) for b in "uvwxy"]
    expected = at(sales)
    assert expected.index == 100 and expected.status == "ok"
    mixed = sales * 3
    random.Random(1).shuffle(mixed)
    assert at(mixed) == expected


@pytest.mark.parametrize("sales, why", [
    ([], "no orders"),
    (crowd(sellers="AB"), "too few independent orders"),
    (crowd(buyers="uvw"), "too few independent orders"),
    (crowd(buyers="uvwxy", hour=H - 8), "out of date"),
    (crowd(hour=H - 30), "no orders"),
    (crowd(hour=H), "no orders"),  # after the hour began: not final yet for this price
])
def test_sparse_or_old_orders_give_no_price(sales, why):
    found = at(sales)
    assert (found.index, found.status) == (None, why) and found.price(rule()) is None
    own = found.price(rule(mode="anchor", anchor=100))
    assert own == 100, "an own anchor stays what it is, without any adjustment"


def test_one_pair_counts_once_however_often_it_trades():
    honest = crowd()
    pumped = honest + [sale("A", "u", 200, n=n) for n in range(1, 500)]
    assert at(pumped).index == at(honest).index == 100


def test_outliers_and_mutual_trades_do_not_count():
    honest = crowd()
    assert at([*honest, *(sale(s, "z", 10**9) for s in "ABC")]).index == 100
    ring = [sale("P", "Q", 190), sale("Q", "P", 190), sale("P", "R", 190), sale("R", "P", 190), sale("Q", "R", 190),
            sale("R", "Q", 190)]
    assert at(honest + ring) == at(honest)
    assert reference(ring, ring)[0] is None
    elsewhere = sale("u", "A", service="other")  # u and A trade both ways, though for another service
    _, _, used = reference(honest, [*honest, elsewhere])
    assert ("u", "A") not in {(s.buyer, s.seller) for s in used}


def test_nobody_follows_own_orders():
    honest = [sale(s, b, amount) for s, amount in zip("ABC", (90, 100, 130), strict=True) for b in "uvwxy"]
    for amount in (80, 180):
        mine = [sale("me", b, amount) for b in "uvwxyz"]
        assert at(honest + mine).index == at(honest).index == 100
    low = [sale("me", b, 80) for b in "uvwxyz"]
    assert at(honest + low, seller="somebody").index < 100, "for others these orders do count"


def test_other_services_do_not_mix():
    assert at([*crowd(), *(replace(s, service="big", order=s.order + "b", amount=900) for s in crowd())]).index == 100


def test_price_moves_by_an_eighth_each_hour_at_most():
    """A sudden majority of dear orders. A gap without a price does not lift the limit either."""
    sales = [*crowd(80, H), *crowd(159, H + 1, buyers="klmnopqr", sellers="ABCDEFG")]
    found = [at(sales, h).index for h in range(H + 1, H + 8)]
    assert found[0] == 80 and found[-1] == 159
    assert all(b - a == min(159 - a, a // 8) for a, b in zip(found, found[1:], strict=False)), found
    later = [*crowd(80, H), *crowd(800, H + 100)]
    assert at(later, H + 101).index == 90


def test_demand_follows_the_busy_part_of_the_capacity():
    busy = [s for h in range(H, H + 12) for s in crowd(hour=h, took=700)]
    idle = [s for h in range(H, H + 12) for s in crowd(hour=h, took=1)]
    assert [at(busy, H + n).demand for n in (1, 2, 8, 12)] == [n * (at(busy, H + 1).demand) for n in (1, 2, 8)] + [FULL]
    assert 0 < at(busy, H + 1).demand <= FULL // 8
    assert at(idle, H + 12).demand == -FULL
    assert at(busy, H + 12).price(rule()) == 120 and at(idle, H + 12).price(rule()) == 90
    assert at(busy + crowd(hour=H + 60, took=1), H + 61).demand < 0, "a gap forgets the demand"


def test_demand_cannot_be_moved_by_one_party():
    quiet, u = crowd(took=1), (H - 1) * HOUR
    one = [*quiet, *(sale("A", "u", took=3400, n=n) for n in range(1, 20)), sale("B", "u", took=3400, n=1)]
    assert utilisation(one, supply(), u) <= 2600, "one buyer: a quarter at most"
    full = crowd(took=3000)
    assert utilisation(full, [*supply(), Supply("Z", "", "s", 64, 0, 10**12)], u) == utilisation(full, supply(), u)
    lots = [*supply("BC"), *(Supply("A", f"node-{n}", "s", 64, 0, 10**12) for n in range(9))]
    assert utilisation(full, lots, u) >= utilisation(full, supply(), u) * 3 // 4, "listing much capacity hardly helps"
    twice = [*supply(), *supply()]
    assert utilisation(quiet, twice, u) == utilisation(quiet, supply(), u), "another name is no more capacity"
    assert utilisation(full, [], u) is None


def test_own_demand_moves_an_anchor():
    anchored = rule(mode="anchor", anchor=200)
    mine = [sale("me", b, 200, h, took=900) for h in range(H, H + 9) for b in "uvwx"]
    offers = supply(["me"])
    assert at(mine[:4], H + 1, offers=offers).price(anchored) == 200, "too few orders say nothing"
    assert at(mine, H + 9, offers=offers).price(anchored) > 200
    assert at([replace(s, delivered=s.funded + 1) for s in mine], H + 9, offers=offers).price(anchored) < 200


# -- on the chain -----------------------------------------------------------------------------------
SELLERS, BUYERS = 3, 5
ANCHOR = {"mode": "anchor", "anchor": PRICE, "up_bps": 2000, "down_bps": 1000, "floor": 200_000, "cap": 300_000,
          "negotiate_bps": 1000}
FOLLOW = {"mode": "market", "up_bps": 2000, "down_bps": 1000, "floor": 150_000, "cap": 300_000, "negotiate_bps": 1000}


@pytest.fixture
def exchange(fair):  # noqa: F811
    """Others trade with one another directly on the chain; Carol's price follows them, Dora has an anchor."""
    x = fair
    x.traders = {}

    def trader(name):
        if name not in x.traders:
            account = Account.create()
            devchain.faucet(x.rpc, x.deployment, account.address, 100 * START)
            x.traders[name] = Chain(x.rpc, x.deployment, account).market()
        return x.traders[name]

    def trade(seller, buyer, amount=PRICE, ending="confirm"):
        s, b = trader(seller), trader(buyer)
        terms = ProviderConfig.model_validate(CONFIG).terms
        quote = Quote(buyer=b.account.address, seller=s.account.address, token=x.deployment.token, amount=amount,
                      termsHash=terms.hash(), expiresAt=b.now() + 600, deliveryWindow=60, reviewWindow=60, nonce=new_salt())
        order = digest(quote, b.deployment.escrow)
        if b.allowance() < amount:
            b.approve(50 * START)
        b.fund(quote, sign(quote, b.deployment.escrow, s.account))
        s.deliver(order, "0x" + "11" * 32)
        b.close(ending, order)

    def everybody(amount=PRICE):
        for s in range(SELLERS):
            for b in range(BUYERS):
                trade(f"s{s}", f"b{b}", amount)

    def next_hour(hours=1):
        now = x.chain.block_time()
        x.advance((now // HOUR + hours) * HOUR + 1 - now)

    def seller(name, port, pricing, offer=None):
        from types import SimpleNamespace

        from conftest import CountingBackend
        from fastapi.testclient import TestClient

        from peercompute.local import load_or_create_key
        from peercompute.provider import ProviderService, public_app
        from peercompute.store import Store

        key = load_or_create_key(x.tmp / name)
        devchain.faucet(x.rpc, x.deployment, key.address, 0)
        config = ProviderConfig.model_validate({
            **CONFIG, "offer": {**{k: v for k, v in CONFIG["offer"].items() if k != "price"}, **(offer or {})},
            "pricing": pricing, "server": {"public_port": port, "requests_per_minute": 10000}})
        made = SimpleNamespace(address=key.address, chain=Chain(x.rpc, x.deployment, key).market(), config=config, port=port)

        def start(config=config):
            made.service = ProviderService(config, made.chain, CountingBackend(), Store(x.tmp / name / "orders.sqlite"))
            x.router.apps[port] = TestClient(public_app(made.service), base_url="http://127.0.0.1")

        def publish(config=config, lifetime=5 * 86400):
            return trading.publish(made.chain, trading.listing_from(config, "chat", made.chain), lifetime)

        made.start, made.publish = start, publish
        start()
        publish()
        return made

    x.entry = lambda who: trading.find(x.board()[0], f"{who.address}/chat")
    x.tape = lambda: Tape(x.chain)
    x.trade, x.everybody, x.next_hour, x.moving = trade, everybody, next_hour, seller
    x.ask = lambda who, limit=300_000: negotiation.request_priced(x.buyer, x.entry(who), limit, x.tape())
    return x


def test_both_sides_compute_the_same_price_from_the_chain(exchange):
    x = exchange
    x.everybody()
    carol = x.moving("carol", 9041, FOLLOW)
    assert x.entry(carol).price is None and x.found(seller=carol.address) == [], "this hour is not over"
    with pytest.raises(ProviderRefused, match="no_price"):
        x.ask(carol)
    assert x.router.apps[9041].get("/v0/info").json()["accepting"] is False
    x.next_hour()
    entry, said = x.entry(carol), x.router.apps[9041].get("/v1/price").json()
    assert (entry.price, said["price"], said["status"]) == (PRICE, str(PRICE), "ok")
    assert (said["block"], said["block_hash"]) == (entry.basis.block, entry.basis.block_hash)
    assert carol.service.store.open_count() == 0, "looking takes no place"
    priced = x.ask(carol)
    assert priced.offer.quote.amount == priced.tag.amount == PRICE
    # What happens in this hour changes only the next one.
    x.trade("s0", "b0", 200_000)
    assert x.entry(carol).price == PRICE and x.entry(carol).basis == entry.basis
    x.next_hour(8)
    assert x.entry(carol).price is None and trading.price_view(x.entry(carol))["status"] == "out of date"


def test_rejected_orders_and_other_deadlines_do_not_count(exchange):
    x = exchange
    for s in range(SELLERS):
        for b in range(BUYERS):
            x.trade(f"s{s}", f"b{b}", 260_000, "reject")
    x.next_hour()
    assert x.tape().view(x.address, trading.service_of(ProviderConfig.model_validate(CONFIG).terms.hash(), 60, 60)
                         ).market.status == "no orders", "rejected orders are not sales"
    x.everybody()
    x.next_hour()
    view = x.tape().view(x.address, trading.service_of(
        ProviderConfig.model_validate(CONFIG).terms.hash(), 60, 60))
    assert view.market.index == PRICE
    assert x.tape().view(x.address, trading.service_of(ProviderConfig.model_validate(CONFIG).terms.hash(), 61, 60)
                         ).market.index is None, "another deadline is another service"
    with pytest.raises(ChainError, match="not known yet"):
        x.tape().view(x.address, "x", x.chain.now() // HOUR + 1)


def test_purchase_at_a_moving_price_and_the_fee(exchange):
    x = exchange
    dora = x.moving("dora", 9042, {**ANCHOR, "anchor": 240_000})
    entry, priced = x.entry(dora), x.ask(dora)
    before = x.chain.balance(x.chain.maintenance)
    assert entry.price == priced.offer.quote.amount == 240_000
    purchase = x.buyer.fund(entry.listing.url, priced.offer, "hello", 32, reserve=True,
                            before_payment=lambda: trading.recheck(x.buyer, entry, priced.offer, priced))
    assert x.buyer.collect(purchase, wait=5).ok
    x.buyer.close("confirm", purchase.order_id)
    assert (x.chain.balance(dora.address), x.chain.balance(x.chain.maintenance) - before) == (237_600, 2_400)


def test_seller_cannot_make_up_a_price(exchange, monkeypatch):
    x = exchange
    dora = x.moving("dora", 9042, ANCHOR)
    entry, service, escrow = x.entry(dora), dora.service, dora.chain.deployment.escrow

    def signed(amount=PRICE, quote=None, **changes):
        priced = service.quote_priced(x.address, amount, service.price()[1])
        tag = priced.tag.model_copy(update=changes)
        return PricedOffer(offer=quote or priced.offer, tag=tag, signature=sign(tag, escrow, dora.chain.account))

    for priced, why in (
        (signed(PRICE + 1), "neither"), (signed(PRICE - 1), "neither"),
        (signed(PRICE + 1, listAmount=PRICE + 1), "not what the rule gives"),
        (signed(PRICE + 1, listAmount=PRICE + 1, base=PRICE + 1), "not what the rule gives"),
        (signed(demand=5), "not what the rule gives"), (signed(rule="0x" + "22" * 32), "another rule"),
        (signed(blockHash="0x" + "22" * 32), "another chain"), (signed(period=1), "not the one of this hour"),
        (signed(orderId="0x" + "22" * 32), "another quote"), (signed(quote=signed().offer), "another quote"),
    ):
        with pytest.raises(ProtocolError, match=why):
            negotiation.check_priced(x.buyer, entry, priced, 300_000, x.tape())
    good = signed()
    forged = good.model_copy(update={"signature": sign(good.tag, escrow, x.alice.chain.account)})
    with pytest.raises(ProtocolError, match="not signed by"):
        negotiation.check_priced(x.buyer, entry, forged, 300_000, x.tape())
    with pytest.raises(ProtocolError, match="above the limit"):
        negotiation.check_priced(x.buyer, entry, good, PRICE - 1, x.tape())
    # Answering like an earlier version, without the ground for the price, does not get around any of this.
    with pytest.raises(ProtocolError, match="says nothing about how"):
        trading.check_against_listing(good.offer, entry)
    with pytest.raises(ProtocolError, match="says nothing about how"):
        trading.recheck(x.buyer, entry, good.offer)


def test_signed_price_stays_while_the_market_moves(exchange):
    x = exchange
    x.everybody()
    carol = x.moving("carol", 9041, FOLLOW, {"quote_ttl": 3600})
    x.next_hour()
    x.advance(1800)
    entry, old = x.entry(carol), x.ask(carol)
    x.everybody(200_000)
    x.everybody(200_000)
    x.next_hour()
    x.advance(130)
    assert x.entry(carol).price < PRICE == old.offer.quote.amount
    new = x.ask(carol)
    assert new.offer.quote.amount == x.entry(carol).price, "only new quotes have the new price"
    with pytest.raises(ProtocolError, match="not the one of this hour"):
        negotiation.check_priced(x.buyer, entry, old, 300_000, x.tape())
    x.buyer.fund(entry.listing.url, old.offer, "hello", 32, reserve=True,  # locked: agreed to before, still payable
                 before_payment=lambda: trading.recheck(x.buyer, entry, old.offer, old))
    changed = old.offer.model_copy(update={"quote": old.offer.quote.model_copy(update={"amount": 1})})
    with pytest.raises(ProtocolError, match="not signed by"):
        x.buyer.check_offer(changed, 300_000)


def test_earlier_versions_see_no_misleading_listing_but_get_ordinary_quotes(exchange):
    x = exchange
    dora = x.moving("dora", 9042, ANCHOR)
    x.alice.publish()
    data = json.loads(x.entry(dora).listing.to_bytes())
    assert data["version"] == 3 and data["price"] == ANCHOR["cap"], "whoever takes it for a price sees the upper bound"
    fixed = json.loads(x.entry(x.alice).listing.to_bytes())
    assert fixed["version"] == 1 and "pricing" not in fixed and trading.price_view(x.entry(x.alice)) == {"mode": "fixed"}
    raw = x.router.apps[9042].post(f"/v0/quotes/{x.address}").json()
    assert set(raw) == {"protocol", "chain_id", "escrow", "terms", "quote", "signature"}, "the format did not change"
    assert "pricing" not in x.router.apps[9001].get("/v0/info").json()
    with pytest.raises(ProtocolError, match="above the limit"):
        x.buyer.request_offer(x.entry(dora).listing.url, PRICE - 1)
    good = x.entry(dora).listing
    for changes in ({"price": 1}, {"version": 1}, {"pricing": None}):
        broken = good.model_copy(update=changes)
        trading.publish(dora.chain, broken, 3600)
        assert [e.state for e in x.board()[0] if e.seller == dora.address] == ["invalid"]


def test_moving_price_needs_the_market(exchange):
    from peercompute.provider import ProviderService
    from peercompute.store import Store

    config = ProviderConfig.model_validate({**CONFIG, "pricing": ANCHOR, "offer": {
        k: v for k, v in CONFIG["offer"].items() if k != "price"}})
    plain = Chain(exchange.rpc, exchange.deployment, Account.create())
    with pytest.raises(ChainError, match="--market"):
        ProviderService(config, plain, None, Store(exchange.tmp / "x.sqlite"))


def test_restart_gives_the_same_price_and_keeps_signed_quotes(exchange):
    x = exchange
    x.everybody()
    carol = x.moving("carol", 9041, FOLLOW)
    x.next_hour()
    entry, priced, said = x.entry(carol), x.ask(carol), carol.service.preview()
    carol.service.store.close()
    carol.start()
    assert carol.service.preview() == said
    purchase = x.buyer.fund(entry.listing.url, priced.offer, "hello", 32, reserve=True,
                            before_payment=lambda: trading.recheck(x.buyer, entry, priced.offer, priced))
    assert x.buyer.collect(purchase, wait=5).ok


def test_reads_again_if_the_chain_was_replaced(exchange):
    x = exchange
    x.next_hour()
    tape = x.tape()
    first = tape.view(x.address, "s")
    assert tape.view(x.address, "s") is first
    tape._last = (tape._last[0], "0x" + "22" * 32)
    assert tape.view(x.address, "s") is not first and isinstance(first, View)


# -- agreeing on a price ----------------------------------------------------------------------------
def test_agreement_is_a_lock_and_no_payment(exchange):
    x = exchange
    dora = x.moving("dora", 9042, ANCHOR)
    entry = x.entry(dora)
    priced, steps = negotiation.negotiate(x.buyer, entry, 300_000, x.tape(), start=210_000)
    assert [s["agreed"] for s in steps][-1] and priced.tag.listAmount == PRICE
    assert PRICE * 9 // 10 <= priced.offer.quote.amount < PRICE
    assert [s["you"] for s in steps] == sorted(s["you"] for s in steps) and all(
        s["you"] <= PRICE and s["seller"] <= PRICE for s in steps)
    assert x.chain.balance(x.address) == START and x.chain.order(priced.tag.orderId).state == "None"
    assert x.chain.w3.eth.get_transaction_count(x.address) == 0


def test_limits_of_both_sides_hold(exchange):
    x = exchange
    dora = x.moving("dora", 9042, {**ANCHOR, "floor": 240_000})
    entry = x.entry(dora)
    priced, steps = negotiation.negotiate(x.buyer, entry, 239_999, x.tape())
    assert priced is None and len(steps) == 4 and max(s["you"] for s in steps) <= 239_999
    assert min(s["seller"] for s in steps) == 240_000 and x.chain.w3.eth.get_transaction_count(x.address) == 0
    priced, _ = negotiation.negotiate(x.buyer, entry, 10**9, x.tape(), start=10**9)
    assert priced.offer.quote.amount == PRICE, "never more than the price of the hour, whatever is offered"
    x.alice.publish()
    with pytest.raises(BuyerError, match="does not negotiate"):
        negotiation.negotiate(x.buyer, x.entry(x.alice), PRICE, x.tape())


def test_talks_cannot_be_replayed_or_reordered(exchange, monkeypatch):
    x = exchange
    dora, sent = x.moving("dora", 9042, ANCHOR), []
    real = x.buyer._call
    monkeypatch.setattr(x.buyer, "_call", lambda method, url, body=None, **k: (sent.append(body), real(method, url, body, **k))[1])
    negotiation.negotiate(x.buyer, x.entry(dora), 300_000, x.tape(), start=200_000)
    http, bids = x.router.apps[9042], [b for b in sent if b]
    again = [http.post("/v1/bids", json=bids[-1]).json() for _ in range(2)]
    assert again[0] == again[1] and again[0]["answer"]["accepted"] == 1, "a lost answer can be fetched again"
    assert dora.service.store.open_count() == 1, "and makes no second quote"
    assert http.post("/v1/bids", json=bids[0]).json()["error"] == "agreed"
    dora.service.store.close()
    dora.start()
    assert x.router.apps[9042].post("/v1/bids", json=bids[-1]).json()["error"] == "out_of_step"
    changed = {**bids[0], "bid": {**bids[0]["bid"], "amount": 1}}
    assert x.router.apps[9042].post("/v1/bids", json=changed).json()["error"] == "bad_signature"


def test_expired_lock_needs_a_new_consent(exchange):
    x = exchange
    dora = x.moving("dora", 9042, ANCHOR)
    entry = x.entry(dora)
    priced, steps = negotiation.negotiate(x.buyer, entry, 300_000, x.tape(), start=PRICE)
    order = negotiation.keep_lock(x.home, entry, priced, steps)
    assert negotiation.locked(x.buyer, entry, order, PRICE, x.tape()) == priced
    with pytest.raises(ProtocolError, match="above the limit"):
        negotiation.locked(x.buyer, entry, order, priced.tag.amount - 1, x.tape())
    dora.publish()
    with pytest.raises(BuyerError, match="listing changed"):
        negotiation.locked(x.buyer, x.entry(dora), order, PRICE, x.tape())
    x.advance(65)
    with pytest.raises(ProtocolError, match="expired"):
        negotiation.locked(x.buyer, entry, order, PRICE, x.tape())
    with pytest.raises(BuyerError, match="no such"):
        negotiation.locked(x.buyer, entry, "0x" + "22" * 32, PRICE, x.tape())


# -- commands and page ------------------------------------------------------------------------------
def test_commands_and_page(exchange, monkeypatch):
    x = exchange
    x.everybody()
    dora, carol = x.moving("dora", 9042, ANCHOR), x.moving("carol", 9041, {**FOLLOW, "cap": 280_000})
    x.next_hour()
    x.deployment.save(x.tmp / "deployment.json")
    monkeypatch.setattr(cli.httpx, "Client", lambda **_: x.router)
    there = ["--rpc", x.rpc, "--deployment", str(x.tmp / "deployment.json")]
    home = ["--home", str(x.home)]

    def run(*parts, code=0):
        done = CliRunner().invoke(cli.app, list(map(str, parts)))
        assert done.exit_code == code, done.output
        return done

    listed = json.loads(run("market", "list", *there).stdout)
    assert {e["price"] for e in listed["listings"]} == {PRICE} and listed["without_a_price"] == []
    seen = json.loads(run("market", "preview", f"{carol.address}/chat", *there).stdout)
    assert seen["same"] is True and seen["computed_here"]["base"] == PRICE
    ref = f"{dora.address}/chat"
    talks = json.loads(run("market", "negotiate", ref, "--revision", 1, "--max-spend", PRICE, "--start", 230_000, *home, *there).stdout)
    assert talks["agreed"] and talks["paid"] is False and x.chain.balance(x.address) == START
    run("market", "negotiate", ref, "--revision", 1, "--max-spend", 1000, *home, *there, code=4)
    pay = [str(p) for p in talks["buy_with"].split()]
    asked = CliRunner().invoke(cli.app, [*pay, "--prompt", "hi", "--max-tokens", "8", *home, *there], input="n\n")
    assert asked.exit_code and x.chain.balance(x.address) == START, "saying no costs nothing"
    run(*pay, "--prompt", "hi", "--max-tokens", 8, "--yes", *home, *there)
    assert x.chain.balance(x.address) == START - talks["price"]
    run("market", "buy", f"{carol.address}/chat", "--revision", 1, "--max-spend", PRICE, "--prompt", "hi", "--max-tokens", 8,
        "--yes", *home, *there)
    too_little = CliRunner().invoke(cli.app, ["market", "buy", f"{carol.address}/chat", "--revision", "1", "--max-spend",
                                              str(PRICE - 1), "--prompt", "hi", "--yes", *home, *there])
    assert "above the limit" in str(too_little.exception)
    page = x.tmp / "page.html"
    page.write_text(comparison.render(comparison.compare(x.chain)), encoding="utf-8")
    assert '"mode":"market"' in page.read_text(encoding="utf-8")
    check_page(page)
    config = x.tmp / "p.toml"
    config.write_text('[offer]\n[terms]\nmodel="simulated"\nrevision="none"\nweights_sha256="none"\nquantization="none"\n'
                      'license="none"\nbackend="simulated"\nmax_prompt_chars=100\nmax_output_tokens=64\n[pricing]\n'
                      'mode="market"\nfloor=1\ncap=300000\n', encoding="utf-8")
    assert json.loads(run("provider", "price", config, "--home", x.tmp / "carol", *there).stdout)["now"] is None
