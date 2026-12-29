"""When an open order gives back its place and the buyer's money: by its own deadlines, in block time.

`pytest -rP` prints one line per step.
"""

import json
import sqlite3
import threading

import pytest
from conftest import PRICE, START, URL
from test_capacity import BUSY, LOCKED, OK, UNPAID, at_once, places
from test_capacity import ask as quote_status
from test_reliability import Barrier, admin, in_background, unavailable  # noqa: F401

from peercompute.store import Store

PAID = (START - PRICE, PRICE, 0)


@pytest.fixture
def clock(world):
    """From here on the chain has no clock of its own: a block comes only with a transaction or `clock(time)`."""
    rpc = world.chain.w3.provider.make_request
    assert "error" not in rpc("evm_setIntervalMining", [0])
    assert "error" not in rpc("evm_setAutomine", [True])

    def at(moment, mine=True):
        """Unless `mine`, the next transaction gets this block time."""
        assert "error" not in rpc("evm_setNextBlockTimestamp", [moment])
        if mine:
            rpc("evm_mine", [])
            assert world.chain.block_time() == moment

    return at


@pytest.fixture
def one(world):
    return lambda **offer: world.restart(max_open_orders=1, **offer)


def report(world, step, order_id):
    found = (world.chain.order(order_id).state, places(world, step)[0], world.balances(), world.backend.calls)
    sent = world.chain.w3.eth.get_transaction_count(world.seller)
    print("DEADLINE %s: chain=%s open=%s balances=%s runs=%s seller transactions=%s" % (step, *found, sent))
    return found


def seller_transactions(world):
    return world.chain.w3.eth.get_transaction_count(world.seller)


def deadline_of(offer):
    return offer.quote.expiresAt


def order_id_of(world):
    [row] = world.provider.store._all("SELECT id FROM orders WHERE state='quoted'")
    return row["id"]


def buy_at(world, clock, monkeypatch, moment):
    """The payment itself lands in a block with exactly this time."""
    offer, real = world.buyer.request_offer(URL, PRICE), world.chain.fund
    moment = moment(offer) if callable(moment) else moment

    def fund(*args):
        clock(moment, mine=False)
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(world.chain, "fund", fund)
        purchase = world.buyer.fund(URL, offer, "hello", 32)
    assert world.chain.order(purchase.order_id).deliver_by == moment + offer.quote.deliveryWindow
    return purchase


# -- never paid --------------------------------------------------------------------------------------
def test_unpaid_quote_leaves_right_after_its_last_second(world, one, clock, monkeypatch):
    provider = one()
    offer = world.buyer.request_offer(URL, PRICE)
    order_id, last = order_id_of(world), deadline_of(offer)
    clock(last)
    provider.sweep()
    assert report(world, "at expiresAt", order_id) == ("None", 1, UNPAID, 0) and quote_status(world) == BUSY
    clock(last + 1)
    for broken in ("order", "block_time"):
        with monkeypatch.context() as patch:
            patch.setattr(provider.chain, broken, unavailable)
            if broken == "order":
                provider.sweep()
            else:
                pytest.raises(Exception, provider.sweep)
        assert report(world, f"expiresAt + 1, {broken} unreadable", order_id) == ("None", 1, UNPAID, 0)
    provider.sweep()
    assert report(world, "expiresAt + 1, chain back", order_id) == ("None", 0, UNPAID, 0)
    assert quote_status(world) == OK and seller_transactions(world) == 0


# -- paid, never started -----------------------------------------------------------------------------
@pytest.mark.parametrize("quote_ttl", [60, 300], ids=["usual", "deadline before expiresAt"])
def test_paid_order_nobody_started_is_refunded_at_its_own_deadline(world, one, clock, monkeypatch, quote_ttl):
    provider = one(quote_ttl=quote_ttl)
    purchase = world.buy()
    order_id, deliver_by = purchase.order_id, world.chain.order(purchase.order_id).deliver_by
    if quote_ttl == 300:
        assert deliver_by < deadline_of(purchase.offer) - 200
    clock(deliver_by)
    provider.sweep()
    assert report(world, "paid, at deliverBy", order_id) == ("Funded", 1, LOCKED, 0) and quote_status(world) == BUSY
    clock(deliver_by + 1)
    with monkeypatch.context() as patch:
        patch.setattr(provider.chain, "close", unavailable)
        provider.sweep()
        provider.sweep()
    assert report(world, "deliverBy + 1, refund failed", order_id) == ("Funded", 1, LOCKED, 0)
    assert provider.store.counts() == {"failed": 1}
    provider.sweep()
    assert report(world, "deliverBy + 1, retried", order_id) == ("Refunded", 0, UNPAID, 0)
    assert quote_status(world) == OK
    provider.sweep()
    assert seller_transactions(world) == 1


def test_payment_in_the_last_second_is_honoured_after_a_restart(world, one, clock, monkeypatch):
    one()
    purchase = buy_at(world, clock, monkeypatch, deadline_of)
    order_id, last = purchase.order_id, deadline_of(purchase.offer)
    clock(last + 1)
    provider = one(delivery_window=30)
    provider.sweep()
    provider.sweep()
    assert report(world, "paid at expiresAt, restarted", order_id) == ("Funded", 1, LOCKED, 0)
    assert world.chain.order(order_id).deliver_by == last + 60, "the new configuration is for new quotes"
    for _ in range(2):
        assert world.buyer.collect(world.buyer.load(order_id), wait=5).ok
    assert report(world, "fetched twice", order_id) == ("Delivered", 1, LOCKED, 1)
    world.buyer.close("confirm", order_id)
    provider.sweep()
    assert report(world, "confirmed", order_id) == ("Settled", 0, PAID, 1)


def test_payment_in_the_last_second_runs_until_its_own_deadline(world, one, clock, monkeypatch):
    one()
    purchase = buy_at(world, clock, monkeypatch, deadline_of)
    last = deadline_of(purchase.offer)
    provider = one(delivery_window=30, max_concurrency=2)
    for moment, expected in ((last + 31, ("Funded", 1, LOCKED, 0)), (last + 60, ("Funded", 1, LOCKED, 0)),
                             (last + 61, ("Refunded", 0, UNPAID, 0))):
        clock(moment)
        provider.sweep()
        assert report(world, f"expiresAt + {moment - last}", purchase.order_id) == expected


def test_buyer_who_took_the_refund_first(world, one, clock):
    provider = one()
    purchase = world.buy()
    clock(world.chain.order(purchase.order_id).deliver_by + 1)
    world.buyer.close("refund", purchase.order_id)
    provider.sweep()
    assert report(world, "refunded by the buyer", purchase.order_id) == ("Refunded", 0, UNPAID, 0)
    assert seller_transactions(world) == 0 and provider.store.counts() == {"refunded": 1}


# -- at the same time --------------------------------------------------------------------------------
def test_sweeps_at_the_same_time(world, clock):
    unpaid, purchase = world.buyer.request_offer(URL, PRICE), world.buy()
    clock(max(deadline_of(unpaid), world.chain.order(purchase.order_id).deliver_by) + 1)
    at_once(*[world.provider.sweep] * 4)
    world.provider.sweep()
    assert report(world, "four sweeps", purchase.order_id) == ("Refunded", 0, UNPAID, 0)
    assert world.provider.store.counts() == {"refunded": 1} and seller_transactions(world) == 1


def test_sweep_does_not_interrupt_a_running_order(world, one, clock, monkeypatch):
    """Started in time: neither its deadline nor a pause takes it away; the result is then judged by the contract."""
    provider = one()
    purchase = world.buy()
    deliver_by = world.chain.order(purchase.order_id).deliver_by
    entered, go_on, real = threading.Event(), threading.Event(), world.backend.generate

    def slow(*args):
        entered.set()
        assert go_on.wait(30)
        return real(*args)

    monkeypatch.setattr(world.backend, "generate", slow)
    answer = in_background(lambda: world.http.post("/v0/inference", json=purchase.sent.model_dump()).status_code)
    assert entered.wait(20)
    clock(deliver_by)
    provider.pause()
    at_once(provider.sweep, provider.sweep)
    assert provider.store.counts() == {"running": 1} and seller_transactions(world) == 0
    assert report(world, "running at deliverBy, paused", purchase.order_id)[:3] == ("Funded", 1, LOCKED)
    clock(deliver_by + 1)
    provider.sweep()
    assert provider.store.counts() == {"running": 1} and seller_transactions(world) == 0
    go_on.set()
    answer()
    provider.sweep()
    assert report(world, "finished too late", purchase.order_id) == ("Refunded", 0, UNPAID, 1)


def test_start_wins_over_a_sweep_that_already_decided(world, one, clock, monkeypatch):
    provider = one()
    purchase = world.buy()
    row = provider.store.get(purchase.order_id)
    clock(world.chain.order(purchase.order_id).deliver_by + 1)
    hold = Barrier(monkeypatch, provider.chain, "order")  # the sweep has seen: overdue and not started
    swept = in_background(provider.sweep)
    assert hold.reached.wait(10)
    assert provider.store.start(row["id"], "0x00")
    hold.go_on.set()
    swept()
    assert provider.store.counts() == {"running": 1} and seller_transactions(world) == 0


# -- cost and lost connections -----------------------------------------------------------------------
def test_quotes_that_are_not_due_cost_nothing(world, monkeypatch):
    provider = world.restart()
    for _ in range(20):
        world.buyer.request_offer(URL, PRICE)
    purchase, asked, real = world.buy(), [], provider.chain.order
    monkeypatch.setattr(provider.chain, "order", lambda order_id: asked.append(order_id) or real(order_id))
    ranges, payments = [], provider.chain.payments
    monkeypatch.setattr(provider.chain, "payments", lambda *r: ranges.append(r) or payments(*r))
    seen = []
    provider.store._db.set_trace_callback(seen.append)
    for _ in range(3):
        provider.sweep()
        world.advance(1)
    provider.store._db.set_trace_callback(None)
    assert asked == [], "one query for new payments has to be enough"
    assert not [sql for sql in seen if sql.startswith("SELECT") and ("offer" in sql or "*" in sql)]
    assert ranges[0][0] == 0 and all(a[1] + 1 == b[0] for a, b in zip(ranges, ranges[1:])), ranges
    provider.pause()
    provider.sweep()
    assert set(asked) == {purchase.order_id}, "in a pause only paid orders are looked at"
    assert world.chain.order(purchase.order_id).state == "Refunded" and provider.store.counts()["quoted"] == 20


@pytest.mark.parametrize("broken", ["height", "payments"])
def test_payments_missed_in_an_outage_are_found_later(world, one, clock, monkeypatch, broken):
    provider = one(quote_ttl=300)
    purchase = world.buy()
    clock(world.chain.order(purchase.order_id).deliver_by + 1)
    with monkeypatch.context() as patch:
        patch.setattr(provider.chain, broken, unavailable)
        provider.sweep()
        assert report(world, f"{broken} unreadable", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    provider.sweep()
    assert report(world, "chain back", purchase.order_id) == ("Refunded", 0, UNPAID, 0)


def test_unseen_payment_is_noticed_before_a_quote_is_dropped(world, one, clock, monkeypatch):
    """Even if the list of payments never arrives, the order itself is asked for."""
    one()
    purchase = buy_at(world, clock, monkeypatch, deadline_of)
    provider = world.provider
    monkeypatch.setattr(provider.chain, "payments", unavailable)
    for later in (1, 60):
        clock(deadline_of(purchase.offer) + later)
        row = provider.store.get(purchase.order_id)
        provider._settle_quote(purchase.order_id, {**row, "deliver_by": None}, world.chain.block_time())
        provider.sweep()
        assert report(world, "payments never read", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    clock(deadline_of(purchase.offer) + 61)
    provider.sweep()
    assert report(world, "still never read", purchase.order_id) == ("Refunded", 0, UNPAID, 0)


def test_paid_order_the_chain_suddenly_does_not_know_is_kept(world, one, clock, monkeypatch):
    provider = one()
    purchase, real = world.buy(), provider.chain.order
    provider.sweep()
    clock(deadline_of(purchase.offer) + 61)
    with monkeypatch.context() as patch:  # as if connected to another chain for a while
        patch.setattr(provider.chain, "order", lambda _: real("0x" + "00" * 32))
        provider.sweep()
    assert report(world, "unknown to the chain", purchase.order_id) == ("Funded", 1, LOCKED, 0)
    provider.sweep()
    assert report(world, "known again", purchase.order_id) == ("Refunded", 0, UNPAID, 0)


# -- journals of earlier versions --------------------------------------------------------------------
def as_before(world):
    """Turn the journal into one of the version before: same rows, without the new columns."""
    world.provider.store.close()
    path = world.tmp / "seller/orders.sqlite"
    db = sqlite3.connect(path)
    db.execute("DROP INDEX open_orders")
    for column in ("pay_by", "deliver_by"):
        db.execute(f"ALTER TABLE orders DROP COLUMN {column}")
    db.commit()
    db.close()
    world.provider = None
    return path


def test_journal_of_the_previous_version(world, clock, monkeypatch):
    unpaid = world.buyer.request_offer(URL, PRICE)
    unpaid_id = order_id_of(world)
    late = buy_at(world, clock, monkeypatch, deadline_of)
    path = as_before(world)
    store = Store(path)
    rows = {row["id"]: row for row in store._all("SELECT * FROM orders")}
    assert rows[unpaid_id]["pay_by"] == deadline_of(unpaid) and rows[late.order_id]["pay_by"] == deadline_of(late.offer)
    assert json.loads(rows[unpaid_id]["offer"])["quote"]["expiresAt"] == rows[unpaid_id]["pay_by"]
    store.close()
    world.provider = world.new_provider(delivery_window=30)
    clock(max(deadline_of(unpaid), deadline_of(late.offer)) + 1)
    world.provider.sweep()
    assert world.provider.store.counts() == {"quoted": 1} and world.provider.store.get(unpaid_id) is None
    clock(world.chain.order(late.order_id).deliver_by + 1)
    world.provider.sweep()
    assert report(world, "from the old journal", late.order_id) == ("Refunded", 0, UNPAID, 0)


def test_unreadable_old_quote_keeps_its_old_deadline(world):
    path = as_before(world)
    db = sqlite3.connect(path)
    db.execute("INSERT INTO orders (id, offer, forget_after) VALUES ('x', '{}', 77)")
    db.commit()
    db.close()
    store = Store(path)
    assert store.get("x")["pay_by"] == 77 and store.due(77, False) == [] and len(store.due(78, False)) == 1
    store.close()


def test_new_start_of_the_test_chain_is_noticed(world, one):
    """Fewer blocks than before means another chain, whose payments have to be read from its beginning."""
    provider = one()
    provider._payments_seen = provider.chain.height() + 1000
    purchase = world.buy()
    provider.sweep()
    assert provider.store.get(purchase.order_id)["deliver_by"] == world.chain.order(purchase.order_id).deliver_by
