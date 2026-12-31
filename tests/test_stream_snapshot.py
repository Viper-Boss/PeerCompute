"""One order paid by use that changes while somebody looks at the list, see `Requests.view` in api.py.

The look is held right after it has read one thing, until the payment has gone on: what it has is old by then, and what it reads next is
new. Nothing here waits for a fixed time. The same for a fixed price: test_order_snapshot.py and test_order_and_statement.py."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count
from test_payment_states import CAP, ONE, TWO, mine, silent  # noqa: F401
from test_retry_wallet import purse  # noqa: F401
from test_streaming import until

from peercompute.statement import AMOUNTS
from peercompute.wallet import WalletAccount

LONG = 20
each = pytest.mark.parametrize(("by_use", "kind"), [("staged", "use"), ("metered", "use")], indirect=["by_use"], ids=["steps", "earlier rule"])


def short(found):
    p = found["payment"]
    return p["state"], p["about"], p["charged"], p["next"], p["final"]


ON_ITS_WAY = "unknown", "payment", None, "wait", False
UNKNOWN = "unknown", "payment", None, "look", False
UNPAID = "authorised_unpaid", None, "0", "order_again", True


class Signed(list):
    """What the wallet was asked to sign. At `stop` it has come to that transaction and waits for `go`; `gone`: then it is not there."""

    stop, gone = None, False

    def __init__(self):
        super().__init__()
        self.there, self.go = threading.Event(), threading.Event()


@pytest.fixture
def signed(monkeypatch):
    made, real = Signed(), WalletAccount.sign_transaction

    def sign(self, tx):
        made.append("approve" if tx["data"].startswith("0x095ea7b3") else "fund")
        if made[-1] == made.stop:
            made.there.set()
            assert made.go.wait(LONG)
            if made.gone:
                self._process.kill()
                self._process.wait(5)
        return real(self, tx)

    monkeypatch.setattr(WalletAccount, "sign_transaction", sign)
    yield made
    made.go.set()


@contextmanager
def look_held(one, monkeypatch, place, name, ask=None):
    """Somebody asks, for the list if nothing else is said. The first answer of `place.name` is read as always and handed over only after `go`."""
    read, go, real = threading.Event(), threading.Event(), getattr(place, name)

    def held(*args, **more):
        found = real(*args, **more)
        if threading.current_thread().name.startswith("look") and not read.is_set():
            read.set()
            assert go.wait(LONG)
        return found

    with monkeypatch.context() as change, ThreadPoolExecutor(1, thread_name_prefix="look") as pool:
        change.setattr(place, name, held)
        look = pool.submit(ask or (lambda: [o for o in one.hall.streams.streams()["orders"] if o["order"] == one.order]))
        try:
            assert read.wait(LONG)

            def answer():
                go.set()
                return look.result(LONG)
            yield answer
        finally:
            go.set()


def done(one):
    """This program has stopped working on it."""
    until(lambda: all(job.over for job in one.hall.streams.jobs.values()))


def listed(one):
    return [o for o in one.said("GET", "streams")["orders"] if o["order"] == one.order]


@each
def test_certainly_not_paid(purse, kind, signed, monkeypatch):  # noqa: F811
    """The record says that the payment is on its way. Then the wallet has not signed it, and the record is gone."""
    one = purse(kind)
    signed.stop, signed.gone = "fund", True
    one.yes(ONE)
    assert signed.there.wait(LONG)
    assert [(short(o), o["writing"]) for o in listed(one)] == [(ON_ITS_WAY, True)]
    with look_held(one, monkeypatch, one.buyer, "record") as answer:
        signed.go.set()
        done(one)
        assert answer() == [], "as at every later look: there is no such order"
    before = count(one.chain, one.who, "pending"), one.chain.balance(one.who)
    for _ in range(3):
        said = one.look(ONE)
        assert short(said) == UNPAID and said["over"] and said["payment"]["allowance"] == CAP and listed(one) == []
        assert one.said("GET", f"orders/{one.order}/money", status=404)["error"] == "no_record"
    assert before == (count(one.chain, one.who, "pending"), one.chain.balance(one.who))
    assert signed == ["approve", "fund"] and one.funded() == 0 and count(one.chain, one.who) == 1 and one.w.backend.calls == 0


@each
def test_perhaps_paid(purse, kind, signed, silent, monkeypatch):  # noqa: F811
    """The record says that nothing was sent. Then it is sent, no answer comes, and the work on it is over: whoever puts the two
    together says that nothing was paid, and that one may order again."""
    one = purse(kind)
    with silent(one.chain):
        one.yes(ONE)
        until(lambda: count(one.chain, one.who, "pending") == 1)
        with look_held(one, monkeypatch, one.buyer, "record") as answer:
            mine(one.chain)  # the allowance
            until(lambda: count(one.chain, one.who, "pending") == 2)
            done(one)
            [held] = answer()
        assert short(held) == ON_ITS_WAY, "as of one moment, when it was worked on"
        assert held["writing"] and held["payment"]["code"] is held["trouble"] is None
        before = one.chain.balance(one.who)
        for _ in range(3):
            [now] = listed(one)
            assert short(now) == short(one.look(ONE)) == UNKNOWN and not now["writing"]
            money = one.said("GET", f"orders/{one.order}/money")
            assert (money["verdict"], money["why"], money["at_most"]) == ("unknown", "maybe_paid", CAP)
            assert [money["amounts"][name] for name in AMOUNTS[2:]] == [None] * 5
        assert one.press(TWO, 409, prompt="another question")["order"] == one.order
        assert signed == ["approve", "fund"] and one.funded() == 0 and one.quiet() and one.chain.balance(one.who) == before and one.w.backend.calls == 0
    until(lambda: one.chain.order(one.order).state != "None")
    [now] = listed(one)
    assert (now["payment"]["state"], now["payment"]["charged"]) == ("confirmed", CAP), "it has come after all, once"
    one.press(ONE)  # the same request goes on with the same order
    until(lambda: one.chain.order(one.order).state == "Delivered")
    done(one)
    money = one.said("GET", f"orders/{one.order}/money")
    assert (money["verdict"], money["amounts"]["locked"]) == ("open", CAP)
    assert signed == ["approve", "fund"] and one.funded() == 1 and count(one.chain, one.who) == 2 and one.w.backend.calls == 1


@pytest.mark.parametrize("asked", ["list", "request"])
@each
def test_in_a_block_meanwhile(purse, kind, asked, signed, monkeypatch):  # noqa: F811
    """The chain knows nothing of the order. Then it is paid in time, and the time for paying passes. That is no reason to say that
    it was not and can no longer be paid."""
    one = purse(kind)
    signed.stop = "approve"
    one.yes(ONE)
    assert signed.there.wait(LONG)
    until_ = one.buyer.record(one.order).offer.quote.expiresAt
    with look_held(one, monkeypatch, one.buyer.chain, "order", None if asked == "list" else lambda: [one.hall.streams.progress(ONE)]) as answer:
        signed.go.set()
        until(lambda: one.chain.order(one.order).state == "Delivered")
        done(one)
        one.w.advance(max(1, until_ - one.chain.block_time() + 1))
        [held] = answer()
    assert short(held) == ON_ITS_WAY, "paid, so never a zero"
    for _ in range(3):
        [now] = listed(one)
        assert (now["payment"]["state"], now["payment"]["charged"], now["writing"]) == ("confirmed", CAP, False)
        assert short(one.look(ONE)) == short(now)  # without the time that is left: the clock of the chain goes on between the two
        assert one.said("GET", f"orders/{one.order}/money")["amounts"]["locked"] == CAP
    assert signed == ["approve", "fund"] and one.funded() == 1 and count(one.chain, one.who) == 2 and one.w.backend.calls == 1


@each
def test_a_record_that_is_removed_while_the_folder_is_read(purse, kind, monkeypatch):  # noqa: F811
    """One order that was not paid must not hide the others."""
    one = purse(kind)
    one.yes(ONE)
    until(lambda: one.chain.order(one.order).state == "Delivered")
    done(one)
    real, gone = Path.glob, one.buyer.orders / f"0x{'7' * 64}.json"
    monkeypatch.setattr(Path, "glob", lambda self, *a, **more: [*real(self, *a, **more), *([gone] if self == one.buyer.orders else [])])
    said = one.said("GET", "streams")
    assert [o["order"] for o in said["orders"]] == [one.order] and said["total"] == 1
