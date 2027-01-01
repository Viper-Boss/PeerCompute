"""Independent tests for post-broadcast lost-receipt failures on the last daily idle listing-budget slot."""

import threading

import pytest
from conftest import PRICE
from test_idle import RULES
from test_idle_budget_failure import (
    MAX_CHANGES,
    _assert_public_info_clean,
    _assert_refused_paused,
    _complete_and_assert_market_order,
    _make_home,
    _Worker,
)
from test_market import fair  # noqa: F401

from peercompute import idle
from peercompute import market as trading
from peercompute.chain import ChainError
from peercompute.protocol import digest, fee_on


@pytest.fixture
def failure_home(fair, monkeypatch):  # noqa: F811
    h = _make_home(fair, monkeypatch)
    try:
        yield h
    finally:
        h.stop()


@pytest.fixture
def withdraw_home(fair, monkeypatch):  # noqa: F811
    h = _make_home(
        fair,
        monkeypatch,
        offer_overrides={"delivery_window": 300, "result_ttl": 300, "review_window": 60},
    )
    try:
        yield h
    finally:
        h.stop()


def test_mined_changes_with_missing_receipts_survive_restart_without_spending_again(failure_home, monkeypatch):
    """A remaining budget must not turn a missing receipt into a second publication or stale withdrawal."""
    h = failure_home
    h.set_wall((int(h.now()) // idle.DAY + 1) * idle.DAY + 12 * 3600)
    started = h.sent()
    publish, withdraw = trading.publish, h.node_chain.withdraw

    def lose_publish(*args, **kwargs):
        publish(*args, **kwargs)
        raise ChainError("simulated missing publication receipt")

    def lose_withdraw(*args, **kwargs):
        withdraw(*args, **kwargs)
        raise ChainError("simulated missing withdrawal receipt")

    with monkeypatch.context() as patch:
        patch.setattr(trading, "publish", lose_publish)
        h.opened()
    assert h.listed() == ["active"] and h.sent() == started + 1
    h.stop()
    h.start()
    h.opened()
    assert h.after(RULES["min_change_interval"] + 1)
    assert h.listed_events() == 1 and h.sent() == started + 1
    assert h.service.store.setting("idle_changes") == 1

    with monkeypatch.context() as patch:
        patch.setattr(h.node_chain, "withdraw", lose_withdraw)
        assert not h.after(1, owner_active=True)
        assert not h.after(RULES["withdraw_after"], owner_active=True)
    assert h.listed() == ["withdrawn"] and h.sent() == started + 2
    assert h.service.status()["idle"]["listed_until"] is None
    h.stop()
    h.start()
    h.opened()
    assert h.after(RULES["min_change_interval"] + 1)
    assert h.listed() == ["active"] and h.sent() == started + 3
    assert h.listed_events() == 2 and h.withdrawn_events() == 1
    assert h.service.store.setting("idle_changes") == 3


def test_last_budget_publish_broadcast_succeeded_but_receipt_lost(failure_home):
    h = failure_home
    day = int(h.now()) // idle.DAY + 1
    midnight = (day + 1) * idle.DAY
    h.set_wall(day * idle.DAY + 12 * 3600)

    # 1. Open and list (used = 1).
    h.opened()
    assert h.listed() == ["active"]
    assert h.service.store.setting("idle_changes") == 1
    assert h.listing_event_count() == 1

    # 2. Withdraw (used = 2), leaving exactly one budget slot remaining.
    assert not h.after(1, owner_active=True)
    assert not h.after(RULES["withdraw_after"], owner_active=True)
    assert h.listed() == ["withdrawn"]
    assert h.service.store.setting("idle_changes") == MAX_CHANGES - 1
    assert h.listing_event_count() == 2
    pre_fail_view = h.service.status()["idle"]
    assert pre_fail_view["listing_changes_today"] == MAX_CHANGES - 1
    assert pre_fail_view["listing_changes_limit"] == MAX_CHANGES
    assert pre_fail_view["listing_budget_exhausted"] is False
    assert "listing_budget_exhausted" not in pre_fail_view["status_reasons"]

    # Reopen while still within min_change_interval so the 3rd attempt has not fired yet.
    h.opened()
    assert h.service.store.setting("idle_changes") == MAX_CHANGES - 1
    sent_before_fail = h.sent()
    events_before_fail = h.listing_event_count()
    listed_before_fail = h.listed_events()
    withdrawn_before_fail = h.withdrawn_events()

    # 3. Allow the real Listed transaction to be mined on Anvil, then lose the return/receipt.
    publish_tries = []
    mp = pytest.MonkeyPatch()
    real_publish = trading.publish

    def lost_receipt_publish(*args, **kwargs):
        publish_tries.append(int(h.now()))
        real_publish(*args, **kwargs)
        raise ChainError("simulated lost receipt after publish broadcast")

    mp.setattr(trading, "publish", lost_receipt_publish)
    h.after(RULES["min_change_interval"])
    mp.undo()

    sent_after_lost_publish = h.sent()
    listed_after_lost_publish = h.listed_events()
    events_after_lost_publish = h.listing_event_count()

    assert len(publish_tries) == 1
    assert h.service.store.setting("idle_changes") == MAX_CHANGES
    assert h.listed() == ["active"]
    assert sent_after_lost_publish == sent_before_fail + 1
    assert listed_after_lost_publish == listed_before_fail + 1
    assert events_after_lost_publish == events_before_fail + 1
    assert h.withdrawn_events() == withdrawn_before_fail
    failed_view = h.service.status()["idle"]
    assert failed_view["open"] is True
    assert failed_view["listing_changes_today"] == MAX_CHANGES
    assert failed_view["listing_changes_limit"] == MAX_CHANGES
    assert failed_view["listing_budget_exhausted"] is True
    assert "listing_budget_exhausted" in failed_view["status_reasons"]
    _assert_public_info_clean(h)

    # Spy on publish/withdraw across same-day recovery, restart, market order, and UTC midnight.
    spy_mp = pytest.MonkeyPatch()
    publish_calls = []
    withdraw_calls = []
    real_withdraw = h.node_chain.withdraw

    def spied_publish(*args, **kwargs):
        publish_calls.append(int(h.now()))
        return real_publish(*args, **kwargs)

    def spied_withdraw(*args, **kwargs):
        withdraw_calls.append(int(h.now()))
        return real_withdraw(*args, **kwargs)

    spy_mp.setattr(trading, "publish", spied_publish)
    spy_mp.setattr(h.node_chain, "withdraw", spied_withdraw)

    try:
        # Repeated same-day ticks across open and withdraw conditions (keeping listing within lifetime).
        assert h.after(RULES["min_change_interval"] + 10)
        assert not h.after(1, owner_active=True)
        assert not h.after(RULES["withdraw_after"] + 1, owner_active=True)
        h.opened()
        assert h.after(RULES["min_change_interval"] + 10)

        assert int(h.now()) // idle.DAY == day
        assert h.service.store.setting("idle_changes") == MAX_CHANGES
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.sent() == sent_after_lost_publish
        assert h.listed_events() == listed_after_lost_publish
        assert h.listing_event_count() == events_after_lost_publish
        assert h.listed() == ["active"]

        # Same-day restart: zero duplicate Listed broadcasts, budget stays capped, listing remains active.
        h.stop()
        h.start()
        assert int(h.now()) // idle.DAY == day
        assert h.service.paused is True
        restarted_view = h.service.status()["idle"]
        assert restarted_view["listing_changes_today"] == MAX_CHANGES
        assert restarted_view["listing_changes_limit"] == MAX_CHANGES
        assert restarted_view["listing_budget_exhausted"] is True
        assert "listing_budget_exhausted" in restarted_view["status_reasons"]

        assert not h.after(RULES["withdraw_after"] + 1, owner_active=True)
        h.opened()
        assert h.after(RULES["min_change_interval"] + 10)

        assert int(h.now()) // idle.DAY == day
        assert h.service.store.setting("idle_changes") == MAX_CHANGES
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.sent() == sent_after_lost_publish
        assert h.listed_events() == listed_after_lost_publish
        assert h.listing_event_count() == events_after_lost_publish
        assert h.listed() == ["active"]

        # Seller fulfills a real Market order with exact 1% floor fee conservation and zero double charge.
        _complete_and_assert_market_order(h, h.buyer1, h.address, "order after lost-receipt last publish")
        sent_after_order = h.sent()
        assert sent_after_order == sent_after_lost_publish + 1  # single deliver tx only
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.listed_events() == listed_after_lost_publish
        assert h.listing_event_count() == events_after_lost_publish
        assert h.service.store.setting("idle_changes") == MAX_CHANGES

        # Cross UTC midnight (day -> day + 1).
        advance_past_midnight = max(1, int(midnight - h.now()) + 30)
        h.clock += advance_past_midnight
        h.sync_chain()
        h.signal()
        assert int(h.now()) // idle.DAY == day + 1

        # Before tick(): owner status reflects the reset budget.
        rolled_view = h.service.status()["idle"]
        assert rolled_view["listing_changes_today"] == 0
        assert rolled_view["listing_budget_exhausted"] is False
        assert "listing_budget_exhausted" not in rolled_view["status_reasons"]

        # First tick after midnight: enforce safe upper bounds (do not require redundant broadcast).
        h.guard.tick()
        day1_budget_used = h.service.status()["idle"]["listing_changes_today"]
        day1_listed_delta = h.listed_events() - listed_after_lost_publish
        day1_publish_calls = len(publish_calls)
        day1_sent = h.sent()
        day1_events = h.listing_event_count()

        assert h.service.open_by_guard is True
        assert h.listed() == ["active"]
        assert 0 <= day1_budget_used <= 1
        assert 0 <= day1_listed_delta <= 1
        assert day1_publish_calls == day1_listed_delta
        assert withdraw_calls == []
        assert day1_sent == sent_after_order + day1_listed_delta
        assert day1_events == events_after_lost_publish + day1_listed_delta
        if day1_budget_used > 0:
            assert h.service.store.setting("idle_day") == day + 1
            assert h.service.store.setting("idle_changes") == day1_budget_used

        # Repeated ticks and a post-midnight restart must not hammer or broadcast again.
        for _ in range(3):
            assert h.after(RULES["min_change_interval"] + 10)
        h.stop()
        h.start()
        h.opened()
        assert h.after(RULES["min_change_interval"] + 10)

        assert int(h.now()) // idle.DAY == day + 1
        assert h.service.status()["idle"]["listing_changes_today"] == day1_budget_used
        assert len(publish_calls) == day1_publish_calls
        assert withdraw_calls == []
        assert h.sent() == day1_sent
        assert h.listed_events() == listed_after_lost_publish + day1_listed_delta
        assert h.listing_event_count() == day1_events
        assert h.listed() == ["active"]
    finally:
        spy_mp.undo()


def test_last_budget_withdraw_broadcast_succeeded_but_receipt_lost_while_paused(
    withdraw_home, monkeypatch
):
    h = withdraw_home
    day = int(h.now()) // idle.DAY + 1
    midnight = (day + 1) * idle.DAY
    h.set_wall(midnight - 1200)  # 23:40:00 UTC

    # 1. Open and list (used = 1, valid until midnight - 200).
    h.opened()
    assert h.listed() == ["active"]
    assert h.service.store.setting("idle_changes") == 1
    assert h.listing_event_count() == 1

    # 2. Advance into renewal window and renew (used = 2, valid until midnight + 600).
    assert h.after(800)
    assert int(h.now()) // idle.DAY == day
    assert h.listed() == ["active"]
    assert h.service.store.setting("idle_changes") == MAX_CHANGES - 1
    assert h.service.store.setting("idle_listed_until") > midnight
    events_at_two = h.listing_event_count()
    withdrawn_at_two = h.withdrawn_events()
    assert events_at_two == 2
    assert withdrawn_at_two == 0
    pre_fail_view = h.service.status()["idle"]
    assert pre_fail_view["listing_changes_today"] == MAX_CHANGES - 1
    assert pre_fail_view["listing_budget_exhausted"] is False

    # Request offer for the paid-not-started order before occupying the single slot.
    paid_offer = h.offer_for(h.buyer2)
    paid_oid = digest(paid_offer.quote, h.node_chain.deployment.escrow)

    # Hold one running Market order behind a backend barrier.
    entered, release = threading.Event(), threading.Event()
    backend_calls = 0
    real_generate = h.backend.generate

    def gated_generate(*args):
        nonlocal backend_calls
        backend_calls += 1
        if backend_calls == 1:
            entered.set()
            if not release.wait(15):
                raise TimeoutError("timed out waiting for backend barrier release")
        return real_generate(*args)

    monkeypatch.setattr(h.backend, "generate", gated_generate)

    all_parties = (h.address, h.rival_key.address, h.key.address, h.market.maintenance, h.market.deployment.escrow)
    before_orders = tuple(h.market.balance(a) for a in all_parties)
    b2_before = h.rival_market.balance(h.rival_key.address)
    seller_before_orders = h.market.balance(h.key.address)

    running_purchase = h.buyer1.fund(h.url, h.offer_for(h.buyer1), "running across lost-receipt withdraw", 16, reserve=True)
    results = []
    worker = _Worker(lambda: results.append(h.buyer1.collect(running_purchase, wait=15)))
    worker.start()

    withdraw_tries = []
    real_withdraw = h.node_chain.withdraw
    mp = pytest.MonkeyPatch()

    try:
        assert entered.wait(10), "running order never entered backend.generate"

        # Owner manually pauses while second buyer funds an unstarted order directly on chain.
        h.service.pause()
        assert h.service.paused is True
        assert h.service.paused_by_owner is True
        _assert_refused_paused(lambda: h.offer_for(h.buyer1))

        h.rival_market.approve(paid_offer.quote.amount)
        h.rival_market.fund_offer(paid_offer)
        assert h.market.order(paid_oid).state == "Funded"

        # 3. Allow the real Withdrawn transaction to be mined on Anvil, then lose the return/receipt.
        def lost_receipt_withdraw(*args, **kwargs):
            withdraw_tries.append(int(h.now()))
            real_withdraw(*args, **kwargs)
            raise ChainError("simulated lost receipt after withdraw broadcast")

        mp.setattr(h.node_chain, "withdraw", lost_receipt_withdraw)
        sent_before_fail = h.sent()

        # Record closed_since, then elapse withdraw_after while paused.
        assert not h.after(1)
        assert not h.after(RULES["withdraw_after"])
        sent_after_lost_withdraw = h.sent()
        events_after_lost_withdraw = h.listing_event_count()
        withdrawn_after_lost_withdraw = h.withdrawn_events()

        assert int(h.now()) // idle.DAY == day
        assert len(withdraw_tries) == 1
        assert h.service.store.setting("idle_changes") == MAX_CHANGES
        assert h.listed() == ["withdrawn"]
        assert sent_after_lost_withdraw == sent_before_fail + 1
        assert events_after_lost_withdraw == events_at_two + 1
        assert withdrawn_after_lost_withdraw == withdrawn_at_two + 1

        failed_view = h.service.status()["idle"]
        assert failed_view["listing_changes_today"] == MAX_CHANGES
        assert failed_view["listing_changes_limit"] == MAX_CHANGES
        assert failed_view["listing_budget_exhausted"] is True
        assert "manual_pause" in failed_view["status_reasons"]
        assert "listing_budget_exhausted" in failed_view["status_reasons"]
        _assert_public_info_clean(h)

        # Further ticks must not retry withdraw on the same UTC day.
        assert not h.after(RULES["min_change_interval"] + 10)
        assert not h.after(RULES["min_change_interval"] + 10)
        assert len(withdraw_tries) == 1
        assert h.service.store.setting("idle_changes") == MAX_CHANGES
        assert h.sent() == sent_after_lost_withdraw
        assert h.listing_event_count() == events_after_lost_withdraw
        assert h.withdrawn_events() == withdrawn_after_lost_withdraw
        assert h.listed() == ["withdrawn"]
    finally:
        release.set()
        worker.join(timeout=15)
        mp.undo()
    worker.raise_if_failed()

    # Running order settles cleanly ONCE with exact 1% floor fee conservation.
    assert len(results) == 1 and results[0].ok
    assert backend_calls == 1
    assert h.market.order(running_purchase.order_id).state == "Delivered"
    h.buyer1.close("confirm", running_purchase.order_id)
    assert h.market.order(running_purchase.order_id).state == "Settled"
    assert len(h.market.escrow.events.Funded.get_logs(
        argument_filters={"orderId": running_purchase.order_id}, from_block=0
    )) == 1
    fee = fee_on(PRICE, h.market.fee_bps)
    assert fee == PRICE // 100 == 2500
    mid_orders = tuple(h.market.balance(a) for a in all_parties)
    mid_deltas = tuple(now - old for old, now in zip(before_orders, mid_orders, strict=True))
    assert mid_deltas == (-PRICE, -PRICE, PRICE - fee, fee, PRICE)
    assert sum(mid_deltas) == 0

    # Unstarted paid order refunds cleanly ONCE with zero-sum conservation.
    seller_after_running = h.market.balance(h.key.address)
    assert seller_after_running == seller_before_orders + PRICE - fee
    h.service.sweep()
    assert h.market.order(paid_oid).state == "Refunded"
    closed_logs = h.market.escrow.events.Closed.get_logs(
        argument_filters={"orderId": paid_oid}, from_block=0
    )
    assert len(closed_logs) == 1
    assert closed_logs[0]["args"]["state"] == 4
    assert closed_logs[0]["args"]["toBuyer"] == PRICE
    assert closed_logs[0]["args"]["toSeller"] == 0
    assert h.rival_market.balance(h.rival_key.address) == b2_before
    assert h.market.balance(h.key.address) == seller_after_running
    after_orders = tuple(h.market.balance(a) for a in all_parties)
    after_deltas = tuple(now - old for old, now in zip(before_orders, after_orders, strict=True))
    assert after_deltas == (-PRICE, 0, PRICE - fee, fee, 0)
    assert sum(after_deltas) == 0

    # Repeating sweep is idempotent.
    h.service.sweep()
    assert len(h.market.escrow.events.Closed.get_logs(
        argument_filters={"orderId": paid_oid}, from_block=0
    )) == 1

    # Spy on publish/withdraw across same-day restart and UTC midnight rollover.
    sent_after_orders = h.sent()
    spy_mp = pytest.MonkeyPatch()
    publish_calls = []
    withdraw_calls = []
    real_publish = trading.publish

    def spied_publish(*args, **kwargs):
        publish_calls.append(int(h.now()))
        return real_publish(*args, **kwargs)

    def spied_withdraw(*args, **kwargs):
        withdraw_calls.append(int(h.now()))
        return real_withdraw(*args, **kwargs)

    spy_mp.setattr(trading, "publish", spied_publish)
    spy_mp.setattr(h.node_chain, "withdraw", spied_withdraw)

    try:
        # Same-day restart: zero duplicate Withdrawn broadcasts, stays paused, budget stays capped.
        h.stop()
        h.start()
        assert int(h.now()) // idle.DAY == day
        assert h.service.paused is True
        assert h.service.paused_by_owner is True
        restarted_view = h.service.status()["idle"]
        assert restarted_view["listing_changes_today"] == MAX_CHANGES
        assert restarted_view["listing_changes_limit"] == MAX_CHANGES
        assert restarted_view["listing_budget_exhausted"] is True
        assert "manual_pause" in restarted_view["status_reasons"]
        assert "listing_budget_exhausted" in restarted_view["status_reasons"]

        assert not h.after(RULES["withdraw_after"] + 1)
        assert int(h.now()) // idle.DAY == day
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.sent() == sent_after_orders
        assert h.listing_event_count() == events_after_lost_withdraw
        assert h.withdrawn_events() == withdrawn_after_lost_withdraw
        assert h.listed() == ["withdrawn"]

        # Cross UTC midnight while still manually paused.
        advance_past_midnight = max(1, int(midnight - h.now()) + 30)
        h.clock += advance_past_midnight
        h.sync_chain()
        h.signal()
        assert int(h.now()) // idle.DAY == day + 1

        # Before tick(): budget reset is visible while manual_pause persists.
        rolled_view = h.service.status()["idle"]
        assert rolled_view["listing_changes_today"] == 0
        assert rolled_view["listing_budget_exhausted"] is False
        assert "listing_budget_exhausted" not in rolled_view["status_reasons"]
        assert "manual_pause" in rolled_view["status_reasons"]
        assert h.service.paused is True

        # First tick after midnight: stays paused, zero duplicate Withdrawn broadcasts, safe budget bound.
        h.guard.tick()
        day1_budget_used = h.service.status()["idle"]["listing_changes_today"]
        assert h.service.paused is True
        assert h.service.paused_by_owner is True
        assert h.service.open_by_guard is False
        assert 0 <= day1_budget_used <= 1
        if day1_budget_used > 0:
            assert h.service.store.setting("idle_day") == day + 1
            assert h.service.store.setting("idle_changes") == day1_budget_used
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.withdrawn_events() == withdrawn_after_lost_withdraw
        assert h.listing_event_count() == events_after_lost_withdraw
        assert h.listed() == ["withdrawn"]
        assert h.sent() == sent_after_orders
        _assert_refused_paused(lambda: h.offer_for(h.buyer1))

        # Repeated ticks and post-midnight restart: zero subsequent spend or broadcasts.
        for _ in range(3):
            assert not h.after(RULES["min_change_interval"] + 10)
        h.stop()
        h.start()
        assert int(h.now()) // idle.DAY == day + 1
        assert h.service.paused is True
        assert h.service.paused_by_owner is True
        for _ in range(2):
            assert not h.after(RULES["withdraw_after"] + 1)

        assert h.service.status()["idle"]["listing_changes_today"] == day1_budget_used
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.sent() == sent_after_orders
        assert h.withdrawn_events() == withdrawn_after_lost_withdraw
        assert h.listing_event_count() == events_after_lost_withdraw
        assert h.listed() == ["withdrawn"]
    finally:
        spy_mp.undo()
