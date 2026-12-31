"""Independent tests for idle daily listing budget across same-day restart, manual pause, and UTC midnight rollover."""

import threading
import time

import pytest
from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from test_idle import CALM, RULES
from test_market import fair  # noqa: F401
from test_nodes import CARD

from peercompute import devchain, idle, load_report, nodes
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerService, ProviderRefused
from peercompute.chain import Chain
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


@pytest.fixture
def budget_home(fair, monkeypatch):  # noqa: F811
    """Seller with idle listing budget=3, controlled wall/monotonic/chain clocks, and two fictional buyers."""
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

    h.config = ProviderConfig.model_validate({
        **CONFIG,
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

    def exhaust_budget_while_open():
        # 1. Open and publish initial listing (idle_changes = 1).
        opened()
        assert h.listed() == ["active"]
        assert h.service.store.setting("idle_changes") == 1
        # 2. Close (starts closed timer), then wait past withdraw_after to withdraw once (idle_changes = 2).
        assert not after(1, owner_active=True)
        assert not after(RULES["withdraw_after"], owner_active=True)
        assert h.listed() == ["withdrawn"]
        assert h.service.store.setting("idle_changes") == 2
        # 3. Reopen and wait past min_change_interval to re-list once (idle_changes = 3 == MAX_CHANGES).
        opened()
        after(RULES["min_change_interval"])
        assert h.listed() == ["active"]
        assert h.service.store.setting("idle_changes") == MAX_CHANGES

    h.now = now
    h.set_wall = set_wall
    h.sync_chain = sync_chain
    h.start = start
    h.stop = stop
    h.signal = signal
    h.after = after
    h.opened = opened
    h.exhaust_budget_while_open = exhaust_budget_while_open
    h.sent = lambda: h.chain.w3.eth.get_transaction_count(h.key.address)
    h.listed = lambda: [e.state for e in h.board()[0] if e.seller == h.key.address]
    h.listing_event_count = lambda: (
        len(h.chain.logs(h.chain.height(), h.chain.board.events.Listed))
        + len(h.chain.logs(h.chain.height(), h.chain.board.events.Withdrawn))
    )
    h.offer_for = lambda buyer: buyer.request_offer(h.url, PRICE)

    start()
    try:
        yield h
    finally:
        stop()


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


def test_exhausted_budget_survives_same_day_restart_without_blocking_auto_accept_or_paid_orders(
    budget_home, monkeypatch
):
    h = budget_home
    day = int(h.now()) // idle.DAY + 1
    h.set_wall(day * idle.DAY + 12 * 3600)

    calls = 0
    real_generate = h.backend.generate

    def counted_generate(*args):
        nonlocal calls
        calls += 1
        return real_generate(*args)

    monkeypatch.setattr(h.backend, "generate", counted_generate)

    # Open idle, publish listing, and exhaust the daily listing budget via real listing changes.
    h.exhaust_budget_while_open()
    st = h.service.status()["idle"]
    assert int(h.now()) // idle.DAY == day
    assert st["open"] is True
    assert st["listing_changes_today"] == MAX_CHANGES
    assert st["listing_changes_limit"] == MAX_CHANGES
    assert st["listing_budget_exhausted"] is True
    assert st["status_reasons"] == ["listing_budget_exhausted"]
    _assert_public_info_clean(h)

    listing_logs_after_exhaust = h.listing_event_count()
    assert listing_logs_after_exhaust == MAX_CHANGES

    # Fictional buyer completes a Market order while budget is exhausted.
    _complete_and_assert_market_order(h, h.buyer1, h.address, "order while exhausted before restart")
    assert calls == 1
    assert h.listing_event_count() == listing_logs_after_exhaust

    sent_after_first_order = h.sent()

    # Restart seller on the SAME UTC day: budget must NOT reset.
    h.stop()
    h.start()
    assert int(h.now()) // idle.DAY == day
    assert h.service.paused is True
    st_restart = h.service.status()["idle"]
    assert st_restart["listing_changes_today"] == MAX_CHANGES
    assert st_restart["listing_changes_limit"] == MAX_CHANGES
    assert st_restart["listing_budget_exhausted"] is True
    assert h.service.store.setting("idle_day") == day
    assert h.service.store.setting("idle_changes") == MAX_CHANGES

    # Repeated ticks meeting withdraw_after must send zero extra listing transactions.
    for _ in range(3):
        assert not h.after(RULES["withdraw_after"] + 1, owner_active=True)
    assert h.sent() == sent_after_first_order
    assert h.listing_event_count() == listing_logs_after_exhaust
    assert h.listed() == ["active"]

    # Reopen on healthy signals: still zero extra listing transactions and budget still exhausted.
    h.opened()
    assert h.sent() == sent_after_first_order
    assert h.listing_event_count() == listing_logs_after_exhaust
    st_reopen = h.service.status()["idle"]
    assert st_reopen["open"] is True
    assert st_reopen["listing_changes_today"] == MAX_CHANGES
    assert st_reopen["listing_budget_exhausted"] is True
    assert st_reopen["status_reasons"] == ["listing_budget_exhausted"]
    _assert_public_info_clean(h)

    # A second fictional buyer Market order auto-accepts, infers once, and settles with exact 1% fee.
    _complete_and_assert_market_order(h, h.buyer2, h.rival_key.address, "order while exhausted after restart")
    assert calls == 2
    assert h.listing_event_count() == listing_logs_after_exhaust
    assert int(h.now()) // idle.DAY == day
    assert h.service.store.setting("idle_changes") == MAX_CHANGES


def test_exhausted_budget_manual_pause_restart_and_utc_midnight_rollover(budget_home, monkeypatch):
    h = budget_home
    day = int(h.now()) // idle.DAY + 1
    midnight = (day + 1) * idle.DAY
    h.set_wall(midnight - 420)  # 23:53:00 UTC

    # Exhaust daily listing budget while open & listed.
    h.exhaust_budget_while_open()
    assert int(h.now()) // idle.DAY == day
    assert h.listed() == ["active"]
    assert h.service.status()["idle"]["listing_budget_exhausted"] is True
    assert h.service.status()["idle"]["listing_changes_today"] == MAX_CHANGES
    listing_logs_at_exhaust = h.listing_event_count()
    assert listing_logs_at_exhaust == MAX_CHANGES

    # Request offer for the paid-not-started order before the single slot is occupied.
    paid_offer = h.offer_for(h.buyer2)
    paid_oid = digest(paid_offer.quote, h.node_chain.deployment.escrow)

    # Start a running buyer order held behind a backend barrier.
    entered, release = threading.Event(), threading.Event()
    calls = 0
    real_generate = h.backend.generate

    def gated_generate(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            if not release.wait(15):
                raise TimeoutError("timed out waiting for backend barrier release")
        return real_generate(*args)

    monkeypatch.setattr(h.backend, "generate", gated_generate)

    all_parties = (h.address, h.rival_key.address, h.key.address, h.market.maintenance, h.market.deployment.escrow)
    before_orders = tuple(h.market.balance(a) for a in all_parties)
    b2_before = h.rival_market.balance(h.rival_key.address)
    seller_before_paid = h.market.balance(h.key.address)

    running_purchase = h.buyer1.fund(h.url, h.offer_for(h.buyer1), "running across pause", 16, reserve=True)
    results = []
    worker = _Worker(lambda: results.append(h.buyer1.collect(running_purchase, wait=15)))
    worker.start()
    try:
        assert entered.wait(10), "running order never entered backend.generate"

        # Owner manually pauses while budget is exhausted.
        h.service.pause()
        paused_view = h.service.status()["idle"]
        assert h.service.paused is True
        assert h.service.paused_by_owner is True
        assert "manual_pause" in paused_view["status_reasons"]
        assert "listing_budget_exhausted" in paused_view["status_reasons"]
        _assert_refused_paused(lambda: h.offer_for(h.buyer1))
        _assert_public_info_clean(h)

        # Second buyer funds the paid-not-started order directly on chain while seller is paused.
        h.rival_market.approve(paid_offer.quote.amount)
        h.rival_market.fund_offer(paid_offer)
        assert h.market.order(paid_oid).state == "Funded"
        assert h.listing_event_count() == listing_logs_at_exhaust
    finally:
        release.set()
        worker.join(timeout=15)
    worker.raise_if_failed()

    # Running order finishes and settles ONCE with exact 1% floor fee.
    assert len(results) == 1 and results[0].ok
    assert calls == 1
    assert h.market.order(running_purchase.order_id).state == "Delivered"
    h.buyer1.close("confirm", running_purchase.order_id)
    assert h.market.order(running_purchase.order_id).state == "Settled"
    assert len(h.market.escrow.events.Funded.get_logs(
        argument_filters={"orderId": running_purchase.order_id}, from_block=0
    )) == 1
    mid_orders = tuple(h.market.balance(a) for a in all_parties)
    mid_deltas = tuple(now - old for old, now in zip(before_orders, mid_orders, strict=True))
    fee = fee_on(PRICE, h.market.fee_bps)
    assert fee == PRICE // 100 == 2500
    assert mid_deltas == (-PRICE, -PRICE, PRICE - fee, fee, PRICE)
    assert sum(mid_deltas) == 0

    # Paid-not-started order is refunded ONCE (zero seller income, zero fee, full refund to buyer2).
    seller_after_running = h.market.balance(h.key.address)
    assert seller_after_running == seller_before_paid + PRICE - fee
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

    # Repeating sweep never refunds twice.
    h.service.sweep()
    assert len(h.market.escrow.events.Closed.get_logs(
        argument_filters={"orderId": paid_oid}, from_block=0
    )) == 1

    # Still on exhausted day: zero extra listing tx even after withdraw_after.
    sent_after_orders = h.sent()
    assert h.listing_event_count() == listing_logs_at_exhaust
    assert not h.after(1)  # records closed_since
    assert not h.after(RULES["withdraw_after"])
    assert int(h.now()) // idle.DAY == day
    assert h.sent() == sent_after_orders
    assert h.listing_event_count() == listing_logs_at_exhaust
    assert h.listed() == ["active"]

    # Restart seller BEFORE UTC midnight: manual_pause and exhausted budget both persist.
    h.stop()
    h.start()
    assert int(h.now()) // idle.DAY == day
    assert h.service.paused is True
    assert h.service.paused_by_owner is True
    before_midnight_view = h.service.status()["idle"]
    assert before_midnight_view["listing_changes_today"] == MAX_CHANGES
    assert before_midnight_view["listing_budget_exhausted"] is True
    assert "manual_pause" in before_midnight_view["status_reasons"]
    assert "listing_budget_exhausted" in before_midnight_view["status_reasons"]
    assert not h.after(RULES["withdraw_after"] + 1)
    assert int(h.now()) // idle.DAY == day
    assert h.sent() == sent_after_orders
    assert h.listing_event_count() == listing_logs_at_exhaust
    assert h.listed() == ["active"]

    # Advance across UTC midnight while still manually paused.
    advance_past_midnight = max(1, int(midnight - h.now()) + 30)
    h.clock += advance_past_midnight
    h.sync_chain()
    h.signal()
    assert int(h.now()) // idle.DAY == day + 1
    assert h.service.store.setting("idle_listed_until") > int(h.now())

    # Before tick(): owner view reflects reset budget and still shows manual_pause.
    rolled_view = h.service.status()["idle"]
    assert rolled_view["listing_changes_today"] == 0
    assert rolled_view["listing_budget_exhausted"] is False
    assert "listing_budget_exhausted" not in rolled_view["status_reasons"]
    assert "manual_pause" in rolled_view["status_reasons"]
    assert h.service.paused is True

    # First tick after midnight: stays manually paused, withdraws AT MOST ONCE (idle_changes == 1).
    h.guard.tick()
    assert h.service.paused is True
    assert h.service.paused_by_owner is True
    assert h.service.open_by_guard is False
    assert h.sent() == sent_after_orders + 1
    assert h.listing_event_count() == listing_logs_at_exhaust + 1
    assert h.listed() == ["withdrawn"]
    assert h.service.store.setting("idle_day") == day + 1
    assert h.service.store.setting("idle_changes") == 1
    _assert_refused_paused(lambda: h.offer_for(h.buyer1))

    # Repeated ticks after midnight do not spend again or reopen.
    for _ in range(3):
        assert not h.after(60)
    assert h.sent() == sent_after_orders + 1
    assert h.listing_event_count() == listing_logs_at_exhaust + 1
    assert h.service.store.setting("idle_changes") == 1
    assert h.service.paused_by_owner is True

    # Second restart after midnight withdrawal: still paused, zero duplicate spend.
    h.stop()
    h.start()
    assert int(h.now()) // idle.DAY == day + 1
    assert h.service.paused is True
    assert h.service.paused_by_owner is True
    assert h.service.store.setting("idle_day") == day + 1
    assert h.service.store.setting("idle_changes") == 1
    for _ in range(2):
        assert not h.after(RULES["withdraw_after"] + 1)
    assert h.sent() == sent_after_orders + 1
    assert h.listing_event_count() == listing_logs_at_exhaust + 1
    assert h.service.store.setting("idle_changes") == 1
    assert h.listed() == ["withdrawn"]

    # Owner manually calls resume(): reopens cleanly on healthy signals, re-lists once (idle_changes == 2).
    h.service.resume()
    assert h.service.paused is True
    assert h.service.store.setting("paused_by_guard") == 1
    h.opened()
    assert h.service.open_by_guard is True
    assert h.service.paused is False
    assert h.sent() == sent_after_orders + 2
    assert h.listing_event_count() == listing_logs_at_exhaust + 2
    assert h.listed() == ["active"]
    assert h.service.store.setting("idle_day") == day + 1
    assert h.service.store.setting("idle_changes") == 2

    # Repeated ticks after resume do not spend again.
    for _ in range(2):
        assert h.after(60)
    assert h.sent() == sent_after_orders + 2
    assert h.listing_event_count() == listing_logs_at_exhaust + 2
    assert h.service.store.setting("idle_changes") == 2

    # Accepts and settles a new fictional buyer Market order with exact 1% floor fee.
    _complete_and_assert_market_order(h, h.buyer1, h.address, "order after midnight resume")
    assert calls == 2
    assert h.listing_event_count() == listing_logs_at_exhaust + 2
    assert h.service.store.setting("idle_changes") == 2
