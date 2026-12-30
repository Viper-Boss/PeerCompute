"""What leaves the buyer's computer when a result is asked for again, and what is shown if it is not the real one.

The question is sent only to start an order that was certainly not started. Requests are recorded by path and by
the names of their fields, never by content.
"""

import json
from threading import Event, Thread

import pytest
from conftest import PRICE, START, URL
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from peercompute import cli
from peercompute.buyer import BuyerError, ProviderRefused, stored_purchase
from peercompute.chain import ChainError
from peercompute.provider import public_app

QUESTION, FALSE = "a private question", "FALSE-ANSWER-5d1c"
SETTLED, FUNDED, REFUNDED = (START - PRICE, PRICE, 0), (START - PRICE, 0, PRICE), (START, 0, 0)


@pytest.fixture
def wire(world):
    """Records requests and can answer some of them itself."""
    class Wire:
        def __init__(self):
            self.sent, self.script, self.change = [], [], None

        def stream(self, method, url, **options):
            body = options.get("json") or {}
            path = url.removeprefix(URL).split("/")[2]
            assert ("prompt" in body) == (path == "inference") == (QUESTION in json.dumps(body))
            self.sent.append(path)
            if self.script and self.script[0][0] == path:
                _, action = self.script.pop(0)
                if isinstance(action, Exception):
                    raise action
                if callable(action):
                    action()
                else:
                    return Reply(503, {"error": action, "message": ""})
            reply = world.http.stream(method, url, **options)
            return Changed(reply, self.change) if self.change and path in ("result", "inference") else reply

    world.buyer.http = found = Wire()
    return found


class Reply:
    def __init__(self, status_code, body):
        self.status_code, self.body = status_code, body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_bytes(self):
        yield json.dumps(self.body).encode()


class Changed:
    """The seller's answer with another text in it."""

    def __init__(self, reply, text):
        self.reply, self.text = reply, text

    def __enter__(self):
        with self.reply as response:
            body = json.loads(b"".join(response.iter_bytes()))
            if "output" in body:
                body["output"] = self.text
            return Reply(response.status_code, body)

    def __exit__(self, *_):
        pass


def bought(world):
    return world.buyer.fund(URL, world.buyer.request_offer(URL, PRICE), QUESTION, 32)


def delivered(world):
    purchase = bought(world)
    assert world.http.post("/v0/inference", json=purchase.sent.model_dump()).status_code == 200
    return purchase


def sent_by(world, address):
    return world.chain.w3.eth.get_transaction_count(address)


@pytest.mark.parametrize("known", ["reply lost", "stored", "settled"])
def test_question_is_not_repeated_for_a_finished_answer(world, wire, known):
    purchase = delivered(world)
    if known != "reply lost":
        assert world.buyer.collect(purchase, wait=5).ok
    if known == "settled":
        world.buyer.close("confirm", purchase.order_id)
    wire.sent.clear()
    before = sent_by(world, world.buyer_address), sent_by(world, world.seller)
    assert world.buyer.collect(world.buyer.load(purchase.order_id), wait=5).ok
    assert wire.sent == ["result"] and world.backend.calls == 1
    assert (sent_by(world, world.buyer_address), sent_by(world, world.seller)) == before
    assert world.balances() == (SETTLED if known == "settled" else FUNDED)


@pytest.mark.parametrize("ending", ["refunded", "erased"])
def test_question_is_not_repeated_when_there_is_nothing_to_get(world, wire, ending):
    if ending == "refunded":
        purchase = bought(world)
        world.provider.pause()
        world.provider.sweep()
        world.provider.store.note_payments({purchase.order_id: 1})
        world.provider.sweep()
    else:
        purchase = delivered(world)
        world.buyer.close("confirm", purchase.order_id)
        world.provider.sweep()
        world.advance(200)
        world.provider.sweep()
    wire.sent.clear()
    with pytest.raises(ProviderRefused, match="inference_failed" if ending == "refunded" else "erased"):
        world.buyer.collect(purchase, wait=5)
    assert wire.sent == ["result"] and world.balances() == (REFUNDED if ending == "refunded" else SETTLED)


def test_paid_order_that_never_started_is_started_once(world, wire):
    purchase = bought(world)
    before = sent_by(world, world.buyer_address), sent_by(world, world.seller)
    wire.sent.clear()
    assert world.buyer.collect(purchase, wait=5).ok
    assert wire.sent == ["result", "inference"] and world.backend.calls == 1
    assert (sent_by(world, world.buyer_address), sent_by(world, world.seller)) == (before[0], before[1] + 1)


@pytest.mark.parametrize("trouble", ["chain_unavailable", "rate_limited", ConnectionError("lost")])
@pytest.mark.parametrize("started", [False, True])
def test_unclear_answer_to_the_question_is_followed_by_asking_for_the_result(world, wire, started, trouble):
    """`started`: the seller did get the question, only its answer was lost."""
    purchase = bought(world)
    wire.sent.clear()

    def lost():
        if started:
            assert world.http.post("/v0/inference", json=purchase.sent.model_dump()).status_code == 200
        if isinstance(trouble, Exception):
            raise trouble

    if isinstance(trouble, Exception):
        wire.script = [("inference", lost)]
    else:
        if started:
            assert world.http.post("/v0/inference", json=purchase.sent.model_dump()).status_code == 200
            wire.script = [("result", trouble), ("result", trouble)]
        else:
            wire.script = [("inference", trouble)]
    assert world.buyer.collect(purchase, wait=10).ok and world.backend.calls == 1
    repeated = {(False, False): ["result", "inference", "result", "inference"],
                (False, True): ["result", "inference", "result", "inference"],
                (True, False): ["result", "result", "result"], (True, True): ["result", "inference", "result"]}
    assert wire.sent == repeated[started, isinstance(trouble, Exception)]


def test_fetch_while_the_model_is_busy_with_it(world, wire, monkeypatch):
    """Running, then a moment without chain, then the result: the question went out before, and never again."""
    entered, go, generate = Event(), Event(), world.backend.generate

    def slow(*args):
        entered.set()
        go.wait(20)
        return generate(*args)

    monkeypatch.setattr(world.backend, "generate", slow)
    purchase = bought(world)
    other = TestClient(public_app(world.provider), base_url=URL)
    first = Thread(target=lambda: other.post("/v0/inference", json=purchase.sent.model_dump()))
    first.start()
    assert entered.wait(10)
    wire.sent.clear()

    def finish():
        go.set()
        first.join()

    # The first answer, "running", is the seller's own. Then a moment without chain, then the model is done.
    wire.script = [("result", lambda: None), ("result", "chain_unavailable"), ("result", finish)]
    assert world.buyer.collect(purchase, wait=15).ok
    assert wire.sent == ["result"] * 3 and world.backend.calls == 1


def test_busy_seller_is_asked_again(world, wire):
    purchase = bought(world)
    wire.sent.clear()
    wire.script = [("inference", "busy")]
    assert world.buyer.collect(purchase, wait=10).ok
    assert wire.sent == ["result", "inference", "inference"] and world.backend.calls == 1


@pytest.mark.parametrize("why", ["refunded", "late", "no chain", "unknown"])
def test_question_stays_here_if_the_order_cannot_go_on(world, wire, monkeypatch, why):
    purchase = bought(world)
    wire.sent.clear()
    if why in ("refunded", "late"):
        world.advance(65)
    if why == "refunded":
        world.buyer.close("refund", purchase.order_id)
    with monkeypatch.context() as patch:
        if why == "no chain":
            def down(_):
                raise ChainError("down")
            patch.setattr(world.buyer.chain, "order", down)
        if why == "unknown":
            order = world.buyer.chain.order(purchase.order_id)
            patch.setattr(world.buyer.chain, "order", lambda _: type(order)(**{**vars(order), "state": "None"}))
        with pytest.raises(BuyerError, match="your question was not sent again"):
            world.buyer.collect(purchase, wait=5)
    assert wire.sent == ["result"] and world.backend.calls == 0


# -- what is shown ----------------------------------------------------------------------------------
@pytest.fixture
def run(world, wire, monkeypatch):
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    return lambda *args: CliRunner().invoke(cli.app, ["buyer", *map(str, args)])


@pytest.mark.parametrize("case", ["first fetch", "good copy stored", "buy --yes"])
def test_answer_that_fails_the_checks_is_not_shown(world, wire, run, case):
    good = None
    if case == "buy --yes":
        wire.change = FALSE
        done = run("buy", URL, "--max-spend", PRICE, "--prompt", QUESTION, "--max-tokens", 32, "--yes")
        [order_id] = world.buyer.list_ids()
    else:
        order_id = delivered(world).order_id
        if case == "good copy stored":
            assert run("fetch", order_id).exit_code == 0
            good = stored_purchase(world.buyer_home, order_id).delivery
        wire.change = FALSE
        done = run("fetch", order_id)
    said = done.stdout + done.stderr
    assert done.exit_code == 3 and FALSE not in said and "--- result ---" not in said
    assert "FAILED: output digest does not match" in said and "review deadline" in said
    for choice in ("buyer fetch", "buyer confirm", "buyer reject"):
        assert choice in said
    record = stored_purchase(world.buyer_home, order_id)
    assert record.delivery_ok is (case == "good copy stored") and (good is None or record.delivery == good)
    assert ("--show` shows it without any network" in said) is (case == "good copy stored")
    assert world.chain.order(order_id).state == "Delivered" and world.balances() == FUNDED

    wire.change = None
    done = run("fetch", order_id)
    assert done.exit_code == 0 and "--- result ---" in done.stdout and "consistency checks: passed" in done.stdout
    assert stored_purchase(world.buyer_home, order_id).delivery_ok is True and world.backend.calls == 1
