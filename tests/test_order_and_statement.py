"""One payment that fails while somebody looks at it: the order and the statement of its money, see hall.py and statement.py.

Each look is held at one place until the payment is over, so that what it read before is old and what it reads next is new. The order
alone: test_order_snapshot.py. Here both together, for a payment that was certainly not made and for one that may still come."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count
from test_payment_states import ONE, TWO, mine, silent  # noqa: F401
from test_retry_wallet import purse  # noqa: F401
from test_streaming import until

from peercompute import wallet
from peercompute.statement import AMOUNTS
from peercompute.wallet import WalletAccount

LONG = 20
fixed = pytest.mark.parametrize(("by_use", "kind"), [("staged", "fixed")], indirect=["by_use"], ids=["fixed price"])
UNPAID = ("authorised_unpaid", None, "0"), ("unpaid", None, "unpaid", ["0"] * 5)
PERHAPS = ("unknown", "payment", None), ("unknown", "maybe_paid", "unknown", [None] * 5)


def order(one):
    said = one.said("GET", "orders/" + one.order)
    p = said["payment"]
    return said["phase"], (p["state"], p["about"], p["charged"]), p["final"]


def money(one):
    said = one.said("GET", f"orders/{one.order}/money")
    assert said["order"] == one.order
    return said["verdict"], said["why"], said["state"], [said["amounts"][name] for name in AMOUNTS[2:]]


class Held:
    """The next bill is read as always, and handed over only after `go`."""

    def __init__(self, one, change):
        self.read, self.go, real = threading.Event(), threading.Event(), one.hall.statements.history.collect

        def collect():
            whole = real()
            if not self.read.is_set():
                self.read.set()
                assert self.go.wait(LONG)
            return whole

        change.setattr(one.hall.statements.history, "collect", collect)


def failed(one):
    until(lambda: one.hall.jobs[one.order].phase == "failed")


def the_same_at_every_look(one, stands, final):
    """Neither the order, the list nor the statement has any effect, and all of them say the same."""
    asked = count(one.chain, one.who, "pending"), one.funded(), one.chain.balance(one.who)
    for _ in range(3):
        assert (order(one), money(one)) == (("failed", stands[0], final), stands[1])
        [listed] = [o for o in one.said("GET", "orders")["orders"] if o["order"] == one.order]
        assert (listed["payment"]["state"], listed["payment"]["charged"]) == (stands[0][0], stands[0][2])
    assert asked == (count(one.chain, one.who, "pending"), one.funded(), one.chain.balance(one.who))


@fixed
def test_certainly_not_paid(purse, kind, monkeypatch):  # noqa: F811
    """The record says for a moment that the payment is on its way, and then the wallet has not signed it."""
    one, signed, marked, go = purse(kind), [], threading.Event(), threading.Event()
    real = WalletAccount.sign_transaction

    def sign(self, tx):
        signed.append(wallet.read(tx, one.w.deployment).action)
        if signed[-1] == "fund":
            marked.set()
            assert go.wait(LONG)
            self._process.kill()
            self._process.wait(5)
        return real(self, tx)

    monkeypatch.setattr(WalletAccount, "sign_transaction", sign)
    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as change:
        held = None
        try:
            one.yes(ONE)
            assert marked.wait(LONG)
            assert order(one) == ("paying", PERHAPS[0], False) and money(one) == PERHAPS[1]
            held = Held(one, change)
            look = pool.submit(money, one)
            assert held.read.wait(LONG)
            go.set()
            failed(one)
            held.go.set()
            assert look.result(LONG) == PERHAPS[1], "what was read is old: it may say less than is known by now, and no zero"
        finally:
            go.set()
            if held:
                held.go.set()
    the_same_at_every_look(one, UNPAID, True)
    assert signed == ["approve", "fund"] and one.funded() == 0 and count(one.chain, one.who) == 1
    amounts = one.said("GET", f"orders/{one.order}/money")["amounts"]
    assert amounts["authorised"] == amounts["allowance_left"] == one.cap, "allowed, and not paid"


@fixed
def test_perhaps_paid(purse, kind, silent, monkeypatch):  # noqa: F811
    """The bill is read before there is a record. Then the payment is sent, no answer comes, and the work on it has failed. Whoever
    takes that failure for the reason why there was no record says that nothing was paid."""
    one, signed = purse(kind), []
    real = WalletAccount.sign_transaction
    monkeypatch.setattr(WalletAccount, "sign_transaction", lambda self, tx: signed.append(wallet.read(tx, one.w.deployment).action) or real(self, tx))
    with silent(one.chain), ThreadPoolExecutor(1) as pool, monkeypatch.context() as change:
        held = Held(one, change)
        try:
            asked = one.begin(ONE)
            look = pool.submit(money, one)
            assert held.read.wait(LONG)
            one.said("POST", "wallet/decide", {"id": asked["id"], "mark": asked["mark"], "agreed": True})
            until(lambda: count(one.chain, one.who, "pending") == 1)
            mine(one.chain)  # the allowance
            until(lambda: count(one.chain, one.who, "pending") == 2)
            failed(one)
            held.go.set()
            assert look.result(LONG) == ("unknown", "under_way", "unknown", [None] * 5), "never unpaid, and no zero"
        finally:
            held.go.set()
        the_same_at_every_look(one, PERHAPS, False)
        assert one.said("GET", f"orders/{one.order}/money")["at_most"] == one.cap
        assert one.press(TWO, 409, prompt="another question")["order"] == one.order
        assert signed == ["approve", "fund"] and one.funded() == 0 and one.quiet()
    until(lambda: one.chain.order(one.order).state != "None")
    said = one.said("GET", f"orders/{one.order}/money")
    assert said["verdict"] == "open" and said["amounts"]["locked"] == one.cap and order(one)[1][2] == one.cap, "it has come after all, once"
    assert signed == ["approve", "fund"] and one.funded() == 1 and count(one.chain, one.who) == 2
