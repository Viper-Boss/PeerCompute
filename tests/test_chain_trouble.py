"""The chain does not know an order, or cannot be read: a seller must not lose track of a paid order.

`pytest -rP` prints one line per step. State and balances always come from the buyer's connection.
"""

import socket
import threading
from dataclasses import replace

import pytest
from conftest import DEPLOYER, PRICE, START, URL
from fastapi.testclient import TestClient
from test_capacity import BUSY, LOCKED, OK, UNPAID, places
from test_capacity import ask as quote_status
from test_deadlines import PAID, buy_at, clock, deadline_of, one, order_id_of, report, seller_transactions  # noqa: F401
from test_reliability import Barrier, in_background
from web3.exceptions import BadFunctionCallOutput, Web3RPCError

from peercompute import devchain
from peercompute.chain import Chain, explain
from peercompute.provider import admin_app

SECRET = "access-key-7f3a"
RPC_ERROR = Web3RPCError(f"cannot serve http://node.invalid/{SECRET}")


@pytest.fixture
def empty_chain(world):
    """The same contracts at the same addresses, without any order."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = devchain.start_anvil(port)
    assert devchain.deploy(f"http://127.0.0.1:{port}", deployer=DEPLOYER) == world.deployment
    yield f"http://127.0.0.1:{port}"
    devchain.stop_anvil(process)


@pytest.fixture(params=["other chain", "one answer"])
def sweep_without_orders(world, request, monkeypatch):
    """One or more sweeps during which the seller's chain knows no order; afterwards everything is as before."""
    other = request.getfixturevalue("empty_chain") if request.param == "other chain" else None

    def run(times=1):
        provider = world.provider
        with monkeypatch.context() as patch:
            if other:
                patch.setattr(provider, "chain", Chain(other, world.deployment, provider.chain.account))
            else:
                real = provider.chain.order
                patch.setattr(provider.chain, "order", lambda _: real("0x" + "00" * 32))
            for _ in range(times):
                provider.sweep()

    return run


def fails(error=RPC_ERROR):
    def call(*_, **__):
        raise error

    return call


def overdue(world, clock, *purchases):  # noqa: F811
    clock(max(world.chain.order(p.order_id).deliver_by for p in purchases) + 1)


# -- the order is unknown for a while ----------------------------------------------------------------
def test_pending_refund_survives(world, one, clock, monkeypatch, sweep_without_orders):  # noqa: F811
    provider = one()
    purchase = world.buy()
    overdue(world, clock, purchase)
    with monkeypatch.context() as patch:
        patch.setattr(provider.chain, "close", fails())
        provider.sweep()
    assert provider.store.counts() == {"failed": 1}
    provider = one()
    sweep_without_orders(2)
    assert report(world, "refund pending, order unknown", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    assert quote_status(world) in (BUSY, (503, "paused"))  # full, or held back while the chain does not know a paid order
    provider.sweep()
    assert report(world, "order known again", purchase.order_id) == ("Refunded", 0, UNPAID, 0)
    one().sweep()
    world.provider.sweep()
    assert seller_transactions(world) == 1 and world.balances() == UNPAID


def test_delivered_order_is_still_collected(world, one, clock, sweep_without_orders):  # noqa: F811
    provider = one()
    purchase = world.buy()
    assert world.buyer.collect(purchase, wait=5).ok
    stored = provider.store.get(purchase.order_id)["delivery"]
    sweep_without_orders(2)
    assert report(world, "delivered, order unknown", purchase.order_id) == ("Delivered", 1, LOCKED, 1)
    assert stored and provider.store.get(purchase.order_id)["delivery"] == stored
    assert world.buyer.collect(purchase, wait=5).ok, "the result can still be fetched"
    clock(world.chain.block_time() + 75)
    provider = one()
    provider.sweep()
    assert report(world, "review over, order known again", purchase.order_id) == ("Settled", 0, PAID, 1)
    one().sweep()
    world.provider.sweep()
    assert seller_transactions(world) == 2 and world.balances() == PAID


def test_result_not_yet_on_chain_is_kept(world, one, monkeypatch, sweep_without_orders):  # noqa: F811
    provider = one()
    purchase = world.buy()
    with monkeypatch.context() as patch:
        patch.setattr(provider.chain, "deliver", fails(ConnectionError(SECRET)))
        reply = world.http.post("/v0/inference", json=purchase.sent.model_dump())
        assert (reply.status_code, reply.json()["error"]) == (503, "chain_unavailable") and SECRET not in reply.text
    sweep_without_orders()
    assert report(world, "result stored, order unknown", purchase.order_id) == ("Funded", 1, LOCKED, 1)
    provider.sweep()
    assert report(world, "order known again", purchase.order_id) == ("Delivered", 1, LOCKED, 1)


def test_interrupted_run_is_refunded_later(world, one, sweep_without_orders):  # noqa: F811
    provider = one()
    purchase = world.buy()
    assert provider.store.start(purchase.order_id, "0x00")
    sweep_without_orders()
    assert provider.store.counts() == {"running": 1}
    one()  # as after a crash
    sweep_without_orders()
    assert report(world, "crashed, order unknown", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    world.provider.sweep()
    assert report(world, "order known again", purchase.order_id) == ("Refunded", 0, UNPAID, 0)


@pytest.mark.parametrize("ending", ["claim", "confirm", "reject"])
def test_delivery_believed_lost_is_not_booked_as_a_refund(world, one, clock, ending):  # noqa: F811
    """The provider gave up on it, but the transaction was mined after all."""
    provider = one()
    purchase = world.buy()
    assert world.buyer.collect(purchase, wait=5).ok
    assert provider.store.move(purchase.order_id, "done", "failed")
    if ending == "claim":
        provider.sweep()
        assert places(world, "found delivered") == (1, 0)
        clock(world.chain.order(purchase.order_id).review_by + 1)
    else:
        world.buyer.close(ending, purchase.order_id)
        provider.sweep()
    provider.sweep()
    assert provider.store.counts() == {"closed": 1}
    expected = ("Rejected", 0, (START - PRICE + PRICE // 2 + 1, PRICE // 2, 0), 1) if ending == "reject" else (
        "Settled", 0, PAID, 1)
    assert report(world, ending, purchase.order_id) == expected
    assert seller_transactions(world) == (2 if ending == "claim" else 1)


# -- a payment seen only by a request ---------------------------------------------------------------
def refused_as_busy(world):
    """Paid, asked for, and turned away because the only slot is taken. No sweep has read the payment yet."""
    purchase, provider = world.buy(), world.provider
    assert provider._slots.acquire()
    reply = world.http.post("/v0/inference", json=purchase.sent.model_dump())
    provider._slots.release()
    assert (reply.status_code, reply.json()["error"]) == (503, "busy")
    assert provider.store.get(purchase.order_id)["deliver_by"] == world.chain.order(purchase.order_id).deliver_by
    return purchase


@pytest.mark.parametrize("restart", [True, False], ids=["restarted", "same process"])
@pytest.mark.parametrize("elsewhere", [True, False], ids=["order unknown for a while", "same chain"])
def test_paid_order_turned_away_can_still_run(world, one, clock, monkeypatch, sweep_without_orders, elsewhere,  # noqa: F811
                                              restart):
    limits = {"quote_ttl": 15, "delivery_window": 120}
    one(**limits)
    purchase = refused_as_busy(world)
    if restart:
        one(**limits)
    clock(world.chain.block_time() + 25)
    assert world.chain.block_time() > deadline_of(purchase.offer)
    if elsewhere:
        monkeypatch.setattr(world.provider.chain, "payments", lambda *_: {})  # nor do the logs show it
        sweep_without_orders(2)
    world.provider.sweep()
    assert report(world, "turned away, quote expired", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    for _ in range(2):
        assert world.http.post("/v0/inference", json=purchase.sent.model_dump()).status_code == 200
    assert report(world, "asked again, twice", purchase.order_id) == ("Delivered", 1, LOCKED, 1)
    assert seller_transactions(world) == 1


@pytest.mark.parametrize("elsewhere", [True, False], ids=["order unknown for a while", "same chain"])
def test_paid_order_turned_away_is_refunded_once(world, one, clock, monkeypatch, sweep_without_orders,  # noqa: F811
                                                 elsewhere):
    limits = {"quote_ttl": 15, "delivery_window": 120}
    one(**limits)
    purchase = refused_as_busy(world)
    one(**limits)
    clock(world.chain.block_time() + 25)
    if elsewhere:
        sweep_without_orders(2)
    deliver_by = world.chain.order(purchase.order_id).deliver_by
    clock(deliver_by)
    world.provider.sweep()
    assert report(world, "turned away, at deliverBy", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    clock(deliver_by + 1)
    if elsewhere:
        sweep_without_orders()
    world.provider.sweep()
    one(**limits).sweep()
    world.provider.sweep()
    assert report(world, "deliverBy + 1", purchase.order_id) == ("Refunded", 0, UNPAID, 0)
    assert seller_transactions(world) == 1


def test_request_during_a_sweep_with_an_old_look(world, one, clock, monkeypatch):  # noqa: F811
    """The sweep has been told that there is no order; before it acts, a request finds the payment."""
    provider = one(quote_ttl=15, delivery_window=120)
    purchase = world.buy()
    clock(deadline_of(purchase.offer) + 1)
    unknown = provider.chain.order("0x" + "00" * 32)
    real, main = provider.chain.order, threading.current_thread()
    with monkeypatch.context() as patch:
        patch.setattr(provider.chain, "payments", lambda *_: {})
        sweeper = []
        patch.setattr(provider.chain, "order",
                      lambda i: unknown if threading.current_thread() in sweeper else real(i))
        hold = Barrier(patch, provider.chain, "order", holds=lambda *_: threading.current_thread() in sweeper)

        def sweep():
            sweeper.append(threading.current_thread())
            provider.sweep()

        swept = in_background(sweep)
        assert hold.reached.wait(10) and main not in sweeper
        assert provider._slots.acquire()
        assert world.http.post("/v0/inference", json=purchase.sent.model_dump()).json()["error"] == "busy"
        provider._slots.release()
        hold.go_on.set()
        swept()
    assert report(world, "after the sweep", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    assert world.buyer.collect(purchase, wait=5).ok and world.backend.calls == 1


def test_payment_that_differs_from_the_quote_is_not_noted(world, monkeypatch):
    purchase, real = world.buy(), world.provider.chain.order
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "order", lambda i: replace(real(i), amount=1))
        reply = world.http.post("/v0/inference", json=purchase.sent.model_dump())
    assert reply.json()["error"] == "not_funded"
    assert world.provider.store.get(purchase.order_id)["deliver_by"] is None


# -- reading fails -----------------------------------------------------------------------------------
@pytest.mark.parametrize("error", [RPC_ERROR, BadFunctionCallOutput(SECRET), ConnectionError(SECRET),
                                   ValueError(SECRET)], ids=lambda e: type(e).__name__)
def test_unreadable_payments_stop_no_order(world, clock, monkeypatch, caplog, error):  # noqa: F811
    provider = world.restart(max_open_orders=2)
    unpaid = world.buyer.request_offer(URL, PRICE)
    purchase = world.buy()
    clock(max(deadline_of(unpaid), world.chain.order(purchase.order_id).deliver_by) + 1)
    seen = provider._payments_seen
    with monkeypatch.context() as patch:
        patch.setattr(provider.chain.w3.eth, "get_logs", fails(error))
        provider.sweep()
        assert report(world, "payments unreadable", purchase.order_id) == ("Refunded", 0, UNPAID, 0)
        provider.sweep()
        assert provider._payments_seen == seen, "the failed range has to be read again"
    provider.sweep()
    assert provider._payments_seen == provider.chain.height() and seller_transactions(world) == 1
    assert "cannot read payments" in caplog.text and SECRET not in caplog.text


@pytest.mark.parametrize("error", [RPC_ERROR, BadFunctionCallOutput(SECRET), ConnectionError(SECRET),
                                   ValueError(SECRET)], ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("broken", ["order", "close"])
def test_one_unreadable_order_does_not_hold_up_another(world, clock, monkeypatch, caplog, error, broken):  # noqa: F811
    provider = world.provider
    first, second = world.buy(), world.buy()
    overdue(world, clock, first, second)
    provider._notice_payments()
    [bad, good] = [row["id"] for row in provider.store.due(world.chain.block_time(), False)]
    real = getattr(provider.chain, broken)

    def partly(*args):
        if args[-1] == bad:
            raise error
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(provider.chain, broken, partly)
        provider.sweep()
        provider.sweep()
    assert report(world, f"{broken} of the other fails", good) == ("Refunded", 1, (START - PRICE, 0, PRICE), 0)
    assert world.chain.order(bad).state == "Funded"
    provider.sweep()
    assert report(world, "readable again", bad) == ("Refunded", 0, UNPAID, 0)
    assert seller_transactions(world) == 2 and SECRET not in caplog.text


@pytest.mark.parametrize("error", [RPC_ERROR, ConnectionError(SECRET)], ids=lambda e: type(e).__name__)
def test_callers_get_a_plain_answer_they_can_retry(world, monkeypatch, caplog, error):
    purchase = world.buy()
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "order", fails(error))
        reply = world.http.post("/v0/inference", json=purchase.sent.model_dump())
        patch.setattr(world.provider.chain, "balance", fails(error))
        status = TestClient(admin_app(world.provider, "t")).get("/status", headers={"Authorization": "Bearer t"})
    for answer in (reply, status):
        assert (answer.status_code, answer.json()["error"]) == (503, "chain_unavailable")
        assert SECRET not in answer.text
    assert SECRET not in caplog.text and quote_status(world) == OK
    assert world.buyer.collect(purchase, wait=5).ok and world.backend.calls == 1


def test_no_url_in_error_texts():
    assert SECRET not in explain(RPC_ERROR) and "cannot serve" in explain(RPC_ERROR)


# -- an old look at the order ------------------------------------------------------------------------
def test_payment_noted_meanwhile_is_not_dropped(world, one, clock, monkeypatch):  # noqa: F811
    """The first sweep missed the payment and is told that there is no order; meanwhile a second one notes it."""
    provider = one()
    purchase = buy_at(world, clock, monkeypatch, deadline_of)
    clock(deadline_of(purchase.offer) + 1)
    unknown = provider.chain.order("0x" + "00" * 32)
    first, real, payments = [], provider.chain.order, provider.chain.payments
    monkeypatch.setattr(provider.chain, "payments", lambda *r: payments(*r) if first else first.append(1) or {})
    provider._payments_seen = -1
    main = threading.current_thread()
    monkeypatch.setattr(provider.chain, "order", lambda i: real(i) if threading.current_thread() is main else unknown)
    hold = Barrier(monkeypatch, provider.chain, "order")
    swept = in_background(provider.sweep)
    assert hold.reached.wait(10)
    provider._payments_seen = -1  # as if the second one had begun from the same block
    provider.sweep()
    assert provider.store.get(purchase.order_id)["deliver_by"] is not None
    hold.go_on.set()
    swept()
    assert report(world, "after both sweeps", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    monkeypatch.undo()
    assert world.buyer.collect(purchase, wait=5).ok and world.backend.calls == 1


def test_unpaid_quote_still_leaves(world, one, clock, sweep_without_orders):  # noqa: F811
    one()
    offer = world.buyer.request_offer(URL, PRICE)
    order_id = order_id_of(world)
    clock(deadline_of(offer) + 1)
    world.provider.sweep()
    assert report(world, "never paid", order_id) == ("None", 0, UNPAID, 0) and quote_status(world) == OK
