"""The list of the orders with a fixed price while records come and go, see `Hall.orders` in hall.py.

A record is removed when it is certain that nothing was paid, also by another program with the same folder. Each time it happens at an
exact point of the look, so nothing here waits for a fixed time. One such order may be left out of the list. One that cannot be read,
or that is being paid, may not, and none of them takes the others with it. For orders by use: test_stream_snapshot.py."""

import contextlib
import os
import threading
from pathlib import Path

import pytest
from test_api import world as by_use  # noqa: F401
from test_order_time import COST, at_the_allowance, ended, fixed, look, money, paid_once, purses, seen_in  # noqa: F401
from test_payment_states import ONE
from test_retry_wallet import purse  # noqa: F401
from test_stream_snapshot import LONG, signed  # noqa: F401

from peercompute import buyer as buyer_mod
from peercompute import hall as hall_mod
from peercompute.chain import Chain

GONE, OTHERS = "0x" + "7" * 64, ["0x" + str(n) * 64 for n in range(1, 6)]
DAMAGED = "unusable", "unknown", None


def file_of(one, order):
    return one.home / "orders" / f"{order}.json"


def put(one, *orders):
    """Records that cannot be used, each older than the one before it."""
    for age, order in enumerate(orders):
        path = file_of(one, order)
        path.parent.mkdir(exist_ok=True)
        path.write_text("{")
        os.utime(path, (2e9 - age, 2e9 - age))


def listed(one):
    said = one.said("GET", "orders")
    return [o["order"] for o in said["orders"]], said["total"]


def brief(found):
    return found["state"], found["payment"]["state"], found["payment"]["charged"]


@pytest.fixture
def when(monkeypatch):
    """`does` is done once, right before the first look at this file: "stat", its time for the list, or "read", what is in it."""
    def new(point, one, order, does):
        done, path = [], file_of(one, order)
        place, name = {"stat": (Path, "stat"), "read": (hall_mod, "stored_purchase")}[point]
        real = getattr(place, name)

        def first(*args, **more):
            if not done and (args[0] == path if point == "stat" else args[1] == order):
                done.append(1)
                does()
            return real(*args, **more)
        monkeypatch.setattr(place, name, first)
        return done
    return new


# -- a record that is gone ---------------------------------------------------------------------------
@pytest.mark.parametrize("point", ["stat", "read"])
@fixed
def test_removed_while_the_list_is_made(purses, kind, point, when, signed):  # noqa: F811
    """By another program, so nobody here knows this order. The others are there, in their order, and it is not counted."""
    one = purses(kind)
    one.yes(ONE)
    ended(one, "received")
    put(one, OTHERS[0], GONE, OTHERS[1])
    done = when(point, one, GONE, file_of(one, GONE).unlink)
    assert listed(one) == ([OTHERS[0], OTHERS[1], one.order], 3) and done
    assert listed(one) == ([OTHERS[0], OTHERS[1], one.order], 3)
    assert one.said("GET", f"orders/{GONE}", status=404)["error"] == one.said("GET", f"orders/{GONE}/money", status=404)["error"] == "no_record"
    paid_once(one, signed)


@pytest.mark.parametrize("point", ["stat", "read"])
@fixed
def test_the_next_one_takes_its_place(purses, kind, point, when, monkeypatch):  # noqa: F811
    monkeypatch.setattr(hall_mod, "MAX_ORDERS", 3)
    one = purses(kind)
    put(one, OTHERS[0], GONE, *OTHERS[1:])
    assert listed(one) == ([OTHERS[0], GONE, OTHERS[1]], 6)
    when(point, one, GONE, file_of(one, GONE).unlink)
    assert listed(one) == (OTHERS[:3], 5)


@pytest.mark.parametrize("point", ["stat", "read"])
@fixed
def test_removed_while_the_chain_is_silent(purses, kind, point, when, signed, monkeypatch):  # noqa: F811
    """The one that was paid is there, unknown and without a zero."""
    one = purses(kind)
    one.yes(ONE)
    ended(one, "received")
    put(one, GONE)
    when(point, one, GONE, file_of(one, GONE).unlink)

    def silence(*_):
        raise ConnectionError

    with monkeypatch.context() as change:
        change.setattr(Chain, "order", silence)
        change.setattr(Chain, "block_time", silence)
        [found] = one.said("GET", "orders")["orders"]
        assert found["order"] == one.order and brief(found) == ("unknown", "unknown", None)
    paid_once(one, signed)


# -- a payment that this program works on ------------------------------------------------------------
@pytest.mark.parametrize("point", ["stat", "read"])
@fixed
def test_refused_while_the_list_is_made(purses, kind, point, when, signed):  # noqa: F811
    """The program itself removes the record of its own order, since the wallet has gone. The order stays in the list: not paid, for certain."""
    one = purses(kind)
    signed.stop, signed.gone = "approve", True
    one.yes(ONE)
    assert signed.there.wait(LONG)
    done = when(point, one, one.order, lambda: (signed.go.set(), ended(one, "failed")))
    said = one.said("GET", "orders")
    assert done and not file_of(one, one.order).exists()
    [found] = said["orders"]
    assert said["total"] == 1 and found["order"] == one.order and brief(found)[::2] == ("unpaid", "0")
    assert signed == ["approve"] and one.funded() == 0 and one.runs == []


class Jobs(dict):
    """The first who looks through them, by the name of the thread, reads them and then waits for `go`, or first waits for it."""

    def __init__(self, jobs, late):
        super().__init__(jobs)
        self.late, self.there, self.go = late, threading.Event(), threading.Event()

    def items(self):
        first = threading.current_thread().name == "look" and not self.there.is_set()
        found = list(super().items())
        if first:
            self.there.set()
            assert self.go.wait(LONG)
        return list(super().items()) if first and self.late else found


@pytest.mark.parametrize("late", [False, True], ids=["read before", "read after"])
@fixed
def test_paid_while_the_list_is_made(purses, kind, late, signed):  # noqa: F811
    """While the wallet is asked there is no record. When the order is paid there is one, and the job says no more what it is about."""
    one = purses(kind)
    asked = one.begin(ONE)
    one.hall.jobs, said = Jobs(one.hall.jobs, late), []
    looking = threading.Thread(target=lambda: said.append(one.hall.orders()), name="look")
    looking.start()
    try:
        assert one.hall.jobs.there.wait(LONG)
        one.said("POST", "wallet/decide", {"id": asked["id"], "mark": asked["mark"], "agreed": True})
        ended(one, "received")
    finally:
        one.hall.jobs.go.set()
        looking.join(LONG)
    [found] = said[0]["orders"]
    assert (found["order"], said[0]["total"]) == (one.order, 1) and brief(found) == ("Delivered", "confirmed", COST)
    paid_once(one, signed)


@pytest.mark.parametrize("point", ["before", "stat", "read"])
@fixed
def test_somebody_takes_the_record_away_while_the_answer_is_fetched(purses, kind, point, when, signed):  # noqa: F811
    """It was paid, and this program still works on it. So it is not left out, and what is said of it comes from the chain."""
    one = purses(kind)
    asked, go, generate = threading.Event(), threading.Event(), one.w.backend.generate

    def slow(*args, **more):
        asked.set()
        assert go.wait(LONG)
        return generate(*args, **more)

    one.w.backend.generate = slow
    one.yes(ONE)
    assert asked.wait(LONG)
    ended(one, "working")
    path = file_of(one, one.order)
    aside = path.with_suffix(".aside")
    try:
        if point == "before":
            path.rename(aside)
        else:
            when(point, one, one.order, lambda: path.rename(aside))
        for _ in range(2):
            said = one.said("GET", "orders")
            [found] = said["orders"]
            assert (found["order"], said["total"]) == (one.order, 1) and brief(found) == ("unusable", "confirmed", COST)
            assert brief(look(one, "order")) == ("unusable", "confirmed", COST) and found["actions"] == []
            assert money(one)[0] not in ("unpaid", "ok")
    finally:
        aside.rename(path)
        go.set()
    ended(one, "received")
    paid_once(one, signed)


# -- a record that comes and goes --------------------------------------------------------------------
@seen_in
@fixed
def test_a_record_that_comes_and_goes(purses, kind, where, signed, monkeypatch):  # noqa: F811
    """Whenever it is read it is not there, and right after that it is. The look ends, and says neither that it was paid nor a zero."""
    one = purses(kind)
    at_the_allowance(one, signed)
    path, real, looks = file_of(one, one.order), hall_mod.stored_purchase, []
    aside = path.with_suffix(".aside")

    def flutter(home, order):
        looks.append(order)
        path.rename(aside)
        try:
            return real(home, order)
        finally:
            aside.rename(path)

    with monkeypatch.context() as change:
        change.setattr(hall_mod, "stored_purchase", flutter)
        for times in (2, 4):
            found = look(one, where)
            assert brief(found) == ("unknown", "unknown", None) and found["actions"] == [] and not found["payment"]["final"]
            assert found["payment"]["next"] == "look" and len(looks) == times, "read twice for each answer"
    assert signed == ["approve"] and one.funded() == 0 and one.runs == []
    signed.go.set()
    ended(one, "received")
    paid_once(one, signed)


@seen_in
@fixed
def test_a_record_that_was_seen_and_is_gone(purses, kind, where, signed, monkeypatch):  # noqa: F811
    """Written since the first look, and at the second one it is not there again. What it said is not known, so that is no zero."""
    one = purses(kind)
    at_the_allowance(one, signed)
    path, real, looks = file_of(one, one.order), hall_mod.stored_purchase, []
    aside = path.with_suffix(".aside")

    def seen_once(home, order):
        looks.append(order)
        path.rename(aside)
        found = real(home, order)
        if len(looks) == 1:
            aside.rename(path)
        return found

    try:
        with monkeypatch.context() as change:
            change.setattr(hall_mod, "stored_purchase", seen_once)
            assert brief(look(one, where)) == ("unknown", "unknown", None) and len(looks) == 2
    finally:
        aside.rename(path)
        signed.go.set()
    ended(one, "received")
    paid_once(one, signed)


# -- a record that cannot be read --------------------------------------------------------------------
@contextlib.contextmanager
def refused(monkeypatch, place, name, path):
    """The system gives this one out to nobody."""
    real = getattr(place, name)

    def refuse(*args, **more):
        if args and Path(args[0]) == path:
            raise PermissionError
        return real(*args, **more)

    with monkeypatch.context() as change:
        change.setattr(place, name, refuse)
        yield


@pytest.mark.parametrize("place", [(Path, "stat"), (buyer_mod, "read_private")], ids=["its time", "its content"])
@fixed
def test_no_permission_for_one(purses, kind, place, signed, monkeypatch):  # noqa: F811
    """It is there, so it is counted and shown, even above the limit, and the paid one says what the chain says."""
    one = purses(kind)
    one.yes(ONE)
    ended(one, "received")
    monkeypatch.setattr(hall_mod, "MAX_ORDERS", 2)
    os.utime(file_of(one, one.order), (3e9, 3e9) if place[1] == "read_private" else (1, 1))
    put(one, *OTHERS[:2])
    with refused(monkeypatch, *place, file_of(one, one.order)):
        said = one.said("GET", "orders")
        assert said["total"] == 3 and [o["order"] for o in said["orders"]] == [one.order, OTHERS[0]]
        assert brief(said["orders"][0]) == (("Delivered" if place[1] == "stat" else "unusable"), "confirmed", COST)
        assert brief(said["orders"][1]) == DAMAGED
    os.utime(file_of(one, one.order), (3e9, 3e9))
    paid_once(one, signed)


@fixed
def test_no_permission_for_the_folder(purses, kind, signed, monkeypatch):  # noqa: F811
    """That is not an empty list: nobody can say that there are no orders."""
    one = purses(kind)
    one.yes(ONE)
    ended(one, "received")
    folder = one.home / "orders"
    with refused(monkeypatch, os, "listdir", folder), refused(monkeypatch, os, "scandir", folder):
        said = one.said("GET", "orders", status=503)
    assert said["error"] == "records_unread" and str(folder) not in str(said)
    paid_once(one, signed)


@fixed
def test_another_file_is_no_order(purses, kind):  # noqa: F811
    one = purses(kind)
    put(one, OTHERS[0])
    for name in ("0x1.json", f"{OTHERS[1]} (copy).json"):
        (one.home / "orders" / name).write_text("{")
    assert listed(one) == ([OTHERS[0]], 1)
