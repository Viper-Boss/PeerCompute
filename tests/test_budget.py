"""Buyer's budget: whatever the seller, the connection or the characters do, an order never costs more than was allowed."""

import json
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from conftest import START
from metered_world import METERED, STEP, Writer, make_world
from test_streaming import until

from peercompute import budget, devchain
from peercompute.api import plain
from peercompute.buyer import BuyerError, ProviderRefused
from peercompute.chain import ChainError
from peercompute.metered import TooLow
from peercompute.protocol import ProtocolError, charge, units

WORDS = "字" * 60
IN = "hello"  # 0.0005 mUSD; each character of the answer 0.0004, and a step has six
STAGED = {"metered": STEP, "staged": True}


def price(output):
    return 500 + 400 * output


@pytest.fixture
def world(rpc, tmp_path):
    made = []

    def new(**more):
        made.append(make_world(rpc, tmp_path, devchain.deploy(rpc), **{**STAGED, "backend": Writer(*WORDS), **more}))
        return made[-1]

    yield new
    for w in made:
        w.close()


def closed_books(w, *buyers):
    """Every coin is somewhere, and every order was paid once and ended at most once."""
    chain, balance = w.streams.chain, w.streams.chain.balance
    held = balance(w.streams.escrow)
    assert sum(balance(b.address) for b in buyers) + balance(w.seller) + w.fees() + held == START * len(buyers)
    paid = [e["args"]["orderId"] for e in chain.escrow.events.Funded.get_logs(from_block=0)]
    ended = [e["args"]["orderId"] for e in chain.escrow.events.Closed.get_logs(from_block=0)]
    assert len(set(paid)) == len(paid) and len(set(ended)) == len(ended) and set(ended) <= set(paid)


# -- arithmetic -------------------------------------------------------------------------------------
def test_reach_is_the_longest_that_can_be_paid():
    rng = random.Random(19)
    for _ in range(3000):
        quote = SimpleNamespace(inputPrice=rng.choice([0, 1, 999, 100_000]), outputPrice=rng.choice([0, 1, 7, 400_000]),
                                maxOutput=rng.randint(1, 300), step=rng.randint(1, 50))
        asked, limit = rng.randint(1, 50), rng.randint(0, 130_000)
        longest = budget.reach(quote, asked, limit)
        assert longest == max((n for n in range(quote.maxOutput + 1) if charge(quote, asked, n) <= limit), default=-1)
        signed = budget.may_confirm(quote, asked, limit)
        if signed >= 0:
            assert budget.worst(quote, asked, signed) <= limit or signed == quote.maxOutput and charge(quote, asked, signed) <= limit
    assert budget.may_confirm(quote, 1, None) == quote.maxOutput
    assert [plain(n) for n in (0, 1, 1700, 2_500_000)] == ["0", "0.000001", "0.0017", "2.5"]


# -- stopped in time --------------------------------------------------------------------------------
@pytest.mark.parametrize("limit, most", [(price(20), 20), (price(20) + 399, 20), (price(6), 6), (price(60), 60), (price(100), 60)])
def test_answer_ends_before_the_budget_does(world, limit, most):
    w = world()
    b = w.buyer()
    stream = b.run(w.buy(b, budget=limit))
    assert stream.problems == [] and stream.text == WORDS[:units(stream.text)]
    view = b.view(stream)
    assert int(view["cost"]) <= limit and units(stream.text) == most, "all that the budget allows, and not one more"
    assert view["finish"] == ("stopped" if most < 60 else "complete") and view["cap"] == str(price(100))
    b.chain.close("confirm", stream.order_id)
    assert START - b.chain.balance(b.address) == int(view["cost"]) <= limit
    closed_books(w, b)


def test_seller_who_does_not_stop_and_reports_all_it_can(world, monkeypatch):
    """The promise rests on the contract and the confirmations, not on the seller."""
    w = world()
    b = w.buyer()
    monkeypatch.setattr(type(w.streams), "stop", lambda self, sent: {"state": "running"})
    counted = units
    monkeypatch.setattr("peercompute.streaming.units", lambda text: counted(text) + 3 if counted(text) > 12 else counted(text))
    limit = price(20)
    stream = w.buy(b, budget=limit)
    try:
        b.run(stream, wait=12)
    except (ProviderRefused, ConnectionError):
        pass  # it may also give up and refund
    until(lambda: b.chain.order(stream.order_id).state != "Funded")
    order = b.chain.order(stream.order_id)
    assert order.state == "Refunded" or charge(stream.offer.quote, order.input_units, order.output_units) <= limit
    assert stream.signed <= 14 and stream.confirmed <= 14


def test_no_confirmation_beyond_the_budget_is_ever_signed(world, monkeypatch):
    w, signed = world(), []
    b = w.buyer(lose=["request", "answer", None, "answer", "request"])
    call = b._base._call
    monkeypatch.setattr(b._base, "_call", lambda method, url, body=None, **more: (
        signed.append(body["progress"]["outputUnits"]) if url.endswith("/confirm") else None, call(method, url, body, **more))[1])
    stream = b.run(w.buy(b, budget=price(25)))
    assert signed and max(signed) <= 19 and int(b.view(stream)["cost"]) <= price(25)


@pytest.mark.parametrize("words", [60, 22])  # stopped by the budget, and written to its end a moment before
def test_seller_need_not_wait_for_a_confirmation_that_will_not_come(world, words):
    w = world(metered={**STEP, "confirm_wait": 25}, backend=Writer(*WORDS[:words]))
    b = w.buyer()
    stream = b.run(w.buy(b, budget=price(25)), wait=15)
    assert stream.problems == [] and b.chain.order(stream.order_id).state == "Delivered"


def test_too_small_for_one_step_is_not_paid(world):
    w = world()
    for name, limit in (("a", price(6) - 1), ("b", 1)):
        b = w.buyer(name)
        with pytest.raises(BuyerError, match="budget is below the price"):
            w.buy(b, budget=limit)
        assert b.chain.balance(b.address) == START and b.ids() == []
    b = w.buyer("c")  # a short answer that fits as a whole needs no whole step
    assert int(b.view(b.run(w.buy(b, most=4, budget=price(4))))["cost"]) == price(4)


def test_earlier_rule_promises_nothing_and_is_not_paid(world):
    w = world(staged=False, metered=METERED)
    b = w.buyer()
    with pytest.raises(BuyerError, match="needs a seller with confirmed steps"):
        w.buy(b, budget=price(20))
    assert b.chain.balance(b.address) == START and b.ids() == []


# -- lowered on the way -----------------------------------------------------------------------------
def test_budget_lowered_while_reading(world):
    w = world()
    w.backend.gate_at = 12
    b = w.buyer()
    stream = w.buy(b)
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(b.run, stream)
        until(lambda: stream.confirmed >= 9)
        now = b.view(stream)["if_ended_now"]
        with pytest.raises(TooLow) as error:
            b.lower(stream, int(now["most"]) - 1)
        assert error.value.least == int(now["most"]) and stream.budget is None
        b.lower(stream, price(30))
        assert b.record(stream.order_id).budget == price(30), "kept for the next start"
        w.backend.go.set()
        reading.result(20)
    assert price(24) <= int(b.view(stream)["cost"]) <= price(30)


def test_budget_and_signed_count_survive_a_restart(world):
    w = world(metered={**STEP, "confirm_wait": 15}, inference_timeout=20, delivery_window=120)
    w.backend.gate_at = 14
    b = w.buyer(lose=[None, "answer", "answer", "answer", "answer"])
    stream = w.buy(b, budget=price(30))
    with pytest.raises((ConnectionError, ProviderRefused)):
        b.run(stream, wait=1.5)
    kept = w.buyer().record(stream.order_id)
    assert kept.budget == price(30) and kept.signed >= kept.confirmed and kept.signed == stream.signed
    w.backend.go.set()
    again = w.buyer()
    done = again.run(kept)
    assert done.problems == [] and int(again.view(done)["cost"]) <= price(30)


def test_record_of_an_order_without_a_budget_is_readable_for_the_earlier_version(world):
    w = world()
    b = w.buyer()
    stream = b.run(w.buy(b))
    said = json.loads(stream.to_json())
    assert not {"signed", "budget"} & set(said) and b.stream_type.from_json(json.dumps(said)).signed == 60
    for wrong in ({"budget": -1}, {"budget": True}, {"signed": "3"}, {"else": 1}):
        with pytest.raises((ValueError, KeyError)):
            b.stream_type.from_json(json.dumps({**said, **wrong}))


# -- what it shows ----------------------------------------------------------------------------------
def test_amounts_while_it_is_open(world):
    w = world()
    w.backend.gate_at = 9
    b = w.buyer()
    stream = w.buy(b, budget=price(40))
    before = b.view(stream)
    assert before["if_ended_now"] == {"most": str(price(6)), "back_at_least": str(price(100) - price(6)), "next": str(price(6))}
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(b.run, stream)
        until(lambda: stream.confirmed == 9)
        now = b.view(stream)
        assert now["confirmed"]["cost"] == str(price(9)) and now["if_ended_now"]["next"] == str(6 * 400)
        assert int(now["if_ended_now"]["most"]) + int(now["if_ended_now"]["back_at_least"]) == int(now["cap"]) == price(100)
        w.backend.go.set()
        reading.result(20)
    after = b.view(stream)
    assert after["if_ended_now"] is None and after["budget"] == str(price(40)) and after["fee"] == str(int(after["cost"]) // 100)


def test_gas_is_shown_apart_and_estimated_high_enough(world):
    w = world()
    b = w.buyer()
    before = b.chain.w3.eth.get_balance(b.address)
    eth = b.chain.w3.eth
    stream = b.run(w.buy(b))
    receipt = eth.get_transaction_receipt(stream.fund_tx)
    assert b.view(stream)["gas"] == str(receipt["gasUsed"] * receipt["effectiveGasPrice"])
    assert budget.GAS["fund"] * 0.4 < receipt["gasUsed"] < budget.GAS["fund"]
    [closing] = [eth.get_transaction_receipt(b.reject(stream))]
    assert closing["gasUsed"] < budget.GAS["decide"]
    after = b.view(stream)
    assert int(after["gas"]) > receipt["gasUsed"] * receipt["effectiveGasPrice"]
    spent = before - eth.get_balance(b.address)
    assert 0 <= spent - int(after["gas"]) <= budget.GAS["approve"] * receipt["effectiveGasPrice"] * 2, "all but the permission"
    assert int(after["cost"]) + int(after["back"]) == int(after["cap"]), "gas is no part of the price"
    [others] = [e["transactionHash"] for e in b.chain.escrow.events.Delivered.get_logs(from_block=0)]
    assert b.chain.gas_for(stream.order_id, others) == int(after["gas"]), "what the seller paid is not the buyer's"


def test_nothing_is_locked_without_gas_for_the_decision(world):
    w = world()
    b = w.buyer()
    offer = b.quote(w.url, w.seller, 5, 100, 10**7)
    eth = b.chain.w3.eth
    b.chain.w3.provider.make_request("anvil_setBalance", [b.address, hex(budget.GAS["fund"] * eth.gas_price)])
    with pytest.raises(ChainError, match="insufficient funds"):
        b.buy(w.url, offer, IN)
    assert b.chain.balance(b.address) == START and b.ids() == []


# -- characters -------------------------------------------------------------------------------------
ODD = ["e\u0301", "👨‍👩‍👧‍👦", "🇪🇸", "\u200b", "ﷺ", "\U0010ffff", "\r\n", "अनु", "a\u0308\u0323", "🙂🏽"]


def test_every_character_counts_once_however_it_looks(world):
    """Combined signs are several characters, on both sides and for the contract."""
    text = "".join(ODD) * 4
    w = world(backend=Writer(*(text[n:n + 5] for n in range(0, len(text), 5))))
    b = w.buyer(cuts=[2, 3, 1])
    prompt = "e\u0301👨‍👩‍👧"
    stream = b.run(b.buy(w.url, b.quote(w.url, w.seller, units(prompt), 100, 10**7), prompt, budget=1000 + 400 * 40))
    view = b.view(stream)
    assert units(prompt) == 7 and stream.text == text[:view["counted"]["output"]] and view["reported"] == view["counted"]
    assert view["counted"]["output"] <= 40 and int(view["cost"]) <= 1000 + 400 * 40


def test_half_characters_are_neither_paid_nor_accepted(world):
    w = world(backend=Writer("ab", "\ud83d", "\ude42"))
    b = w.buyer()
    with pytest.raises(ProviderRefused):
        b.run(w.buy(b))
    until(lambda: b.chain.balance(b.address) == START)
    before = b.ids()
    with pytest.raises((BuyerError, ProtocolError, ValueError)):
        w.buy(b, prompt="\ud83d")
    assert b.chain.balance(b.address) == START and b.ids() == before


# -- all at once ------------------------------------------------------------------------------------
def test_gas_is_enough_when_a_balance_is_empty_by_then(world):
    """Writing into an empty balance costs more. Others may empty it after the estimate, and the transaction would fail."""
    w = world(max_open_orders=8)
    w.service._slots.limit = 8
    first, second = w.buyer("first"), w.buyer("second")
    paid = first.run(w.buy(first))
    paying, late = second.chain, w.buy(second)
    until(lambda: first.chain.order(paid.order_id).state == "Delivered")

    def mined(chain, tx):
        sent = chain.w3.eth.send_raw_transaction(chain.account.sign_transaction(tx).raw_transaction)
        return chain.w3.eth.wait_for_transaction_receipt(sent)["status"]

    # a payment, while the order of somebody else is all that the contract holds
    second.stop(late)
    until(lambda: paying.order(late.order_id).state == "Refunded")
    offer = second.quote(w.url, w.seller, 5, 50, 10_000_000)
    paying.approve(offer.cap)
    tx = paying.unsigned(paying.funding(offer))
    assert paying.balance(paying.deployment.escrow) > 0
    first.chain.close("confirm", paid.order_id)
    assert paying.balance(paying.deployment.escrow) == 0
    assert mined(paying, tx) == 1

    # an end, while everybody who gets something takes out what they had
    third = w.buyer("third")
    order = third.run(w.buy(third))
    until(lambda: third.chain.order(order.order_id).state == "Delivered")
    chain, rpc = third.chain, third.chain.w3.provider.make_request
    tx = chain.unsigned(chain.escrow.functions.confirm(order.order_id))
    for who in (w.seller, chain.deployment.maintenance, chain.account.address):
        assert chain.balance(who) > 0
        rpc("anvil_impersonateAccount", [who])
        rpc("anvil_setBalance", [who, hex(10**18)])
        move = chain.token.functions.transfer("0x" + "77" * 20, chain.balance(who))
        tx["nonce"] += who == chain.account.address
        chain.w3.eth.wait_for_transaction_receipt(move.transact({"from": who}))
        rpc("anvil_stopImpersonatingAccount", [who])
        assert chain.balance(who) == 0
    assert mined(chain, tx) == 1


def test_stops_breaks_and_a_budget_together(world):
    """Eight answers with lost connections, each stopped by several callers at some moment. Seeded, but not timed."""
    rng = random.Random(2019)
    w = world(metered={**STEP, "confirm_wait": 5}, max_open_orders=8, quote_ttl=60)
    w.service._slots.limit = 8
    buyers = [w.buyer(f"b{n}", cuts=[rng.randint(1, 4) for _ in range(3)], lose=[rng.choice([None, "request", "answer"]) for _ in range(4)])
              for n in range(6)]
    limits = [price(rng.randint(8, 50)) for _ in buyers]

    def one(n):
        b, stop_at = buyers[n], rng.randint(0, 30)
        stream = w.buy(b, budget=limits[n])
        reading = threading.Thread(target=lambda: _quiet(b.run, stream, None, 20))
        reading.start()
        if n % 2:
            _soon(lambda: units(stream.text) >= stop_at or not reading.is_alive())
            with ThreadPoolExecutor(3) as many:
                list(many.map(lambda _: _quiet(b.stop, stream), range(3)))
        reading.join(30)
        until(lambda: b.chain.order(stream.order_id).state in ("Delivered", "Refunded"), 30)
        with ThreadPoolExecutor(3) as many:  # and decided more than once
            list(many.map(lambda _: _quiet(b.chain.close, "confirm", stream.order_id), range(3)))
        return START - b.chain.balance(b.address)

    with ThreadPoolExecutor(3) as pool:
        spent = list(pool.map(one, range(len(buyers))))
    assert all(s <= limit for s, limit in zip(spent, limits, strict=True)), (spent, limits)
    assert w.streams.chain.balance(w.streams.escrow) == 0
    closed_books(w, *buyers)


def _quiet(work, *args):
    try:
        return work(*args)
    except (ProviderRefused, ConnectionError, ChainError, ProtocolError):
        return None


def _soon(check):
    try:
        until(check, 5)
    except AssertionError:
        pass


# -- through the page and the local address -----------------------------------------------------------
def test_programs_may_name_a_budget(world):
    from test_api import Desk, publish

    w = world(metered={**STEP, "confirm_wait": 5})
    publish(w)
    d = Desk(w)
    try:
        said = d.ask(peercompute={"stop_at": price(20)}).json()
        ours = said["peercompute"]
        assert int(ours["cost"]) <= price(20) and ours["budget"] == str(price(20)) and said["choices"][0]["finish_reason"] == "stop"
        assert d.ask("k2", peercompute={"stop_at": price(6) - 1}).json()["error"]["code"] == "budget_too_small"
        assert d.funded() == 1 and d.ask(peercompute={"stop_at": price(30)}).json()["peercompute"]["order"] == ours["order"]
        looked = d.requests.streams()
        assert int(looked["gas"]["expected"]) > 0 and looked["orders"][0]["budget"] == str(price(20))
        with pytest.raises(Exception, match="不能再改上限"):
            d.requests.lower(ours["order"], price(10))
    finally:
        d.close()


def test_requests_at_the_same_time_share_one_budget(world):
    from test_api import Desk, publish

    w = world(metered={**STEP, "confirm_wait": 5}, max_open_orders=8)
    w.service._slots.limit = 8
    publish(w)
    d = Desk(w, budget=100_000)  # for two of them
    try:
        with ThreadPoolExecutor(6) as pool:
            said = list(pool.map(lambda n: d.ask(f"k{n}", peercompute={"max_spend": 40_500}), range(6)))
        assert sum(s.status_code == 200 for s in said) <= 2 and any(s.status_code == 402 for s in said)
        assert d.spent() <= 100_000 and d.funded() <= 2
    finally:
        d.close()
