"""`buyer reconcile --accept` that fails, or is ended, between two lines for the list of requests or at its very last write, and is then
run again: see `accept_buyer` in reconcile.py.

Every run is a program of its own. No disk is filled and no permission changed: the faults are put into that program."""

import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from test_api import Desk
from test_recovery import staged  # noqa: F401

from peercompute import reconcile, recovery
from peercompute.buyer import BuyerError, BuyerService, require_all_known

PROGRAM = """
import errno, os, sqlite3, sys
fault, place, name = sys.argv.pop(1), sys.argv.pop(1), "accepted-orders.json"
real, ours = {n: getattr(os, n) for n in ("open", "fsync", "replace")}, set()
writing = False  # whether it is this file that is written just now: what it is called until it is complete says nothing about that

def stop(when, code):
    if fault == when:
        raise OSError(code, "the words of the system", os.path.join(place, name))

def open_(path, *more, **others):
    if writing:
        stop("not opened", errno.EACCES)
    handle = real["open"](path, *more, **others)
    (ours.add if writing else ours.discard)(handle)
    return handle

def fsync(handle):
    if handle in ours:
        stop("disk full", errno.ENOSPC)
    real["fsync"](handle)

def replace(source, target):
    if name not in str(target):
        return real["replace"](source, target)
    stop("not replaced", errno.EIO)
    if fault == "ended before":
        os._exit(9)
    real["replace"](source, target)
    stop("written all the same", errno.EIO)
    if fault == "ended after":
        os._exit(9)

class Requests(sqlite3.Connection):
    lines = 0

    def execute(self, sql, *more):
        if not sql.startswith("INSERT"):
            return super().execute(sql, *more)
        self.lines += 1
        second = fault if self.lines == 2 else None
        if second == "second line refused":
            raise sqlite3.OperationalError("the words of the system " + place)
        if second == "second line locked":  # really, by somebody else who writes at this moment
            self.other = connect(os.path.join(place, "requests.sqlite"), isolation_level=None)
            self.other.execute("BEGIN IMMEDIATE")
        if second == "ended before the second line":
            os._exit(9)
        done = super().execute(sql, *more)
        if second == "second line written all the same":
            raise sqlite3.OperationalError("the words of the system " + place)
        return done

connect = sqlite3.connect
sqlite3.connect = lambda *more, **others: connect(*more, **{"factory": Requests, **others})
os.open, os.fsync, os.replace = open_, fsync, replace
from peercompute import cli, reconcile

def write_private(path, *more, **others):
    global writing
    writing = path.name == name
    try:
        return write(path, *more, **others)
    finally:
        writing = False

write, reconcile.write_private = reconcile.write_private, write_private
cli.main()
"""
# Whether the acceptance is there afterwards. Nobody can tell from the error.
FAULTS = {"none": True, "not opened": False, "disk full": False, "not replaced": False, "written all the same": True, "ended before": False, "ended after": True}


def accept(w, fault):
    w.deployment.save(w.tmp / "deployment.json")
    done = subprocess.run([sys.executable, "-c", PROGRAM, fault, str(w.tmp / "buyer"), "buyer", "reconcile", "--accept", "--rpc", w.rpc, "--deployment",
                           str(w.tmp / "deployment.json"), "--home", str(w.tmp / "buyer")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    return done.returncode, done.stdout, done.stderr


def refund_all(w):
    w.advance(300)
    w.service.sweep()


def seen(w):
    """Through programs that were just started: the list of requests, the budget, what is accepted, and whether new orders are let through."""
    desk, home = Desk(w), w.tmp / "buyer"
    try:
        used, rows = desk.requests.used(), sorted(r[0] for r in desk.requests._sql("SELECT order_id FROM requests"))
        try:
            require_all_known(desk.chain, home, desk.chain.account.address)
            lets = True
        except BuyerError as error:
            assert "have no record here" in str(error)
            lets = False
        wallet = desk.chain.w3.eth.get_transaction_count(desk.chain.account.address, "pending"), desk.spent(), desk.funded()
    finally:
        desk.close()
        desk.requests._db.close()
    return rows, int(used["spent"]) + int(used["held"]), sorted(json.loads((home / recovery.ACCEPTED).read_text())), lets, wallet


def accepted_earlier(w):
    """An order that is on the list of requests, lost, and accepted some time ago. And a chain to buy by."""
    home, desk = w.tmp / "buyer", Desk(w)
    assert desk.ask().status_code == 200
    [path] = (home / "staged").glob("0x*.json")
    path.unlink()
    desk.close()
    desk.requests._db.close()
    assert accept(w, "none")[0] == 0
    return path.stem, desk.chain


@pytest.mark.parametrize("fault", FAULTS)
def test_the_last_write_fails(staged, fault):  # noqa: F811
    w, home = staged, staged.tmp / "buyer"

    def look():
        return seen(w)

    earlier, chain = accepted_earlier(w)
    direct = BuyerService(chain, home, client=httpx.Client(trust_env=False))
    fixed = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "fixed", 32).order_id
    still_open = w.buy(w.buyer(), "in steps", most=40).order_id
    (home / "orders" / f"{fixed}.json").unlink()
    rows, _, accepted, lets, wallet = look()
    assert (rows, accepted, lets) == ([earlier], [earlier], False)

    code, out, err = accept(w, fault)
    after = look()
    both, now = sorted([earlier, fixed]), FAULTS[fault]
    assert after == (both, wallet[1] - w.buyer().chain.order(still_open).amount, both if now else [earlier], now, wallet)
    if fault == "none":
        assert (code, json.loads(out), err) == (0, {"accepted": [fixed], "confirmations_unknown": [still_open]}, "")
    elif fault.startswith("ended"):
        assert (code, out, err) == (9, "", "")
    else:
        assert (code, out) == (1, "") and err.startswith("error: the last step, writing down which orders are accepted") and err.count("\n") == 1, err
        for words in ("not certain whether that was written", "Do not count on it that new orders are held back now, nor that they are let through",
                      "does not count it twice", "Nothing was signed or paid now", "run `buyer reconcile --accept` again"):
            assert words in err
        assert not any(part in err for part in (str(w.tmp), "Errno", "the words of the system", recovery.ACCEPTED, "Traceback"))

    for found in ([] if now else [fixed], []):  # and each of them names the open order, which the first run has changed already
        code, out, err = accept(w, "none")
        assert (code, json.loads(out), err) == (0, {"accepted": found, "confirmations_unknown": [still_open]}, "")
        assert look() == (both, after[1], both, True, wallet)

    refund_all(w)
    code, out, _ = accept(w, "none")
    assert (code, json.loads(out)) == (0, {"accepted": [], "confirmations_unknown": []}), "given back, so nothing about it is unknown"
    rows, counted, accepted, lets, (_, spent, _) = look()
    assert (rows, counted, accepted, lets) == (both, spent, both, True)


def test_only_orders_whose_confirmations_are_unknown_are_named(staged):  # noqa: F811
    """Each is named while it is open. Delivered, settled or given back, the chain has said what counts, whatever the record once lost."""
    w, home = staged, staged.tmp / "buyer"
    chain = w.buyer().chain

    def named():
        return reconcile.accept_buyer(home, chain)["confirmations_unknown"]

    def forgot(order_id):
        return w.buyer().record(order_id).forgot

    first = w.buy(w.buyer(), "first", most=40).order_id
    assert named() == [first] == named() and forgot(first)
    buyer = w.buyer()
    buyer.run(buyer.record(first), wait=30)
    assert chain.order(first).state == "Delivered" and forgot(first) and named() == []
    second = w.buy(w.buyer(), "second", most=40).order_id
    assert named() == [second] == named() and forgot(second)
    refund_all(w)
    assert (chain.order(first).state, chain.order(second).state) == ("Settled", "Refunded") and forgot(second) and named() == []


# Whether the second line is there afterwards. The first one always is.
LINES = {"none": True, "second line refused": False, "second line locked": False, "second line written all the same": True, "ended before the second line": False}


@pytest.mark.parametrize("fault", LINES)
def test_the_list_of_requests_fails_half_way(staged, fault):  # noqa: F811
    w, home = staged, staged.tmp / "buyer"
    earlier, chain = accepted_earlier(w)
    buyer = w.buyer()
    by_use = w.buy(buyer, "by use", most=40)
    buyer.run(by_use, wait=30)
    direct = BuyerService(chain, home, client=httpx.Client(trust_env=False))
    fixed = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "fixed", 32).order_id
    (home / "staged" / f"{by_use.order_id}.json").unlink()
    (home / "orders" / f"{fixed}.json").unlink()
    lost, everything = sorted([by_use.order_id, fixed]), sorted([earlier, by_use.order_id, fixed])
    rows, _, accepted, lets, wallet = seen(w)
    assert (rows, accepted, lets) == ([earlier], [earlier], False)

    code, out, err = accept(w, fault)
    rows, counted, accepted, lets, now = seen(w)
    assert now == wallet and len(rows) == len(set(rows)) and set(rows) <= set(everything) and earlier in rows
    if fault == "none":
        assert (code, json.loads(out), err) == (0, {"accepted": lost, "confirmations_unknown": []}, "")
        assert (rows, counted, accepted, lets) == (everything, wallet[1], everything, True)
    else:
        assert len(rows) == (3 if LINES[fault] else 2) and (counted == wallet[1]) == LINES[fault]
        assert (accepted, lets) == ([earlier], False)
        desk = Desk(w)
        try:
            assert desk.ask("another key").json()["error"]["code"] == "older_records"
        finally:
            desk.close()
            desk.requests._db.close()
        with pytest.raises(BuyerError, match="have no record here"):
            direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "another", 32)
        assert seen(w) == (rows, counted, accepted, lets, wallet), "nothing was paid, and nothing was left of the attempts"
    if fault.startswith("ended"):
        assert (code, out, err) == (9, "", "")
    elif fault != "none":
        assert (code, out) == (1, "") and err.startswith("error: the list of requests, which the budget is counted from, reported an error") and err.count("\n") == 1, err
        for words in ("accepting is not complete", "may count against the budget already", "does not count them twice", "Nothing was signed or paid now",
                      "This does not say whether new orders are held back or let through", "run `buyer reconcile --accept` again"):
            assert words in err
        assert not any(part in err for part in (str(w.tmp), "the words of the system", "locked", "sqlite", "Traceback", "File ", ".py", *everything))

    for found in ([] if fault == "none" else lost, []):
        code, out, err = accept(w, "none")
        assert (code, json.loads(out), err) == (0, {"accepted": found, "confirmations_unknown": []}, "")
        assert seen(w) == (everything, wallet[1], everything, True, wallet)

    refund_all(w)
    rows, counted, accepted, lets, (_, spent, _) = seen(w)
    assert (rows, counted, accepted, lets) == (everything, spent, everything, True)


def test_a_chain_without_an_answer_is_no_fault_of_the_list(world, monkeypatch):
    """The chain is asked between the lines for what an order cost. Its trouble keeps its own words."""
    lost = world.buy("lost").order_id
    (world.buyer_home / "orders" / f"{lost}.json").unlink()
    db = sqlite3.connect(world.buyer_home / "requests.sqlite")
    db.execute("CREATE TABLE requests (key TEXT PRIMARY KEY, body TEXT, kind TEXT, order_id TEXT, cap INTEGER, at INTEGER)")
    db.commit()
    db.close()
    silent, real = ConnectionError("silent"), recovery.paid

    def paid(*more, **others):
        def order(_):
            raise silent

        return {i: (kind, SimpleNamespace(order=order)) for i, (kind, _) in real(*more, **others).items()}

    monkeypatch.setattr(reconcile, "paid", paid)
    with pytest.raises(ConnectionError) as said:
        reconcile.accept_buyer(world.buyer_home, world.chain)
    assert said.value is silent and not (world.buyer_home / recovery.ACCEPTED).exists()
