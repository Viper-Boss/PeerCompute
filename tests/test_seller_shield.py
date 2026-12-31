"""The seller does not work for a payment that is not certain, and whatever was confirmed is paid without the buyer."""

import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import START
from metered_world import STEP, Writer
from test_staged import (
    PIECES,
    SIZE,
    TEXT,
    books,
    confirmation,
    price,
    silent,
    state,
    until,
    world,  # noqa: F401  (a fixture)
)

from peercompute import streaming
from peercompute.buyer import BuyerError, ProviderRefused
from peercompute.chain import Chain, ChainError
from peercompute.config import ProviderConfig
from peercompute.protocol import Progress, SignedProgress, digest, exposure, salted_digest, sign, units
from peercompute.provider import Refused


@pytest.fixture
def staged(request):
    return request.getfixturevalue("world")


def ask(chain, method, *args):
    answer = chain.w3.provider.make_request(method, list(args))
    assert "result" in answer, answer
    return answer["result"]


def only_wanted_blocks(chain):
    """The test chain adds a block every second. Where blocks are counted it must not."""
    ask(chain, "evm_setIntervalMining", 0)
    ask(chain, "evm_setAutomine", True)


def mine(chain, blocks=1):
    for _ in range(blocks):
        ask(chain, "evm_mine")


def reading(buyer, stream):
    def read():
        try:
            buyer.run(stream, wait=40)
        except (ProviderRefused, BuyerError, ConnectionError):
            pass
    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    return thread


class Clock:
    """The time that the model and the buyer take, for the seller and for the chain. What this computer needs besides does not count, or
    a slow one would look like a slow model or a late buyer."""

    def __init__(self, w, monkeypatch):
        self.chain, self.now, self._moving = w.streams.chain, 0.0, threading.Lock()
        only_wanted_blocks(self.chain)
        ask(self.chain, "anvil_setBlockTimestampInterval", 0)  # every later block has the same time, until `spend` changes it
        self.began = self.chain.block_time()
        monkeypatch.setattr(self.chain, "now", self.chain.block_time)
        monkeypatch.setattr(streaming, "time", SimpleNamespace(monotonic=lambda: self.now, time=time.time))

    def spend(self, seconds):
        with self._moving:
            self.now += seconds
            ask(self.chain, "evm_setNextBlockTimestamp", self.began + int(self.now + 1e-6))
            ask(self.chain, "evm_mine")


def deliveries(w):
    return len(w.streams.chain.escrow.events.Delivered.get_logs(from_block=0))


# -- not before the payment is certain ---------------------------------------------------------------
def test_model_waits_until_the_payment_is_deep_enough(staged):
    w = staged(payment_blocks=3)
    buyer = w.buyer()
    only_wanted_blocks(buyer.chain)
    stream = w.buy(buyer)
    for depth in (1, 2):
        with pytest.raises(Refused, match=f"in {depth} of the 3 blocks") as refused:
            w.streams.start(stream.sent)
        assert (refused.value.code, refused.value.retry_after) == ("busy", 1)
        assert state(w, stream.order_id) == "quoted" and w.service._slots.reserved == 1  # and its slot is still kept
        if depth == 1:
            mine(buyer.chain)
    reader = reading(buyer, stream)
    time.sleep(1.5)
    assert w.backend.calls == 0
    mine(buyer.chain)
    reader.join(30)
    assert stream.text == TEXT and w.backend.calls == 1 and buyer.chain.order(stream.order_id).state == "Delivered"


def test_payment_taken_back_before_the_start_is_not_worked_for(staged):
    w = staged(payment_blocks=2)
    buyer = w.buyer()
    only_wanted_blocks(buyer.chain)
    offer = buyer.quote(w.url, w.seller, 5, 100, 10_000_000)
    before = ask(buyer.chain, "evm_snapshot")
    stream = buyer.buy(w.url, offer, "hello")
    with pytest.raises(Refused, match="1 of the 2"):
        w.streams.start(stream.sent)
    ask(buyer.chain, "evm_revert", before)
    mine(buyer.chain, 5)
    with pytest.raises(Refused, match="order is None") as refused:
        w.streams.start(stream.sent)
    assert refused.value.code == "not_funded" and w.backend.calls == 0
    # Paid once more in a later block, it has to become as deep as any other payment.
    buyer.chain.approve(offer.cap)
    buyer.chain.fund_offer(offer)
    with pytest.raises(Refused, match="1 of the 2"):
        w.streams.start(stream.sent)
    mine(buyer.chain)
    reading(buyer, stream).join(30)
    assert stream.text == TEXT and w.backend.calls == 1


def test_payment_taken_back_while_writing(staged):
    """At most the step that had begun is written. It is named, and delivered once if the payment comes back."""
    w = staged()
    w.backend.gate_at = 4  # 20 characters are written, 18 confirmed
    buyer = w.buyer()
    offer = buyer.quote(w.url, w.seller, 5, 100, 10_000_000)
    before = ask(buyer.chain, "evm_snapshot")
    stream = buyer.buy(w.url, offer, "hello")
    reader = reading(buyer, stream)
    until(lambda: stream.confirmed == 18 and units(w.streams.live[stream.order_id].text) == 20)
    ask(buyer.chain, "evm_revert", before)
    w.backend.go.set()
    until(lambda: state(w, stream.order_id) == "done")
    w.streams.sweep(buyer.chain.block_time())
    [row] = w.streams.status()["orders"]
    assert row["payment_missing"] and row["output_units"] == 24 and row["finish"] == "unconfirmed" and w.backend.calls == 1
    assert deliveries(w) == 0 and books(w, buyer) == [START, 0, 0, 0]
    buyer.chain.approve(offer.cap)
    buyer.chain.fund_offer(offer)
    for _ in range(3):
        w.streams.sweep(buyer.chain.block_time())
    reader.join(30)
    assert not w.streams.status()["orders"][0]["payment_missing"] and w.backend.calls == 1 and deliveries(w) == 1
    order = buyer.chain.order(stream.order_id)
    assert (order.state, order.confirmed_output, order.output_units) == ("Delivered", 24, 24)
    buyer.reject(stream)
    assert START - books(w, buyer)[0] == price(stream, 24)


def test_delivery_taken_back_is_sent_again(staged, monkeypatch):
    w = staged()
    buyer, before = w.buyer(), []
    sent = w.streams.chain.deliver_use

    def deliver(*args):
        before.append(ask(buyer.chain, "evm_snapshot"))
        return sent(*args)
    monkeypatch.setattr(w.streams.chain, "deliver_use", deliver)
    stream = buyer.run(w.buy(buyer))
    was = buyer.chain.order(stream.order_id)
    ask(buyer.chain, "evm_revert", before[0])
    assert buyer.chain.order(stream.order_id).state == "Funded"
    for _ in range(3):
        w.streams.sweep(buyer.chain.block_time())
    order = buyer.chain.order(stream.order_id)
    assert (order.state, order.output_digest, order.confirmed_output) == ("Delivered", was.output_digest, 40)
    assert w.backend.calls == 1 and len(before) == 2 and deliveries(w) == 1


def test_payment_through_another_contract_or_of_another_quote_starts_nothing(staged):
    """The number of an order names chain, contract, seller, buyer, prices and limits. Nothing else counts as paid."""
    w = staged()
    buyer = w.buyer()
    offer = buyer.quote(w.url, w.seller, 5, 100, 10_000_000)
    direct = Chain(w.rpc, w.deployment, buyer.chain.account).staged()
    assert digest(offer.quote, direct.deployment.escrow) != digest(offer.quote, w.streams.escrow)
    direct.approve(offer.cap)
    with pytest.raises(ChainError, match="InvalidQuote"):  # the seller signed for the market
        direct.fund_offer(offer)
    monkey = buyer.chain.fund_offer
    buyer.chain.fund_offer = lambda *_: "0x" + "00" * 32  # says that it has paid
    try:
        stream = buyer.buy(w.url, offer, "hello")
    except (BuyerError, ChainError, ConnectionError):
        stream = buyer.record(digest(offer.quote, w.streams.escrow))
    buyer.chain.fund_offer = monkey
    with pytest.raises(Refused) as refused:
        w.streams.start(stream.sent)
    assert refused.value.code == "not_funded" and w.backend.calls == 0


def test_too_late_to_finish_even_at_worst(staged):
    """Started only if the model, two waits for the buyer and the delivery all fit in the time that is left."""
    w = staged()  # 60 s; needed: 5 for the model, 10 for the delivery, 2 x 3 for the buyer
    buyer = w.buyer()
    stream = w.buy(buyer)
    w.advance(60 - 21 + 5)
    with pytest.raises(Refused, match="not enough time"):
        w.streams.start(stream.sent)
    assert w.backend.calls == 0 and books(w, buyer) == [START, 0, 0, 0]


@pytest.mark.parametrize("window, timeout, wanted, patience", [
    (300, 120, 30, 30), (300, 120, 600, 56), (60, 5, 25, 15), (135, 120, 30, 1), (86400, 120, 600, 600)])
def test_every_offer_can_be_finished(staged, window, timeout, wanted, patience):
    w = staged(delivery_window=window, inference_timeout=timeout, metered={**STEP, "confirm_wait": wanted})
    assert w.streams.announce()["patience"] == patience
    offer = w.buyer().quote(w.url, w.seller, 5, 100, 10_000_000)
    assert offer.quote.patience == patience and w.streams._time_needed(offer) < window


def test_blocks_are_a_number_of_the_owner():
    from conftest import CONFIG
    assert ProviderConfig.model_validate(CONFIG).offer.payment_blocks == 1
    with pytest.raises(ValueError):
        ProviderConfig.model_validate({**CONFIG, "offer": {**CONFIG["offer"], "payment_blocks": 0}})


# -- what was confirmed is paid -----------------------------------------------------------------------
class Uneven(Writer):
    """Quick, but for one step, which takes nearly all the time that a model may have."""

    def __init__(self, slow, seconds):
        super().__init__(*TEXT * 2)
        self.slow, self.seconds = slow, seconds

    def stream(self, *args):
        for number, piece in enumerate(super().stream(*args)):
            if number // SIZE == self.slow:
                self.clock.spend(self.seconds / SIZE)
            yield piece


def slow_on_both_sides(staged, monkeypatch, slow, seconds, before):
    """An order that is paid, and started only so many seconds later."""
    monkeypatch.setattr(streaming, "MARGIN", 2)
    # 20 s: 9 for the model, 2 for the delivery, 2 x 3 for the buyer, 3 left over. A seller that does not keep the time of
    # the model free waits for the buyer at every step up to the slow one.
    w = staged(backend=Uneven(slow, seconds), inference_timeout=9, delivery_window=30, metered={**STEP, "confirm_wait": 3})
    w.service.config.offer.delivery_window = 20
    w.backend.clock = clock = Clock(w, monkeypatch)
    buyer = w.buyer()
    said = buyer._received

    def late(stream, asked=False):
        if asked:
            clock.spend(0.9)  # less than a second, after which it would be asked once more
            said(stream, True)
    buyer._received = late
    stream = w.buy(buyer)
    clock.spend(before)
    return w, buyer, stream, clock


@pytest.mark.parametrize("slow, ends, seconds, before", [
    (1, "gone", 8.4, 0), (2, "reject", 8.4, 0), (13, "gone", 8.4, 0), (13, "reject", 8.4, 0),
    # nothing left over: started at the last moment, by a model that takes nearly all its time
    (1, "gone", 8.9, 3), (2, "reject", 8.9, 3), (13, "gone", 8.9, 3), (13, "reject", 8.9, 3)])
def test_buyer_who_is_as_slow_as_it_may_be(staged, monkeypatch, slow, ends, seconds, before):
    """It confirms each step at the last moment, so that the time for the delivery might run out. It does not."""
    w, buyer, stream, clock = slow_on_both_sides(staged, monkeypatch, slow, seconds, before)
    own = buyer.chain.w3.eth.get_transaction_count(buyer.address)
    reader = reading(buyer, stream)
    until(lambda: buyer.chain.order(stream.order_id).state != "Funded", 30)
    reader.join(20)
    order = buyer.chain.order(stream.order_id)
    assert (order.state, w.backend.calls, stream.end.receipt.finish) == ("Delivered", 1, 3)
    kept, made = order.confirmed_output, order.output_units
    assert 0 < kept <= made <= kept + SIZE and kept % SIZE == 0
    delivered_at = order.review_by - order.review_window
    assert delivered_at <= order.deliver_by
    if ends == "reject":
        buyer.reject(stream)
    else:  # nothing is heard of it any more: the seller collects alone
        clock.spend(65)
        w.streams.sweep(buyer.chain.block_time())
        assert buyer.chain.w3.eth.get_transaction_count(buyer.address) == own
    due, whole = price(stream, kept), price(stream, made)
    paid = START - books(w, buyer)[0]
    assert paid == (due + (whole - due) // 2 if ends == "reject" else whole)
    assert paid >= due and whole - paid <= exposure(stream.offer.quote)["after_a_confirmation"]["seller"]


@pytest.mark.parametrize("seconds, before, code, calls", [(8.4, 4, "too_late", 0), (9.1, 0, "inference_failed", 1)],
                         ids=["started a second too late", "a model that is too slow"])
def test_beyond_what_was_planned_everything_goes_back(staged, monkeypatch, seconds, before, code, calls):
    """The same order, just beyond one limit or the other: no answer is sold, and the buyer has all its money at once."""
    w, buyer, stream, _ = slow_on_both_sides(staged, monkeypatch, 1, seconds, before)
    with pytest.raises(ProviderRefused) as refused:
        buyer.run(stream, wait=40)
    assert (refused.value.code, w.backend.calls, stream.end) == (code, calls, None)
    until(lambda: buyer.chain.order(stream.order_id).state == "Refunded")
    assert books(w, buyer) == [START, 0, 0, 0] and deliveries(w) == 0


@pytest.mark.parametrize("after", [0, 2])
def test_buyer_who_is_gone_after_reading(staged, after):
    """No message and no transaction of the buyer is needed once it has paid and confirmed."""
    w = staged(metered={**STEP, "confirm_wait": 1})
    buyer = silent(w.buyer(), after)
    stream = buyer.run(w.buy(buyer))
    own = buyer.chain.w3.eth.get_transaction_count(buyer.address)
    w.streams.sweep(buyer.chain.block_time())
    assert state(w, stream.order_id) == "done"  # not before the time for an objection is over
    w.advance(65)
    for _ in range(2):
        w.streams.sweep(buyer.chain.block_time())
    cost = price(stream, after * SIZE + SIZE)
    assert books(w, buyer) == [START - cost, cost - cost // 100, cost // 100, 0]
    assert buyer.chain.w3.eth.get_transaction_count(buyer.address) == own


def test_restart_while_waiting_for_the_last_word(staged):
    w = staged(metered={**STEP, "confirm_wait": 15}, backend=Writer(*PIECES[:2]))  # 10 characters
    buyer = silent(w.buyer(), 1)
    stream = w.buy(buyer)
    reader = reading(buyer, stream)
    until(lambda: stream.order_id in w.streams.ending)
    w.served.stop()
    w.service.store.close()
    old = w.streams
    w.open()
    w.streams.sweep(buyer.chain.block_time())
    order = buyer.chain.order(stream.order_id)
    assert (order.state, order.confirmed_output, order.output_units) == ("Delivered", 6, 10) and w.backend.calls == 1
    old.ending.clear()
    stream.url = w.url
    buyer.reject(stream)
    due, whole = price(stream, 6), price(stream, 10)
    assert START - books(w, buyer)[0] == due + (whole - due) // 2
    reader.join(1)
    with pytest.raises(sqlite3.ProgrammingError):
        old.store._all("SELECT 1")


# -- nobody is paid for its own word --------------------------------------------------------------------
def test_count_of_the_seller_alone_is_worth_one_step(staged):
    """Without a signature of this buyer over this text the contract accepts one step and no more."""
    w = staged(backend=Writer(TEXT[:SIZE]), metered={**STEP, "confirm_wait": 1})
    buyer = silent(w.buyer())
    stream = w.buy(buyer)
    chain, name = w.streams.chain, stream.order_id
    out = salted_digest("0x" + "11" * 32, TEXT)
    said = Progress(orderId=name, inputUnits=5, outputUnits=40, textDigest=out)
    forged = SignedProgress(progress=said, signature=sign(said, w.streams.escrow, chain.account))
    true = confirmation(w, buyer, stream, 6, TEXT[:6])
    grown = SignedProgress(progress=true.progress.model_copy(update={"outputUnits": 36}), signature=true.signature)
    for counts, confirmed in (((5, 40), None), ((5, 7), None), ((5, 40), forged), ((5, 40), grown), ((5, 13), true), ((101, 6), None)):
        with pytest.raises(ChainError):
            chain.deliver_use(name, out, *counts, confirmed)
    assert chain.order(name).state == "Funded"
    buyer.run(stream)
    assert units(stream.text) == SIZE


def test_word_of_the_buyer_alone_takes_nothing_confirmed_back(staged):
    w = staged()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    for counted in ((0, 0), (5, 39), (4, 40)):
        with pytest.raises(ChainError, match="BelowConfirmed"):
            buyer.chain.dispute(stream.order_id, *counted)
    with pytest.raises(ChainError):
        buyer.chain.close("refund", stream.order_id)
    buyer.reject(stream)
    assert START - books(w, buyer)[0] == price(stream, 40)


# -- the same for a fixed price -------------------------------------------------------------------------
def test_fixed_price_waits_for_the_blocks_too(rpc, tmp_path):
    w = fixed_world(rpc, tmp_path)
    w.restart(payment_blocks=3)
    only_wanted_blocks(w.chain)
    before = ask(w.chain, "evm_snapshot")
    purchase = w.buy()
    with pytest.raises(Refused, match="1 of the 3") as refused:
        w.provider.infer(purchase.sent)
    assert refused.value.code == "busy" and w.backend.calls == 0
    ask(w.chain, "evm_revert", before)
    mine(w.chain, 4)
    with pytest.raises(Refused, match="None on chain"):
        w.provider.infer(purchase.sent)
    assert w.backend.calls == 0
    again = w.buy()
    threading.Timer(1.5, mine, (w.chain, 2)).start()
    assert w.buyer.collect(again, 30).ok and w.backend.calls == 1


def test_fixed_price_delivery_taken_back_is_sent_again(rpc, tmp_path):
    w = fixed_world(rpc, tmp_path)
    purchase, before = w.buy(), []
    sent = w.provider.chain.deliver

    def deliver(*args):
        before.append(ask(w.chain, "evm_snapshot"))
        return sent(*args)
    w.provider.chain.deliver = deliver
    assert w.buyer.collect(purchase).ok
    was = w.chain.order(purchase.order_id)
    ask(w.chain, "evm_revert", before[0])
    for _ in range(3):
        w.provider.sweep()
    order = w.chain.order(purchase.order_id)
    assert (order.state, order.output_digest) == ("Delivered", was.output_digest) and w.backend.calls == 1 and len(before) == 2


def fixed_world(rpc, tmp_path):
    import conftest
    make = getattr(conftest.world, "__wrapped__", None) or conftest.world.__pytest_wrapped__.obj
    return make(rpc, tmp_path)
