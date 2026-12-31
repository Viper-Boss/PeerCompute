"""One order with a fixed price that is paid while somebody looks at it, see `Hall.order` in hall.py.

The look is held between two things that it reads, until the payment has gone on and, in some of them, the time for paying is over.
Whoever puts the two together says that nothing was paid. Nothing here waits for a fixed time. More: test_order_snapshot.py and
test_order_and_statement.py, and for orders by use test_stream_snapshot.py."""

import json
from dataclasses import FrozenInstanceError

import pytest
from conftest import PRICE
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count
from test_payment_states import ONE, TWO, mine, silent  # noqa: F401
from test_retry_wallet import purse  # noqa: F401
from test_stream_snapshot import LONG, ON_ITS_WAY, UNKNOWN, look_held, short, signed  # noqa: F401
from test_streaming import until

from peercompute.buyer import BuyerService
from peercompute.chain import Chain
from peercompute.hall import Job
from peercompute.local import read_private
from peercompute.statement import AMOUNTS

fixed = pytest.mark.parametrize(("by_use", "kind"), [("staged", "fixed")], indirect=["by_use"], ids=["fixed price"])
seen_in = pytest.mark.parametrize("where", ["list", "order"])
COST, NOTHING = str(PRICE), [None] * 5


def look(one, where):
    if where == "order":
        return one.hall.order(one.order)
    [found] = [o for o in one.hall.orders()["orders"] if o["order"] == one.order]
    return found


def money(one):
    said = one.said("GET", f"orders/{one.order}/money")
    return said["verdict"], said["why"], [said["amounts"][name] for name in AMOUNTS[2:]]


def ended(one, *phases):
    """This program has stopped paying."""
    until(lambda: one.hall.jobs[one.order].phase in phases)


def past_the_quote(one):
    until_ = int(json.loads(read_private(one.home / "orders" / f"{one.order}.json"))["offer"]["quote"]["expiresAt"])
    one.w.advance(max(1, until_ - one.chain.block_time() + 1))


def at_the_allowance(one, signed):  # noqa: F811
    """There is a record, and it says that no payment was sent."""
    signed.stop = "approve"
    one.yes(ONE)
    assert signed.there.wait(LONG)


def paid_once(one, signed):  # noqa: F811
    for _ in range(3):
        for where in ("list", "order"):
            now = look(one, where)["payment"]
            assert (now["state"], now["charged"]) == ("confirmed", COST)
        said = one.said("GET", f"orders/{one.order}/money")
        assert (said["verdict"], said["amounts"]["locked"], said["amounts"]["in_escrow"]) == ("open", COST, COST)
    assert signed == ["approve", "fund"] and one.funded() == 1 and count(one.chain, one.who) == 2 and len(one.runs) == 1


@pytest.fixture
def purses(purse):  # noqa: F811
    """`runs`: the orders with a fixed price for which the model was asked."""
    def new(kind):
        one = purse(kind)
        one.runs, generate = [], one.w.backend.generate
        one.w.backend.generate = lambda *a, **more: (one.runs.append(1), generate(*a, **more))[1]
        return one
    return new


@pytest.mark.parametrize("late", [False, True], ids=["in time", "quote over"])
@seen_in
@fixed
def test_in_a_block_meanwhile(purses, kind, where, late, signed, monkeypatch):  # noqa: F811
    """The chain knows nothing of the order. Then it is paid, and perhaps the time for paying passes before the clock is read."""
    one = purses(kind)
    at_the_allowance(one, signed)
    with look_held(one, monkeypatch, BuyerService, "order", lambda: look(one, where)) as answer:
        signed.go.set()
        ended(one, "received")
        if late:
            past_the_quote(one)
        held = answer()
    assert short(held) == ON_ITS_WAY and held["phase"] == "paying", "paid, so never a zero"
    paid_once(one, signed)


@seen_in
@fixed
def test_paid_since_there_was_no_record(purses, kind, where, signed, monkeypatch):  # noqa: F811
    """While the wallet is asked there is no record, and nothing was paid. By the time this is said there is one."""
    one = purses(kind)
    asked = one.begin(ONE)
    contract = one.hall.jobs[one.order].offer[0]
    with look_held(one, monkeypatch, contract, "block_time", lambda: look(one, where)) as answer:
        one.said("POST", "wallet/decide", {"id": asked["id"], "mark": asked["mark"], "agreed": True})
        ended(one, "received")
        held = answer()
    assert (held["payment"]["state"], held["payment"]["charged"]) == ("confirmed", COST)
    paid_once(one, signed)


@seen_in
@fixed
def test_perhaps_sent_and_then_too_late(purses, kind, where, signed, silent, monkeypatch):  # noqa: F811
    """Allowed, and by now perhaps sent: unknown until the last moment to pay is over. Only after that it is certain."""
    one = purses(kind)
    with silent(one.chain):
        one.yes(ONE)
        until(lambda: count(one.chain, one.who, "pending") == 1)
        with look_held(one, monkeypatch, BuyerService, "order", lambda: look(one, where)) as answer:
            mine(one.chain)  # the allowance
            until(lambda: count(one.chain, one.who, "pending") == 2)
            ended(one, "failed")
            held = answer()
        assert short(held) == ON_ITS_WAY and held["phase"] == "paying", "as of one moment, when it was worked on"
        for _ in range(3):
            assert short(look(one, "list")) == short(look(one, "order")) == UNKNOWN and money(one) == ("unknown", "maybe_paid", NOTHING)
        assert one.press(TWO, 409, prompt="another question")["order"] == one.order
        assert signed == ["approve", "fund"] and one.funded() == 0
        past_the_quote(one)  # the block with the payment comes too late, so the contract does not take it
        for _ in range(3):
            for found in (look(one, "list"), look(one, "order")):
                assert (found["payment"]["charged"], found["payment"]["code"], found["payment"]["final"]) == ("0", "expired", True)
            assert money(one) == ("unpaid", None, ["0"] * 5)
    assert signed == ["approve", "fund"] and one.funded() == 0 and one.quiet() and one.runs == []


@seen_in
@fixed
def test_the_chain_cannot_be_read(purses, kind, where, signed, monkeypatch):  # noqa: F811
    """Paid, and for a moment nobody answers: that is no zero either, at whichever of the questions it happens."""
    one = purses(kind)
    one.yes(ONE)
    ended(one, "received")

    def silence(*_):
        raise ConnectionError

    for place, name in ((BuyerService, "order"), (Chain, "block_time")):
        with monkeypatch.context() as change:
            change.setattr(place, name, silence)
            assert short(look(one, where)) == ("unknown", None, None, "look", False)
    paid_once(one, signed)


@seen_in
@fixed
def test_the_chain_cannot_be_read_and_nothing_was_sent(purses, kind, where, signed, monkeypatch):  # noqa: F811
    """While the wallet is asked nothing has left this program. That is certain without the chain, and it is not over."""
    one = purses(kind)
    one.begin(ONE)

    def silence(*_):
        raise ConnectionError

    with monkeypatch.context() as change:
        change.setattr(Chain, "block_time", silence)
        found = look(one, where)
        assert short(found) == ("not_authorised", None, "0", "wait", False) and found["phase"] == "paying"
    assert signed == one.runs == [] and one.funded() == 0


@seen_in
@fixed
def test_the_record_cannot_be_read_any_more(purses, kind, where, signed, monkeypatch):  # noqa: F811
    """When it is looked at once more it is damaged. It may say that a payment was sent, so that is unknown, and the list is there."""
    one = purses(kind)
    at_the_allowance(one, signed)
    file = one.home / "orders" / f"{one.order}.json"
    whole = file.read_bytes()
    with look_held(one, monkeypatch, BuyerService, "order", lambda: look(one, where)) as answer:
        file.write_bytes(b"{")
        held = answer()
    assert short(held) == ON_ITS_WAY
    file.write_bytes(whole)
    signed.go.set()
    ended(one, "received")
    paid_once(one, signed)


def test_a_job_is_replaced_and_never_changed():
    """So whoever has got one has what was true at one moment."""
    with pytest.raises(FrozenInstanceError):
        Job("paying").phase = "failed"
