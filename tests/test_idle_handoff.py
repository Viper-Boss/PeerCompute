"""Idle handoff and shared-pool reservation release: barriers, write failures, and targeted cancellation."""

import sqlite3
import threading
import time

import pytest
from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from test_idle import CALM, RULES
from test_market import Router
from test_nodes import CARD

from peercompute import devchain, idle, nodes
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerService, ProviderRefused
from peercompute.chain import Chain
from peercompute.config import ProviderConfig
from peercompute.load_report import LoadReport
from peercompute.local import load_or_create_key
from peercompute.nodes import Pool
from peercompute.protocol import fee_on
from peercompute.provider import ProviderService, Refused, public_app
from peercompute.store import Store


def _refused(action, code: str) -> None:
    with pytest.raises(ProviderRefused) as caught:
        action()
    assert caught.value.code == code
    text = str(caught.value)
    assert not any(word in text for word in ("owner", "idle", "hot", "power", "memory", "signal"))


@pytest.fixture
def shared_idle(rpc, tmp_path):
    """Alice sells while idle and Bob sells continuously; both share one single-slot pool."""
    deployment, router = devchain.deploy(rpc), Router()
    pool_dir = tmp_path / "card"
    buyer_key = load_or_create_key(tmp_path / "buyer")
    rival_key = load_or_create_key(tmp_path / "rival")
    alice_key = load_or_create_key(tmp_path / "alice")
    bob_key = load_or_create_key(tmp_path / "bob")
    for key, amount in ((buyer_key, START), (rival_key, START), (alice_key, 0), (bob_key, 0)):
        devchain.faucet(rpc, deployment, key.address, amount)

    sig_file = tmp_path / "signals.json"
    alice_cfg = ProviderConfig.model_validate({
        **CONFIG,
        "node": {**CARD, "id": "node-a", "pool_folder": str(pool_dir)},
        "idle": {**RULES, "settle_seconds": 1, "signals_file": str(sig_file)},
        "offer": {**CONFIG["offer"], "reservation_ttl": 20},
        "server": {"public_port": 9051, "requests_per_minute": 10000},
    })
    bob_cfg = ProviderConfig.model_validate({
        **CONFIG,
        "node": {**CARD, "id": "node-b", "pool_folder": str(pool_dir)},
        "offer": {**CONFIG["offer"], "reservation_ttl": 20},
        "server": {"public_port": 9052, "requests_per_minute": 10000},
    })

    alice_chain = Chain(rpc, deployment, alice_key).node_market()
    bob_chain = Chain(rpc, deployment, bob_key).node_market()
    buyer_chain = Chain(rpc, deployment, buyer_key).node_market()
    rival_chain = Chain(rpc, deployment, rival_key).node_market()
    nodes.register(alice_chain, alice_cfg)
    nodes.register(bob_chain, bob_cfg)

    alice_store = Store(tmp_path / "alice" / "orders.sqlite")
    bob_store = Store(tmp_path / "bob" / "orders.sqlite")
    alice_backend, bob_backend = SimulatedBackend(), SimulatedBackend()
    alice_svc = ProviderService(alice_cfg, alice_chain, alice_backend, alice_store)
    bob_svc = ProviderService(bob_cfg, bob_chain, bob_backend, bob_store)
    idle.allow(tmp_path / "alice", alice_cfg, alice_key.address)

    clock, wall = [0.0], time.time()
    alice_guard = idle.IdleGuard(
        alice_svc, alice_cfg, tmp_path / "alice",
        clock=lambda: clock[0], minute=lambda: 0, wall=lambda: wall + clock[0],
    )
    router.apps[9051] = TestClient(public_app(alice_svc), base_url="http://127.0.0.1")
    router.apps[9052] = TestClient(public_app(bob_svc), base_url="http://127.0.0.1")

    def signal(**changes):
        idle.write_signals(sig_file, at=wall + clock[0], **{**CALM, **changes})

    def open_alice():
        signal()
        alice_guard.tick()
        clock[0] += 2
        signal()
        alice_guard.tick()
        assert alice_svc.open_by_guard

    buyer = BuyerService(buyer_chain, tmp_path / "buyer", client=router)
    rival = BuyerService(rival_chain, tmp_path / "rival", client=router)
    pool = Pool(pool_dir.resolve(), 1)
    open_alice()
    parties = (
        buyer_key.address, bob_key.address, alice_key.address, rival_key.address,
        buyer_chain.maintenance, buyer_chain.deployment.escrow,
    )
    try:
        yield {
            "alice_svc": alice_svc, "bob_svc": bob_svc, "alice_store": alice_store,
            "alice_guard": alice_guard, "alice_chain": alice_chain, "buyer_chain": buyer_chain,
            "alice_key": alice_key, "buyer_key": buyer_key, "buyer": buyer, "rival": rival,
            "pool": pool, "signal": signal, "clock": clock, "parties": parties,
            "alice_url": "http://127.0.0.1:9051", "bob_url": "http://127.0.0.1:9052",
            "alice_backend": alice_backend, "bob_backend": bob_backend,
        }
    finally:
        alice_store.close()
        bob_store.close()


def _buy_and_settle_on_bob(env) -> None:
    buyer, chain, parties = env["buyer"], env["buyer_chain"], env["parties"]
    before = tuple(chain.balance(addr) for addr in parties)
    tx_before = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    purchase = buyer.fund(env["bob_url"], buyer.request_offer(env["bob_url"], PRICE), "hello", 16, reserve=True)
    assert buyer.collect(purchase, wait=15).ok
    buyer.close("confirm", purchase.order_id)
    assert chain.order(purchase.order_id).state == "Settled"
    after = tuple(chain.balance(addr) for addr in parties)
    deltas = tuple(now - old for old, now in zip(before, after, strict=True))
    fee = fee_on(PRICE, chain.fee_bps)
    assert fee == PRICE // 100 == 2500
    assert deltas == (-PRICE, PRICE - fee, 0, 0, fee, 0)
    assert sum(deltas) == 0
    assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) - tx_before == 3
    assert len(chain.escrow.events.Funded.get_logs(argument_filters={"orderId": purchase.order_id}, from_block=0)) == 1


def test_owner_return_handoff_barrier_distinguishes_paused_from_released(shared_idle):
    env = shared_idle
    alice, guard, chain, buyer = env["alice_svc"], env["alice_guard"], env["buyer_chain"], env["buyer"]
    kept = env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
    assert env["pool"].state()[:2] == (0, 1)
    _refused(lambda: buyer.reserve(env["bob_url"], buyer.request_offer(env["bob_url"], PRICE)), "busy")

    entered_end, release_end = threading.Event(), threading.Event()
    real_end = env["alice_store"].end_all_reservations

    def paused_end(now):
        entered_end.set()
        release_end.wait(5)
        return real_end(now)

    env["alice_store"].end_all_reservations = paused_end
    alice_tx_before = env["alice_chain"].w3.eth.get_transaction_count(env["alice_key"].address)
    buyer_tx_before = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    buyer_bal_before = chain.balance(env["buyer_key"].address)

    env["clock"][0] += 1
    env["signal"](owner_active=True)
    worker = threading.Thread(target=guard.tick, daemon=True)
    worker.start()
    try:
        assert entered_end.wait(5)
        _refused(lambda: buyer.request_offer(env["alice_url"], PRICE), "paused")
        mid = alice.status()
        assert mid["paused"] is True
        assert mid["idle"]["open"] is False
        assert mid["idle"]["releasing"] is True
        assert mid["idle"]["handoff_complete"] is False
        assert mid["capacity"]["inference"]["reserved"] == 1
        assert env["pool"].state()[:2] == (0, 1)
        _refused(lambda: buyer.fund(
            env["bob_url"], buyer.request_offer(env["bob_url"], PRICE), "hello", 16, reserve=True
        ), "busy")
        assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) == buyer_tx_before
        assert chain.balance(env["buyer_key"].address) == buyer_bal_before
    finally:
        release_end.set()
        worker.join(timeout=5)
    assert not worker.is_alive()

    done = alice.status()
    assert done["idle"]["open"] is False
    assert done["idle"]["releasing"] is False
    assert done["idle"]["handoff_complete"] is True
    assert done["capacity"]["inference"]["reserved"] == 0
    assert done["capacity"]["inference"]["pending_releases"] == 0
    assert env["pool"].state()[:2] == (0, 0)
    assert time.time() < kept.expiresAt
    _buy_and_settle_on_bob(env)
    _refused(lambda: buyer.request_offer(env["alice_url"], PRICE), "paused")
    assert env["alice_chain"].w3.eth.get_transaction_count(env["alice_key"].address) == alice_tx_before


def test_transient_pool_cancel_write_failure_keeps_tracking_and_recovers(shared_idle, monkeypatch):
    env = shared_idle
    alice, guard, chain, buyer = env["alice_svc"], env["alice_guard"], env["buyer_chain"], env["buyer"]
    kept = env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
    assert env["pool"].state()[:2] == (0, 1)

    alice_pool = alice._slots.pool
    real_write = alice_pool._write
    failed_once = []

    def fail_once(holds, runs):
        if not failed_once:
            failed_once.append(1)
            raise PermissionError("simulated transient write failure")
        return real_write(holds, runs)

    monkeypatch.setattr(alice_pool, "_write", fail_once)
    buyer_tx_before = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    buyer_bal_before = chain.balance(env["buyer_key"].address)

    env["clock"][0] += 1
    env["signal"](owner_active=True)
    guard.tick()
    assert failed_once == [1]
    _refused(lambda: buyer.request_offer(env["alice_url"], PRICE), "paused")

    st = alice.status()
    assert st["idle"]["open"] is False
    assert st["idle"]["releasing"] is True
    assert st["idle"]["handoff_complete"] is False
    assert st["capacity"]["inference"]["reserved"] == 1
    assert st["capacity"]["inference"]["pending_releases"] == 1
    assert alice._slots.can_start() is False
    assert env["pool"].state()[:2] == (0, 1)
    _refused(lambda: buyer.fund(
        env["bob_url"], buyer.request_offer(env["bob_url"], PRICE), "hello", 16, reserve=True
    ), "busy")
    assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) == buyer_tx_before
    assert chain.balance(env["buyer_key"].address) == buyer_bal_before

    # Next tick retries boundedly and completes the release before reservation TTL expires.
    guard.tick()
    done = alice.status()
    assert done["idle"]["releasing"] is False
    assert done["idle"]["handoff_complete"] is True
    assert done["capacity"]["inference"]["reserved"] == 0
    assert done["capacity"]["inference"]["pending_releases"] == 0
    assert env["pool"].state()[:2] == (0, 0)
    assert time.time() < kept.expiresAt
    _buy_and_settle_on_bob(env)


def test_persistent_pool_cancel_write_failure_is_bounded_and_conservative(shared_idle, monkeypatch, tmp_path):
    env = shared_idle
    alice, guard, chain, buyer = env["alice_svc"], env["alice_guard"], env["buyer_chain"], env["buyer"]
    env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
    assert env["pool"].state()[:2] == (0, 1)

    alice_pool = alice._slots.pool
    monkeypatch.setattr(alice_pool, "_write", lambda holds, runs: (_ for _ in ()).throw(
        PermissionError("simulated persistent write failure")
    ))
    buyer_tx_before = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    buyer_bal_before = chain.balance(env["buyer_key"].address)

    env["clock"][0] += 1
    env["signal"](owner_active=True)
    for _ in range(3):
        guard.tick()
        alice.sweep()

    st = alice.status()
    assert st["idle"]["open"] is False
    assert st["idle"]["releasing"] is True
    assert st["idle"]["handoff_complete"] is False
    assert st["capacity"]["inference"]["reserved"] == 1
    assert st["capacity"]["inference"]["pending_releases"] == 1
    assert env["pool"].state()[:2] == (0, 1)
    _refused(lambda: buyer.fund(
        env["bob_url"], buyer.request_offer(env["bob_url"], PRICE), "hello", 16, reserve=True
    ), "busy")
    assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) == buyer_tx_before
    assert chain.balance(env["buyer_key"].address) == buyer_bal_before

    # Once the hold expires on a controlled clock, pending cancel prunes cleanly and flush is idempotent.
    now = [1000.0]
    pool = Pool(tmp_path / "exp-pool", limit=1, clock=lambda: now[0])
    slots = LoadReport(1, pool=pool, wall=lambda: now[0])
    assert slots.reserve("order-exp", 1020) is True
    real_write = pool._write
    pool._write = lambda holds, runs: (_ for _ in ()).throw(PermissionError("blocked"))
    assert slots.cancel("order-exp") is False
    assert slots.pending_cancels == 1 and slots.reserved == 1
    now[0] = 1020.0
    pool._write = real_write
    assert slots.flush_cancels() is True
    assert slots.flush_cancels() is True
    assert slots.pending_cancels == 0 and slots.reserved == 0 and pool.state()[:2] == (0, 0)


def test_payment_confirmation_keeps_the_original_slot_if_extending_it_fails(tmp_path, monkeypatch):
    """A paid buyer must not lose its slot between cancellation and a failed replacement write."""
    pool = Pool(tmp_path / "pool", limit=1, clock=lambda: 1000)
    rival = Pool(tmp_path / "pool", limit=1, clock=lambda: 1000)
    slots = LoadReport(1, pool=pool, wall=lambda: 1000)
    assert slots.reserve("paid", 1030)
    write = pool._write

    def fail_update(holds, runs):
        if holds.get("paid") == 1060:
            raise PermissionError("simulated write failure")
        write(holds, runs)

    with monkeypatch.context() as patch:
        patch.setattr(pool, "_write", fail_update)
        slots.prolong("paid", 1060)
    assert pool.active_holds() == ({"paid": 1030}, None)
    assert slots.reserved == 1 and not rival.reserve("other", 1050)
    slots.prolong("paid", 1060)
    assert pool.active_holds() == ({"paid": 1060}, None)
    assert slots.cancel("paid")
    assert rival.reserve("other", 1050)


def test_stale_payment_confirmation_cannot_claim_a_reused_hold(tmp_path):
    pool = Pool(tmp_path / "pool", limit=1, clock=lambda: 1000)
    rival = Pool(tmp_path / "pool", limit=1, clock=lambda: 1000)
    slots = LoadReport(1, pool=pool, wall=lambda: 1000)
    assert slots.reserve("paid", 1030)
    assert rival.cancel("paid", expected_until=1030)
    assert rival.reserve("paid", 1060)
    slots.prolong("paid", 1060)
    assert slots.cancel("paid")
    assert pool.active_holds() == ({"paid": 1060}, None)


def test_pool_cancel_never_releases_other_order_reused_reservation_or_running_task(tmp_path):
    now = [2000.0]
    pool_dir = tmp_path / "pool"
    pool_a = Pool(pool_dir, limit=2, clock=lambda: now[0])
    pool_b = Pool(pool_dir, limit=2, clock=lambda: now[0])
    a = LoadReport(2, pool=pool_a, wall=lambda: now[0])
    b = LoadReport(2, pool=pool_b, wall=lambda: now[0])
    real_write_a = pool_a._write

    # 1. Other order stays untouched when a pending cancel finally flushes.
    assert a.reserve("order-a", 2060) is True
    assert b.reserve("order-b", 2060) is True
    pool_a._write = lambda holds, runs: (_ for _ in ()).throw(PermissionError("once"))
    assert a.cancel("order-a") is False
    assert a.pending_cancels == 1 and a.reserved == 1
    pool_a._write = real_write_a
    assert a.flush_cancels() is True
    assert pool_a.state()[:2] == (0, 1) and b.reserved == 1 and a.reserved == 0
    assert b.cancel("order-b") is True
    assert pool_a.state()[:2] == (0, 0)

    # 2. A newer/reused reservation for the same key is NOT deleted by a stale pending cancel.
    assert a.reserve("order-x", 2030) is True
    pool_a._write = lambda holds, runs: (_ for _ in ()).throw(PermissionError("once"))
    assert a.cancel("order-x") is False
    pool_a._write = real_write_a
    with pool_b._look() as (_, holds, runs):
        pool_b._write({**holds, "order-x": 2090}, runs)
    assert a.flush_cancels() is True
    assert a.pending_cancels == 0 and pool_a.state()[:2] == (0, 1)
    assert pool_b.cancel("order-x", expected_until=2090) is True
    assert pool_a.state()[:2] == (0, 0)

    # 3. Re-reserving the same key is refused while its cancellation is still pending.
    assert a.reserve("order-y", 2050) is True
    pool_a._write = lambda holds, runs: (_ for _ in ()).throw(PermissionError("persistent"))
    assert a.cancel("order-y") is False
    assert a.reserve("order-y", 2090) is False
    assert a.pending_cancels == 1
    pool_a._write = real_write_a
    assert a.flush_cancels() is True
    assert pool_a.state()[:2] == (0, 0)

    # 4. A running task is never disturbed by flushing a pending reservation cancel.
    ticket = b.acquire()
    assert ticket is not None
    assert a.reserve("order-r", 2060) is True
    pool_a._write = lambda holds, runs: (_ for _ in ()).throw(PermissionError("once"))
    assert a.cancel("order-r") is False
    pool_a._write = real_write_a
    assert a.flush_cancels() is True
    assert b.used == 1 and pool_a.state()[:2] == (1, 0)
    assert b.release(ticket) is True
    assert pool_a.state()[:2] == (0, 0)


@pytest.mark.parametrize("fail_key", ["paused_by_guard", "paused"])
def test_close_for_owner_store_write_failure_does_not_leak_releasing_counter(shared_idle, monkeypatch, fail_key):
    env = shared_idle
    alice, guard, buyer = env["alice_svc"], env["alice_guard"], env["buyer"]
    env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
    assert env["pool"].state()[:2] == (0, 1)

    real_put = env["alice_store"].put
    failed = []

    def fail_once(key, value):
        if key == fail_key and not failed:
            failed.append(key)
            raise sqlite3.OperationalError(f"simulated db failure on {fail_key}")
        return real_put(key, value)

    monkeypatch.setattr(env["alice_store"], "put", fail_once)
    with pytest.raises(sqlite3.OperationalError):
        alice.close_for_owner()
    assert failed == [fail_key]
    assert alice._releasing == 0
    assert alice.releasing_reservations is False
    assert alice.paused is False
    assert alice.handoff_complete is False
    assert env["pool"].state()[:2] == (0, 1)

    # Next owner-return close succeeds cleanly and hands the shared card to Bob.
    env["clock"][0] += 1
    env["signal"](owner_active=True)
    guard.tick()
    _refused(lambda: buyer.request_offer(env["alice_url"], PRICE), "paused")
    assert alice._releasing == 0
    st = alice.status()
    assert st["idle"]["releasing"] is False
    assert st["idle"]["handoff_complete"] is True
    assert st["capacity"]["inference"]["reserved"] == 0
    assert env["pool"].state()[:2] == (0, 0)
    _buy_and_settle_on_bob(env)

    # Alice can reopen normally once the owner leaves (never stuck in still_paused).
    env["clock"][0] += 1
    env["signal"](owner_active=False)
    guard.tick()
    env["clock"][0] += 2
    env["signal"](owner_active=False)
    guard.tick()
    assert alice.open_by_guard is True
    assert alice.paused is False
    assert alice._releasing == 0
    assert buyer.request_offer(env["alice_url"], PRICE)


def test_resume_while_release_incomplete_never_claims_handoff_or_oversells(shared_idle, monkeypatch):
    env = shared_idle
    alice, guard, chain, buyer = env["alice_svc"], env["alice_guard"], env["buyer_chain"], env["buyer"]

    # Part A: in-flight release barrier (_releasing == 1) blocks resume with still_paused.
    env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
    assert env["pool"].state()[:2] == (0, 1)
    entered_end, release_end = threading.Event(), threading.Event()
    real_end = env["alice_store"].end_all_reservations

    def paused_end(now):
        entered_end.set()
        release_end.wait(5)
        return real_end(now)

    env["alice_store"].end_all_reservations = paused_end
    buyer_tx_before = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    buyer_bal_before = chain.balance(env["buyer_key"].address)
    env["clock"][0] += 1
    env["signal"](owner_active=True)
    worker = threading.Thread(target=guard.tick, daemon=True)
    worker.start()
    try:
        assert entered_end.wait(5)
        with pytest.raises(Refused) as err:
            alice.resume(guard=True)
        assert err.value.code == "still_paused"
        assert alice.paused is True
        assert alice.open_by_guard is False
        assert alice.releasing_reservations is True
        assert alice.handoff_complete is False
        _refused(lambda: buyer.fund(
            env["bob_url"], buyer.request_offer(env["bob_url"], PRICE), "hello", 16, reserve=True
        ), "busy")
        assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) == buyer_tx_before
        assert chain.balance(env["buyer_key"].address) == buyer_bal_before
    finally:
        release_end.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert alice.handoff_complete is True
    assert alice._releasing == 0
    env["alice_store"].end_all_reservations = real_end

    # Part B: pending pool cancel (_releasing == 0, pending_cancels == 1) never claims handoff or oversells.
    env["clock"][0] += 1
    env["signal"](owner_active=False)
    guard.tick()
    env["clock"][0] += 2
    env["signal"](owner_active=False)
    guard.tick()
    assert alice.open_by_guard is True

    env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
    assert env["pool"].state()[:2] == (0, 1)
    alice_pool = alice._slots.pool
    real_write = alice_pool._write
    monkeypatch.setattr(alice_pool, "_write", lambda holds, runs: (_ for _ in ()).throw(
        PermissionError("simulated persistent write failure")
    ))
    env["clock"][0] += 1
    env["signal"](owner_active=True)
    guard.tick()
    assert alice.paused is True
    assert alice.releasing_reservations is True
    assert alice.handoff_complete is False
    assert alice._slots.pending_cancels == 1

    env["clock"][0] += 1
    env["signal"](owner_active=False)
    guard.tick()
    env["clock"][0] += 2
    env["signal"](owner_active=False)
    guard.tick()
    assert alice.open_by_guard is False
    assert guard.reasons == ["the shared hardware is in use"]
    assert alice.handoff_complete is False

    buyer_tx_before = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    buyer_bal_before = chain.balance(env["buyer_key"].address)
    with pytest.raises(Refused) as err:
        alice.resume(guard=True)
    assert err.value.code == "still_paused"
    assert alice.paused is True
    assert env["alice_store"].setting("paused") == 1
    assert alice.open_by_guard is False
    assert alice.handoff_complete is False
    assert alice.releasing_reservations is True
    st = alice.status()
    assert st["capacity"]["inference"]["reserved"] == 1
    assert st["capacity"]["inference"]["pending_releases"] == 1
    _refused(lambda: buyer.request_offer(env["alice_url"], PRICE), "paused")
    _refused(lambda: buyer.fund(
        env["bob_url"], buyer.request_offer(env["bob_url"], PRICE), "hello", 16, reserve=True
    ), "busy")
    assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) == buyer_tx_before
    assert chain.balance(env["buyer_key"].address) == buyer_bal_before

    monkeypatch.setattr(alice_pool, "_write", real_write)
    alice.resume(guard=True)
    assert alice.paused is False
    assert alice._slots.pending_cancels == 0
    assert env["pool"].state()[:2] == (0, 0)
    _buy_and_settle_on_bob(env)
