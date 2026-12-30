"""Answers paid by use and confirmed in steps: what either side can lose is limited, and the money always adds up."""

import json
import threading
import time

import pytest
from conftest import START
from metered_world import STEP, Writer, make_world

from peercompute import devchain
from peercompute.buyer import BuyerError, ProviderRefused
from peercompute.chain import Chain, ChainError, Deployment
from peercompute.metered import Tariff
from peercompute.protocol import (
    FINISH,
    Progress,
    ProtocolError,
    SignedProgress,
    charge,
    exposure,
    fee_on,
    salted_digest,
    sign,
    units,
)
from peercompute.provider import Refused

PIECES = [f"{n}🙂你好。" for n in range(8)]  # 40 characters
TEXT = "".join(PIECES)
SIZE = STEP["step_chars"]


@pytest.fixture
def world(rpc, tmp_path):
    made = []

    def new(**more):
        more = {"backend": Writer(*PIECES), "metered": STEP, "staged": True, **more}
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


def price(stream, output, question=None):
    return charge(stream.offer.quote, units(stream.sent.prompt) if question is None else question, output)


def books(w, buyer, held=0):
    """What the buyer paid is what the seller, the maintenance address and the contract got. Nothing else exists."""
    chain = w.streams.chain
    parts = [chain.balance(a) for a in (buyer.address, w.seller, w.deployment.maintenance, w.streams.escrow)]
    assert parts[3] == held and sum(parts) == START, parts
    return parts


def confirmation(w, buyer, stream, length, text=None, question=None):
    text = stream.text[:length] if text is None else text
    said = Progress(orderId=stream.order_id, inputUnits=units(stream.sent.prompt) if question is None else question, outputUnits=length,
                    textDigest=salted_digest(stream.sent.prompt_salt, text))
    return SignedProgress(progress=said, signature=sign(said, w.streams.escrow, buyer.chain.account))


def silent(buyer, after=0):
    """A buyer who reads everything and confirms no more than so many times."""
    said, left = buyer._received, [after]

    def receive(stream, asked=False):
        if asked and left[0] > 0:
            left[0] -= 1
            said(stream, True)
    buyer._received = receive
    return buyer


# -- as agreed ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("market", [True, False])
def test_read_confirmed_and_paid(world, market):
    w = world(market=market)
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    assert (stream.text, stream.problems) == (TEXT, []) and stream.confirmed == 40
    order = buyer.chain.order(stream.order_id)
    assert (order.output_units, order.confirmed_output, order.confirmed_input, order.step) == (40, 40, 5, SIZE)
    said = buyer.view(stream)
    assert said["rule"] == "staged" and said["confirmed"] == {"input": 5, "output": 40, "cost": str(price(stream, 40))}
    assert said["count_differs"] is False and "dispute" not in said["actions"]
    buyer.chain.close("confirm", stream.order_id)
    cost = price(stream, 40)
    fee = cost // 100 if market else 0
    assert books(w, buyer) == [START - cost, cost - fee, fee, 0]


def test_nothing_readable_on_the_chain_and_little_in_the_status(world):
    w = world()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer, prompt="geheim 秘密"))
    w3 = buyer.chain.w3
    data = b"".join(bytes(t["input"]) for n in range(w3.eth.block_number + 1) for t in w3.eth.get_block(n, True)["transactions"])
    data += b"".join(bytes(e["data"]) for e in w3.eth.get_logs({"fromBlock": 0}))
    for word in ("geheim", "秘密", "🙂", "你好", "cl100"):
        assert word.encode() not in data
    assert "geheim" not in json.dumps(w.streams.status()) and "你好" not in json.dumps(w.streams.status(), ensure_ascii=False)
    assert "geheim" not in json.dumps(buyer.view(stream))


def test_both_rules_are_offered_and_the_buyer_takes_the_better_one(world):
    w = world()
    info = w.service.info()
    assert info["staged"]["step"] == SIZE and "step" not in info["metered"]
    found = Tariff.best(info, w.deployment)
    assert (found.step, found.patience, found.escrow) == (SIZE, STEP["confirm_wait"], w.deployment.staged_market)
    old = w.buyer("old", staged=False)
    stream = old.run(w.buy(old, most=20))
    assert stream.text == TEXT[:20] and old.view(stream)["rule"] == "metered"
    assert old.chain.deployment.escrow == w.deployment.metered_market != w.deployment.staged_market


def test_seller_may_drop_the_earlier_rule(world):
    w = world(metered={**STEP, "earlier_rule": False})
    info = w.service.info()
    assert "metered" not in info and Tariff.best(info, w.deployment).step == SIZE
    old = w.buyer("old", staged=False)
    with pytest.raises(BuyerError):
        w.buy(old)


@pytest.mark.parametrize("change, problem", [
    ({"step": 0}, "size of a step"), ({"patience": 0}, "time"), ({"patience": 60}, "time"), ({"node": "0x" + "12" * 32}, "node")])
def test_quote_with_other_rules_is_not_signed_for(world, monkeypatch, change, problem):
    w = world()
    rule = w.streams._rule
    monkeypatch.setattr(w.streams, "_rule", lambda: {**rule(), **change})
    buyer = w.buyer()
    with pytest.raises(ProtocolError, match=problem):
        w.buy(buyer)
    assert buyer.chain.balance(buyer.address) == START


# -- one side is not honest --------------------------------------------------------------------------
@pytest.mark.parametrize("after", [0, 1, 3])
def test_buyer_who_reads_on_and_confirms_no_more(world, after):
    """The seller stops one step later. What it can lose is half a step, however long the answer could have been."""
    w = world(metered={**STEP, "confirm_wait": 1})
    buyer = silent(w.buyer(), after)
    stream = buyer.run(w.buy(buyer))
    confirmed = after * SIZE
    assert stream.end.receipt.finish == 3 and units(stream.text) == confirmed + SIZE and w.backend.calls == 1
    order = buyer.chain.order(stream.order_id)
    assert (order.confirmed_output, order.output_units) == (confirmed, confirmed + SIZE)
    if after:  # and nothing below that counts
        with pytest.raises(ChainError, match="BelowConfirmed"):
            buyer.chain.dispute(stream.order_id, 0, 0)
    buyer.reject(stream)
    due, whole = price(stream, confirmed) if after else 0, price(stream, confirmed + SIZE)
    gross = due + (whole - due) // 2
    left, seller, fee, _ = books(w, buyer)
    assert (START - left, seller + fee) == (gross, gross)
    limit = exposure(stream.offer.quote)["after_a_confirmation" if after else "before_first_confirmation"]["seller"]
    assert whole - gross <= limit


@pytest.mark.parametrize("remembered", [None, (5, 12)])  # the second: an older copy of the buyer's record
def test_seller_who_counts_more(world, monkeypatch, remembered):
    """More than a step is refused by the contract, and of a step the buyer who objects in time loses half."""
    w = world()
    buyer = w.buyer()
    sent = w.streams.chain.deliver_use
    refused = []

    def more(order_id, output, used_in, used_out, said):
        try:
            sent(order_id, output, used_in, used_out + SIZE + 1, said)
        except ChainError as error:
            refused.append(str(error))
        return sent(order_id, output, used_in, used_out + SIZE, said)

    monkeypatch.setattr(w.streams.chain, "deliver_use", more)
    stream = buyer.run(w.buy(buyer))
    assert "BeyondStep" in refused[0]
    said = buyer.view(stream)
    assert said["count_differs"] and said["reported"]["output"] == 46 and said["confirmed"]["output"] == 40
    buyer.dispute(stream, remembered)
    left, seller, fee, _ = books(w, buyer)
    over = START - left - price(stream, 40)
    assert 0 < over <= exposure(stream.offer.quote)["after_a_confirmation"]["buyer"]
    assert seller + fee == START - left


def test_confirmations_that_do_not_fit(world):
    w = world(max_concurrency=2)
    w.backend.gate_at = 1
    buyer, stranger = silent(w.buyer()), w.buyer("stranger")
    stream, other = w.buy(buyer), w.buy(buyer, prompt="other")
    buyer._start(stream)
    until(lambda: w.streams.live.get(stream.order_id) and w.streams.live[stream.order_id].text)
    text = PIECES[0]
    n = units(text)
    for sent, code in (
            (confirmation(w, stranger, stream, n, text), "bad_signature"), (confirmation(w, buyer, stream, n, "x" * n), "other_text"),
            (confirmation(w, buyer, stream, n + 1, text + "x"), "other_text"), (confirmation(w, buyer, stream, n, text, 4), "other_text")):
        with pytest.raises(Refused) as error:
            w.streams.confirm(sent)
        assert error.value.code == code
    assert w.streams.live[stream.order_id].confirmed == 0
    assert w.streams.confirm(confirmation(w, buyer, stream, n, text)) == {"confirmed": n, "over": False}
    assert w.streams.confirm(confirmation(w, buyer, stream, 2, text[:2]))["confirmed"] == n, "an older one takes nothing back"
    taken = SignedProgress.model_validate_json(w.streams._row(stream.order_id)["progress"])
    moved = taken.model_copy(update={"progress": taken.progress.model_copy(update={"orderId": other.order_id})})
    with pytest.raises(Refused):
        w.streams.confirm(moved)
    w.backend.go.set()


def test_another_text_after_the_end_changes_nothing(world):
    """It is not refused with a reason as before the end, but nothing of it is taken either."""
    w = world()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    kept = w.streams._row(stream.order_id)["progress"]
    until(lambda: stream.order_id not in w.streams.live and stream.order_id not in w.streams.ending)
    assert w.streams.confirm(confirmation(w, buyer, stream, 40, "x" * 40)) == {"confirmed": 40, "over": True}
    assert w.streams._row(stream.order_id)["progress"] == kept


# -- the network, and the programs -------------------------------------------------------------------
@pytest.mark.parametrize("lose", [["request"] * 3, ["answer"] * 3, ["request", None, "answer", "answer", None, "request"]])
def test_lost_confirmations_are_made_again(world, lose):
    # The seller asks again after 1 s, 2 s and so on. Its patience must be longer than that takes on a busy computer: a buyer
    # who is silent for `confirm_wait` gets a shorter answer, see test_api.py, and that is not what is tested here.
    w = world(metered={**STEP, "confirm_wait": 15})
    buyer = w.buyer(lose=lose)
    stream = buyer.run(w.buy(buyer))
    assert FINISH[stream.end.receipt.finish] == "complete"
    assert (stream.text, stream.problems, w.backend.calls) == (TEXT, [], 1) and not buyer.wire.lose
    order = buyer.chain.order(stream.order_id)
    assert (order.output_units, order.confirmed_output) == (40, 40)
    buyer.chain.close("confirm", stream.order_id)
    assert START - books(w, buyer)[0] == price(stream, 40)


def test_sweeper_does_not_deliver_before_the_last_confirmation(world, monkeypatch):
    """The regular round over all orders comes just when the answer is written, but its end is not confirmed yet."""
    w, swept = world(), threading.Event()
    confirm, last_word = w.streams.confirm, w.streams._last_word

    def late(sent):
        assert sent.progress.outputUnits < 40 or swept.wait(10)
        return confirm(sent)

    def meanwhile(order_id, *more):
        w.streams.sweep(w.streams.chain.block_time())
        swept.set()
        last_word(order_id, *more)

    monkeypatch.setattr(w.streams, "confirm", late)
    monkeypatch.setattr(w.streams, "_last_word", meanwhile)
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer), wait=30)
    order = buyer.chain.order(stream.order_id)
    assert swept.is_set() and (order.output_units, order.confirmed_output) == (40, 40)


def test_lost_connections_and_confirmations_together(world):
    # Six cuts (each with a 0.5 s reconnect pause) plus lost confirmations can exceed the 3 s default confirm_wait on a busy host.
    w = world(metered={**STEP, "confirm_wait": 15})
    buyer = w.buyer(cuts=[1, 0, 2, 1, 0, 3], lose=["answer", "request", None, "answer"])
    heard = []
    stream = buyer.run(w.buy(buyer), heard.append)
    assert FINISH[stream.end.receipt.finish] == "complete"
    assert "".join(heard) == stream.text == TEXT and stream.reconnects >= 4 and w.backend.calls == 1 and stream.problems == []
    assert not buyer.wire.cuts and not buyer.wire.lose
    order = buyer.chain.order(stream.order_id)
    assert (order.output_units, order.confirmed_output) == (40, 40)
    buyer.chain.close("confirm", stream.order_id)
    assert START - books(w, buyer)[0] == price(stream, 40)


def test_unconfirmed_timeout_bills_actual_output_only_with_exact_callbacks(world):
    """A wait timeout stops one step beyond confirmed progress, keeps callbacks exact, and bills only actual output."""
    w = world(metered={**STEP, "confirm_wait": 1})
    buyer = silent(w.buyer(), after=1)
    heard = []
    stream = buyer.run(w.buy(buyer), heard.append)
    assert FINISH[stream.end.receipt.finish] == "unconfirmed"
    assert "".join(heard) == stream.text == TEXT[:2 * SIZE]
    assert stream.problems == [] and w.backend.calls == 1
    order = buyer.chain.order(stream.order_id)
    assert (order.confirmed_output, order.output_units) == (SIZE, 2 * SIZE)
    buyer.chain.close("confirm", stream.order_id)
    assert START - books(w, buyer)[0] == price(stream, 2 * SIZE) < price(stream, len(TEXT))


def test_buyer_whose_program_ends_and_comes_back(world):
    w = world(metered={**STEP, "confirm_wait": 1})
    buyer = w.buyer()
    stream = w.buy(buyer, key="k")
    buyer._start(stream)  # and then it is gone
    until(lambda: state(w, stream.order_id) == "done" and buyer.chain.order(stream.order_id).state == "Delivered")
    again = w.buyer()
    found = again.run(again.record(stream.order_id))
    assert found.text == TEXT[:SIZE] and found.end.receipt.finish == 3 and found.problems == []
    said = again.view(found)
    assert said["finish"] == "unconfirmed" and said["confirmed"]["output"] == 0 and w.backend.calls == 1
    again.chain.close("confirm", stream.order_id)
    assert START - books(w, again)[0] == price(stream, SIZE), "no more than what was written"


def test_buyer_who_comes_back_in_time_gets_all(world):
    w = world(metered={**STEP, "confirm_wait": 10})
    buyer = w.buyer()
    stream = w.buy(buyer, key="k")
    buyer._start(stream)
    until(lambda: w.streams.live.get(stream.order_id) and w.streams.live[stream.order_id].wanted)
    again = w.buyer()
    found = again.run(again.record(stream.order_id))
    assert (found.text, found.problems, found.confirmed) == (TEXT, [], 40) and w.backend.calls == 1


def test_stopped_before_the_start_and_in_the_middle(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer.stop(stream)
    until(lambda: buyer.chain.order(stream.order_id).state == "Refunded")
    assert books(w, buyer) == [START, 0, 0, 0]
    buyer.stop(stream)  # once more changes nothing
    second = w.buy(buyer, prompt="again")
    w.backend.gate_at = 4
    reader = threading.Thread(target=buyer.run, args=(second,))
    reader.start()
    until(lambda: units(second.text) >= 18)
    buyer.stop(second)
    w.backend.go.set()
    reader.join(20)
    assert second.end.receipt.finish == 2 and second.problems == []
    buyer.chain.close("confirm", second.order_id)
    with pytest.raises(ChainError):
        buyer.chain.close("confirm", second.order_id)
    assert START - books(w, buyer)[0] == price(second, units(second.text))


def test_stopped_while_the_seller_waits_for_a_confirmation(world):
    w = world(metered={**STEP, "confirm_wait": 20})
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer._start(stream)
    until(lambda: w.streams.live.get(stream.order_id) and w.streams.live[stream.order_id].wanted)
    began = time.monotonic()
    buyer.stop(stream)
    buyer.run(stream)
    assert stream.end.receipt.finish == 2 and units(stream.text) == SIZE and time.monotonic() - began < 10


def test_the_same_request_again_pays_and_runs_once(world):
    w = world()
    buyer = w.buyer()
    offer = buyer.quote(w.url, w.seller, 5, 100, 10_000_000)
    streams = [buyer.buy(w.url, offer, "hello") for _ in range(3)]
    assert len({s.order_id for s in streams}) == 1
    for stream in streams:
        buyer.run(stream)
    assert w.backend.calls == 1 and [s.text for s in streams] == [TEXT] * 3
    books(w, buyer, held=offer.cap)


@pytest.mark.parametrize("confirmed", [False, True])
def test_seller_that_breaks_down_gives_everything_back(world, confirmed):
    w = world()
    w.backend.fail_at = 4 if confirmed else 0
    buyer = w.buyer()
    stream = w.buy(buyer)
    with pytest.raises(ProviderRefused):
        buyer.run(stream)
    assert (stream.confirmed > 0) is confirmed
    until(lambda: buyer.chain.order(stream.order_id).state == "Refunded")
    assert books(w, buyer) == [START, 0, 0, 0]
    for _ in range(2):
        w.streams.sweep(buyer.chain.block_time())
        with pytest.raises(ChainError):
            buyer.chain.close("refund", stream.order_id)
    assert books(w, buyer) == [START, 0, 0, 0]


def test_restart_of_the_seller_in_the_middle_never_runs_again(world):
    w = world()
    w.backend.gate_at = 4
    buyer = w.buyer()
    stream = w.buy(buyer)

    def read():
        with pytest.raises((ProviderRefused, BuyerError, ConnectionError)):
            buyer.run(stream, wait=20)
    reader = threading.Thread(target=read)
    reader.start()
    until(lambda: stream.confirmed >= 15)
    w.served.stop()
    w.service.store.close()  # the answer it was writing can no longer be kept
    w.backend.go.set()
    w.open()
    w.streams.sweep(buyer.chain.block_time())
    reader.join(30)
    assert buyer.chain.order(stream.order_id).state == "Refunded" and w.backend.calls == 1
    assert books(w, buyer) == [START, 0, 0, 0]


def test_delivery_after_a_restart_shows_the_last_confirmation(world, monkeypatch):
    w = world()

    def broken(*_):
        raise ConnectionError
    monkeypatch.setattr(w.streams.chain, "deliver_use", broken)
    buyer = w.buyer()
    stream = w.buy(buyer)
    reader = threading.Thread(target=buyer.run, args=(stream,))
    reader.start()
    until(lambda: state(w, stream.order_id) == "done" and stream.confirmed == 40)
    w.close()
    w.open()
    for _ in range(3):
        w.streams.sweep(buyer.chain.block_time())
    buyer.http = None
    order = buyer.chain.order(stream.order_id)
    assert (order.state, order.confirmed_output, w.backend.calls) == ("Delivered", 40, 1)
    assert len(w.streams.chain.escrow.events.Delivered.get_logs(from_block=0)) == 1
    stream.url = w.url  # the same seller at its new port
    reader.join(40)


def test_payment_that_nobody_starts_goes_back_once(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    with pytest.raises(ChainError):
        buyer.chain.close("refund", stream.order_id)
    w.advance(100)
    w.streams.sweep(buyer.chain.block_time())
    with pytest.raises(ChainError):
        buyer.chain.close("refund", stream.order_id)
    assert books(w, buyer) == [START, 0, 0, 0]


def test_silence_after_the_delivery_pays_once(world):
    w = world()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    w.advance(100)
    for _ in range(2):
        w.streams.sweep(buyer.chain.block_time())
    assert state(w, stream.order_id) == "closed" and START - books(w, buyer)[0] == price(stream, 40)
    with pytest.raises(ChainError):
        buyer.reject(stream)


def test_figures_for_the_seller(world):
    w = world()
    w.backend.gate_at = 4
    buyer = w.buyer()
    stream = w.buy(buyer)
    reader = threading.Thread(target=buyer.run, args=(stream,))
    reader.start()
    until(lambda: stream.confirmed >= 15)
    [row] = w.streams.status()["orders"]
    assert row["confirmed_units"] >= 15 and int(row["secured"]) == price(stream, row["confirmed_units"])
    assert int(row["at_risk"]) == exposure(stream.offer.quote)["after_a_confirmation"]["seller"]
    w.backend.go.set()
    reader.join(20)


def test_deployment_of_an_earlier_version_keeps_the_earlier_rule(world, tmp_path):
    w = world(staged=False)
    w.deployment.save(tmp_path / "five.json", 5)
    old = Deployment.load(tmp_path / "five.json")
    assert old.staged is None and old.metered_market and Chain(w.rpc, old, w.service.chain.account).market().staged() is None
    w.close()
    w.deployment = old
    from peercompute.provider import ProviderService, public_app  # noqa: F401
    from peercompute.store import Store
    service = ProviderService(w.config, Chain(w.rpc, old, w.service.chain.account).market(), w.backend, Store(tmp_path / "x.sqlite"))
    try:
        assert "staged" not in service.info() and "metered" in service.info() and service.staged is None
    finally:
        service.store.close()
    w.open()


def test_exposure_is_the_split_of_the_contract(world):
    w = world()
    quote = w.buyer().quote(w.url, w.seller, 5, 100, 10_000_000).quote
    found = exposure(quote)
    step = -(-quote.outputPrice * SIZE // 1000)
    assert found["after_a_confirmation"] == {"buyer": step // 2, "buyer_silent": step, "seller": step - step // 2}
    assert found["before_first_confirmation"]["buyer_silent"] == charge(quote, 5, SIZE)
    assert fee_on(step, 100) == step // 100


def test_nothing_is_started_without_the_owner(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    w.service.owner_reachable = lambda: False
    with pytest.raises(ProviderRefused):
        buyer._start(stream)
    assert w.backend.calls == 0 and w.service.paused and books(w, buyer)[0] == START
