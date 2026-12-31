"""`buyer reconcile --accept` that fails, or is ended, at its very last write, and is then run again: see `accept_buyer` in reconcile.py.

Every run is a program of its own. No disk is filled and no permission changed: the faults are put into that program."""

import json
import subprocess
import sys

import httpx
import pytest
from test_api import Desk
from test_recovery import staged  # noqa: F401

from peercompute import reconcile, recovery
from peercompute.buyer import BuyerError, BuyerService, require_all_known

PROGRAM = """
import errno, os, sys
fault, place, name = sys.argv.pop(1), sys.argv.pop(1), "accepted-orders.json"
real, ours = {n: getattr(os, n) for n in ("open", "fsync", "replace")}, set()

def stop(when, code):
    if fault == when:
        raise OSError(code, "the words of the system", os.path.join(place, name))

def open_(path, *more, **others):
    if name in str(path):
        stop("not opened", errno.EACCES)
    handle = real["open"](path, *more, **others)
    (ours.add if name in str(path) else ours.discard)(handle)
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

os.open, os.fsync, os.replace = open_, fsync, replace
from peercompute import cli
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


@pytest.mark.parametrize("fault", FAULTS)
def test_the_last_write_fails(staged, fault):  # noqa: F811
    w, home = staged, staged.tmp / "buyer"

    def look():
        """Through programs that were just started: the list of requests, the budget, what is accepted, and whether new orders are let through."""
        desk = Desk(w)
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

    desk = Desk(w)
    assert desk.ask().status_code == 200
    [path] = (home / "staged").glob("0x*.json")
    earlier = path.stem  # on the list of requests, lost, and accepted some time ago
    path.unlink()
    desk.close()
    desk.requests._db.close()
    assert accept(w, "none")[0] == 0
    direct = BuyerService(desk.chain, home, client=httpx.Client(trust_env=False))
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
