"""Two programs use one wallet: neither takes the other's transaction number or allowance, and what goes wrong is called by its name.

Shown elsewhere and not repeated here: several contracts in one program (test_payment_states.py::
test_two_contracts_do_not_use_the_same_transaction_number, ::test_requests_at_the_same_time_do_not_stop_each_other), one question from
two halls on one folder (::test_two_programs_do_not_sell_one_question_twice), an allowance that is being taken back (test_retry_wallet.py).
Programs of their own: test_shared_wallet.py."""

import errno
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import PRICE, START
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count, no_blocks
from test_discovery import ESCROW, net  # noqa: F401
from test_hall import Page
from test_market import fair  # noqa: F401
from test_streaming import until
from web3.eth import Eth
from web3.exceptions import Web3RPCError

from peercompute import desk, failover, local, payment, reconcile, wallet, webui
from peercompute.api import Job, Requests
from peercompute.buyer import BuyerError, BuyerService
from peercompute.chain import Chain, ChainError, Displaced, NodeSaid, NumberTaken, Refused, Unsure, WalletBusy, refusal
from peercompute.discovery import Peer
from peercompute.relay import SIDES, Relay
from peercompute.streaming import Streams


# -- the words -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("words, code", [
    ("replacement transaction underpriced", "chain_refused"), ("max fee per gas is over the limit", "chain_refused"),
    ("the filter has expired", "chain_refused"), ("lengths differ", "chain_refused"), ("execution reverted: WrongState()", "state_changed"),
    ("insufficient funds for gas * price + value", "no_gas"), ("Pausable: paused", "coin_paused")])
def test_words_of_the_node_decide_nothing(words, code):
    """They were looked through for "price", "the limit" and the like, as if this program had written them."""
    error = refusal(Web3RPCError(words))
    assert isinstance(error, NodeSaid) and webui.explain(error).code == code
    wrapped = BuyerError(f"token approval succeeded, but the last check failed: {error}")
    wrapped.__cause__ = error
    assert webui.explain(wrapped).code == "approved_only"


def test_four_ways_not_to_pay_have_four_names():
    assert webui.explain(BuyerError("price 5 is not the listed one")).code == "bad_price", "only what this program found out itself"
    assert webui.explain(Unsure("no answer")).unsure
    assert webui.explain(refusal(ConnectionError("gone"))).code == "chain" and not isinstance(refusal(ConnectionError("gone")), NodeSaid)
    for error in (NumberTaken(), Displaced(), WalletBusy()):
        said = webui.explain(error)
        assert isinstance(error, Refused) and isinstance(error, ChainError)
        assert (said.code, said.status, said.unsure) == (error.code, 409, False)
        assert "钱包" in said.message and "没有付款" not in said.message, "it may be about an order that is paid"
        paid = {"state": "authorised_unpaid", "code": error.code, "next": "order_again"}
        words, code = webui.of_payment(paid, said)
        assert code == error.code and "这一单没有付款" in words and "报价没有问题" in words
        assert webui.of_payment(paid | {"state": "confirmed"}, said) == (None, None), "it is on the chain after all"


# -- two programs ------------------------------------------------------------------------------------------
class Two:
    """Two programs with one wallet and a folder each. They share nothing but the key, and the desk if there is one."""

    def __init__(self, w):
        self.w, self.one = w, w.buyer()
        (w.tmp / "copy").mkdir()
        shutil.copy(w.tmp / "buyer" / "test-key", w.tmp / "copy" / "test-key")
        self.two = w.buyer("copy")
        assert self.one.address == self.two.address
        self.who = self.one.address

    def funded(self):
        return len(self.one.chain.escrow.events.Funded.get_logs(from_block=0))

    def records(self, buyer):
        return len(list(buyer.orders.glob("0x*.json")))

    def reserved(self):
        return self.w.service.status()["capacity"]["inference"]["reserved"]


@pytest.fixture
def two(by_use):  # noqa: F811
    return Two(by_use(max_concurrency=8))


@pytest.fixture
def sold_twice(monkeypatch):
    """A seller lets a buyer have one unpaid quote at a time. As if the two programs had chosen two sellers."""
    monkeypatch.setattr(Streams, "_limit_unpaid", lambda *_: None)


@pytest.fixture
def alone(monkeypatch):
    """No program knows of another one, as if one of them was of an earlier version or on another computer."""
    monkeypatch.setattr(desk, "take", lambda *_, **__: None)


def slip_in(call, *args, before):
    """Something the other program does right before this call."""
    def changed(*given):
        before()
        return call(*given)
    return changed


def raw(chain, call, **more):
    """Hands over a transaction of this account and waits for nothing."""
    tx = {**chain.unsigned(call), **more}
    return chain.w3.eth.send_raw_transaction(chain.account.sign_transaction(tx).raw_transaction)


def mine(chain):
    chain.w3.provider.make_request("evm_mine", [])


def allowance_of(chain, amount):
    return chain.token.functions.approve(chain.deployment.escrow, amount)


@pytest.mark.parametrize("both", ["same contract", "other contract"])
def test_both_programs_get_a_number_of_their_own(two, monkeypatch, both):
    """Each waits at its signature until the other one signs as well, which must not happen."""
    a = two.one.chain
    b = two.two.chain if both == "same contract" else next(c for c in two.two.chain.settlement_contracts() if c.deployment.escrow != a.deployment.escrow)
    meet, real, met = threading.Barrier(2), type(a.account).sign_transaction, []

    def sign(self, tx):
        try:
            met.append(meet.wait(1))
        except threading.BrokenBarrierError:
            pass
        return real(self, tx)

    monkeypatch.setattr(type(a.account), "sign_transaction", sign)
    with ThreadPoolExecutor(2) as pool:
        sent = [pool.submit(c.approve, 7) for c in (a, b)]
        assert all(s.result(30) for s in sent)
    assert met == [] and count(a, two.who) == 2


@pytest.mark.parametrize("when", ["before the signature", "after the last look", "in a block"])
def test_who_comes_too_late_without_a_desk_sends_nothing_else(two, alone, monkeypatch, when):
    a, b = two.one.chain, two.two.chain
    sent, send = [], Eth.send_raw_transaction
    monkeypatch.setattr(Eth, "send_raw_transaction", lambda self, tx: (sent.append(bytes(tx)), send(self, tx))[1])
    other = lambda: raw(b, allowance_of(b, 9))  # noqa: E731
    with no_blocks(a):
        if when == "before the signature":
            real = a.unsigned
            monkeypatch.setattr(a, "unsigned", lambda call: (real(call), other())[0])
        else:
            real_next, asked = a._next_number, []

            def next_number():
                found = real_next()
                asked.append(found)
                if len(asked) == 2:  # the last look has seen nothing
                    other()
                    mine(a) if when == "in a block" else None
                return found

            monkeypatch.setattr(a, "_next_number", next_number)
        with pytest.raises(NumberTaken):
            a.approve(6)
    assert len(sent) == (1 if when == "before the signature" else 2), "refused before it was sent, or by the node, and never tried again"
    assert (a.allowance(), count(a, two.who)) == (9, 1), "what the other program did stays as it is"


@pytest.mark.parametrize("block", [True, False], ids=["other one in a block", "no block yet"])
def test_a_transaction_that_was_displaced(two, alone, monkeypatch, block):
    a, b = two.one.chain, two.two.chain
    wait = Eth.wait_for_transaction_receipt
    monkeypatch.setattr(Eth, "wait_for_transaction_receipt", lambda self, tx, timeout=0, **more: wait(self, tx, timeout=min(timeout, 2), **more))
    with no_blocks(a), ThreadPoolExecutor(1) as pool:
        job = pool.submit(a.approve, 6)
        until(lambda: count(a, two.who, "pending") == 1)
        dear = b.unsigned(allowance_of(b, 9))
        raw(b, allowance_of(b, 9), nonce=0, maxFeePerGas=5 * dear["maxFeePerGas"], maxPriorityFeePerGas=5 * max(dear["maxPriorityFeePerGas"], 10**9))
        mine(a) if block else None
        with pytest.raises(Displaced if block else Unsure):
            job.result(20)
    assert (a.allowance(), count(a, two.who)) == (9, 1)


# -- one order next to another program ----------------------------------------------------------------------
def test_what_another_program_sends_does_not_make_a_clear_no_unknown(two, monkeypatch):
    """The account has a transaction under way, but not one of this order."""
    one, contract = two.one, two.one.chain
    contract.approve(10**6)
    monkeypatch.setattr(contract, "fund_offer", lambda offer: (_ for _ in ()).throw(NodeSaid("transaction reverted")))
    with no_blocks(contract):
        raw(two.two.chain, contract.token.functions.transfer(two.w.seller, 1))
        with pytest.raises(NodeSaid):
            two.w.buy(one)
        assert contract.sending() and payment.unclear(contract, one.home) is None
        assert (two.records(one), two.reserved()) == (0, 0), "nothing is left, and the place went back"


@pytest.mark.parametrize("notes", ["none", "of an earlier order"])
def test_an_allowance_of_another_program_is_not_an_unknown_one_of_this(two, notes):
    one = two.one
    if notes != "none":
        payment.note(one.home, one.chain, "0x" + "1" * 64, 5)
    with no_blocks(one.chain):
        raw(two.two.chain, allowance_of(two.two.chain, 9))
        with pytest.raises(WalletBusy):
            two.w.buy(one)
        assert (two.records(one), two.reserved(), count(one.chain, two.who, "pending")) == (0, 0, 1)
    two.w.buy(one)
    assert two.funded() == 1


def test_a_refused_allowance_leaves_no_note(two, alone, monkeypatch):
    """Or the one of the other program would be taken for the one of this order."""
    one = two.one
    real, done = one.chain.unsigned, []

    def unsigned(call):
        tx = real(call)
        if call.fn_name == "approve" and not done:
            done.append(raw(two.two.chain, allowance_of(two.two.chain, 9)))
        return tx

    monkeypatch.setattr(one.chain, "unsigned", unsigned)
    with no_blocks(one.chain):
        with pytest.raises(NumberTaken):
            two.w.buy(one)
        assert payment.unclear(one.chain, one.home) is None and two.records(one) == two.reserved() == 0
    assert payment.Look(one.home).allowances(one.chain.market())[0] | {"contract": ""} == {"contract": "", "amount": "9", "order": None, "at": None}


def test_nobody_changes_an_allowance_that_is_about_to_be_used(two, sold_twice, monkeypatch):
    """Both programs order at the same moment, through one contract. The second waits until the first has paid."""
    one, other, order = two.one, two.two, []
    real = one.chain.fund_offer

    def slow(offer):
        order.append("first allowed")
        until(lambda: two.records(other) == 1)
        time.sleep(0.5)  # time enough for the other one to change it
        order.append("first paid")
        return real(offer)

    monkeypatch.setattr(one.chain, "fund_offer", slow)
    approve = other.chain.approve
    monkeypatch.setattr(other.chain, "approve", lambda amount: (order.append("second allows"), approve(amount))[1])
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(two.w.buy, one)
        until(lambda: order)
        second = pool.submit(two.w.buy, other)
        assert first.result(30).fund_tx and second.result(30).fund_tx
    assert order == ["first allowed", "first paid", "second allows"] and two.funded() == 2 and one.chain.allowance() == 0


def test_an_allowance_changed_without_a_desk_is_called_so(two, alone, monkeypatch):
    one = two.one
    monkeypatch.setattr(one.chain, "fund_offer", slip_in(one.chain.fund_offer, before=lambda: two.two.chain.approve(7)))
    with pytest.raises(WalletBusy):
        two.w.buy(one)
    assert (two.funded(), two.records(one), two.reserved(), one.chain.allowance()) == (0, 0, 0, 7)


def late(chain, monkeypatch, quote):
    """The turn comes when the quote is over."""
    real = payment.turn

    def turn(*given):
        chain.w3.provider.make_request("evm_increaseTime", [quote().expiresAt - chain.block_time() + 1])
        mine(chain)
        return real(*given)

    monkeypatch.setattr(payment, "turn", turn)


def test_nothing_is_allowed_for_a_quote_that_ended_while_waiting(two, monkeypatch):
    one, offers = two.one, []
    real = one.chain.order
    monkeypatch.setattr(one.chain, "order", lambda order, *a, **m: (offers.append(order), real(order, *a, **m))[1])
    late(one.chain, monkeypatch, lambda: one.record(offers[-1]).offer.quote)
    with pytest.raises(ChainError, match="expired"):
        two.w.buy(one)
    assert (count(one.chain, two.who, "pending"), two.records(one)) == (0, 0)


@pytest.mark.parametrize("reserve", [False, True])
def test_nor_at_a_fixed_price(fair, monkeypatch, reserve):  # noqa: F811
    fair.alice.publish()
    [entry] = fair.board()[0]
    offer = fair.buyer.request_offer(entry.listing.url, PRICE, entry.seller)
    late(fair.chain, monkeypatch, lambda: offer.quote)
    before = count(fair.chain, fair.chain.account.address, "pending")
    with pytest.raises(ChainError, match="expired"):
        fair.buyer.fund(entry.listing.url, offer, "hello", 32, reserve=reserve)
    assert count(fair.chain, fair.chain.account.address, "pending") == before and fair.chain.allowance() == 0


def test_waiting_ends_and_says_so(two, monkeypatch):
    one = two.one
    monkeypatch.setattr(desk, "ALLOWANCE", 0.3)
    monkeypatch.setattr(desk, "NUMBER", 0.3)
    for what, contract in (("allowance", one.chain.deployment.escrow), ("number", "")):
        held = desk.take(what, two.who, contract, wait=0)
        with pytest.raises(WalletBusy):
            two.w.buy(one)
        assert (count(one.chain, two.who, "pending"), two.records(one), two.reserved()) == (0, 0, 0)
        desk.leave(held)
    two.w.buy(one)
    assert two.funded() == 1


def test_another_wallet_does_not_wait(two):
    other = two.w.buyer("somebody else")
    held = [desk.take("number", two.who, wait=0), desk.take("allowance", two.who, two.one.chain.deployment.escrow, wait=0)]
    assert None not in held
    two.w.buy(other)
    [desk.leave(h) for h in held]
    assert two.funded() == 1


def test_a_silent_chain_does_not_unsay_a_no(two, monkeypatch):
    """The node refused, and is gone when the program looks whether the order is there."""
    one = two.one
    real, gone = one.chain.order, []

    def refused(offer):
        gone.append(True)
        raise NumberTaken()

    monkeypatch.setattr(one.chain, "fund_offer", refused)
    monkeypatch.setattr(one.chain, "order", lambda *a, **m: (_ for _ in ()).throw(ConnectionError("gone")) if gone else real(*a, **m))
    with pytest.raises(NumberTaken):
        two.w.buy(one)
    gone.clear()
    assert payment.unclear(one.chain, one.home) is None and two.records(one) == 0


def test_orders_of_another_folder_stop_this_one_until_its_owner_has_read(two, sold_twice):
    """The way through itself is in test_recovery::test_buyer_who_lost_sight_of_a_payment_buys_nothing_new."""
    def refused():
        with pytest.raises(BuyerError, match="have no record here") as said:
            two.w.buy(two.two)
        words = webui.explain(said.value)
        assert words.code == "older_records" and "另一个文件夹或程序在用同一个钱包" in words.message and "--accept" in words.message
        assert "another folder or program uses the same wallet" in str(said.value) and "--accept" in str(said.value)

    two.w.buy(two.one)
    refused()
    assert len(reconcile.accept_buyer(two.two.home, two.two.chain)["accepted"]) == 1
    two.w.buy(two.two)
    assert len(reconcile.accept_buyer(two.one.home, two.one.chain)["accepted"]) == 1
    two.w.buy(two.one)
    assert two.funded() == 3
    refused()  # a new one, which nobody has read about
    assert two.funded() == 3


def test_an_order_written_down_is_not_stopped_by_one_that_is_paid_meanwhile(two, sold_twice, monkeypatch):
    """Both have a record and nothing is paid. The other folder pays first."""
    meet = threading.Barrier(2)
    monkeypatch.setattr(payment, "turn", slip_in(payment.turn, before=lambda: meet.wait(20)))
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(two.w.buy, b) for b in (two.one, two.two)]
        assert len({j.result(60).order_id for j in jobs}) == 2
    assert two.funded() == 2 and two.one.chain.allowance() == 0 and count(two.one.chain, two.who) == 4, "one allowance and one payment each"


@pytest.mark.parametrize("end", ["Funded", "Refunded", "Rejected"])
def test_an_order_that_stands_on_the_chain_after_all(two, end):
    """A block with the other transaction may be replaced by one with the payment. The record is gone by then."""
    one, w = two.one, two.w
    stream = w.buy(one)
    if end == "Refunded":
        w.advance(200)
        one.chain.close("refund", stream.order_id)
    if end == "Rejected":
        one.run(stream, wait=20)
        one.reject(stream)
    cost = {"Funded": stream.offer.cap, "Refunded": 0}.get(end, START - one.chain.balance(two.who))
    assert end != "Rejected" or 0 < cost < stream.offer.cap
    (one.orders / f"{stream.order_id}.json").unlink()
    asks = Requests(one.chain, one.home)
    asks.jobs[asks._named("key")] = Job("key", asked=int(stream.offer.cap), over=True, trouble=webui.explain(Displaced()),
                                        tried=(one.chain, stream.order_id, stream.offer.quote.expiresAt))
    said = asks.progress("key")
    paid = said["payment"]
    assert (said["trouble"], "code" in said, paid["state"], paid["code"]) == (None, False, "confirmed", None)
    assert paid["charged"] == str(cost), "what it cost, not what was locked"
    asks.close()


# -- a fixed price ------------------------------------------------------------------------------------------
def test_fixed_price_says_the_same_on_the_page(fair, monkeypatch):  # noqa: F811
    """With the state of T43: certain, by hand again, and the seller's place is free."""
    fair.alice.publish()
    page = Page(fair)
    try:
        monkeypatch.setattr(fair.chain, "fund_offer", lambda offer: (_ for _ in ()).throw(NumberTaken()))
        other = Chain(fair.rpc, fair.deployment, fair.chain.account)
        with monkeypatch.context() as lost:
            real = fair.chain.approve
            lost.setattr(fair.chain, "approve", lambda amount: (real(amount), other.w3.provider.make_request("evm_setAutomine", [False]),
                                                                raw(other, other.token.functions.transfer(fair.alice.address, 1)))[0])
            order = page.post(f"quotes/{page.quote()['id']}/pay", page.wanted())["order"]
            view = page.wait(order, "failed")
        paid = view["payment"]
        assert (paid["state"], paid["code"], paid["order"], paid["next"], paid["charged"], paid["final"]) == (
            "authorised_unpaid", "number_taken", order, "order_again", "0", True)
        assert "这一单没有付款" in view["trouble"] and "报价没有问题" in view["trouble"]
        assert fair.alice.service.status()["capacity"]["inference"]["reserved"] == 0
        assert payment.unclear(fair.chain, fair.home) is None
        other.w3.provider.make_request("evm_setAutomine", [True])
        mine(other)
        monkeypatch.undo()
        order = page.post(f"quotes/{page.quote()['id']}/pay", page.wanted())["order"]
        page.wait(order, "received")
        assert fair.chain.balance(fair.chain.account.address) == START - PRICE - 1
    finally:
        page.hall.close()


def test_a_silent_chain_does_not_unsay_a_no_at_a_fixed_price_either(fair, monkeypatch):  # noqa: F811
    fair.alice.publish()
    [entry] = fair.board()[0]
    offer = fair.buyer.request_offer(entry.listing.url, PRICE, entry.seller)
    real, gone = fair.chain.order, []
    monkeypatch.setattr(fair.chain, "fund_offer", lambda offer: (gone.append(True), (_ for _ in ()).throw(NumberTaken())))
    monkeypatch.setattr(fair.chain, "order", lambda *a, **m: (_ for _ in ()).throw(ConnectionError("gone")) if gone else real(*a, **m))
    with pytest.raises(NumberTaken):
        fair.buyer.fund(entry.listing.url, offer, "hello", 32, reserve=True)
    assert list((fair.home / "orders").glob("0x*.json")) == []


def test_a_record_of_a_certain_no_does_not_stop_the_next_order(fair, monkeypatch):  # noqa: F811
    """The place could not be given back, so the record stayed. Another program is sending something all the time."""
    fair.alice.publish()
    buyer = BuyerService(fair.chain, fair.home, client=fair.router)
    [entry] = fair.board()[0]
    offer = buyer.request_offer(entry.listing.url, PRICE, entry.seller)
    monkeypatch.setattr(buyer, "release", lambda *_: (_ for _ in ()).throw(ConnectionError("gone")))
    monkeypatch.setattr(fair.chain, "approve", lambda amount: (_ for _ in ()).throw(WalletBusy()))
    with pytest.raises(WalletBusy):
        buyer.fund(entry.listing.url, offer, "hello", 32, reserve=True)
    [path] = (fair.home / "orders").glob("0x*.json")
    with no_blocks(fair.chain):
        raw(fair.chain, fair.chain.token.functions.transfer(fair.alice.address, 1))
        assert fair.chain.sending()
        assert failover.standing(fair.chain, fair.home, path.stem).code == "never_paid"


# -- what a wallet takes back ---------------------------------------------------------------------------------
def test_an_allowance_of_another_folder_is_not_taken_back(fair, monkeypatch):  # noqa: F811
    lock, escrow = fair.home / "orders" / ".lock", fair.chain.deployment.escrow
    monkeypatch.setattr(wallet, "WalletAccount", type(fair.chain.account))
    payment.note(fair.home, fair.chain, "0x" + "1" * 64, 5)
    fair.chain.approve(9)
    wallet.take_back(fair.chain, lock)
    assert fair.chain.allowance() == 9, "not one that this folder has asked for"
    fair.chain.approve(5)
    held = desk.take("allowance", fair.chain.account.address, escrow, wait=0)
    monkeypatch.setattr(payment.desk, "ALLOWANCE", 0.2)
    wallet.take_back(fair.chain, lock)
    assert fair.chain.allowance() == 5, "somebody is about to use it"
    desk.leave(held)
    for after in (NumberTaken(), Displaced(), WalletBusy()):
        wallet.take_back(fair.chain, lock, after=after)
        assert fair.chain.allowance() == 5, "the other program is still at work"
    wallet.take_back(fair.chain, lock)
    assert fair.chain.allowance() == 0


# -- what two halls on one folder know about sellers -------------------------------------------------------------
def test_two_programs_put_a_seller_into_the_same_segment(tmp_path):
    one, two = Relay(tmp_path, [ESCROW]), Relay(tmp_path, [ESCROW])  # both have read the file while it was empty
    sellers = ["0x" + f"{n:02x}" * 20 for n in range(1, 5)]
    assert [one.side(sellers[0]), two.side(sellers[0]), two.side(sellers[1]), one.side(sellers[1])] == [SIDES[0]] * 2 + [SIDES[1]] * 2
    assert [two.side(sellers[2]), one.side(sellers[3])] == list(SIDES), "in turn, also if the other one was first"
    assert all(one.side(s) == two.side(s) for s in sellers)
    one.close()
    two.close()


def test_an_older_statement_does_not_replace_what_another_program_has_heard(net, tmp_path):  # noqa: F811
    wall, path = lambda: net.clock.now, tmp_path / "peer.sqlite"
    one, two = (Peer(ESCROW, wall=wall, path=path) for _ in range(2))
    assert one.take(net.say(3, withdrawn=True)) == "new" and two.take(net.say(2)) == "new"  # two has not heard of the third
    again = Peer(ESCROW, wall=wall, path=path)
    assert again.take(net.say(2)) == "older than known", "a withdrawn listing would come back"
    assert one.take(net.say(4)) == "new" and two.take(net.say(4, withdrawn=True)) == "new"  # signed twice under one number
    last = Peer(ESCROW, wall=wall, path=path)
    assert [r["state"] for r in last.view(net.board)] == ["contradictory"]
    [p.close() for p in (one, two, again, last)]


# -- the desk itself --------------------------------------------------------------------------------------------
def test_without_a_place_for_locks_everything_goes_on(two, monkeypatch, tmp_path):
    file = tmp_path / "file"
    file.write_text("", encoding="utf-8")
    monkeypatch.setenv("PEERCOMPUTE_WALLETS", str(file / "below"))
    assert desk.take("number", two.who, wait=0) is None
    monkeypatch.setenv("PEERCOMPUTE_WALLETS", str(tmp_path / "desk"))
    with monkeypatch.context() as full:
        full.setattr(local.os, "open", lambda *_, **__: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
        assert desk.take("number", two.who, wait=0) is None
    real = local._try_lock

    def no_locks(handle, strict=False):
        if strict:
            raise OSError(errno.ENOLCK, "none")
        return real(handle)

    with monkeypatch.context() as remote:  # a folder of another computer that knows no locks
        remote.setattr(local, "_try_lock", no_locks)
        assert desk.take("number", two.who, wait=0) is None
        two.w.buy(two.one)
    assert two.funded() == 1


def test_names_of_the_locks_tell_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("PEERCOMPUTE_WALLETS", str(tmp_path / "desk"))
    who, contract = "0x" + "aB" * 20, "0x" + "Cd" * 20
    held = [desk.take("number", who, wait=0), desk.take("allowance", who, contract, wait=0)]
    with pytest.raises(local.LockedError):
        desk.take("number", who.lower(), wait=0)
    [desk.leave(h) for h in held]
    names = {p.name: p.read_text(encoding="utf-8") for p in (tmp_path / "desk").iterdir()}
    assert len(names) == 2 and set(names.values()) == {""} and not any(x[2:].lower() in n.lower() for n in names for x in (who, contract))
    if local.os.name != "nt":
        assert (tmp_path / "desk").stat().st_mode & 0o777 == 0o700
    monkeypatch.delenv("PEERCOMPUTE_WALLETS")
    assert desk.folder().parts[-2:] == (".peercompute", "wallets")
