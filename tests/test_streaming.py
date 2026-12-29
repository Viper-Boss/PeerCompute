"""Answers paid by use: nothing runs or is charged twice, nothing costs more than agreed, and both sides count."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import START
from metered_world import METERED, Writer, make_world

from peercompute import devchain
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerError, ProviderRefused
from peercompute.chain import Chain, ChainError
from peercompute.metered import Tariff
from peercompute.protocol import (
    UNIT,
    ProtocolError,
    SignedStop,
    SignedStream,
    StreamRequest,
    StreamStop,
    UsageReceipt,
    charge,
    digest,
    new_salt,
    salted_digest,
    sign,
    split_use,
)
from peercompute.provider import Refused

TEXT = "你好，世界🙂!"  # 7 characters, of which one needs two units in JavaScript and four bytes
COST = (5 * 100_000 + 7 * 400_000) // 1000  # 3300


@pytest.fixture
def world(rpc, tmp_path):
    made = []

    def new(**more):
        made.append(make_world(rpc, tmp_path, devchain.deploy(rpc), **more))
        return made[-1]

    yield new
    for w in made:
        w.close()


def until(check, seconds=15):
    stop = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < stop, "waited in vain"
        time.sleep(0.02)
    return found


def state(w, order):
    return w.streams._row(order)["state"]


# -- the normal way ---------------------------------------------------------------------------------
@pytest.mark.parametrize("market", [True, False])
def test_read_while_written_and_paid_by_use(world, market):
    w = world(market=market)
    w.backend.gate_at = 2
    buyer, heard = w.buyer(), []
    stream = w.buy(buyer)
    assert stream.offer.cap == (5 * 100_000 + 100 * 400_000) // 1000 == START - buyer.chain.balance(buyer.address)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(buyer.run, stream, heard.append)
        until(lambda: "".join(heard) == TEXT[:5])
        [row] = w.service.status()["metered"]["orders"]
        assert (row["state"], row["output_units"], row["charge"]) == ("running", 5, str((5 * 100_000 + 5 * 400_000) // 1000))
        assert buyer.chain.order(stream.order_id).state == "Funded", "read before it is finished"
        w.backend.go.set()
        assert running.result(20).problems == []
    assert stream.text == TEXT and stream.reported == stream.counted == (5, 7) and not stream.count_differs
    view = buyer.view(stream)
    assert (view["state"], view["cost"], view["cap"], view["answer"], view["finish"]) == (
        "Delivered", str(COST), str(stream.offer.cap), "ready", "complete")
    assert view["actions"] == ["confirm", "reject"] and view["first_ms"] >= 0 and view["chars_per_s"] > 0
    [row] = w.service.status()["metered"]["orders"]
    assert row["first_ms"] >= 0 and row["chars_per_s"] > 0 and row["charge"] == view["cost"]
    buyer.chain.close("confirm", stream.order_id)
    fee = COST // 100 if market else 0
    assert view["fee"] == str(fee) and buyer.chain.balance(buyer.address) == START - COST
    assert buyer.chain.balance(w.seller) == COST - fee and (w.fees() == fee or not market)
    assert buyer.view(stream)["actions"] == [] and len(w.closed()) == 1 and w.backend.calls == 1


def test_both_sides_agree_on_the_rules_before_paying(world):
    w = world()
    buyer = w.buyer()
    tariff = buyer.tariff(w.url)
    assert tariff.cost(5, 7) == COST and tariff.max_output == 1000 and tariff.max_input == 100
    info = buyer._base.info(w.url)
    for broken in ({"unit": "0x" + 64 * "0"}, {"escrow": w.deployment.market}, {"input_price": 1}, {"max_output": "9"}, {"max_input": 0}):
        assert Tariff.of({"metered": {**info["metered"], **broken}}, buyer.escrow) is None
    assert info["metered"]["unit"] == UNIT and info["price"], "the fixed price is still there"
    with pytest.raises(ProtocolError, match="above the limit"):
        buyer.quote(w.url, w.seller, 5, 100, 40_499)
    assert buyer.chain.balance(buyer.address) == START and buyer.ids() == []


@pytest.mark.parametrize(("change", "problem"), [
    ({"maxOutput": 1000}, "other limits"), ({"maxInput": 100}, "other limits"), ({"unit": "0x" + 64 * "0"}, "another unit"),
    ({"token": "0x" + 40 * "1"}, "unknown token"), ({"buyer": "0x" + 40 * "1"}, "another buyer"),
    ({"termsHash": "0x" + 64 * "0"}, "terms"), ({"expiresAt": 1}, "expired"), ({"expiresAt": 2**40}, "suspiciously long"), ({}, None)])
def test_signed_quote_that_differs_is_not_paid(world, monkeypatch, change, problem):
    w = world()
    honest = w.streams.quote

    def quote(sent):
        offer = honest(sent)
        other = offer.quote.model_copy(update=change)
        return offer.model_copy(update={"quote": other, "signature": sign(other, w.streams.escrow, w.streams.chain.account)})

    monkeypatch.setattr(w.streams, "quote", quote)
    buyer = w.buyer()
    if problem is None:
        with pytest.raises(ProtocolError, match="unexpected seller"):
            buyer.quote(w.url, "0x" + 40 * "1", 5, 100, 10_000_000)
    else:
        with pytest.raises(ProtocolError, match=problem):
            buyer.quote(w.url, w.seller, 5, 100, 10_000_000)


def test_silent_buyer_pays_the_count_once(world):
    w = world()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    w.advance(65)
    for _ in range(3):
        w.service.sweep()
    assert buyer.chain.order(stream.order_id).state == "Settled" and len(w.closed()) == 1
    assert buyer.chain.balance(buyer.address) == START - COST and state(w, stream.order_id) == "closed"
    w.advance(200)
    w.service.sweep()
    assert w.streams._row(stream.order_id)["output"] is None, "erased after a while"


# -- lost connections and repeated requests ---------------------------------------------------------
def test_reading_goes_on_after_lost_connections(world):
    pieces = [f"第{n}句🙂。" for n in range(30)]
    w = world(backend=Writer(*pieces))
    w.backend.gate_at = 15
    buyer = w.buyer(cuts=[1, 0, 0, 2])

    def go_on():  # after three lost connections, however long they took
        until(lambda: buyer.wire.reads >= 4)
        w.backend.go.set()

    threading.Thread(target=go_on, daemon=True).start()
    heard = []
    stream = buyer.run(w.buy(buyer, most=1000), heard.append)
    assert "".join(heard) == stream.text == "".join(pieces), "no gap and nothing twice"
    assert stream.problems == [] and stream.reconnects >= 3 and w.backend.calls == 1
    assert len(w.closed()) == 0 and stream.reported == stream.counted


def test_writing_goes_on_without_a_reader_and_after_a_restart_of_the_buyer(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer, key="k")
    buyer._start(stream)  # and then the buyer's program dies
    until(lambda: state(w, stream.order_id) == "done")
    again = w.buyer()
    found = again.record(stream.order_id)
    assert found.started and found.text == "" and found.key == "k"
    assert again.run(found).text == TEXT and found.first_ms is None, "nobody knows the time to the first character any more"
    assert again.run(found) is found and w.backend.calls == 1
    assert buyer.chain.balance(buyer.address) == START - stream.offer.cap


def test_the_same_request_many_times_runs_and_pays_once(world):
    w = world(max_concurrency=4)
    buyer = w.buyer()
    offer = buyer.quote(w.url, w.seller, 5, 100, 10_000_000)
    with ThreadPoolExecutor(4) as pool:
        bought = list(pool.map(lambda _: buyer.buy(w.url, offer, "hello"), range(4)))
        assert len({s.sent.signature for s in bought}) == 1
        w.backend.gate_at = 0
        said = list(pool.map(lambda s: buyer._base._call("POST", w.url + "/v0/metered/start", s.sent.model_dump()), bought))
    assert said == [{"state": "running"}] * 4 and w.backend.calls <= 1
    w.backend.go.set()
    assert buyer.run(bought[0]).text == TEXT and w.backend.calls == 1
    assert len(buyer.chain.escrow.events.Funded.get_logs(from_block=0)) == 1
    with pytest.raises(BuyerError, match="different request"):
        buyer.buy(w.url, offer, "other")
    other = bought[1].sent.request.model_copy(update={"seed": 5})
    changed = bought[1].sent.model_copy(update={"request": other, "signature": sign(other, buyer.escrow, buyer.chain.account)})
    with pytest.raises(ProviderRefused, match="order_used"):
        buyer._base._call("POST", w.url + "/v0/metered/start", changed.model_dump())


def test_lost_answer_to_the_payment_does_not_pay_twice(world, monkeypatch):
    w = world()
    buyer = w.buyer()
    offer, fund = buyer.quote(w.url, w.seller, 5, 100, 10_000_000), buyer.chain.fund_offer

    def lost(offer):
        fund(offer)
        raise ChainError("test chain unreachable")

    monkeypatch.setattr(buyer.chain, "fund_offer", lost)
    with pytest.raises(ChainError):
        buyer.buy(w.url, offer, "hello")
    stream = buyer.buy(w.url, offer, "hello")
    assert stream.fund_tx and buyer.run(stream).text == TEXT
    assert START - buyer.chain.balance(buyer.address) == offer.cap


def test_clock_of_the_chain_may_be_ahead(world):
    w = world()
    w.advance(5 * 3600)
    buyer = w.buyer()
    stream = w.buy(buyer)
    assert buyer.run(stream).text == TEXT and buyer.stop(stream) == {"state": "done"}


# -- stopping ---------------------------------------------------------------------------------------
def test_stopped_before_the_start_costs_nothing(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    assert w.service.status()["capacity"]["inference"]["reserved"] == 1
    assert buyer.stop(stream) == {"state": "refunded"}
    assert w.service.status()["capacity"]["inference"]["reserved"] == 0
    with pytest.raises(ProviderRefused):
        buyer.run(stream, wait=2)
    assert w.backend.calls == 0 and buyer.chain.balance(buyer.address) == START and buyer.view(stream)["cost"] == "0"


def test_stopped_in_the_middle_costs_what_was_written(world):
    w = world(backend=Writer("abc", "def", "ghi"))
    w.backend.gate_at = 1
    buyer, heard = w.buyer(), []
    stream = w.buy(buyer)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(buyer.run, stream, heard.append)
        until(lambda: heard)
        assert buyer.stop(stream) == {"state": "running"} == buyer.stop(stream)
        w.backend.go.set()
        assert running.result(20).text == "abc"
    view = buyer.view(stream)
    assert (view["finish"], view["cost"], view["reported"]["output"]) == ("stopped", str((500_000 + 3 * 400_000) // 1000), 3)
    assert buyer.stop(stream) == {"state": "done"}, "too late changes nothing"


def test_released_before_the_payment_and_paid_all_the_same(world):
    w = world()
    buyer = w.buyer()
    offer = buyer.quote(w.url, w.seller, 5, 100, 10_000_000)
    stop = StreamStop(orderId=(stream := _unpaid(buyer, w, offer)).order_id, issuedAt=int(time.time()))
    buyer._base._call("POST", w.url + "/v0/metered/stop", SignedStop(
        request=stop, signature=sign(stop, buyer.escrow, buyer.chain.account)).model_dump())
    assert state(w, stream.order_id) == "cancelled"
    buyer.chain.approve(offer.cap)
    buyer.chain.fund_offer(offer)  # was already on its way
    w.service.sweep()
    assert buyer.chain.order(stream.order_id).state == "Refunded" and buyer.chain.balance(buyer.address) == START
    assert w.backend.calls == 0


def _unpaid(buyer, w, offer):
    def no():
        raise BuyerError("changed my mind")

    stop, buyer.stop = buyer.stop, lambda stream: kept.append(stream)
    kept = []
    with pytest.raises(BuyerError, match="changed my mind"):
        buyer.buy(w.url, offer, "hello", before_payment=no)
    buyer.stop = stop
    assert buyer.ids() == [], "certainly nothing was paid, so no record is left"
    return kept[0]


def test_payment_that_did_not_happen_gives_the_slot_back(world):
    w = world()
    buyer = w.buyer()
    offer = buyer.quote(w.url, w.seller, 5, 100, 10_000_000)
    with pytest.raises(BuyerError):
        buyer.buy(w.url, offer, "hello", before_payment=lambda: (_ for _ in ()).throw(BuyerError("no")))
    assert w.service.status()["capacity"]["inference"]["reserved"] == 0 and buyer.chain.balance(buyer.address) == START
    w.advance(65)
    w.service.sweep()
    assert w.streams._rows("SELECT state FROM streams")[0]["state"] == "expired"


# -- limits -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("most, text, finish", [(4, "你好，世", "limit"), (7, TEXT, "complete"), (6, TEXT[:6], "limit")])
def test_cut_exactly_at_the_limit(world, most, text, finish):
    w = world()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer, most=most))
    view = buyer.view(stream)
    assert (stream.text, view["finish"], stream.problems) == (text, finish, []) and int(view["cost"]) <= int(view["cap"])
    buyer.chain.close("confirm", stream.order_id)
    assert START - buyer.chain.balance(buyer.address) == int(view["cost"])


def test_contract_refuses_a_count_above_the_limit(world, monkeypatch):
    w = world()
    buyer = w.buyer()
    monkeypatch.setattr("peercompute.streaming.units", lambda text: 101 if text == TEXT else len(text))
    stream = w.buy(buyer)
    with pytest.raises(ConnectionError):
        buyer.run(stream, wait=2)
    assert buyer.chain.order(stream.order_id).state == "Funded"
    w.advance(65)
    w.service.sweep()
    assert buyer.chain.balance(buyer.address) == START and w.backend.calls == 1


@pytest.mark.parametrize("most_in, most_out", [(101, 10), (5, 1001), (0, 10), (5, 0)])
def test_more_than_the_seller_offers(world, most_in, most_out):
    w = world()
    with pytest.raises(ProviderRefused, match="bad_request"):
        w.buyer().quote(w.url, w.seller, most_in, most_out, 10_000_000)


def test_only_buyers_who_could_pay_and_not_too_often(world):
    w = world(max_concurrency=8, metered={**METERED, "output_price": 5_500_000})
    buyer = w.buyer()
    with pytest.raises(ProviderRefused, match="insufficient_balance"):
        buyer.quote(w.url, w.seller, 5, 1000, 10_000_000)
    buyer.quote(w.url, w.seller, 5, 10, 10_000_000)
    with pytest.raises(ProviderRefused, match="too_many") as refused:
        buyer.quote(w.url, w.seller, 5, 11, 10_000_000)
    assert 0 < refused.value.retry_after <= 60
    for _ in range(2):
        w.streams.store._run("UPDATE streams SET state='expired'")
        buyer.quote(w.url, w.seller, 5, 10, 10_000_000)
    w.streams.store._run("UPDATE streams SET state='expired'")
    with pytest.raises(ProviderRefused, match="without a payment"):
        buyer.quote(w.url, w.seller, 5, 10, 10_000_000)


# -- different counts -------------------------------------------------------------------------------
def test_seller_who_counts_more_gets_only_half_of_the_difference(world, monkeypatch):
    w = world()
    monkeypatch.setattr("peercompute.streaming.units", lambda text: 27 if text == TEXT else len(text))
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    monkeypatch.undo()
    assert stream.problems == [] and stream.text == TEXT and stream.count_differs
    view = buyer.view(stream)
    assert view["actions"] == ["confirm", "dispute", "reject"] and view["reported"]["output"] == 27 and view["counted"]["output"] == 7
    whole = (500_000 + 27 * 400_000) // 1000
    gross = COST + (whole - COST) // 2
    assert view["if"]["dispute"] == {"back": str(stream.offer.cap - gross), "seller_net": str(gross - gross // 100), "fee": str(gross // 100)}
    buyer.dispute(stream)
    assert START - buyer.chain.balance(buyer.address) == gross and buyer.chain.balance(w.seller) == gross - gross // 100
    after = buyer.view(stream)
    assert (after["state"], after["cost"], after["actions"]) == ("Rejected", str(gross), [])
    with pytest.raises(ChainError, match="WrongState"):
        buyer.dispute(stream)
    w.advance(65)
    w.service.sweep()
    assert len(w.closed()) == 1


def test_rejecting_an_answer_is_a_count_of_zero(world):
    w = world()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    with pytest.raises(ChainError, match="NotLess"):  # both counted the same
        buyer.dispute(stream)
    expected = buyer.view(stream)["if"]["reject"]
    buyer.dispute(stream, (0, 0))
    assert expected["back"] == str(stream.offer.cap - COST // 2)
    assert START - buyer.chain.balance(buyer.address) == COST // 2


def test_split_matches_the_contract(world):
    w = world()
    quote = w.buyer().quote(w.url, w.seller, 5, 100, 10_000_000).quote
    rules = w.streams.chain.escrow.functions
    for used, made in ((0, 0), (1, 1), (5, 99), (3, 7)):
        assert rules.chargeFor(quote.inputPrice, quote.outputPrice, used, made).call() == charge(quote, used, made)
    assert split_use(quote, (5, 100), (5, 100)) == (0, 40_500)
    odd = quote.model_copy(update={"inputPrice": 1000})
    assert split_use(odd, (1, 0), (0, 0)) == (charge(odd, 5, 100), 0), "the odd unit stays with the buyer"


# -- trouble at the seller ----------------------------------------------------------------------------
def test_failure_in_the_middle_refunds_everything_and_never_runs_again(world):
    w = world()
    w.backend.fail_at = 1
    buyer = w.buyer()
    stream = w.buy(buyer)
    with pytest.raises(ProviderRefused, match="inference_failed"):
        buyer.run(stream)
    assert stream.text == "你好，" and buyer.chain.balance(buyer.address) == START
    with pytest.raises(ProviderRefused):
        buyer._start(stream)
    assert w.backend.calls == 1 and w.service.status()["capacity"]["inference"]["used"] == 0


def test_started_too_late_to_be_finished_in_time(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    order = buyer.chain.order(stream.order_id)
    w.advance(order.deliver_by - buyer.chain.now() - w.config.offer.inference_timeout)
    with pytest.raises(BuyerError, match="not enough time"):
        buyer.run(stream)
    assert w.backend.calls == 0 and buyer.chain.balance(buyer.address) == START


def test_an_empty_answer_is_a_failure(world):
    w = world(backend=Writer(""))
    buyer = w.buyer()
    stream = w.buy(buyer)
    with pytest.raises(BuyerError):
        buyer.run(stream)
    until(lambda: buyer.chain.order(stream.order_id).state == "Refunded")
    assert buyer.chain.balance(buyer.address) == START


def test_changed_model_refunds_what_was_not_started(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    w.service.config = w.config.model_copy(update={"terms": w.config.terms.model_copy(update={"max_prompt_chars": 99})})
    with pytest.raises(BuyerError, match="refunded"):
        buyer.run(stream)
    assert w.backend.calls == 0 and buyer.chain.balance(buyer.address) == START


def test_restart_of_the_seller_in_the_middle(world):
    w = world()
    w.backend.gate_at = 1
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer._start(stream)
    until(lambda: w.streams.live)
    w.served.stop()
    old = w.streams
    w.service.store.close()  # as if the program had been killed: its thread can write no more
    w.backend.go.set()
    w.open()
    assert state(w, stream.order_id) == "failed"
    w.service.sweep()
    old.wait()
    assert buyer.chain.order(stream.order_id).state == "Refunded" and buyer.chain.balance(buyer.address) == START
    stream.url = w.url
    with pytest.raises(ProviderRefused):
        buyer.run(stream, wait=3)
    assert w.backend.calls == 1


def test_delivery_that_could_not_be_sent_is_sent_later(world, monkeypatch):
    w = world()
    deliver = w.streams.chain.deliver_use
    monkeypatch.setattr(w.streams.chain, "deliver_use", lambda *args: (_ for _ in ()).throw(ChainError("test chain unreachable")))
    buyer = w.buyer()
    stream = w.buy(buyer)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(buyer.run, stream)
        until(lambda: state(w, stream.order_id) == "done")
        time.sleep(0.5)
        assert not running.done(), "without the chain there is no signed end"
        monkeypatch.setattr(w.streams.chain, "deliver_use", deliver)
        w.service.sweep()
        assert running.result(20).problems == []


def test_pause_refunds_what_was_paid_and_not_started(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    w.service.pause()
    with pytest.raises(ProviderRefused, match="paused"):
        w.buyer("other").quote(w.url, w.seller, 5, 10, 10_000_000)
    with pytest.raises(ProviderRefused, match="refunded"):
        buyer.run(stream)
    assert buyer.chain.balance(buyer.address) == START and w.backend.calls == 0


def test_payment_nobody_starts_is_refunded_after_the_deadline(world):
    w = world()
    buyer = w.buyer()
    w.buy(buyer)
    w.advance(65)
    w.service.sweep()
    assert buyer.chain.balance(buyer.address) == START


# -- a seller that lies -----------------------------------------------------------------------------
def test_answer_that_was_not_signed_is_not_used(world, monkeypatch):
    w = world()
    monkeypatch.setattr("peercompute.streaming.salted_digest", lambda salt, text: "0x" + 64 * "1" if text == TEXT else _digest(salt, text))
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    assert stream.problems == ["answer does not match"] and buyer.view(stream)["answer"] == "bad"


from peercompute.protocol import salted_digest as _digest  # noqa: E402


@pytest.mark.parametrize("lines, problem", [
    ([{"at": 1, "text": "a"}], "gap"), ([{"at": 0, "text": "a" * 101}], "more than was agreed"),
    ([{"at": 0, "text": 5}], "gap"), (["nonsense"], "not a stream"), ([{"end": {}}], "not a stream")])
def test_broken_streams_are_refused(world, monkeypatch, lines, problem):
    import json

    w = world()

    async def said(self, order_id, at):
        for line in lines:
            yield (line if isinstance(line, str) else json.dumps(line)) + "\n"

    monkeypatch.setattr("peercompute.streaming.Streams._lines", said)
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    assert problem in stream.problems[0] and stream.end is None


def test_strangers_can_neither_read_nor_stop(world):
    w = world()
    w.backend.gate_at = 1
    buyer, thief = w.buyer(), w.buyer("thief")
    stream = w.buy(buyer)
    buyer._start(stream)
    with pytest.raises(ProviderRefused, match="bad_signature"):
        thief.stop(stream)
    with pytest.raises(ProviderRefused, match="bad_signature"):
        thief._listen(stream, None, time.monotonic() + 5)
    w.backend.go.set()
    assert buyer.run(stream).problems == []


# -- next to the fixed price ------------------------------------------------------------------------
def test_requests_that_do_not_match_the_order_start_nothing(world):
    w = world()
    buyer = w.buyer()
    offer = buyer.quote(w.url, w.seller, 5, 100, 10_000_000)
    order = digest(offer.quote, buyer.escrow)

    def ask(prompt, other=None):
        salt = new_salt()
        request = StreamRequest(orderId=order, promptDigest=salted_digest(salt, other or prompt), temperatureMilli=0, seed=0)
        with pytest.raises(Refused) as refused:
            w.streams.start(SignedStream(request=request, prompt=prompt, prompt_salt=salt,
                                         signature=sign(request, buyer.escrow, buyer.chain.account)))
        return refused.value.code

    assert ask("hello") == "not_funded"
    buyer.chain.approve(offer.cap)
    buyer.chain.fund_offer(offer)
    assert ask("hello", "other") == "bad_prompt" and ask("longer") == "bad_prompt" and ask("") == "bad_prompt"
    assert w.backend.calls == 0 and state(w, order) == "quoted"


def test_old_requests_are_not_accepted(world):
    w = world()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    old = StreamStop(orderId=stream.order_id, issuedAt=int(time.time()) - 3600)
    with pytest.raises(Refused, match="too old"):
        w.streams.stop(SignedStop(request=old, signature=sign(old, buyer.escrow, buyer.chain.account)))


def test_slots_are_shared_with_orders_of_a_fixed_price(world):
    from peercompute.buyer import BuyerService

    w = world()
    w.backend.gate_at = 0
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer._start(stream)
    fixed = BuyerService(Chain(w.rpc, w.deployment, buyer.chain.account).market(), w.tmp / "buyer")
    offer = fixed.request_offer(w.url, 250_001)
    with pytest.raises(ProviderRefused, match="busy"):
        fixed.reserve(w.url, offer)
    w.backend.go.set()
    assert buyer.run(stream).problems == []
    w.streams.wait()
    purchase = fixed.fund(w.url, offer, "hello", 8, reserve=True)
    with pytest.raises(ProviderRefused, match="busy"):
        w.buyer("third").quote(w.url, w.seller, 5, 10, 10_000_000)
    assert fixed.collect(purchase).ok, "orders with a fixed price work as before"
    fixed.close("confirm", purchase.order_id)
    assert fixed.chain.order(purchase.order_id).state == "Settled"
    assert w.backend.most == 1


def test_open_orders_are_finished_after_the_offer_was_withdrawn(world):
    w = world()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    w.close()
    w.config = w.config.model_copy(update={"metered": None})
    from peercompute.provider import ProviderService
    from peercompute.store import Store

    chain = Chain(w.rpc, w.deployment, w.service.chain.account)
    with pytest.raises(ChainError, match="paid by use"):  # this run could not settle them
        ProviderService(w.config, chain, w.backend, Store(w.tmp / "seller" / "orders.sqlite"))
    w.service = ProviderService(w.config, chain.market(), w.backend, Store(w.tmp / "seller" / "orders.sqlite"))
    w.streams = w.service.streams
    assert "metered" not in w.service.info()
    w.advance(65)
    w.service.sweep()
    assert buyer.chain.order(stream.order_id).state == "Settled"


def test_deployment_of_an_earlier_version(world, tmp_path):
    from dataclasses import replace

    w = world()
    old = replace(w.deployment, metered=None, metered_market=None)
    chain = Chain(w.rpc, old, w.service.chain.account)
    assert chain.metered() is None and chain.market().metered() is None
    from peercompute.provider import ProviderService
    from peercompute.store import Store

    with pytest.raises(ChainError, match="does not name"):
        ProviderService(w.config, chain, w.backend, Store(tmp_path / "x.sqlite"))
    plain = ProviderService(w.config.model_copy(update={"metered": None}), chain, w.backend, Store(tmp_path / "y.sqlite"))
    assert plain.streams is None and plain.info()["price"]


def test_wrong_contract_is_refused(world):
    from dataclasses import replace

    w = world()
    for wrong in (w.deployment.metered, w.deployment.market):
        with pytest.raises(ChainError):
            Chain(w.rpc, replace(w.deployment, metered_market=wrong)).market().metered()


# -- backends ---------------------------------------------------------------------------------------
def test_simulated_words_say_so():
    backend = SimulatedBackend()
    backend.pause = 0
    said = "".join(backend.stream("hello", 10, 0, 3))
    assert said.startswith("[SIMULATED, no model ran]") and "种子 3" in said


def test_answers_of_a_model_server_are_passed_on(monkeypatch):
    import httpx

    from peercompute.backends import BackendError, OpenAIBackend

    def backend(body, status=200):
        made = OpenAIBackend("http://127.0.0.1:1/v1", "m", 5)
        made.client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, text=body)))
        return made

    piece = 'data: {"choices":[{"delta":{"content":"%s"}}]}\n\n'
    good = 'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n' + piece % "你" + ": note\n" + piece % "好" + 'data: {"choices":[]}\n\n'
    assert list(backend(good + "data: [DONE]\n\n").stream("q", 9, 0, 0)) == ["你", "好"]
    for body, status in ((good, 200), ("data: nonsense\n", 200), ("", 500), (piece.replace('"%s"', "5"), 200)):
        with pytest.raises(BackendError) as error:
            list(backend(body, status).stream("secret question", 9, 0, 0))
        assert "secret" not in str(error.value)


def test_receipt_and_refusal_types():
    assert UsageReceipt.model_fields["finish"].metadata and Refused(1, "a", "b").message == "b"
