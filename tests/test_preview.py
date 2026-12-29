"""Buyer's shield: what is paid is what was shown, one step may be looked at first, and every bad end has a way out."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import START
from metered_world import METERED, STEP, Writer, make_world
from test_streaming import until

from peercompute import devchain
from peercompute.api import Problem, Wish
from peercompute.buyer import BuyerError, ProviderRefused
from peercompute.chain import ChainError
from peercompute.metered import Tariff
from peercompute.protocol import ProtocolError, units

WORDS = "字" * 60
STAGED = {"metered": STEP, "staged": True}


def price(output):
    return 500 + 400 * output  # "hello", and each character of the answer


@pytest.fixture
def world(rpc, tmp_path):
    made = []

    def new(**more):
        made.append(make_world(rpc, tmp_path, devchain.deploy(rpc), **{**STAGED, "backend": Writer(*WORDS), **more}))
        return made[-1]

    yield new
    for w in made:
        w.close()


def shares(w, b):
    """What buyer, seller and maintenance have after the end. Nothing is left in the contract, nothing is lost."""
    balance = w.streams.chain.balance
    assert balance(w.streams.escrow) == 0 and balance(b.address) + balance(w.seller) + w.fees() == START
    return START - balance(b.address), balance(w.seller), w.fees()


def paid(cost):
    return cost, cost - cost // 100, cost // 100


def confirmations(b):
    """What the buyer's program sends, whatever becomes of it."""
    sent, call = [], b._base._call
    b._base._call = lambda method, url, body=None, **more: (
        sent.append(body["progress"]["outputUnits"]) if url.endswith("/confirm") else None, call(method, url, body, **more))[1]
    return sent


# -- one step first ---------------------------------------------------------------------------------
@pytest.mark.parametrize("decision, cost", [("confirm", price(6)), ("reject", price(6) // 2), ("claim", price(6))])
def test_without_a_word_it_ends_after_one_step(world, decision, cost):
    w = world()
    b = w.buyer()
    signed = confirmations(b)
    stream = b.run(w.buy(b, preview=True))
    assert (stream.text, stream.problems, signed, stream.signed) == (WORDS[:6], [], [], 0)
    view = b.view(stream)
    assert (view["state"], view["finish"], view["cost"], view["confirmed"]["cost"]) == ("Delivered", "unconfirmed", str(price(6)), "0")
    if decision == "claim":
        w.advance(w.config.offer.review_window + 1)
    b.reject(stream) if decision == "reject" else b.chain.close(decision, stream.order_id)
    assert shares(w, b) == paid(cost) and w.backend.calls == 1


def test_go_on_after_a_look(world):
    w = world()
    b = w.buyer()
    signed = confirmations(b)
    stream = w.buy(b, preview=True)
    before = b.view(stream)
    assert before["preview"] == {"state": "arriving", "characters": 6, "costs_at_most": str(price(6)), "patience": 3, "seconds_left": None}
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(b.run, stream)
        until(lambda: stream.asked_at)
        now = b.view(stream)
        assert now["actions"][0] == "continue" and now["preview"]["state"] == "waiting" and 0 <= now["preview"]["seconds_left"] <= 3
        assert int(now["if_ended_now"]["most"]) == price(6) and signed == [] and units(stream.text) == 6
        assert b.go_on(stream) and signed[0] == 6
        reading.result(20)
    assert stream.text == WORDS and b.view(stream)["confirmed"]["output"] == 60 and b.view(stream)["preview"] is None
    b.chain.close("confirm", stream.order_id)
    assert shares(w, b) == paid(price(60))


def test_after_going_on_the_budget_still_holds(world):
    w = world()
    b = w.buyer()
    stream = w.buy(b, preview=True, budget=price(20))
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(b.run, stream)
        until(lambda: stream.asked_at)
        b.go_on(stream)
        reading.result(20)
    assert units(stream.text) == 20 and b.view(stream)["cost"] == str(price(20))


def test_restart_does_not_count_as_a_word(world):
    """Closed page, ended program: whoever comes back has still confirmed nothing."""
    w = world(metered={**STEP, "confirm_wait": 6})
    b = w.buyer()
    stream = w.buy(b, preview=True)
    with pytest.raises((ConnectionError, ProviderRefused)):
        b.run(stream, wait=0.8)
    again = w.buyer()
    signed = confirmations(again)
    kept = again.record(stream.order_id)
    assert kept.preview is True and kept.signed == 0
    done = again.run(kept)
    assert signed == [] and done.text == WORDS[:6] and again.chain.order(done.order_id).confirmed_output == 0


@pytest.mark.parametrize("words", [4, 60])
def test_nobody_waits_when_there_is_nothing_more(world, words):
    w = world(metered={**STEP, "confirm_wait": 25}, backend=Writer(*WORDS[:words]))
    b = w.buyer()
    began = time.monotonic()
    stream = b.run(w.buy(b, preview=True, most=6 if words == 60 else 100), wait=20)  # shorter than a step, or cut at its end
    assert time.monotonic() - began < 15 and units(stream.text) == min(words, 6) and stream.signed == 0
    assert b.view(stream)["state"] == "Delivered"


def test_earlier_rule_has_no_preview_and_is_not_paid(world):
    w = world(staged=False, metered=METERED)
    b = w.buyer()
    with pytest.raises(BuyerError, match="preview needs"):
        w.buy(b, preview=True)
    assert b.chain.balance(b.address) == START and b.ids() == []


def test_records_without_a_preview_are_as_before(world):
    w = world()
    b = w.buyer()
    stream = b.run(w.buy(b))
    assert "preview" not in stream.to_json()
    with pytest.raises(BuyerError, match="no preview"):
        b.go_on(stream)


# -- what was shown is what is signed ---------------------------------------------------------------
@pytest.mark.parametrize("change, name", [
    ({"inputPrice": 8_100_000, "outputPrice": 0}, "input price"),  # the same total, but a short answer costs as much as a long one
    ({"outputPrice": 399_999}, "output price"), ({"step": 5}, "step"), ({"patience": 2}, "patience"),
    ({"reviewWindow": 10}, "review window"), ({"deliveryWindow": 86_400}, "delivery window")])
def test_quote_that_differs_from_the_announcement_is_not_paid(world, monkeypatch, change, name):
    from test_api import Desk, publish

    w = world()
    publish(w)
    made = w.streams._quote_type
    monkeypatch.setattr(w.streams, "_quote_type", lambda **said: made(**{**said, **change}))
    d = Desk(w)
    try:
        said = d.ask().json()
        assert said["error"]["code"] == "other_terms", said
        assert d.funded() == 0 and d.spent() == 0
        assert w.streams._rows("SELECT state FROM staged")[0]["state"] == "cancelled", "the slot is free for others"
    finally:
        d.close()
    announced = Tariff.agreed(w.service.info(), w.streams.escrow, "staged")
    quote = w.buyer("other").quote(w.url, w.seller, 5, 100, 10**8).quote
    assert announced.differs(quote) == name


def test_what_the_page_showed_must_still_hold(world):
    from test_api import Desk, publish

    w = world()
    publish(w)
    d = Desk(w)
    try:
        terms, tariff = w.config.terms.model_dump(), Tariff.agreed(w.service.info(), w.streams.escrow, "staged").public()
        for number, shown in enumerate((
                ({**terms, "model": "another"}, tariff), ({**terms, "quantization": "Q2"}, tariff), (terms, {**tariff, "input_price": "1"}),
                (terms, {**tariff, "review_window": 1}))):
            job = d.requests.begin(f"bad{number}", Wish("hello", max_spend=price(100), max_chars=100, shown=shown))
            job.done.wait(20)
            assert job.trouble.code == "other_terms" and job.order is None
        assert d.spent() == 0
        job = d.requests.begin("good", Wish("hello", max_spend=price(100), max_chars=100, shown=(terms, tariff)))
        job.done.wait(20)
        assert job.trouble is None and job.text == WORDS
    finally:
        d.close()


def test_from_the_page(world):
    from test_api import Page, publish

    w = world(metered={**STEP, "confirm_wait": 8}, delivery_window=120, inference_timeout=20)
    publish(w)
    page = Page(w)
    try:
        [row] = [r for r in page.said("POST", "pick", {"fresh": True})["rows"] if r["metered"]]
        key = "0123456789abcdef-page"
        body = {"key": key, "listing": row["node"], "prompt": "hello", "max_chars": 100, "max_spend": str(price(100)), "step": 6,
                "preview": True, "shown": [row["terms"], row["metered"]], "agreed": True}
        page.said("POST", "streams", body)
        view = until(lambda: (v := page.said("GET", "streams/request/" + key)["view"]) and v["preview"] and v["preview"]["state"] == "waiting" and v)
        assert view["confirmed"]["cost"] == "0"
        page.said("POST", f"streams/{view['order']}/continue", {"agreed": True})
        until(lambda: page.said("GET", "streams/request/" + key)["over"])
        assert page.said("GET", "streams/request/" + key)["text"] == WORDS
    finally:
        page.hall.close()


# -- ways out ---------------------------------------------------------------------------------------
def test_empty_answer_is_named_and_may_be_rejected(world):
    w = world(backend=Writer("  ", "\n"))
    b = w.buyer()
    stream = b.run(w.buy(b, preview=True))
    view = b.view(stream)
    assert view["answer"] == "empty" and view["if"]["reject"]["back"] == str(price(100) - price(3) // 2)
    b.reject(stream)
    assert shares(w, b) == paid(price(3) // 2)


def test_no_word_from_the_model_is_refunded(world):
    w = world(backend=Writer())
    b = w.buyer()
    stream = w.buy(b)
    with pytest.raises(ProviderRefused):
        b.run(stream)
    until(lambda: b.chain.order(stream.order_id).state == "Refunded")
    assert shares(w, b) == (0, 0, 0)


@pytest.mark.parametrize("begun", [False, True])
def test_vanished_seller_cannot_keep_the_money(world, begun):
    """The buyer needs nobody: not the seller's program, and not the market."""
    w = world()
    w.backend.gate_at = 8
    b = w.buyer()
    stream = w.buy(b)
    if begun:
        with pytest.raises((ConnectionError, ProviderRefused)):
            b.run(stream, wait=1)
        assert stream.confirmed >= 3
    w.served.stop()
    view = b.view(stream)
    assert "refund" not in view["actions"] and 0 < view["deliver_in"] <= w.config.offer.delivery_window
    with pytest.raises(ChainError, match="TooEarly"):
        b.chain.close("refund", stream.order_id)
    w.advance(w.config.offer.delivery_window + 1)
    assert b.view(stream)["actions"] == ["refund"]
    b.chain.close("refund", stream.order_id)
    assert shares(w, b) == (0, 0, 0) and b.view(stream)["back"] == str(price(100))


def test_seller_who_delivers_nothing_but_a_count(world):
    """It can claim one step without any confirmation. Whoever objects in time pays half of that, and never more."""
    w = world()
    b = w.buyer()
    stream = w.buy(b)
    with pytest.raises(ChainError, match="BeyondStep"):
        w.streams.chain.deliver_use(stream.order_id, "0x" + "11" * 32, 5, 7)
    w.streams.chain.deliver_use(stream.order_id, "0x" + "11" * 32, 5, 6)
    view = b.view(stream)
    assert view["answer"] is None and "reject" in view["actions"] and view["review_in"] > 0
    b.reject(stream)
    assert shares(w, b) == paid(price(6) // 2)


# -- for programs -----------------------------------------------------------------------------------
def test_programs_may_look_first(world):
    import json

    from test_api import Desk, publish

    w = world(metered={**STEP, "confirm_wait": 10}, delivery_window=120, inference_timeout=20)
    publish(w)
    d = Desk(w)
    try:
        assert d.ask("k0", peercompute={"preview": True}).json()["error"]["code"] == "invalid" and d.funded() == 0
        heard, last = "", None
        with d.http.stream("POST", "/v1/chat/completions", json=d.body(stream=True, peercompute={"preview": True}),
                           headers={"idempotency-key": "k1"}) as said:
            for line in said.iter_lines():
                if not line.startswith("data: {"):
                    continue
                last = json.loads(line[6:])
                heard += last["choices"][0]["delta"].get("content") or ""
                if (ours := last.get("peercompute")) and ours.get("preview"):
                    assert heard == WORDS[:6] and ours["preview"]["costs_at_most"] == str(price(6)) and ours["confirmed"]["output"] == 0
                    assert d.http.post(f"/v1/orders/{ours['order']}/continue").status_code == 200
        assert heard == WORDS and last["peercompute"]["cost"] == str(price(60))
        late = d.http.post(f"/v1/orders/{last['peercompute']['order']}/continue")
        assert late.status_code == 409
        with pytest.raises(Problem):
            d.requests.act(last["peercompute"]["order"], "continue")
    finally:
        d.close()
