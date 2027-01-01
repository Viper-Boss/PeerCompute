"""Independent tests for last daily listing-budget attempt hitting transient chain failures."""

import threading
import time

import pytest
from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from test_idle import CALM, RULES
from test_market import fair  # noqa: F401
from test_nodes import CARD

from peercompute import devchain, idle, load_report, nodes
from peercompute import market as trading
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerService, ProviderRefused
from peercompute.chain import Chain, ChainError
from peercompute.config import ProviderConfig
from peercompute.local import load_or_create_key
from peercompute.protocol import digest, fee_on
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

MAX_CHANGES = 3
PRIVATE_STATUS_FIELDS = (
    "listing_budget_exhausted",
    "listing_changes_today",
    "listing_changes_limit",
    "status_reasons",
    "manual_pause",
)


class _Worker:
    """Run a target on a daemon thread and surface any hang or exception."""

    def __init__(self, target):
        self._target = target
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            self._target()
        except BaseException as exc:
            self.error = exc

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout: float = 15.0) -> None:
        if self._thread.ident is not None:
            self._thread.join(timeout=timeout)

    def raise_if_failed(self) -> None:
        if self._thread.is_alive():
            raise TimeoutError("worker thread did not finish within timeout")
        if self.error is not None:
            raise self.error


def _make_home(fair, monkeypatch, *, offer_overrides=None):  # noqa: F811
    """Seller with idle listing budget=3, controlled clocks, and two fictional buyers."""
    h = fair
    real_time = time.time
    latest = h.chain.w3.eth.get_block("latest")["timestamp"]
    anchor = max(real_time(), latest)
    h.clock = 0.0
    h.wall = float(anchor)
    h.file = h.tmp / "signals.json"

    def now() -> float:
        return h.wall + h.clock

    monkeypatch.setattr(time, "time", now)
    monkeypatch.setattr(load_report, "time", now)

    def sync_chain() -> None:
        target = int(now())
        head = h.chain.w3.eth.get_block("latest")["timestamp"]
        if target > head:
            h.chain.w3.provider.make_request("evm_setNextBlockTimestamp", [target])
            h.chain.w3.provider.make_request("evm_mine", [])

    def set_wall(target_ts: float) -> None:
        h.wall = float(target_ts) - h.clock
        sync_chain()

    offer_cfg = {**CONFIG["offer"], **(offer_overrides or {})}
    h.config = ProviderConfig.model_validate({
        **CONFIG,
        "offer": offer_cfg,
        "node": {**CARD, "pool_folder": str(h.tmp / "card")},
        "idle": {**RULES, "signals_file": str(h.file), "max_changes_per_day": MAX_CHANGES},
        "server": {"public_port": 9051, "requests_per_minute": 10000},
    })
    h.key = h.alice.chain.account
    h.node_chain = h.alice.chain.node_market()
    nodes.register(h.node_chain, h.config)
    h.folder = h.tmp / "alice"
    h.backend = SimulatedBackend()

    h.rival_key = load_or_create_key(h.tmp / "rival")
    devchain.faucet(h.rpc, h.deployment, h.rival_key.address, START)
    h.market = h.chain.node_market()
    h.rival_market = Chain(h.rpc, h.deployment, h.rival_key).node_market()
    h.buyer1 = BuyerService(h.market, h.home, client=h.router)
    h.buyer2 = BuyerService(h.rival_market, h.tmp / "rival", client=h.router)
    h.url = "http://127.0.0.1:9051"

    h.service = None

    def start(allow=True):
        h.service = ProviderService(h.config, h.node_chain, h.backend, Store(h.folder / "idle.sqlite"))
        if allow:
            idle.allow(h.folder, h.config, h.key.address)
        h.guard = idle.IdleGuard(
            h.service, h.config, h.folder, clock=lambda: h.clock, minute=lambda: 0, wall=now
        )
        h.router.apps[9051] = TestClient(public_app(h.service), base_url="http://127.0.0.1")

    def stop():
        if h.service is not None:
            h.service.store.close()
            h.service = None

    def signal(**changes):
        idle.write_signals(h.file, at=now(), **{**CALM, **changes})

    def after(seconds, **changes):
        h.clock += seconds
        sync_chain()
        signal(**changes)
        h.guard.tick()
        return h.service.open_by_guard

    def opened():
        after(0)
        assert after(RULES["settle_seconds"])

    h.now = now
    h.set_wall = set_wall
    h.sync_chain = sync_chain
    h.start = start
    h.stop = stop
    h.signal = signal
    h.after = after
    h.opened = opened
    h.sent = lambda: h.chain.w3.eth.get_transaction_count(h.key.address)
    h.listed = lambda: [e.state for e in h.board()[0] if e.seller == h.key.address]
    h.listed_events = lambda: len(h.chain.logs(h.chain.height(), h.chain.board.events.Listed))
    h.withdrawn_events = lambda: len(h.chain.logs(h.chain.height(), h.chain.board.events.Withdrawn))
    h.listing_event_count = lambda: h.listed_events() + h.withdrawn_events()
    h.offer_for = lambda buyer: buyer.request_offer(h.url, PRICE)

    start()
    return h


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


def _assert_public_info_clean(h) -> None:
    resp = h.router.apps[9051].get("/v0/info")
    assert resp.status_code == 200
    for field in PRIVATE_STATUS_FIELDS:
        assert field not in resp.text, f"public /v0/info leaked {field!r}"


def _assert_refused_paused(action) -> None:
    with pytest.raises(ProviderRefused, match="paused"):
        action()


def _complete_and_assert_market_order(h, buyer, buyer_addr, prompt: str) -> str:
    parties = (buyer_addr, h.key.address, h.market.maintenance, h.market.deployment.escrow)
    before = tuple(h.market.balance(a) for a in parties)
    offer = h.offer_for(buyer)
    purchase = buyer.fund(h.url, offer, prompt, 16, reserve=True)
    delivery = buyer.collect(purchase, wait=15)
    assert delivery.ok
    assert h.market.order(purchase.order_id).state == "Delivered"
    buyer.close("confirm", purchase.order_id)
    assert h.market.order(purchase.order_id).state == "Settled"
    assert len(h.market.escrow.events.Funded.get_logs(
        argument_filters={"orderId": purchase.order_id}, from_block=0
    )) == 1
    after = tuple(h.market.balance(a) for a in parties)
    deltas = tuple(now - old for old, now in zip(before, after, strict=True))
    fee = fee_on(PRICE, h.market.fee_bps)
    assert fee == PRICE // 100 == 2500
    assert deltas == (-PRICE, PRICE - fee, fee, 0)
    assert sum(deltas) == 0
    return purchase.order_id


def test_last_listing_budget_attempt_fails_transiently_no_overrun_or_duplicate_broadcast_on_recovery_and_restart(
    failure_home,
):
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

    # Reopen (still within min_change_interval so the 3rd attempt has not fired yet).
    h.opened()
    assert h.service.store.setting("idle_changes") == MAX_CHANGES - 1
    sent_before_fail = h.sent()
    events_before_fail = h.listing_event_count()
    listed_before_fail = h.listed_events()

    # 3. Inject transient ChainError on the 3rd (last) publish attempt.
    publish_tries = []
    mp = pytest.MonkeyPatch()

    def failing_publish(*args, **kwargs):
        publish_tries.append(int(h.now()))
        raise ChainError("transient rpc outage")

    mp.setattr(trading, "publish", failing_publish)
    h.after(RULES["min_change_interval"])

    assert len(publish_tries) == 1
    assert h.service.store.setting("idle_changes") == MAX_CHANGES
    assert h.service.store.setting("idle_listed_until") == 0
    assert h.listed() == ["withdrawn"]
    assert h.sent() == sent_before_fail
    assert h.listing_event_count() == events_before_fail
    assert h.listed_events() == listed_before_fail
    failed_view = h.service.status()["idle"]
    assert failed_view["open"] is True
    assert failed_view["listing_changes_today"] == MAX_CHANGES
    assert failed_view["listing_changes_limit"] == MAX_CHANGES
    assert failed_view["listing_budget_exhausted"] is True
    assert "listing_budget_exhausted" in failed_view["status_reasons"]
    _assert_public_info_clean(h)

    # Restore chain and spy on publish/withdraw to confirm zero extra calls on recovery.
    mp.undo()
    spy_mp = pytest.MonkeyPatch()
    publish_calls = []
    withdraw_calls = []
    real_publish = trading.publish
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
        # Repeated ticks across open, renew, and withdraw conditions on the SAME UTC day.
        assert h.after(RULES["min_change_interval"] + 10)
        assert h.after(RULES["listing_lifetime"])
        assert not h.after(1, owner_active=True)
        assert not h.after(RULES["withdraw_after"] + 1, owner_active=True)
        h.opened()
        assert h.after(RULES["min_change_interval"] + 10)

        assert int(h.now()) // idle.DAY == day
        assert h.service.store.setting("idle_changes") == MAX_CHANGES
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.sent() == sent_before_fail
        assert h.listing_event_count() == events_before_fail
        assert h.listed() == ["withdrawn"]

        # Restart seller on the SAME UTC day: budget stays exhausted with zero extra broadcasts.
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

        assert h.service.store.setting("idle_changes") == MAX_CHANGES
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.sent() == sent_before_fail
        assert h.listing_event_count() == events_before_fail
        assert h.listed() == ["withdrawn"]

        # Fictional buyer completes a real Market order while budget remains exhausted.
        _complete_and_assert_market_order(h, h.buyer1, h.address, "order after failed last publish and restart")
        sent_after_order = h.sent()
        assert sent_after_order == sent_before_fail + 1  # single deliver tx only
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.listing_event_count() == events_before_fail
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

        # First tick after midnight re-lists ONCE.
        h.guard.tick()
        assert h.service.open_by_guard is True
        assert h.listed() == ["active"]
        assert h.service.store.setting("idle_day") == day + 1
        assert h.service.store.setting("idle_changes") == 1
        assert len(publish_calls) == 1
        assert withdraw_calls == []
        assert h.listed_events() == listed_before_fail + 1
        assert h.listing_event_count() == events_before_fail + 1
        sent_after_midnight_list = h.sent()
        assert sent_after_midnight_list == sent_after_order + 1

        # Repeated ticks and a post-midnight restart must not broadcast a duplicate listing.
        for _ in range(3):
            assert h.after(RULES["min_change_interval"] + 10)
        h.stop()
        h.start()
        h.opened()
        assert h.after(RULES["min_change_interval"] + 10)

        assert int(h.now()) // idle.DAY == day + 1
        assert h.service.store.setting("idle_day") == day + 1
        assert h.service.store.setting("idle_changes") == 1
        assert len(publish_calls) == 1
        assert withdraw_calls == []
        assert h.sent() == sent_after_midnight_list
        assert h.listed_events() == listed_before_fail + 1
        assert h.listing_event_count() == events_before_fail + 1
        assert h.listed() == ["active"]
    finally:
        spy_mp.undo()


def test_last_budget_withdraw_failure_preserves_running_order_and_refunds_unstarted_order(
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

    # Hold one paid Market order running behind a backend barrier.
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

    running_purchase = h.buyer1.fund(h.url, h.offer_for(h.buyer1), "running across withdraw failure", 16, reserve=True)
    results = []
    worker = _Worker(lambda: results.append(h.buyer1.collect(running_purchase, wait=15)))
    worker.start()

    withdraw_tries = []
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

        # Inject transient ChainError on the 3rd (last) withdraw attempt.
        def failing_withdraw(*args, **kwargs):
            withdraw_tries.append(int(h.now()))
            raise ChainError("transient withdraw outage")

        mp.setattr(h.node_chain, "withdraw", failing_withdraw)
        sent_before_fail = h.sent()

        # Record closed_since, then elapse withdraw_after while paused.
        assert not h.after(1)
        assert not h.after(RULES["withdraw_after"])
        assert int(h.now()) // idle.DAY == day
        assert len(withdraw_tries) == 1
        assert h.service.store.setting("idle_changes") == MAX_CHANGES
        assert h.service.store.setting("idle_listed_until") > midnight
        assert h.listed() == ["active"]
        assert h.sent() == sent_before_fail
        assert h.listing_event_count() == events_at_two
        assert h.withdrawn_events() == withdrawn_at_two

        failed_view = h.service.status()["idle"]
        assert failed_view["listing_changes_today"] == MAX_CHANGES
        assert failed_view["listing_budget_exhausted"] is True
        assert "manual_pause" in failed_view["status_reasons"]
        assert "listing_budget_exhausted" in failed_view["status_reasons"]
        _assert_public_info_clean(h)

        # Further ticks must not retry withdraw again on the same UTC day.
        assert not h.after(RULES["min_change_interval"] + 10)
        assert not h.after(RULES["min_change_interval"] + 10)
        assert len(withdraw_tries) == 1
        assert h.service.store.setting("idle_changes") == MAX_CHANGES
        assert h.sent() == sent_before_fail
        assert h.listing_event_count() == events_at_two
    finally:
        release.set()
        worker.join(timeout=15)
        mp.undo()
    worker.raise_if_failed()

    # Running order finishes and settles ONCE with exact 1% floor fee.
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

    # Paid-not-started order is refunded ONCE (zero seller income, zero fee, full buyer refund).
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

    # Restore chain already undone; spy on publish/withdraw across restart and UTC midnight.
    sent_after_orders = h.sent()
    spy_mp = pytest.MonkeyPatch()
    publish_calls = []
    withdraw_calls = []
    real_publish = trading.publish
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
        # Restart seller on SAME UTC day: manual_pause and exhausted budget both persist.
        h.stop()
        h.start()
        assert int(h.now()) // idle.DAY == day
        assert h.service.paused is True
        assert h.service.paused_by_owner is True
        restarted_view = h.service.status()["idle"]
        assert restarted_view["listing_changes_today"] == MAX_CHANGES
        assert restarted_view["listing_budget_exhausted"] is True
        assert "manual_pause" in restarted_view["status_reasons"]
        assert "listing_budget_exhausted" in restarted_view["status_reasons"]

        assert not h.after(RULES["withdraw_after"] + 1)
        assert int(h.now()) // idle.DAY == day
        assert publish_calls == []
        assert withdraw_calls == []
        assert h.sent() == sent_after_orders
        assert h.listing_event_count() == events_at_two
        assert h.listed() == ["active"]

        # Cross UTC midnight while still manually paused.
        advance_past_midnight = max(1, int(midnight - h.now()) + 30)
        h.clock += advance_past_midnight
        h.sync_chain()
        h.signal()
        assert int(h.now()) // idle.DAY == day + 1
        assert h.service.store.setting("idle_listed_until") > int(h.now())

        # Before tick(): budget reset is visible while manual_pause persists.
        rolled_view = h.service.status()["idle"]
        assert rolled_view["listing_changes_today"] == 0
        assert rolled_view["listing_budget_exhausted"] is False
        assert "listing_budget_exhausted" not in rolled_view["status_reasons"]
        assert "manual_pause" in rolled_view["status_reasons"]
        assert h.service.paused is True

        # First tick after midnight: stays manually paused, withdraws AT MOST ONCE.
        h.guard.tick()
        assert h.service.paused is True
        assert h.service.paused_by_owner is True
        assert h.service.open_by_guard is False
        assert h.service.store.setting("idle_day") == day + 1
        assert h.service.store.setting("idle_changes") == 1
        assert publish_calls == []
        assert len(withdraw_calls) == 1
        assert h.withdrawn_events() == withdrawn_at_two + 1
        assert h.listing_event_count() == events_at_two + 1
        assert h.listed() == ["withdrawn"]
        sent_after_midnight_withdraw = h.sent()
        assert sent_after_midnight_withdraw == sent_after_orders + 1
        _assert_refused_paused(lambda: h.offer_for(h.buyer1))

        # Repeated ticks and post-midnight restart must not broadcast a duplicate withdraw.
        for _ in range(3):
            assert not h.after(RULES["min_change_interval"] + 10)
        h.stop()
        h.start()
        assert int(h.now()) // idle.DAY == day + 1
        assert h.service.paused is True
        assert h.service.paused_by_owner is True
        for _ in range(2):
            assert not h.after(RULES["withdraw_after"] + 1)

        assert h.service.store.setting("idle_day") == day + 1
        assert h.service.store.setting("idle_changes") == 1
        assert publish_calls == []
        assert len(withdraw_calls) == 1
        assert h.sent() == sent_after_midnight_withdraw
        assert h.withdrawn_events() == withdrawn_at_two + 1
        assert h.listing_event_count() == events_at_two + 1
        assert h.listed() == ["withdrawn"]
    finally:
        spy_mp.undo()
