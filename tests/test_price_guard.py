"""Prices that a few traders cannot move, limits that both sides keep, and an agreed price that never changes."""

import random
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import PRICE, START
from pydantic import ValidationError
from test_hall import Page
from test_market import fair  # noqa: F401
from test_pricing import ANCHOR, FOLLOW, H, exchange, rule, sale  # noqa: F401

from peercompute import market as trading
from peercompute import negotiation
from peercompute.buyer import ProviderRefused
from peercompute.config import PricingConfig, ProviderConfig
from peercompute.pricing import GUARDED, HOUR, GuardedRule, PriceRule, Sample, replay
from peercompute.protocol import PricedOffer, ProtocolError, sign

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
SELLERS, BUYERS = "ABCDE", "klmnopqrst"


def guarded(**changes):
    return GuardedRule(**{"rule": 2, "mode": "market", "floor": 50, "cap": 1000, **changes})


def crowd(amount=100, last=H - 1, sellers=SELLERS, buyers=BUYERS, hours=3):
    """Everybody with everybody once, over so many hours up to the last one."""
    pairs = [(s, b) for s in sellers for b in buyers]
    return [sale(s, b, amount, last - n % hours) for n, (s, b) in enumerate(pairs)]


def at(sales, period=H):
    return replay(sales, [], "me", "s", period).guarded


# -- the rule ---------------------------------------------------------------------------------------
def test_rule_1_is_what_it_was():
    """Its digest is in listings and signed quotes that exist."""
    first = rule()
    assert first.digest() == "0xf278d312822e363e4a5ed9d8f2ab9033e177fcf264b57da5de9a85c273ded6eb"
    assert "fallback" not in first.model_dump() and guarded(up_bps=2000, down_bps=1000).digest() != first.digest()
    thin = replay([sale(s, b) for s in "ABC" for b in "uvwxy"], [], "me", "s", H)
    assert (thin.base(first), thin.source(first)) == (100, "market"), "enough for rule 1"
    assert (thin.base(guarded()), thin.reason(guarded())) == (None, "too few independent orders")


@pytest.mark.parametrize("wrong", [
    {"fallback": 49}, {"fallback": 1001}, {"mode": "anchor", "anchor": 100}, {"anchor": 100}, {"rule": 1}, {"rule": 3}])
def test_impossible_guarded_rules(wrong):
    with pytest.raises(ValidationError):
        guarded(**wrong)


def test_settings_choose_the_rule():
    base = {"mode": "market", "floor": 90, "cap": 110}
    assert type(PricingConfig(**base).rule()) is PriceRule
    assert PricingConfig(**base, guarded=True, fallback=100).rule() == GuardedRule(rule=2, **base, fallback=100)
    for wrong in ({"fallback": 100}, {"guarded": True, "fallback": 120}, {"guarded": True, "mode": "anchor", "anchor": 100}):
        with pytest.raises(ValidationError):
            PricingConfig(**{**base, **wrong})


# -- the market -------------------------------------------------------------------------------------
def test_enough_independent_orders_make_a_price():
    found = at(crowd())
    assert (found.index, found.status, found.seen) == (100, "ok", 100)
    assert found.sample == Sample(5, 10, 50, found.sample.newest) and found.sample.newest < H * HOUR


@pytest.mark.parametrize("sales, why", [
    ([], "no orders"),
    (crowd(sellers="ABCD"), "too few independent orders"),
    (crowd(buyers=BUYERS[:9]), "too few independent orders"),
    ([sale(s, b, hour=H - 1 - n % 3) for n, (s, b) in enumerate((s, b) for i, s in enumerate(SELLERS)
                                                                 for b in (BUYERS * 2)[3 * i:3 * i + 3])], "too few independent orders"),
    (crowd(hours=1), "all within a short time"), (crowd(hours=2), "all within a short time"),
    (crowd(last=H - 5), "out of date")])
def test_a_thin_sudden_or_old_market_makes_none(sales, why):
    found = replay(sales, [], "me", "s", H)
    assert (found.guarded.index, found.reason(guarded())) == (None, why)
    assert found.price(guarded()) is None and found.source(guarded()) is None, "nothing is guessed"
    own = guarded(fallback=80, up_bps=5000, down_bps=5000)
    assert (found.price(own), found.source(own), found.push(own)) == (80, "fallback", 0), "the seller's own number, and named so"


def test_no_more_than_a_quarter_within_a_day():
    """Whatever others pay, and however long they go on. Checked for every pair of hours less than a day apart."""
    for seed in range(4):
        chance, sales = random.Random(seed), []
        for hour in range(H, H + 60):
            level = chance.choice((30, 100, 400, 5000))
            sales += [replace(s, order=s.order + str(hour)) for s in crowd(level, hour, hours=1) if chance.random() < 0.6]
        found = [at(sales, h).index for h in range(H + 3, H + 60)]
        assert len(set(found)) > 5
        for n, first in enumerate(found):  # None: so different at once that too few of them are left
            for later in [i for i in found[n + 1:n + 25] if i and first]:
                assert first - max(1, first // 4) <= later <= first + max(1, first // 4), (seed, first, later)


def test_a_pause_does_not_lift_the_limit():
    sales = [*crowd(100, H), *crowd(900, H + 100)]
    found = replay(sales, [], "me", "s", H + 101)
    assert (found.guarded.index, found.guarded.seen) == (112, 900), "the reader sees that the price is still on its way"


def test_tricks_are_bounded_as_the_document_says():
    from price_guard import CASES, run

    worst = {}
    for name in CASES:
        points = [run(name, seed)["points"] for seed in range(2)]
        worst[name] = {p["after_h"]: max((abs(q[n]["rule2"] / 250_000 - 1) for q in points if q[n]["rule2"]), default=None)
                       for n, p in enumerate(points[0])}
        if name in ("honest", "outlier", "one_pair", "circle", "few"):
            assert max(v for v in worst[name].values()) < 0.06, name
    assert all(worst[n][24] < 0.32 for n in ("burst", "many_up", "many_down")), worst
    assert worst["new_burst"] == dict.fromkeys((1, 6, 24, 72)), "one hour of made-up orders makes no market"
    assert worst["many_up"][72] > 0.5, "whoever goes on for days does move it: the document must say so"
    assert run("many_up", 0)["points"][2]["rule1"] > 1.8 * 250_000, "what rule 1 allowed within a day"


# -- on the chain -----------------------------------------------------------------------------------
GUARD = {**FOLLOW, "guarded": True, "fallback": 220_000}


def busy(x, amount=PRICE):
    """Twenty pairs of five sellers and ten buyers, over three hours."""
    for n in range(20):
        x.trade(f"s{n % 5}", f"b{(2 * (n % 5) + n // 5) % 10}", amount)
        if n in (6, 13):
            x.next_hour()


def test_fallback_until_there_is_a_market(exchange):  # noqa: F811
    x = exchange
    carol, erin = x.moving("carol", 9041, GUARD), x.moving("erin", 9043, {**GUARD, "fallback": None})
    entry, priced = x.entry(carol), x.ask(carol)
    assert priced.offer.quote.amount == entry.price == 220_000 and priced.tag.demand == 0
    seen = trading.price_view(entry)
    assert (seen["source"], seen["status"], seen["rule"], seen["seen"]) == ("fallback", "no orders", 2, None)
    assert x.entry(erin).price is None and x.router.apps[9043].get("/v0/info").json()["accepting"] is False
    with pytest.raises(ProviderRefused, match="no_price"):
        x.ask(erin)
    # A seller who says that the market made this price is not believed.
    service, escrow = carol.service, carol.chain.deployment.escrow
    tag = service.quote_priced(x.address).tag.model_copy(update={"base": 230_000, "listAmount": 230_000})
    with pytest.raises(ProtocolError, match="not what the rule gives"):
        negotiation.check_priced(x.buyer, entry, PricedOffer(offer=priced.offer.model_copy(), tag=tag.model_copy(update={
            "orderId": priced.tag.orderId, "amount": 220_000}), signature=sign(tag.model_copy(update={
                "orderId": priced.tag.orderId, "amount": 220_000}), escrow, carol.chain.account)), 300_000, x.tape())
    page = Page(x)
    said = page.post("pick", {"model": "", "budget": None, "max_seconds": None, "allow_unmeasured": True, "instead_of": None, "fresh": True})
    [row], [out] = said["rows"], said["excluded"]
    assert row["pricing"]["source"] == "fallback" and row["pricing"]["fallback"] == "220000"
    assert out["price_status"] == "no orders" and out["node"].startswith(erin.address)
    page.hall.close()

    busy(x)
    x.next_hour()
    for who in (carol, erin):
        entry, priced, said = x.entry(who), x.ask(who), who.service.preview()
        seen = trading.price_view(entry)
        assert priced.tag.base == seen["base"] == PRICE and (seen["source"], seen["sample"]["orders"]) == ("market", 20)
        assert (said["price"], said["source"], said["status"]) == (str(entry.price), "market", "ok")
    x.next_hour(4)
    assert trading.price_view(x.entry(carol))["status"] == "out of date" and x.entry(carol).price == 220_000
    assert x.entry(erin).price is None, "an old market is no reason for a price"


def test_earlier_programs_leave_a_guarded_listing_out(exchange):  # noqa: F811
    carol = exchange.moving("carol", 9041, GUARD)
    said = exchange.entry(carol).listing.model_dump(exclude_none=True)["pricing"]
    assert said["rule"] == 2 and said["fallback"] == 220_000
    with pytest.raises(ValidationError):
        PriceRule.model_validate(said)  # all that they know
    assert trading.Listing.model_validate_json(exchange.entry(carol).listing.to_bytes()) == exchange.entry(carol).listing


def test_no_agreement_outside_of_either_limit(exchange):  # noqa: F811
    """Seeded: many limits of buyers against many of the seller."""
    x, chance, agreed, not_agreed = exchange, random.Random(25), 0, 0
    dora = x.moving("dora", 9042, {**ANCHOR, "up_bps": 0, "down_bps": 0}, {"max_open_orders": 1000})
    entry, tape, service = x.entry(dora), x.tape(), dora.service
    for _ in range(30):
        bps, most = chance.randrange(0, 2500), chance.randrange(170_000, 280_000)
        service.config = service.config.model_copy(update={"pricing": service.config.pricing.model_copy(update={"negotiate_bps": bps})})
        least = max(200_000, PRICE - PRICE * bps // 10_000)
        priced, steps = negotiation.negotiate(x.buyer, entry, most, tape, start=chance.choice((None, 150_000, 10**9)))
        assert max(s["you"] for s in steps) <= min(most, PRICE) and min(s["seller"] for s in steps if not s["agreed"] or s["seller"]) >= least
        assert (priced is not None) == (most >= least), (bps, most, steps)
        if priced:
            assert least <= priced.offer.quote.amount <= min(most, PRICE)
        agreed, not_agreed = agreed + bool(priced), not_agreed + (not priced)
    assert agreed > 5 and not_agreed > 5 and x.chain.w3.eth.get_transaction_count(x.address) == 0


def test_an_agreed_price_survives_everything(exchange):  # noqa: F811
    """The market moves, the seller asks for more, the chain loses the payment and it is sent once more."""
    x = exchange
    dora = x.moving("dora", 9042, ANCHOR, {"quote_ttl": 3600})
    entry = x.entry(dora)
    priced, _ = negotiation.negotiate(x.buyer, entry, 300_000, x.tape(), start=PRICE * 9 // 10)
    price, order = priced.offer.quote.amount, priced.tag.orderId
    assert price < PRICE
    ask = lambda method, *values: x.chain.w3.provider.make_request(method, list(values))["result"]  # noqa: E731
    before = ask("evm_snapshot")
    assert x.buyer.fund(entry.listing.url, priced.offer, "hello", 32).order_id == order and x.chain.balance(x.address) == START - price
    assert ask("evm_revert", before)
    assert x.chain.order(order).state == "None" and x.chain.balance(x.address) == START
    x.buyer.fund(entry.listing.url, priced.offer, "hello", 32)
    assert x.chain.balance(x.address) == START, "a payment on record is never made once more by itself"
    (x.home / "orders" / f"{order}.json").unlink()  # as after going back to a copy from before the payment
    dearer = ProviderConfig.model_validate({**dora.config.model_dump(), "pricing": {**ANCHOR, "anchor": 290_000}})
    dora.service.adopt(dearer)
    dora.publish(dearer)
    assert x.entry(dora).price == 290_000
    purchase = x.buyer.fund(entry.listing.url, priced.offer, "hello", 32)
    assert purchase.order_id == order and x.buyer.collect(purchase, wait=10).ok
    x.buyer.fund(entry.listing.url, priced.offer, "hello", 32)
    x.buyer.close("confirm", order)
    assert x.chain.order(order).amount == price == START - x.chain.balance(x.address), "once, and what was agreed"
    assert x.chain.balance(dora.address) == price - price // 100
    with pytest.raises(trading.BuyerError, match="differs from listing"):
        trading.recheck(x.buyer, entry, priced.offer, priced)  # what the hall and `market buy` ask before the payment


def test_the_hall_bids_for_less(exchange):  # noqa: F811
    x = exchange
    dora = x.moving("dora", 9042, {**ANCHOR, "floor": 240_000, "up_bps": 0, "down_bps": 0})
    page, wanted = Page(x), {"listing": f"{dora.address}/chat", "revision": 1, "haggle": True}
    said = page.post("quotes", {**wanted, "budget": "239999"}, 409)
    assert said["error"] == "no_agreement" and dora.service.store.open_count() == 0
    draft = page.post("quotes", {**wanted, "budget": str(PRICE)})
    assert 240_000 <= int(draft["price"]) < int(draft["list_price"]) == PRICE and x.chain.balance(x.address) == START
    page.post(f"quotes/{draft['id']}/reserve")
    order = page.post(f"quotes/{draft['id']}/pay", page.wanted(amount=draft["price"]))["order"]
    page.wait(order)
    page.act(order, "confirm", amount=draft["price"])
    assert START - x.chain.balance(x.address) == int(draft["price"])
    page.hall.close()


def test_limits_are_the_ones_of_the_document():
    text = (Path(__file__).parent.parent / "docs" / "price-guard.zh-CN.md").read_text(encoding="utf-8")
    assert (f"{GUARDED.sellers} 个卖家、{GUARDED.buyers} 个买家、{GUARDED.pairs} 对" in text and f"{GUARDED.fresh} 小时" in text
            and f"1/{GUARDED.day}" in text and f"{GUARDED.hours} 个不同的小时" in text)
