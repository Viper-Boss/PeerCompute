"""What became of a payment, one state for every page: nothing is paid, allowed or reserved again while one is unknown.

Shown elsewhere and not repeated here: a payment with a fixed price that got no answer stops every other one with a fixed price
(test_failover.py::test_a_payment_without_an_answer_blocks_every_other_one, ::test_authorisation_without_an_answer), the same key
never pays twice (test_api.py::test_payment_with_an_unknown_end_is_never_repeated), a payment is found by its order after a
restart (test_cross_end_seller.py::test_a_payment_is_found_by_its_order), a limit is asked right before the payment
(test_loss_limits.py), and a lost release of a place (test_reservations.py, test_failover.py::test_seller_lost_before_the_payment).
"""

import json
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
import requests
from conftest import PRICE, START
from metered_world import METERED, STEP, make_world
from test_api import Page as StreamPage
from test_api import earlier, publish
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count, line, no_blocks  # noqa: F401
from test_hall import Page
from test_market import fair  # noqa: F401
from test_settlement import issuer
from test_streaming import until
from test_wallet import Shop
from web3.eth import Eth

from peercompute import devchain, failover, losslimit, payment, wallet
from peercompute import market as trading
from peercompute.api import ANY_STEP, Requests, Wish
from peercompute.buyer import Blocked, BuyerService
from peercompute.chain import Chain, ChainError, Refused, Unsure
from peercompute.exposure import BuyerLimit
from peercompute.local import load_or_create_key
from peercompute.metered import MeteredBuyer
from peercompute.protocol import digest

ONE, TWO, THREE = "a" * 16, "b" * 16, "c" * 16  # keys of the page
CAP, SPEND = "40500", "50000"  # what is locked for "hello", and enough for longer questions
QUOTE_TTL = 60  # seconds, by default. The seller counts them from the later one of its own clock and the chain's, see Chain.now
FIELDS = {"state", "about", "order", "asked", "allowance", "charged", "final", "code", "next", "until"}


class Window:
    """The hall's page of one buyer, and what it may press."""

    def __init__(self, w):
        self.w, self.page = w, StreamPage(w)
        self.hall, self.home, self.said = self.page.hall, w.tmp / "buyer", self.page.said
        self.buyer = self.hall.streams.buyers[w.rule]
        self.chain, self.who = self.buyer.chain, self.hall.address
        [self.row] = self.said("POST", "pick", {})["rows"]

    def press(self, key, status=200, prompt="hello", **more):
        return self.said("POST", "streams", {
            "key": key, "listing": self.row["node"], "prompt": prompt, "max_chars": 100, "max_spend": SPEND,
            "step": self.row["metered"].get("step", 0), "agreed": True, **more}, status)

    def look(self, key):
        found = self.said("GET", "streams/request/" + key)
        assert set(found["payment"]) == FIELDS and (found["view"] is None or found["view"]["payment"] == found["payment"])
        return found

    def over(self, key):
        return until(lambda: (p := self.look(key))["over"] and p)

    def paid(self, key):
        """As shown for this key, in a few words."""
        p = self.over(key)["payment"]
        return p["state"], p["about"], p["allowance"], p["charged"], p["code"]

    def listed(self):
        said = self.said("GET", "streams")
        assert said["allowances"] == self.said("GET", "orders")["allowances"]
        return said

    def funded(self):
        return len(self.chain.escrow.events.Funded.get_logs(from_block=0))

    def reserved(self):
        return self.w.service.status()["capacity"]["inference"]["reserved"]

    def missing(self):
        """In the wallet, and by what the orders say."""
        orders = [*self.said("GET", "streams")["orders"], *self.said("GET", "orders")["orders"]]
        return START - self.chain.balance(self.who), sum(int(o["payment"]["charged"]) for o in orders)

    def again(self):
        """The program ends and is started anew."""
        self.hall.close()
        return Window(self.w)


@pytest.fixture
def window(by_use, monkeypatch):  # noqa: F811
    opened = []

    def new(**more):
        w = by_use(max_concurrency=4, **more)
        opened.append(Window(w))
        monkeypatch.setattr("test_api.devchain.faucet", lambda *_: None)  # also after a restart there is no more than this
        w.program = lambda: opened.append(opened[-1].again()) or opened[-1]
        return opened[-1]

    yield new
    for one in opened:
        one.hall.close()


@pytest.fixture
def silent(monkeypatch):
    """What is sent meanwhile gets no block, and after three seconds nobody waits for an answer any more."""
    real = Eth.wait_for_transaction_receipt

    @contextmanager
    def on(chain):
        with monkeypatch.context() as change, no_blocks(chain):
            change.setattr(Eth, "wait_for_transaction_receipt", lambda self, tx, timeout=0, **more: real(self, tx, timeout=min(timeout, 3), **more))
            yield

    return on


def mine(chain):
    chain.w3.provider.make_request("evm_mine", [])


ahead = pytest.mark.parametrize("ahead", [0, 1], ids=["clocks agree", "computer a second ahead"])


@contextmanager
def stopped_clocks(chain, ahead):
    """The clock of this computer as `Chain.now` reads it, and that of the chain so many seconds behind. Both stand still, so that every
    number is known. One that is started at the turn of a second may stay a second behind. Gives the time here, and moves the chain's."""
    ask, here = chain.w3.provider.make_request, chain.w3.eth.get_block("latest")["timestamp"] + 1

    def block_at(moment):
        assert "error" not in ask("evm_setNextBlockTimestamp", [moment]) | ask("evm_mine", [])
        assert chain.block_time() == moment

    with pytest.MonkeyPatch.context() as change:
        change.setattr("peercompute.chain.time", SimpleNamespace(time=lambda: here + 0.5, sleep=time.sleep))
        block_at(here - ahead)
        assert "error" not in ask("anvil_setBlockTimestampInterval", [0])  # every later block has the same time
        try:
            yield here, block_at
        finally:
            ask("anvil_removeBlockTimestampInterval", [])
            ask("evm_setTime", [max(int(time.time()), chain.block_time())])


def unheard(one, press):
    """An order whose payment is sent and gets neither a block nor an answer. Inside of `silent`."""
    before = count(one.chain, one.who)
    press()
    until(lambda: count(one.chain, one.who, "pending") == before + 1)
    mine(one.chain)  # the allowance
    until(lambda: count(one.chain, one.who, "pending") == before + 2)


# -- an unknown payment -------------------------------------------------------------------------------
@ahead
def test_nothing_new_while_a_payment_is_unknown(window, silent, ahead):
    one = window()
    w, chain, who = one.w, one.chain, one.who
    w.backend.gate_at = 1
    with stopped_clocks(chain, ahead) as (here, _), silent(chain):
        unheard(one, lambda: one.press(ONE))
        first = one.over(ONE)
        order, paid = first["order"], first["payment"]
        assert (paid["state"], paid["about"], paid["order"], paid["asked"], paid["allowance"], paid["charged"], paid["final"], paid["next"]) == (
            "unknown", "payment", order, CAP, CAP, None, False, "look")
        ends, block = one.buyer.record(order).offer.quote.expiresAt, chain.block_time()  # as signed by the seller, and the block that was asked
        assert (ends, block) == (here + QUOTE_TTL, here - ahead)
        # The contract goes by the time of the block, and so does what is left: a second more, if the seller's clock was a second ahead.
        assert paid["until"] == {"what": "quote", "at": ends, "left_s": ends - block} and ends - block == QUOTE_TTL + ahead
        assert first["code"] == "unsure"
        row = {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}

        def refused(one):
            """The key of another question, that of the same one, and a fixed price: the first order is named each time."""
            for ask in (lambda: one.press(TWO, 409), lambda: one.press(THREE, 409, prompt="another question"), lambda: one.press(ONE, 409),
                        lambda: one.said("POST", "quotes", row, 409)):
                said = ask()
                assert (said["error"], said["order"]) == ("maybe_paid", order), said
            with pytest.raises(Blocked) as no:  # nor past the page
                one.hall.streams.begin("a program", Wish("something else", max_spend=int(SPEND), max_chars=100, billing="metered"))
            assert (no.value.code, no.value.order) == ("maybe_paid", order)
            assert (one.reserved(), chain.allowance(), count(chain, who, "pending")) == (1, int(CAP), 2)
            assert one.said("GET", "streams/request/" + TWO, status=404)["error"] == "no_record"

        refused(one)
        one = w.program()
        found = one.look(ONE)
        assert found["over"] and "待核实" in found["trouble"] and found["code"] == "maybe_paid", "not over without a word"
        assert found["payment"]["state"] == "unknown" and "失败" not in found["trouble"]
        assert found["payment"]["until"] == paid["until"] and chain.block_time() == block
        refused(one)
    found = one.look(ONE)
    assert found["trouble"] is None and "code" not in found, "it is certain now"
    paid = found["payment"]
    assert (paid["state"], paid["charged"], paid["allowance"], paid["next"], paid["until"]["what"]) == ("confirmed", CAP, "0", "read", "delivery")
    assert one.listed()["allowances"] == [] and (one.funded(), count(chain, who), w.backend.calls) == (1, 2, 0)
    said = one.press(TWO, 409, prompt="  hello ")
    assert (said["error"], said["order"]) == ("same_question", order)
    w.backend.go.set()
    w.service.sweep()  # the seller lets a buyer have one unpaid place at a time, and has not noticed the payment yet
    one.press(THREE, prompt="another question")
    assert one.over(THREE)["payment"]["state"] == "confirmed" and one.funded() == 2
    one.said("POST", f"streams/{order}/fetch", {"agreed": True})
    until(lambda: one.look(ONE)["payment"]["next"] == "decide")
    assert w.backend.calls == 2 and len(set(one.missing())) == 1


@ahead
def test_the_last_second_of_a_quote(window, monkeypatch, ahead):
    """At the deadline itself the contract still takes a payment, whatever the clock of this computer says. One second later it does not."""
    one = window()
    with stopped_clocks(one.chain, ahead) as (here, block_at):
        with monkeypatch.context() as lost:
            lost.setattr(one.chain, "fund_offer", lambda offer: (_ for _ in ()).throw(Unsure("lost")))
            one.press(ONE)
            assert one.paid(ONE) == ("unknown", "payment", CAP, None, "unsure")
        order = one.look(ONE)["order"]
        ends = one.buyer.record(order).offer.quote.expiresAt
        assert ends == here + QUOTE_TTL
        for left in (1, 0):
            block_at(ends - left)
            said = one.look(ONE)["payment"]
            assert (said["state"], said["charged"], said["until"]) == ("unknown", None, {"what": "quote", "at": ends, "left_s": left})
            no = one.press(TWO, 409)
            assert (no["error"], no["order"]) == ("maybe_paid", order)
        block_at(ends + 1)
        assert one.paid(ONE) == ("authorised_unpaid", None, CAP, "0", "expired") and one.look(ONE)["payment"]["until"] is None
        assert (one.funded(), count(one.chain, one.who, "pending"), one.w.backend.calls) == (0, 1, 0), "the allowance, and nothing else"


def test_the_end_of_the_quote_makes_it_certain(window, monkeypatch):
    """The payment never reached the node. The allowance made for it is still there, and the next order uses it."""
    one = window()
    with monkeypatch.context() as lost:
        lost.setattr(one.chain, "fund_offer", lambda offer: (_ for _ in ()).throw(Unsure("lost")))
        one.press(ONE)
        assert one.paid(ONE) == ("unknown", "payment", CAP, None, "unsure")
    order = one.look(ONE)["order"]
    one.press(TWO, 409)
    one.w.advance(65)
    for one in (one, one.w.program()):  # noqa: B020 - the same page, and after a restart
        found = one.look(ONE)
        assert "没有付款" in found["trouble"] and found["code"] == "expired"
        assert one.paid(ONE) == ("authorised_unpaid", None, CAP, "0", "expired")
        assert found["payment"]["final"] and found["payment"]["next"] == "order_again" and found["payment"]["until"] is None
        [left] = one.listed()["allowances"]
        assert (left["contract"], left["amount"], left["order"]) == ("market_staged" if one.w.rule == "staged" else "market_by_use", CAP, order)
        assert abs(left["at"] - time.time()) < 60
    shutil.rmtree(one.home / payment.NOTES)  # a home of an earlier version
    assert one.paid(ONE)[0] == "authorised_unpaid" and one.listed()["allowances"][0] | {"order": None, "at": None} == one.listed()["allowances"][0]
    before = count(one.chain, one.who)
    one.w.service.sweep()
    one.press(TWO)
    assert one.paid(TWO)[0] == "confirmed" and count(one.chain, one.who) == before + 1, "no second allowance"
    assert one.look(ONE)["payment"]["state"] == "refused" and one.listed()["allowances"] == []


def test_nothing_new_while_an_allowance_is_unknown(window, silent):
    one = window()
    with silent(one.chain):
        one.press(ONE)
        until(lambda: count(one.chain, one.who, "pending") == 1)
        assert one.paid(ONE) == ("unknown", "authorisation", None, "0", "unsure")
        assert one.press(TWO, 409)["error"] == "maybe_paid"
        one = one.w.program()
        found = one.look(ONE)
        assert found["payment"]["about"] == "authorisation" and "授权" in found["trouble"] and not found["payment"]["final"]
        assert one.press(TWO, 409)["order"] == found["order"]
        assert count(one.chain, one.who, "pending") == 1
    assert one.paid(ONE) == ("authorised_unpaid", None, CAP, "0", None) and "没有付款" in one.look(ONE)["trouble"]
    one.w.advance(65)  # the seller keeps one unpaid place at a time for a buyer
    one.w.service.sweep()
    one.press(TWO)
    assert one.paid(TWO)[0] == "confirmed" and count(one.chain, one.who) == 2, "no second allowance"


def quoted(escrow='"0x1"', until="1"):
    return f'{{"payment_sent": true, "offer": {{"quote": {{"expiresAt": {until}}}, "escrow": {escrow}}}}}'


@pytest.mark.parametrize("text", ["{", quoted(until="1e999"), quoted(escrow="[1]"), quoted(escrow="{}")], ids=["cut", "endless", "list", "object"])
@pytest.mark.parametrize("folder", ["streams", "orders"])
def test_a_damaged_record_may_have_been_paid(window, folder, text):
    """It stops the next order and is named. For how long is told by one clock, which is not that of the chain."""
    one = window()
    (one.home / folder).mkdir(exist_ok=True)
    path = one.home / folder / f"0x{'5' * 64}.json"
    path.write_text(text, encoding="utf-8")
    one.w.advance(3700)  # only the chain is ahead
    row = {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}
    for said in (one.press(ONE, 409), one.said("POST", "quotes", row, 409)):
        assert (said["error"], said["order"]) == ("unreadable", path.stem)
    one.listed()
    os.utime(path, (time.time() - 3700,) * 2)
    one.press(ONE)
    assert one.paid(ONE)[0] == "confirmed"


def test_a_file_from_the_future_does_not_stop_orders_for_as_long(tmp_path, monkeypatch):
    path, now = tmp_path / "record", time.time()
    path.write_text("{", encoding="utf-8")
    os.utime(path, (now + 10**8,) * 2)
    assert 3600 < payment.damaged_for(path) <= 3660
    monkeypatch.setattr(payment.time, "time", lambda: now + 3700)
    assert payment.damaged_for(path) < 0
    path.unlink()
    assert payment.damaged_for(path) < 0


def test_a_damaged_record_with_a_fixed_price_is_timed_the_same(fair):  # noqa: F811
    path = fair.home / "orders" / f"0x{'5' * 64}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("{", encoding="utf-8")
    fair.advance(3700)
    assert 0 < failover.standing(fair.chain, fair.home, path.stem).wait <= 3660
    os.utime(path, (time.time() - 3700,) * 2)
    assert failover.standing(fair.chain, fair.home, path.stem).code == "never_paid"


def test_a_damaged_hint_is_no_hint(window):
    one = window()
    one.chain.approve(7)
    (one.home / payment.NOTES).mkdir()
    note = {"order": "0x" + "5" * 64, "amount": "7", "at": "WHEN"}
    (one.home / payment.NOTES / f"{one.chain.deployment.escrow}.json").write_text(json.dumps([note]).replace('"WHEN"', "1e999"), encoding="utf-8")
    [left] = one.listed()["allowances"]
    assert (left["amount"], left["order"], left["at"]) == ("7", None, None)


@pytest.mark.parametrize("way", ["fixed", "by use"])
def test_the_same_payment_is_not_sent_again_while_it_is_under_way(by_use, silent, way):  # noqa: F811
    """Its quote runs out before the block comes. In that block it would fail, which must not look as if it had never been sent."""
    w = by_use()
    buyer = w.buyer()
    chain, who = buyer.chain, buyer.address
    if way == "fixed":
        chain = chain.market()
        buyer = BuyerService(chain, buyer.home)
        offer = buyer.request_offer(w.url, PRICE)
        pay = lambda: buyer.fund(w.url, offer, "hello", 32)  # noqa: E731
    else:
        offer = buyer.quote(w.url, w.seller, 5, 100, 10**7)
        pay = lambda: buyer.buy(w.url, offer, "hello")  # noqa: E731
    chain.approve(10**7)
    with silent(chain):
        for _ in range(2):
            with pytest.raises(Unsure):
                pay()
            assert count(chain, who, "pending") == 2
            chain.w3.provider.make_request("evm_increaseTime", [65])
    with pytest.raises(ChainError, match="expired"):
        pay()
    assert chain.order(digest(offer.quote, offer.escrow)).state == "None" and count(chain, who) == 2 and chain.balance(who) == START


# -- certainly not paid ----------------------------------------------------------------------------------
def test_limit_lowered_after_the_allowance(window, monkeypatch):
    one = window()
    real = one.chain.approve
    with monkeypatch.context() as change:
        change.setattr(one.chain, "approve", lambda amount: (real(amount), losslimit.save(one.home, BuyerLimit(0, False)))[0])
        one.press(ONE)
        assert one.paid(ONE) == ("authorised_unpaid", None, CAP, "0", "over_loss_limit")
    found = one.look(ONE)
    order = found["payment"]["order"]
    assert found["order"] is None and order and found["payment"]["final"] and "没有付款" in found["trouble"]
    one.press(TWO)
    assert one.paid(TWO) == ("refused", None, "0", "0", "over_loss_limit"), "that one allowed nothing"
    assert (one.reserved(), one.funded(), count(one.chain, one.who)) == (0, 0, 1)
    one = one.w.program()
    assert one.listed()["orders"] == [] and [a["order"] for a in one.listed()["allowances"]] == [order], "still in sight"
    assert one.said("GET", "streams/request/" + ONE, status=404)["error"] == "no_record"
    losslimit.save(one.home, None)
    one.press(THREE)
    assert one.paid(THREE)[0] == "confirmed" and count(one.chain, one.who) == 2 and one.listed()["allowances"] == []


@pytest.mark.parametrize("no", ["not even sent", "in a block without effect"])
def test_a_no_of_the_contract_is_certain(window, monkeypatch, no):
    """The coin is paused after the allowance. Nobody has to wait for the end of the quote to know that nothing was paid."""
    one = window()
    fund, send = one.chain.fund_offer, Eth.send_raw_transaction

    def refused(offer):
        if no == "not even sent":
            issuer(one.chain, "pause")
            return fund(offer)
        with monkeypatch.context() as change:
            def late(eth, raw):  # somebody else's transaction gets into the same block, before this one
                change.undo()
                call = one.chain.token.functions.pause()
                call.transact({"from": one.chain.token.functions.issuer().call(), "gasPrice": 10**12})
                return send(eth, raw)

            change.setattr(Eth, "send_raw_transaction", late)
            with no_blocks(one.chain), ThreadPoolExecutor(1) as pool:
                paid = pool.submit(fund, offer)
                until(lambda: count(one.chain, one.who, "pending") == 2)
                mine(one.chain)
                return paid.result(20)

    monkeypatch.setattr(one.chain, "fund_offer", refused)
    one.press(ONE)
    state = one.paid(ONE)
    assert state[:4] == ("authorised_unpaid", None, CAP, "0") and state[4] not in ("unsure", "maybe_paid", "expired")
    assert one.reserved() == 0 and one.listed()["orders"] == [] and count(one.chain, one.who) == (1 if no == "not even sent" else 2)
    monkeypatch.setattr(one.chain, "fund_offer", fund)
    issuer(one.chain, "unpause")
    before = count(one.chain, one.who)
    one.press(ONE)
    assert one.paid(ONE)[0] == "confirmed" and count(one.chain, one.who) == before + 1, "no second allowance"


def test_fixed_price_stopped_after_the_allowance_with_a_seller_who_is_gone(fair, monkeypatch):  # noqa: F811
    """The place cannot even be given back, and the record stays. All the same it is certain that nothing was paid."""
    fair.alice.publish()
    page, real = Page(fair), fair.chain.approve
    away = {}

    def then_gone(amount):
        done = real(amount)
        away.update(fair.router.apps)
        fair.router.apps.clear()
        return done

    try:
        draft = page.quote()
        with monkeypatch.context() as change:
            change.setattr(fair.chain, "approve", then_gone)
            order = page.post(f"quotes/{draft['id']}/pay", page.wanted())["order"]
            page.wait(order, "failed")
        fair.router.apps.update(away)
        assert (fair.home / "orders" / f"{order}.json").exists()
        page.hall.close()
        for page in (page, Page(fair)):  # noqa: B020
            view = page.get("orders/" + order)
            assert (view["state"], view["payment"]["state"], view["payment"]["allowance"], view["payment"]["charged"]) == (
                "None", "authorised_unpaid", str(PRICE), "0")
            assert not view["under_way"] and "待核实" not in view["trouble"]
            assert [(a["contract"], a["order"]) for a in page.get("orders")["allowances"]] == [("market", order)]
        assert fair.alice.service.status()["capacity"]["inference"]["reserved"] == 1, "until the reservation ends by itself"
    finally:
        page.hall.close()


def test_fixed_price_without_a_record_says_the_same(fair, monkeypatch):  # noqa: F811
    fair.alice.publish()
    page, real = Page(fair), fair.chain.approve
    try:
        monkeypatch.setattr(fair.chain, "approve", lambda amount: (real(amount), losslimit.save(fair.home, BuyerLimit(0, False)))[0])
        order = page.post(f"quotes/{page.quote()['id']}/pay", page.wanted())["order"]
        page.wait(order, "failed")
        view = page.get("orders/" + order)  # again: the look before may have read the record just before it was removed, and says "None" then
        paid = view["payment"]
        assert (view["state"], paid["state"], paid["allowance"], paid["code"], paid["final"]) == (
            "unpaid", "authorised_unpaid", str(PRICE), "over_loss_limit", True)
        assert set(paid) == FIELDS and page.get("orders")["orders"][0]["payment"]["order"] == order
    finally:
        page.hall.close()


def test_a_wallet_takes_nothing_back_while_a_payment_is_unknown(fair, monkeypatch):  # noqa: F811
    """The node has not even seen the payment, so nothing is under way there. It may still arrive, and needs its allowance."""
    fair.alice.publish()
    shop = Shop(fair)
    try:
        draft = shop.begin()
        shop.decide(agreed=False)
        shop.over(draft)
        paid = shop.get("orders/" + draft["order"])["payment"]
        assert (paid["state"], paid["allowance"], paid["charged"], paid["code"]) == ("refused", "0", "0", "wallet_refused")
        with monkeypatch.context() as lost:
            lost.setattr(shop.hall.chain, "fund_offer", lambda offer: (_ for _ in ()).throw(Unsure("lost")))
            draft = shop.begin()
            shop.decide()
            shop.over(draft)
        assert shop.get("orders/" + draft["order"])["payment"]["state"] == "unknown"
        lock = fair.home / "orders" / ".lock"
        for contract in (shop.hall.chain, shop.hall.chain.metered()):
            wallet.take_back(contract, lock)
        assert fair.chain.allowance() == PRICE and count(fair.chain, shop.held.address) == 1
        fair.advance(65)
        wallet.take_back(shop.hall.chain, lock)
        assert fair.chain.allowance() == 0 and shop.get("orders/" + draft["order"])["payment"]["state"] == "refused"
    finally:
        shop.close()


# -- the same question -----------------------------------------------------------------------------------
def test_one_question_is_not_sold_twice_in_two_ways(window):
    """By use and with a fixed price, both ways round. From the page only: a program with keys of its own means it."""
    one = window()
    w, fixed = one.w, {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}
    w.backend.gate_at = 1

    def buy(prompt, status=200):
        draft = one.said("POST", f"quotes/{one.said('POST', 'quotes', fixed)['id']}/reserve")
        said = one.said("POST", f"quotes/{draft['id']}/pay", {"amount": str(PRICE), "prompt": prompt, "max_tokens": 32, "agreed": True}, status)
        if status != 200:
            one.said("POST", f"quotes/{draft['id']}/cancel")
        return said

    one.press(ONE)
    order = until(lambda: one.look(ONE)["order"])
    said = buy(" hello ", 409)
    assert (said["error"], said["order"]) == ("same_question", order)
    one.hall._collect = lambda *_: None  # nobody asks for this answer
    other = buy("something else")["order"]
    until(lambda: one.said("GET", "orders/" + other)["state"] == "Funded")
    said = one.press(TWO, 409, prompt="something else")
    assert (said["error"], said["order"]) == ("same_question", other)
    w.backend.go.set()
    assert one.over(ONE)["payment"]["next"] == "decide"
    one.press(TWO)  # it is delivered now
    assert one.over(TWO)["payment"]["state"] == "confirmed"
    job = one.hall.streams.begin("a program", Wish("something else", max_spend=int(SPEND), max_chars=100, billing="metered"))
    assert job.done.wait(30) and job.trouble is None and one.funded() == 3
    assert one.said("GET", "orders/" + other)["payment"]["state"] == "confirmed"


@pytest.mark.parametrize("answer", ["at once", "later"])
@pytest.mark.parametrize("first", ["by use", "fixed"])
def test_two_programs_do_not_sell_one_question_twice(window, monkeypatch, first, answer):
    """Two halls on one folder. The second begins while the first has asked for its payment, when no order can be seen yet.
    Even if the answer is there before the second looks again, both buttons were pressed for one question."""
    one = window()
    two, chain = Window(one.w), one.hall.chain
    entered, go, asked = threading.Event(), threading.Event(), []

    def slow(real, offer):
        asked.append(offer)
        if len(asked) == 1:
            entered.set()
            assert go.wait(30)
        return real(offer)

    for hall in (one.hall, two.hall):
        for contract in hall.chain.settlement_contracts():
            monkeypatch.setattr(contract, "fund_offer", partial(slow, contract.fund_offer))

    def pay(page, how):
        if how == "by use":
            page.press(ONE if page is one else TWO)
            return lambda: (p := page.look(ONE if page is one else TWO))["over"] and p
        draft = page.said("POST", "quotes", {"listing": page.row["node"], "revision": 1, "budget": str(PRICE)})
        page.said("POST", f"quotes/{draft['id']}/reserve")
        order = page.said("POST", f"quotes/{draft['id']}/pay", {"amount": str(PRICE), "prompt": "hello", "max_tokens": 32, "agreed": True})["order"]
        return lambda: (o := page.said("GET", "orders/" + order))["phase"] not in ("paying", "working") and o

    one.w.backend.gate_at = 1 if answer == "later" else None
    try:
        pay(one, first)
        assert entered.wait(20)
        found = pay(two, "fixed" if first == "by use" else "by use")
        time.sleep(1)
        assert len(asked) == 1 and not found()
        go.set()
        end = until(found)
        assert end["payment"]["state"] == "refused" and end["payment"]["code"] == "same_question", end
        assert sum(len(c.escrow.events.Funded.get_logs(from_block=0)) for c in chain.settlement_contracts()) == 1 == len(asked)
        assert count(chain, one.who) == 2, "nor a second allowance"
        one.w.service.sweep()
        assert one.reserved() == 0, "its place was given back"
    finally:
        go.set()
        one.w.backend.go.set()
        two.hall.close()


def test_who_waits_too_long_for_the_same_question_is_told_which_order(by_use):  # noqa: F811
    """The first one may wait for somebody to look at a wallet. Another question does not wait."""
    w = by_use()
    buyer = w.buyer()
    again = lambda question, new="0x" + "1" * 64: payment.only_once(buyer.chain, buyer.home, question, Blocked, new, set(), wait=0.1)  # noqa: E731
    with again("hello"):
        with pytest.raises(Blocked) as no, again(" hello "):
            pass
        assert (no.value.code, no.value.order) == ("in_progress", "0x" + "1" * 64), "no record yet"
        stream = w.buy(buyer, "hello")
        with pytest.raises(Blocked) as no, again(" hello "):
            pass
        assert (no.value.code, no.value.order) == ("same_question", stream.order_id)
        with again("something else"):
            pass
    pressed = payment.answered(buyer.chain, buyer.home, "hello", Blocked)
    buyer.run(stream, wait=20)
    assert (pressed, payment.answered(buyer.chain, buyer.home, "hello", Blocked)) == (set(), {stream.order_id})
    with pytest.raises(Blocked, match="same question"), payment.only_once(buyer.chain, buyer.home, "hello", Blocked, "new", pressed):
        pass  # answered meanwhile
    with payment.only_once(buyer.chain, buyer.home, "hello", Blocked, "new", {stream.order_id}):
        pass  # asked again by somebody who could know


def test_two_windows_at_the_same_moment(window):
    one = window()
    start = threading.Barrier(2)

    def press(key):
        start.wait()
        return one.page.http.post("/api/streams", json={
            "key": key, "listing": one.row["node"], "prompt": "hello", "max_chars": 100, "max_spend": SPEND,
            "step": one.row["metered"].get("step", 0), "agreed": True})

    one.w.backend.gate_at = 1
    with ThreadPoolExecutor(2) as pool:
        said = sorted(pool.map(press, (ONE, TWO)), key=lambda r: r.status_code)
    assert [s.status_code for s in said] == [200, 409] and said[1].json()["error"] == "same_question"
    one.w.backend.go.set()
    until(lambda: one.funded() == 1 and one.listed()["orders"][0]["state"] == "Delivered")
    assert count(one.chain, one.who) == 2


def test_requests_at_the_same_time_do_not_stop_each_other(rpc, tmp_path):
    """Three kinds of payment, each with records and a lock of its own. Blocks come late, so that they overlap. A payment that is
    being made is not an unknown one, and nobody waits for somebody who waits."""
    deployment, sellers = devchain.deploy(rpc), {}
    for name, staged in (("staged", True), ("metered", False)):
        (tmp_path / name).mkdir()
        sellers[name] = w = make_world(rpc, tmp_path / name, deployment, staged=staged, metered=STEP if staged else METERED, max_concurrency=4)
        if not staged:
            w.service.info = (lambda info=w.service.info: earlier(info()))
        publish(w)
    account = load_or_create_key(tmp_path / "buyer")
    devchain.faucet(rpc, deployment, account.address, START)
    chain = Chain(rpc, deployment, account).market()
    desk = Requests(chain, tmp_path / "buyer", client=httpx.Client(trust_env=False), workers=6)
    entries = {name: next(e.ref for e in trading.read_board(chain)[0] if e.seller == w.seller) for name, w in sellers.items()}
    wishes = [Wish(f"question {n}", max_spend=PRICE, max_chars=None if kind == "fixed" else 20, listing=entries["metered" if kind == "fixed" else kind],
                   billing="fixed" if kind == "fixed" else "metered", step=ANY_STEP if kind == "staged" else None)
              for n, kind in enumerate(("staged", "metered", "fixed"))]
    chain.w3.provider.make_request("evm_setIntervalMining", [1])
    chain.w3.provider.make_request("evm_setAutomine", [False])
    try:
        with ThreadPoolExecutor(len(wishes)) as pool:
            jobs = list(pool.map(lambda n: desk.begin(f"key {n}", wishes[n]), range(len(wishes))))
        assert all(job.done.wait(90) for job in jobs)
    finally:
        chain.w3.provider.make_request("evm_setAutomine", [True])
        chain.w3.provider.make_request("evm_setIntervalMining", [0])
    try:
        assert [job.trouble and job.trouble.code for job in jobs] == [None] * len(jobs)
        assert sum(len(c.escrow.events.Funded.get_logs(from_block=0)) for c in chain.settlement_contracts()) == len(jobs)
    finally:
        desk.close()
        for w in sellers.values():
            w.close()


def test_two_contracts_do_not_use_the_same_transaction_number(by_use, monkeypatch):  # noqa: F811
    """One wallet pays through several contracts. Both sign at the same moment, if nothing keeps them apart."""
    chain = by_use().buyer().chain
    one, two = chain.settlement_contracts()[:2]
    both, real = threading.Barrier(2), chain.account.sign_transaction

    def sign(tx):
        with suppress(threading.BrokenBarrierError):
            both.wait(1)
        return real(tx)

    monkeypatch.setattr(type(chain.account), "sign_transaction", lambda self, tx: sign(tx))
    with ThreadPoolExecutor(2) as pool:
        sent = [pool.submit(c.approve, 7) for c in (one, two)]
        assert all(s.result(30) for s in sent)
    assert (one.allowance(), two.allowance(), count(chain, chain.account.address)) == (7, 7, 2)


def test_who_is_about_to_pay_waits_for_the_other_kind(by_use):  # noqa: F811
    """Its record looks like an unknown payment, but its folder is locked: that one is being paid."""
    w = by_use()
    buyer = w.buyer()
    other = MeteredBuyer(w.buyer(staged=w.rule != "staged").chain, buyer.home) if w.rule == "staged" else w.buyer(staged=True)
    real, entered, go = buyer.chain.fund_offer, threading.Event(), threading.Event()
    buyer.chain.fund_offer = lambda offer: (entered.set(), go.wait(20), real(offer))[2]
    ready = lambda wait: payment.require_certain(other.chain, other.home, Blocked, other.folder, wait=wait)  # noqa: E731
    with ThreadPoolExecutor(2) as pool:
        paying = pool.submit(w.buy, buyer)
        assert entered.wait(20)
        ready(0.3)  # only looks, and leaves it to the last check
        waiting = pool.submit(ready, 60)
        time.sleep(0.5)
        assert not waiting.done()
        go.set()
        assert waiting.result(20) is None and paying.result(20).fund_tx


# -- the money ---------------------------------------------------------------------------------------------
def test_what_the_orders_say_is_what_is_missing(window):
    """After each end, also if the coin cannot be paid back at that moment."""
    one = window()
    w, orders = one.w, {}
    fixed = {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}
    for n, end in enumerate(("confirm", "reject", None)):
        one.press(f"{n}" * 16, prompt=f"question {n}")
        assert one.over(f"{n}" * 16)["payment"]["until"]["what"] == "review"
        orders[end] = one.look(f"{n}" * 16)["order"]
        if end:
            one.said("POST", f"streams/{orders[end]}/{end}", {"agreed": True})
            paid = one.look(f"{n}" * 16)["payment"]
            assert paid["final"] and paid["next"] == "none" and paid["until"] is None and 0 < int(paid["charged"]) < int(SPEND)
    assert len(set(one.missing())) == 1
    for end, cost in (("confirm", PRICE), ("reject", PRICE // 2)):
        draft = one.said("POST", f"quotes/{one.said('POST', 'quotes', fixed)['id']}/reserve")
        order = one.said("POST", f"quotes/{draft['id']}/pay", {"amount": str(PRICE), "prompt": "fixed " + end, "max_tokens": 32, "agreed": True})["order"]
        until(lambda: one.said("GET", "orders/" + order)["phase"] == "received")  # noqa: B023
        assert one.said("GET", "orders/" + order)["payment"]["next"] == "decide"
        paid = one.said("POST", f"orders/{order}/{end}", {"amount": str(PRICE), "agreed": True})["payment"]
        assert (paid["state"], paid["charged"], paid["final"]) == ("confirmed", str(cost), True)
    assert len(set(one.missing())) == 1
    stream = w.buy(one.buyer, "never asked for")
    w.advance(65)
    found = lambda: next(o["payment"] for o in one.listed()["orders"] if o["order"] == stream.order_id)  # noqa: E731
    assert (found()["next"], found()["charged"], found()["until"]) == ("refund", str(stream.offer.cap), None)
    issuer(one.chain, "pause")
    one.said("POST", f"streams/{stream.order_id}/refund", {"agreed": True})
    issuer(one.chain, "unpause")
    assert (found()["charged"], found()["final"]) == (str(stream.offer.cap), False), "the contract still keeps it"
    assert len(set(one.missing())) == 1
    one.chain.collect()
    assert (found()["charged"], found()["final"]) == ("0", True) and len(set(one.missing())) == 1


def test_a_silent_chain_is_not_taken_for_an_answer(by_use, rpc, line):  # noqa: F811
    w = by_use()
    w.rpc = line.url
    one = Window(w)
    w.rpc = rpc
    try:
        one.press(ONE)
        order = one.over(ONE)["order"]
        line.cut()
        for _ in range(2):  # and after a restart, which needs the chain for a moment
            found = one.look(ONE)
            assert (found["order"], found["view"], found["code"]) == (order, None, "unreachable") and found["text"]
            assert found["payment"] == {"state": "unknown", "about": None, "order": order, "asked": CAP, "allowance": None, "charged": None,
                                        "final": False, "code": None, "next": "look", "until": None}
            said = one.said("GET", "streams")
            assert said["allowances"] is None and said["orders"][0]["payment"]["state"] == "unknown"
            one.hall.streams.jobs.clear()
    finally:
        one.hall.close()


@pytest.mark.parametrize("sent", [True, False], ids=["paid", "never paid"])
def test_hundreds_of_old_orders_cost_a_few_questions(window, monkeypatch, sent):
    """The chain is not asked about each of them. Counted below web3, which keeps its own reference to the provider's method."""
    one = window()
    stream = one.w.buy(one.buyer)
    kept = json.loads((one.buyer.orders / f"{stream.order_id}.json").read_text(encoding="utf-8"))
    kept["offer"]["quote"]["expiresAt"], kept["payment_sent"] = 1, sent
    asked, real = [], requests.Session.request

    def counted(self, method, url, *args, **more):
        asked.append(url)
        return real(self, method, url, *args, **more)

    monkeypatch.setattr(requests.Session, "request", counted)

    def cost():
        asked.clear()
        assert payment.unclear(one.hall.chain, one.home) is None
        assert payment.still_open(one.hall.chain, one.home, "nobody asked this", Blocked) is None
        return len(asked)

    def old(numbers):
        for n in numbers:
            (one.buyer.orders / f"0x{n:064x}.json").write_text(json.dumps(kept), encoding="utf-8")

    old(range(1))
    few = cost()
    old(range(300))
    assert 0 < cost() <= few


def test_a_clear_no_is_a_kind_of_its_own():
    """Whoever catches a ChainError as before still does, and never takes an unknown end for a no."""
    assert issubclass(Refused, ChainError) and not issubclass(Unsure, Refused)
