"""Payments whose end is unknown, with the simulated wallet in between: a program of its own that can say no, be switched or be gone.

Nothing is paid twice, nobody is asked in the wallet for a payment that may have happened, and an allowance is only taken back
when it is certain that no payment needs it any more. More about both: test_payment_states.py and test_wallet.py."""

import json
import time
from contextlib import suppress

import httpx
import pytest
from conftest import PRICE, START
from fastapi.testclient import TestClient
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count
from test_hall import BASE, KEY, PORT
from test_payment_states import (  # noqa: F401
    CAP,
    ONE,
    SPEND,
    THREE,
    TWO,
    Window,
    mine,
    silent,
)
from test_streaming import until

from peercompute import devchain, wallet, webui
from peercompute.chain import Chain
from peercompute.hall import Hall, hall_app
from peercompute.local import file_lock, load_or_create_key
from peercompute.wallet import WalletAccount

KINDS = [("staged", "use"), ("metered", "use"), ("staged", "fixed")]
each = pytest.mark.parametrize(("by_use", "kind"), KINDS, indirect=["by_use"], ids=["steps", "earlier rule", "fixed price"])


class Purse(Window):
    """The page of a hall without a key, and somebody in front of its wallet. Orders of one kind go the same way for every test."""

    def __init__(self, w, kind):
        self.w, self.kind, self.home, self.who = w, kind, w.tmp / "buyer", load_or_create_key(w.tmp / "buyer").address
        w.deployment.save(file := w.tmp / "deployment-of-the-wallet.json")
        self.held = WalletAccount.open(self.home, w.rpc, file)
        self.hall = Hall(Chain(w.rpc, w.deployment, self.held).market(), self.home, client=httpx.Client(trust_env=False))
        http = TestClient(webui.protect(hall_app(self.hall), PORT, KEY)[0], base_url=BASE, headers={webui.KEY_HEADER: KEY})

        def said(method, path, body=None, status=200):
            response = http.request(method, "/api/" + path, json=body)
            assert response.status_code == status, response.text
            return response.json()

        self.said, self.buyer = said, self.hall.streams.buyers[w.rule]
        self.chain = self.buyer.chain if kind == "use" else self.hall.chain
        self.cap, self.contract = (CAP, "market_staged" if w.rule == "staged" else "market_by_use") if kind == "use" else (str(PRICE), "market")
        [self.row] = said("POST", "pick", {})["rows"]
        self.order = None

    def close(self):
        self.hall.close()
        self.held.close()

    def begin(self, key, prompt="hello"):
        """Up to the question in the wallet."""
        if self.kind == "use":
            self.press(key, prompt=prompt)
        else:
            draft = self.said("POST", "quotes", {"listing": self.row["node"], "revision": 1, "budget": str(PRICE)})
            self.said("POST", f"quotes/{draft['id']}/reserve", {})
            self.said("POST", f"quotes/{draft['id']}/pay", {"amount": str(PRICE), "prompt": prompt, "max_tokens": 32, "agreed": True})
        p = until(lambda: self.said("GET", "wallet")["wallet"]["pending"])
        assert (p["kind"], p["amount"]) == ("pay", self.cap)
        self.order = p["order"]
        return p

    def yes(self, key, prompt="hello"):
        p = self.begin(key, prompt)
        self.said("POST", "wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": True})

    def stands(self, key):
        """What is said about its payment once the hall has stopped working on it, in a few words, and the words of the page."""
        if self.kind == "use":
            found = until(lambda: (p := self.look(key))["over"] and p)
        else:
            found = until(lambda: (p := self.said("GET", "orders/" + self.order))["phase"] not in ("paying", "working") and p)
        p = found["payment"]
        assert p["order"] == self.order
        return (p["state"], p["about"], p["allowance"], p["charged"]), p["code"], found["trouble"]

    def left(self):
        return [(a["contract"], a["amount"], a["order"]) for a in self.listed()["allowances"]]

    def quiet(self):
        return self.said("GET", "wallet")["wallet"]["pending"] is None


@pytest.fixture
def purse(by_use, monkeypatch):  # noqa: F811
    opened = []

    def new(kind):
        w = by_use(max_concurrency=4)
        devchain.faucet(w.rpc, w.deployment, load_or_create_key(w.tmp / "buyer").address, START)
        opened.append(Purse(w, kind))

        def program():
            opened[-1].close()
            opened.append(Purse(w, kind))
            opened[-1].order = opened[-2].order
            return opened[-1]

        w.program = program
        return opened[-1]

    yield new
    for one in opened:
        with suppress(OSError, ValueError):
            one.close()


def settled(one, key, transactions):
    """The order that was paid: read, and every sum as the chain has it."""
    until(lambda: one.chain.order(one.order).state == "Delivered")
    assert one.stands(key)[0] == ("confirmed", None, "0", one.cap)
    assert one.left() == [] and count(one.chain, one.who) == transactions
    lacks, said = one.missing()
    assert lacks == said


@each
def test_a_payment_is_unknown_and_the_wallet_was_started_anew(purse, kind, silent):  # noqa: F811
    one = purse(kind)
    w, sent = one.w, lambda: count(one.chain, one.who, "pending")
    with silent(one.chain):
        one.yes(ONE)
        until(lambda: sent() == 1)
        mine(one.chain)
        until(lambda: sent() == 2)
        for again in range(2):
            assert one.stands(ONE)[0] == ("unknown", "payment", one.cap, None)
            for key, prompt in ((TWO, "hello"), (THREE, "another question")):
                assert one.press(key, 409, prompt=prompt)["order"] == one.order
            assert one.said("POST", "quotes", {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}, 409)["order"] == one.order
            if kind == "use":
                assert one.press(ONE, 409)["error"] == "maybe_paid"
            for contract in one.hall.chain.settlement_contracts():
                wallet.take_back(contract, one.home / "orders" / ".lock")
            assert one.quiet() and (sent(), one.chain.allowance()) == (2, int(one.cap)), "asked, sent and taken back: nothing"
            if not again:
                one = w.program()
    if kind == "use":
        one.press(ONE)
    else:
        one.said("POST", f"orders/{one.order}/fetch", {})
    settled(one, ONE, 2)
    assert one.quiet() and one.funded() == 1


@each
def test_an_allowance_is_unknown_and_goes_before_the_next_order(purse, kind, silent):  # noqa: F811
    one = purse(kind)
    with silent(one.chain):
        one.yes(ONE)
        until(lambda: count(one.chain, one.who, "pending") == 1)
        assert one.stands(ONE)[0] == ("unknown", "authorisation", None, "0")
        one = one.w.program()
        assert one.stands(ONE)[0] == ("unknown", "authorisation", None, "0")
        assert one.press(TWO, 409)["order"] == one.order
        assert one.quiet() and count(one.chain, one.who, "pending") == 1
    assert one.stands(ONE)[0] == ("authorised_unpaid", None, one.cap, "0") and one.left() == [(one.contract, one.cap, one.order)]
    one.w.advance(65)  # the seller keeps one unpaid place at a time for a buyer
    one.w.service.sweep()
    first = one.order
    one.yes(TWO, "other")  # as long as the first
    settled(one, TWO, 4)  # an allowance, taken back, another one, and a payment
    one.order = first
    assert one.stands(ONE)[0] == ("not_authorised", None, "0", "0") and one.funded() == 1


@each
@pytest.mark.parametrize("how", ["switched", "gone"])
def test_a_no_after_the_allowance(purse, kind, how, monkeypatch):
    """The allowance stands in a block. Then the wallet does not sign the payment, and nobody can sign for taking it back either."""
    one = purse(kind)
    real = WalletAccount.sign_transaction

    def sign_(self, tx):
        if wallet.read(tx, one.w.deployment).action == "fund":
            if how == "gone":
                self._process.kill()
                self._process.wait(5)
            else:
                self.switch(account=1)
        return real(self, tx)

    with monkeypatch.context() as change:
        change.setattr(WalletAccount, "sign_transaction", sign_)
        one.yes(ONE)
        stands, code, words = one.stands(ONE)
    assert stands == ("authorised_unpaid", None, one.cap, "0"), "certainly not paid"
    assert code == {"switched": "wallet_account", "gone": "wallet_gone"}[how] and "没有签名" in words
    assert one.left() == [(one.contract, one.cap, one.order)] and one.missing() == (0, 0)
    first = one.order
    if how == "gone":
        said = one.said("GET", "wallet", status=409)
        assert "没有" in json.dumps(said, ensure_ascii=False)
        one = one.w.program()
        assert one.left() == [(one.contract, one.cap, first)], "still in sight"
    else:
        one.said("POST", "wallet/switch", {"account": 0})
    assert one.quiet() and count(one.chain, one.who) == 1
    one.w.advance(65)
    one.w.service.store.end_all_reservations(int(time.time()))  # nobody could sign for giving it back, so it ends by itself
    one.w.service.sweep()
    one.yes(TWO)  # the same question may be asked again
    settled(one, TWO, 4)
    assert one.funded() == 1


@each
@pytest.mark.parametrize("later", [False, True], ids=["agreed to at once", "agreed to later"])
def test_the_taking_back_is_unknown(purse, kind, later, silent):  # noqa: F811
    """An allowance of earlier goes before the next order, and nothing is heard of it. It is no longer one that this order can use:
    a payment behind it in the same block would fail, and stay unknown until the end of the quote."""
    one = purse(kind)
    key = Chain(one.w.rpc, one.w.deployment, load_or_create_key(one.home)).market()
    (key if kind == "fixed" else key.staged() if one.w.rule == "staged" else key.metered()).approve(int(one.cap) + 7)
    assert one.left() == [(one.contract, str(int(one.cap) + 7), None)]
    with silent(one.chain):
        p = one.begin(ONE)
        assert count(one.chain, one.who, "pending") == 2
        if not later:
            one.said("POST", "wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": True})
            assert one.stands(ONE)[0][:2] != ("unknown", "payment"), "nothing is paid with it"
    if later:
        one.said("POST", "wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": True})
        settled(one, ONE, 4)
    else:
        assert one.stands(ONE)[0][0] != "unknown" and one.funded() == 0 and one.missing() == (0, 0)
    blocks = one.chain.w3.eth
    assert all(blocks.get_transaction_receipt(tx)["status"] for n in range(blocks.block_number + 1) for tx in blocks.get_block(n)["transactions"])


@each
def test_the_block_with_the_payment_is_gone(purse, kind):
    """Another chain of blocks takes the place of the one in which it stood. Confirmed is unknown again, not unpaid, until the quote is over."""
    one = purse(kind)
    one.w.backend.gate_at = 1  # it does not answer
    ask = lambda what, *with_: one.chain.w3.provider.make_request(what, list(with_))["result"]
    before = ask("evm_snapshot")
    one.yes(ONE)
    until(lambda: one.chain.order(one.order).state == "Funded")
    with file_lock(one.chain is one.hall.chain and one.home / "orders" / ".lock" or one.buyer.orders / ".lock", wait=20):
        pass  # the payment is written down
    look = lambda: (one.look(ONE) if kind == "use" else one.said("GET", "orders/" + one.order))["payment"]
    assert (look()["state"], look()["charged"]) == ("confirmed", one.cap)
    ask("evm_revert", before)
    assert (START - one.chain.balance(one.who), look()["state"], look()["about"], look()["charged"]) == (0, "unknown", "payment", None)
    assert one.press(TWO, 409, prompt="another question")["order"] == one.order
    wallet.take_back(one.chain, one.home / "orders" / ".lock")
    assert one.quiet() and count(one.chain, one.who, "pending") == 0
    one.w.advance(65)
    assert look()["state"] in ("not_authorised", "refused") and look()["charged"] == "0" and one.missing() == (0, 0)
    one.w.backend.go.set()
