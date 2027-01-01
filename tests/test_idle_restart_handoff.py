"""Restart recovery of pending shared-pool cancellations for ended unpaid reservations."""

import time

import pytest
from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from test_idle import CALM, RULES
from test_market import Router
from test_nodes import CARD

from peercompute import devchain, idle, load_report, nodes
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerService, ProviderRefused
from peercompute.chain import Chain
from peercompute.config import ProviderConfig
from peercompute.local import load_or_create_key
from peercompute.nodes import Pool
from peercompute.protocol import digest, fee_on
from peercompute.provider import ProviderService, Refused, public_app
from peercompute.store import FORMAT, Store


def _refused(action, code: str) -> None:
    with pytest.raises(ProviderRefused) as caught:
        action()
    assert caught.value.code == code


def _build_env(rpc, tmp_path, monkeypatch):
    real_time = time.time
    offset = [0.0]
    base = [real_time()]

    def now() -> float:
        return base[0] + offset[0]

    monkeypatch.setattr(time, "time", now)
    monkeypatch.setattr(load_report, "time", now)

    deployment, router = devchain.deploy(rpc), Router()
    base[0] = real_time()
    pool_dir = (tmp_path / "card").resolve()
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

    alice_dir = tmp_path / "alice"
    bob_store = Store(tmp_path / "bob" / "orders.sqlite")
    bob_svc = ProviderService(bob_cfg, bob_chain, SimulatedBackend(), bob_store)
    router.apps[9052] = TestClient(public_app(bob_svc), base_url="http://127.0.0.1")

    def start_alice(allow: bool = True):
        store = Store(alice_dir / "orders.sqlite")
        svc = ProviderService(alice_cfg, alice_chain, SimulatedBackend(), store)
        if allow:
            idle.allow(alice_dir, alice_cfg, alice_key.address)
        guard = idle.IdleGuard(svc, alice_cfg, alice_dir, clock=lambda: offset[0], minute=lambda: 0, wall=now)
        router.apps[9051] = TestClient(public_app(svc), base_url="http://127.0.0.1")
        return store, svc, guard

    def signal(**changes):
        idle.write_signals(sig_file, at=now(), **{**CALM, **changes})

    def open_alice(guard, svc):
        signal()
        guard.tick()
        offset[0] += 2
        signal()
        guard.tick()
        assert svc.open_by_guard is True

    buyer = BuyerService(buyer_chain, tmp_path / "buyer", client=router)
    rival = BuyerService(rival_chain, tmp_path / "rival", client=router)
    pool = Pool(pool_dir, 1, clock=now)
    parties = (
        buyer_key.address, bob_key.address, alice_key.address, rival_key.address,
        buyer_chain.maintenance, buyer_chain.deployment.escrow,
    )
    return {
        "offset": offset, "now": now, "pool_dir": pool_dir, "start_alice": start_alice,
        "bob_store": bob_store, "bob_svc": bob_svc, "signal": signal, "open_alice": open_alice,
        "buyer": buyer, "rival": rival, "pool": pool, "alice_chain": alice_chain,
        "buyer_chain": buyer_chain, "buyer_key": buyer_key, "rival_key": rival_key,
        "parties": parties, "alice_url": "http://127.0.0.1:9051", "bob_url": "http://127.0.0.1:9052",
    }


def _settle_on_bob(env, purchaser, purchaser_key, reservation_offer=None) -> None:
    chain, parties = env["buyer_chain"], env["parties"]
    before = tuple(chain.balance(addr) for addr in parties)
    tx_before = chain.w3.eth.get_transaction_count(purchaser_key.address)
    offer = reservation_offer or purchaser.request_offer(env["bob_url"], PRICE)
    purchase = purchaser.fund(env["bob_url"], offer, "hello", 16, reserve=True)
    assert purchaser.collect(purchase, wait=15).ok
    purchaser.close("confirm", purchase.order_id)
    assert chain.order(purchase.order_id).state == "Settled"
    after = tuple(chain.balance(addr) for addr in parties)
    deltas = tuple(now - old for old, now in zip(before, after, strict=True))
    fee = fee_on(PRICE, chain.fee_bps)
    assert fee == PRICE // 100 == 2500
    assert deltas[1] == PRICE - fee and deltas[4] == fee and deltas[5] == 0
    assert deltas[2] == 0 and sum(deltas) == 0
    assert chain.w3.eth.get_transaction_count(purchaser_key.address) - tx_before == 3
    assert len(chain.escrow.events.Funded.get_logs(argument_filters={"orderId": purchase.order_id}, from_block=0)) == 1


def _assert_bob_busy_no_charge(env) -> None:
    chain = env["buyer_chain"]
    tx0 = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    bal0 = chain.balance(env["buyer_key"].address)
    _refused(lambda: env["buyer"].fund(
        env["bob_url"], env["buyer"].request_offer(env["bob_url"], PRICE), "hello", 16, reserve=True
    ), "busy")
    assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) == tx0
    assert chain.balance(env["buyer_key"].address) == bal0


def _fail_pool_method(monkeypatch, attr: str, pool_dir):
    real = getattr(Pool, attr)

    def failing(self, *args, **kwargs):
        if self.folder == pool_dir:
            raise PermissionError(f"simulated {attr} failure")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Pool, attr, failing)
    return real


def test_paused_restart_after_pool_cancel_write_failure_recovers_when_writable(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        env["open_alice"](alice_guard, alice_svc)
        kept = env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
        assert env["pool"].state()[:2] == (0, 1)
        _assert_bob_busy_no_charge(env)

        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        pre = alice_svc.status()
        assert pre["paused"] is True and pre["idle"]["open"] is False
        assert pre["idle"]["releasing"] is True and pre["idle"]["handoff_complete"] is False
        assert pre["capacity"]["inference"]["reserved"] == 1
        assert pre["capacity"]["inference"]["pending_releases"] == 1
        assert env["pool"].state()[:2] == (0, 1)

        # Disk is writable again when Alice restarts before TTL; recovery completes before first status/tick.
        monkeypatch.setattr(Pool, "_write", real_write)
        alice_store.close()
        alice_store = None
        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_store, restarted_svc, _ = env["start_alice"]()
        assert restarted_store._db.execute("PRAGMA user_version").fetchone()[0] == FORMAT

        st = restarted_svc.status()
        assert st["paused"] is True and st["idle"]["open"] is False
        assert st["idle"]["releasing"] is False
        assert st["idle"]["handoff_complete"] is True
        assert st["capacity"]["inference"]["reserved"] == 0
        assert st["capacity"]["inference"]["pending_releases"] == 0
        assert st["load"]["pool"]["reserved"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        assert env["now"]() < kept.expiresAt
        _settle_on_bob(env, env["buyer"], env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_paused_restart_persistent_write_failure_is_conservative_idempotent_and_recovers(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        env["open_alice"](alice_guard, alice_svc)
        kept = env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
        assert env["pool"].state()[:2] == (0, 1)

        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        assert alice_svc.status()["idle"]["handoff_complete"] is False

        # Restart twice while pool writes keep failing: conservative state is restored idempotently.
        alice_store.close()
        alice_store = None
        for _ in range(2):
            env["offset"][0] += 1
            assert env["now"]() < kept.expiresAt
            restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
            st = restarted_svc.status()
            assert st["paused"] is True and st["idle"]["open"] is False
            assert st["idle"]["releasing"] is True
            assert st["idle"]["handoff_complete"] is False
            assert st["capacity"]["inference"]["reserved"] == 1
            assert st["capacity"]["inference"]["pending_releases"] == 1
            assert st["load"]["pool"]["reserved"] == 1
            assert env["pool"].state()[:2] == (0, 1)
            _assert_bob_busy_no_charge(env)
            if _ == 0:
                restarted_store.close()
                restarted_store = None

        # Restore writes before TTL -> next guard tick clears cleanly and hands the card to Bob.
        monkeypatch.setattr(Pool, "_write", real_write)
        env["signal"](owner_active=True)
        restarted_guard.tick()
        done = restarted_svc.status()
        assert done["idle"]["releasing"] is False
        assert done["idle"]["handoff_complete"] is True
        assert done["capacity"]["inference"]["reserved"] == 0
        assert done["capacity"]["inference"]["pending_releases"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        assert env["now"]() < kept.expiresAt
        _settle_on_bob(env, env["buyer"], env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_paused_restart_persistent_write_failure_clears_after_ttl(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        env["open_alice"](alice_guard, alice_svc)
        kept = env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()

        alice_store.close()
        alice_store = None
        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_store, restarted_svc, _ = env["start_alice"]()
        before = restarted_svc.status()
        assert before["idle"]["handoff_complete"] is False
        assert before["capacity"]["inference"]["pending_releases"] == 1
        assert env["pool"].state()[:2] == (0, 1)
        _assert_bob_busy_no_charge(env)

        # Advance past TTL while writes still fail -> clears conservatively and Bob settles after write recovery.
        env["offset"][0] += 25
        assert env["now"]() > kept.expiresAt
        after = restarted_svc.status()
        assert after["idle"]["handoff_complete"] is True
        assert after["idle"]["releasing"] is False
        assert after["capacity"]["inference"]["pending_releases"] == 0
        assert after["capacity"]["inference"]["reserved"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        monkeypatch.setattr(Pool, "_write", real_write)
        _settle_on_bob(env, env["buyer"], env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


@pytest.mark.parametrize("paused", [False, True])
def test_restart_cannot_forget_an_active_hold_if_the_pool_is_unreadable(rpc, tmp_path, monkeypatch, paused):
    """The seller stopped before closing its live reservation, then restarted while the pool was offline."""
    env = _build_env(rpc, tmp_path, monkeypatch)
    store, svc, guard = env["start_alice"]()
    try:
        env["open_alice"](guard, svc)
        kept = env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
        if paused:
            svc.pause()
        assert env["pool"].state()[:2] == (0, 1)
        store.close()
        store = None
        with monkeypatch.context() as patch:
            _fail_pool_method(patch, "_read", env["pool_dir"])
            store, svc, guard = env["start_alice"]()
            status = svc.status()
            assert not status["idle"]["handoff_complete"]
            assert status["capacity"]["inference"]["pending_releases"] == 1
            assert svc.paused_by_owner is paused
        _assert_bob_busy_no_charge(env)
        env["signal"](owner_active=True)
        guard.tick()
        assert svc.handoff_complete and svc.paused_by_owner is paused
        assert env["now"]() < kept.expiresAt and env["pool"].state()[:2] == (0, 0)
    finally:
        if store is not None:
            store.close()
        env["bob_store"].close()


def test_paused_restart_unreadable_pool_stays_conservative_until_readable(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        env["open_alice"](alice_guard, alice_svc)
        kept = env["rival"].reserve(env["alice_url"], env["rival"].request_offer(env["alice_url"], PRICE))
        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()

        alice_store.close()
        alice_store = None
        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        st = restarted_svc.status()
        assert st["idle"]["handoff_complete"] is False
        assert st["idle"]["releasing"] is True
        assert st["capacity"]["inference"]["pending_releases"] == 1
        assert st["capacity"]["inference"]["reserved"] == 1

        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", real_write)
        env["signal"](owner_active=True)
        restarted_guard.tick()
        done = restarted_svc.status()
        assert done["idle"]["handoff_complete"] is True
        assert done["idle"]["releasing"] is False
        assert done["capacity"]["inference"]["pending_releases"] == 0
        assert done["capacity"]["inference"]["reserved"] == 0
        assert env["pool"].state()[:2] == (0, 0)
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_paused_restart_control_preserves_other_node_reused_prolonged_paid_and_corrupt_records(
    rpc, tmp_path, monkeypatch
):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        # (a) Other node's normal reservation stays intact and is not claimed by Alice.
        env["open_alice"](alice_guard, alice_svc)
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        assert alice_svc.handoff_complete is True and env["pool"].state()[:2] == (0, 0)

        bob_offer = env["rival"].request_offer(env["bob_url"], PRICE)
        env["rival"].reserve(env["bob_url"], bob_offer)
        assert env["pool"].state()[:2] == (0, 1)

        alice_store.close()
        alice_store = None
        env["offset"][0] += 1
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        st = restarted_svc.status()
        assert st["capacity"]["inference"]["reserved"] == 0
        assert st["capacity"]["inference"]["pending_releases"] == 0
        assert st["idle"]["releasing"] is False
        assert st["idle"]["handoff_complete"] is True
        assert st["load"]["pool"]["reserved"] == 1
        assert env["pool"].state()[:2] == (0, 1)
        _settle_on_bob(env, env["rival"], env["rival_key"], reservation_offer=bob_offer)
        assert env["pool"].state()[:2] == (0, 0)

        # (b) Reused/prolonged reservation with a newer `until` is never deleted on restart.
        restarted_store.close()
        restarted_store = None
        alice_store, alice_svc, alice_guard = env["start_alice"]()
        env["open_alice"](alice_guard, alice_svc)
        alice_offer = env["rival"].request_offer(env["alice_url"], PRICE)
        kept = env["rival"].reserve(env["alice_url"], alice_offer)
        alice_oid = digest(alice_offer.quote, env["alice_chain"].deployment.escrow)
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        assert env["pool"].state()[:2] == (0, 0)
        newer_until = kept.expiresAt + 60
        with env["pool"]._look() as (_, holds, runs):
            env["pool"]._write({**holds, alice_oid: newer_until}, runs)
        assert env["pool"].state()[:2] == (0, 1)

        # (c) Paid order row + malformed legacy `signed` row cause zero crash and zero startup chain RPCs.
        paid_oid = "0x" + "aa" * 32
        corrupt_oid = "0x" + "bb" * 32
        now_int = int(env["now"]())
        minimal_offer = f'{{"escrow": "{env["alice_chain"].deployment.escrow}"}}'
        alice_store._run(
            "INSERT INTO orders (id, offer, forget_after, state, pay_by, deliver_by) VALUES (?,?,?,?,?,?)",
            paid_oid, minimal_offer, now_int + 100, "quoted", now_int + 60, now_int + 100,
        )
        alice_store._run(
            "INSERT INTO reservations VALUES (?,?,?,?,?)",
            paid_oid, env["rival_key"].address, now_int, now_int - 1, "not-json",
        )
        alice_store._run(
            "INSERT INTO orders (id, offer, forget_after, state, pay_by) VALUES (?,?,?,?,?)",
            corrupt_oid, minimal_offer, now_int + 100, "quoted", now_int + 60,
        )
        alice_store._run(
            "INSERT INTO reservations VALUES (?,?,?,?,?)",
            corrupt_oid, env["rival_key"].address, now_int, now_int - 1, "{broken",
        )

        alice_store.close()
        alice_store = None
        real_order = env["alice_chain"].order

        def no_chain_order(*args, **kwargs):
            raise AssertionError("startup recovery must not call chain.order")

        monkeypatch.setattr(env["alice_chain"], "order", no_chain_order)
        restarted_store, restarted_svc, _ = env["start_alice"]()
        monkeypatch.setattr(env["alice_chain"], "order", real_order)

        st2 = restarted_svc.status()
        assert st2["capacity"]["inference"]["reserved"] == 0
        assert st2["capacity"]["inference"]["pending_releases"] == 0
        assert env["pool"].state()[:2] == (0, 1)
        assert env["pool"].cancel(alice_oid, expected_until=newer_until) is True
        assert env["pool"].state()[:2] == (0, 0)
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def _assert_public_info_clean(svc: ProviderService) -> None:
    resp = TestClient(public_app(svc), base_url="http://127.0.0.1").get("/v0/info")
    assert resp.status_code == 200
    body = resp.json()
    assert "capacity" not in body and "pending_releases" not in resp.text


def _insert_ended_unpaid(
    store: Store,
    escrow: str,
    buyer_addr: str,
    count: int,
    *,
    made_at: int,
    until: int,
    prefix: str = "ee",
) -> None:
    minimal_offer = f'{{"escrow": "{escrow}"}}'
    orders = [
        ("0x" + f"{prefix}{'0' * 58}{i:04x}", minimal_offer, made_at + 120, "quoted", made_at + 60)
        for i in range(count)
    ]
    reservations = [
        ("0x" + f"{prefix}{'0' * 58}{i:04x}", buyer_addr, made_at, until, "{}")
        for i in range(count)
    ]
    with store._lock:
        store._db.execute("BEGIN IMMEDIATE")
        try:
            store._db.executemany(
                "INSERT INTO orders (id, offer, forget_after, state, pay_by) VALUES (?,?,?,?,?)",
                orders,
            )
            store._db.executemany(
                "INSERT INTO reservations VALUES (?,?,?,?,?)",
                reservations,
            )
            store._db.execute("COMMIT")
        except BaseException:
            store._db.execute("ROLLBACK")
            raise


def _reservation_made_at(store: Store, order_id: str) -> int:
    rows = store._all("SELECT made_at FROM reservations WHERE order_id=?", order_id)
    assert len(rows) == 1
    return rows[0]["made_at"]


def test_paused_restart_recovers_failed_cancel_crowded_by_256_newer_ended_reservations(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        env["open_alice"](alice_guard, alice_svc)
        offer = env["rival"].request_offer(env["alice_url"], PRICE)
        kept = env["rival"].reserve(env["alice_url"], offer)
        alice_oid = digest(offer.quote, env["alice_chain"].deployment.escrow)
        r0_made_at = _reservation_made_at(alice_store, alice_oid)
        assert env["pool"].state()[:2] == (0, 1)

        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        assert alice_svc.status()["idle"]["handoff_complete"] is False

        # Insert 256 newer ended unpaid reservations that are NOT in state.json.
        _insert_ended_unpaid(
            alice_store,
            env["alice_chain"].deployment.escrow,
            env["rival_key"].address,
            256,
            made_at=r0_made_at + 1,
            until=int(env["now"]()),
            prefix="ee",
        )
        alice_store.close()
        alice_store = None

        # Restart twice while pool writes keep failing: must stay conservative and never falsely hand off.
        for attempt in range(2):
            env["offset"][0] += 1
            assert env["now"]() < kept.expiresAt
            restarted_store, restarted_svc, _ = env["start_alice"]()
            st = restarted_svc.status()
            assert st["paused"] is True and st["idle"]["open"] is False
            assert st["idle"]["releasing"] is True
            assert st["idle"]["handoff_complete"] is False
            assert st["capacity"]["inference"]["reserved"] == 1
            assert st["capacity"]["inference"]["pending_releases"] == 1
            assert st["load"]["pool"]["reserved"] == 1
            assert env["pool"].state()[:2] == (0, 1)
            _assert_public_info_clean(restarted_svc)
            _assert_bob_busy_no_charge(env)
            if attempt == 0:
                restarted_store.close()
                restarted_store = None

        # Restore writes and restart before TTL: cleanly recovers and lets Bob settle once.
        restarted_store.close()
        restarted_store = None
        monkeypatch.setattr(Pool, "_write", real_write)
        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_store, restarted_svc, _ = env["start_alice"]()
        done = restarted_svc.status()
        assert done["paused"] is True and done["idle"]["open"] is False
        assert done["idle"]["releasing"] is False
        assert done["idle"]["handoff_complete"] is True
        assert done["capacity"]["inference"]["reserved"] == 0
        assert done["capacity"]["inference"]["pending_releases"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        _settle_on_bob(env, env["buyer"], env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_paused_restart_recovers_failed_cancel_crowded_by_256_same_timestamp_reservations(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        env["open_alice"](alice_guard, alice_svc)
        offer = env["rival"].request_offer(env["alice_url"], PRICE)
        kept = env["rival"].reserve(env["alice_url"], offer)
        alice_oid = digest(offer.quote, env["alice_chain"].deployment.escrow)
        r0_made_at = _reservation_made_at(alice_store, alice_oid)
        assert env["pool"].state()[:2] == (0, 1)

        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        assert alice_svc.status()["idle"]["handoff_complete"] is False

        # Insert 256 ended unpaid reservations with the exact same made_at and higher order ids.
        _insert_ended_unpaid(
            alice_store,
            env["alice_chain"].deployment.escrow,
            env["rival_key"].address,
            256,
            made_at=r0_made_at,
            until=int(env["now"]()),
            prefix="ff",
        )
        alice_store.close()
        alice_store = None

        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        st = restarted_svc.status()
        assert st["paused"] is True and st["idle"]["open"] is False
        assert st["idle"]["releasing"] is True
        assert st["idle"]["handoff_complete"] is False
        assert st["capacity"]["inference"]["reserved"] == 1
        assert st["capacity"]["inference"]["pending_releases"] == 1
        assert env["pool"].state()[:2] == (0, 1)
        _assert_public_info_clean(restarted_svc)
        _assert_bob_busy_no_charge(env)

        monkeypatch.setattr(Pool, "_write", real_write)
        env["signal"](owner_active=True)
        restarted_guard.tick()
        done = restarted_svc.status()
        assert done["idle"]["releasing"] is False
        assert done["idle"]["handoff_complete"] is True
        assert done["capacity"]["inference"]["reserved"] == 0
        assert done["capacity"]["inference"]["pending_releases"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        assert env["now"]() < kept.expiresAt
        _settle_on_bob(env, env["buyer"], env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_paused_restart_unreadable_pool_with_crowded_db_stays_conservative_and_recovers(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        # Part A: unreadable pool + crowded DB stays conservative until pool is readable, then recovers.
        env["open_alice"](alice_guard, alice_svc)
        offer = env["rival"].request_offer(env["alice_url"], PRICE)
        kept = env["rival"].reserve(env["alice_url"], offer)
        alice_oid = digest(offer.quote, env["alice_chain"].deployment.escrow)
        r0_made_at = _reservation_made_at(alice_store, alice_oid)
        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()

        _insert_ended_unpaid(
            alice_store,
            env["alice_chain"].deployment.escrow,
            "0x" + "77" * 20,
            256,
            made_at=r0_made_at + 1,
            until=int(env["now"]()),
            prefix="dd",
        )
        alice_store.close()
        alice_store = None

        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        st = restarted_svc.status()
        assert st["paused"] is True and st["idle"]["open"] is False
        assert st["idle"]["releasing"] is True
        assert st["idle"]["handoff_complete"] is False
        assert st["capacity"]["inference"]["pending_releases"] >= 1
        assert st["capacity"]["inference"]["reserved"] >= 1
        assert st["capacity"]["inference"]["free"] == 0
        _assert_public_info_clean(restarted_svc)

        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", real_write)
        env["signal"](owner_active=True)
        restarted_guard.tick()
        done = restarted_svc.status()
        assert done["idle"]["handoff_complete"] is True
        assert done["idle"]["releasing"] is False
        assert done["capacity"]["inference"]["pending_releases"] == 0
        assert done["capacity"]["inference"]["reserved"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        _settle_on_bob(env, env["buyer"], env["buyer_key"])

        # Part B: persistent unreadable pool clears only after conservative TTL upper bound elapses.
        env["open_alice"](restarted_guard, restarted_svc)
        offer2 = env["rival"].request_offer(env["alice_url"], PRICE)
        kept2 = env["rival"].reserve(env["alice_url"], offer2)
        oid2 = digest(offer2.quote, env["alice_chain"].deployment.escrow)
        r2_made_at = _reservation_made_at(restarted_store, oid2)
        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        restarted_guard.tick()
        _insert_ended_unpaid(
            restarted_store,
            env["alice_chain"].deployment.escrow,
            "0x" + "88" * 20,
            256,
            made_at=r2_made_at + 1,
            until=int(env["now"]()),
            prefix="cc",
        )
        restarted_store.close()
        restarted_store = None

        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        env["offset"][0] += 1
        assert env["now"]() < kept2.expiresAt
        restarted_store, restarted_svc, _ = env["start_alice"]()
        still = restarted_svc.status()
        assert still["idle"]["handoff_complete"] is False
        assert still["idle"]["releasing"] is True
        assert still["capacity"]["inference"]["pending_releases"] >= 1
        assert still["capacity"]["inference"]["reserved"] >= 1
        assert still["capacity"]["inference"]["free"] == 0

        env["offset"][0] += 305
        cleared = restarted_svc.status()
        assert cleared["idle"]["handoff_complete"] is True
        assert cleared["idle"]["releasing"] is False
        assert cleared["capacity"]["inference"]["pending_releases"] == 0
        assert cleared["capacity"]["inference"]["reserved"] == 0
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_paused_restart_incomplete_pool_stays_conservative_and_recovers(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        env["open_alice"](alice_guard, alice_svc)
        offer = env["rival"].request_offer(env["alice_url"], PRICE)
        kept = env["rival"].reserve(env["alice_url"], offer)
        alice_oid = digest(offer.quote, env["alice_chain"].deployment.escrow)

        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        assert alice_svc.status()["idle"]["handoff_complete"] is False

        # Place 65 unrelated unexpired holds BEFORE R0 so R0 falls past the 64-entry inspection cap.
        monkeypatch.setattr(Pool, "_write", real_write)
        unrelated = {f"0x{'11' * 30}{i:04x}": kept.expiresAt + 10 for i in range(65)}
        with env["pool"]._look() as (_, holds, runs):
            assert alice_oid in holds
            env["pool"]._write({**unrelated, alice_oid: holds[alice_oid]}, runs)
        assert env["pool"].state()[1] == 66

        alice_store.close()
        alice_store = None
        real_order = env["alice_chain"].order

        def no_chain_order(*args, **kwargs):
            raise AssertionError("startup recovery must not call chain.order")

        monkeypatch.setattr(env["alice_chain"], "order", no_chain_order)
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        monkeypatch.setattr(env["alice_chain"], "order", real_order)

        st = restarted_svc.status()
        assert st["paused"] is True and st["idle"]["open"] is False
        assert st["idle"]["releasing"] is True
        assert st["idle"]["handoff_complete"] is False
        assert st["capacity"]["inference"]["pending_releases"] >= 1
        assert st["capacity"]["inference"]["reserved"] >= 1
        assert st["capacity"]["inference"]["free"] == 0
        assert env["pool"].state()[1] == 66
        _assert_public_info_clean(restarted_svc)

        # Remove the 65 unrelated holds, leaving only R0; next tick verifies and releases R0 cleanly.
        with env["pool"]._look() as (_, holds, runs):
            env["pool"]._write({alice_oid: holds[alice_oid]}, runs)
        assert env["pool"].state()[1] == 1
        env["signal"](owner_active=True)
        restarted_guard.tick()
        done = restarted_svc.status()
        assert done["idle"]["handoff_complete"] is True
        assert done["idle"]["releasing"] is False
        assert done["capacity"]["inference"]["pending_releases"] == 0
        assert done["capacity"]["inference"]["reserved"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        assert env["now"]() < kept.expiresAt
        _settle_on_bob(env, env["buyer"], env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def _settle_on_alice(env, purchaser: BuyerService, purchaser_key) -> None:
    chain, parties = env["buyer_chain"], env["parties"]
    before = tuple(chain.balance(addr) for addr in parties)
    tx_before = chain.w3.eth.get_transaction_count(purchaser_key.address)
    offer = purchaser.request_offer(env["alice_url"], PRICE)
    purchase = purchaser.fund(env["alice_url"], offer, "hello", 16, reserve=True)
    assert purchaser.collect(purchase, wait=15).ok
    purchaser.close("confirm", purchase.order_id)
    assert chain.order(purchase.order_id).state == "Settled"
    after = tuple(chain.balance(addr) for addr in parties)
    deltas = tuple(now - old for old, now in zip(before, after, strict=True))
    fee = fee_on(PRICE, chain.fee_bps)
    assert fee == PRICE // 100 == 2500
    assert deltas[2] == PRICE - fee and deltas[4] == fee and deltas[5] == 0
    assert deltas[1] == 0 and sum(deltas) == 0
    assert chain.w3.eth.get_transaction_count(purchaser_key.address) - tx_before == 3
    assert len(chain.escrow.events.Funded.get_logs(argument_filters={"orderId": purchase.order_id}, from_block=0)) == 1


def _make_no_guard_alice(env, alice_cfg: ProviderConfig, alice_dir, router: Router):
    store = Store(alice_dir / "orders.sqlite")
    svc = ProviderService(alice_cfg, env["alice_chain"], SimulatedBackend(), store)
    client = TestClient(public_app(svc), base_url="http://127.0.0.1")
    router.apps[9051] = client
    router.apps[9052] = TestClient(public_app(env["bob_svc"]), base_url="http://127.0.0.1")
    return store, svc, client


def test_manual_resume_refuses_still_paused_while_unverified_then_recovers_via_sweep_and_resume(
    rpc, tmp_path, monkeypatch
):
    env = _build_env(rpc, tmp_path, monkeypatch)
    tmp_store, tmp_svc, _ = env["start_alice"]()
    alice_cfg = tmp_svc.config.model_copy(update={"idle": None})
    alice_dir = tmp_store.home
    tmp_store.close()

    router = Router()
    alice_buyer = BuyerService(env["buyer_chain"], tmp_path / "abuyer", client=router)
    alice_rival = BuyerService(env["rival"].chain, tmp_path / "arival", client=router)
    alice_store, alice_svc, _ = _make_no_guard_alice(env, alice_cfg, alice_dir, router)
    restarted_store = None
    try:
        alice_svc.resume()
        offer = alice_rival.request_offer(env["alice_url"], PRICE)
        kept = alice_rival.reserve(env["alice_url"], offer)
        alice_oid = digest(offer.quote, env["alice_chain"].deployment.escrow)
        r0_made_at = _reservation_made_at(alice_store, alice_oid)
        assert env["pool"].state()[:2] == (0, 1)

        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        alice_svc.close_for_owner()
        _insert_ended_unpaid(
            alice_store, env["alice_chain"].deployment.escrow, "0x" + "77" * 20, 256,
            made_at=r0_made_at + 1, until=int(env["now"]()), prefix="ee",
        )
        alice_store.close()
        alice_store = None

        # Restart twice while pool is unreadable: manual resume must refuse still_paused and stay paused on disk.
        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        for attempt in range(2):
            env["offset"][0] += 1
            assert env["now"]() < kept.expiresAt
            restarted_store, restarted_svc, restarted_client = _make_no_guard_alice(env, alice_cfg, alice_dir, router)
            with pytest.raises(Refused) as err:
                restarted_svc.resume()
            assert err.value.code == "still_paused"
            assert restarted_store.setting("paused") == 1
            assert restarted_svc.paused is True
            st = restarted_svc.status()
            assert st["paused"] is True and st["quotes"]["open"] is False
            assert st["capacity"]["inference"]["reserved"] == 1
            assert st["capacity"]["inference"]["pending_releases"] == 1
            assert st["capacity"]["inference"]["free"] == 0
            info = restarted_client.get("/v0/info").json()
            assert info["accepting"] is False and info["can_start"] is False
            _assert_public_info_clean(restarted_svc)
            _refused(lambda: alice_buyer.request_offer(env["alice_url"], PRICE), "paused")
            _assert_bob_busy_no_charge(env)
            if attempt == 0:
                restarted_store.close()
                restarted_store = None

        # Restore pool read/write BEFORE R0.expiresAt: sweep clears stale R0/unverified without unpausing.
        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", real_write)
        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_svc.sweep()
        assert restarted_svc.paused is True and restarted_store.setting("paused") == 1
        st_swept = restarted_svc.status()
        assert st_swept["capacity"]["inference"]["pending_releases"] == 0
        assert st_swept["capacity"]["inference"]["reserved"] == 0
        assert env["pool"].state()[:2] == (0, 0)

        # Manual resume now succeeds cleanly BEFORE R0.expiresAt (no 300s wait) and settles once with 1% fee.
        restarted_svc.resume()
        assert restarted_svc.paused is False and restarted_store.setting("paused") == 0
        assert env["now"]() < kept.expiresAt
        _settle_on_alice({**env, "buyer": alice_buyer}, alice_buyer, env["buyer_key"])

        # Cycle 2: direct manual resume() (without sweep() first) also clears stale R1 before TTL and settles once.
        offer2 = alice_rival.request_offer(env["alice_url"], PRICE)
        kept2 = alice_rival.reserve(env["alice_url"], offer2)
        oid2 = digest(offer2.quote, env["alice_chain"].deployment.escrow)
        r1_made_at = _reservation_made_at(restarted_store, oid2)
        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        restarted_svc.close_for_owner()
        _insert_ended_unpaid(
            restarted_store, env["alice_chain"].deployment.escrow, "0x" + "88" * 20, 256,
            made_at=r1_made_at + 1, until=int(env["now"]()), prefix="dd",
        )
        restarted_store.close()
        restarted_store = None

        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        env["offset"][0] += 1
        assert env["now"]() < kept2.expiresAt
        restarted_store, restarted_svc, _ = _make_no_guard_alice(env, alice_cfg, alice_dir, router)
        with pytest.raises(Refused) as err:
            restarted_svc.resume()
        assert err.value.code == "still_paused"
        assert restarted_store.setting("paused") == 1

        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", real_write)
        env["offset"][0] += 1
        assert env["now"]() < kept2.expiresAt
        restarted_svc.resume()
        assert restarted_svc.paused is False and restarted_store.setting("paused") == 0
        assert restarted_svc.status()["capacity"]["inference"]["pending_releases"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        _settle_on_alice({**env, "buyer": alice_buyer}, alice_buyer, env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_idle_guard_auto_recovery_clears_own_stale_hold_before_ttl_and_respects_owner_manual_pause(
    rpc, tmp_path, monkeypatch
):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        # Part A: paused_by_guard=1 stays paused while unreadable, then auto-recovers BEFORE R0.expiresAt.
        env["open_alice"](alice_guard, alice_svc)
        offer = env["rival"].request_offer(env["alice_url"], PRICE)
        kept = env["rival"].reserve(env["alice_url"], offer)
        alice_oid = digest(offer.quote, env["alice_chain"].deployment.escrow)
        r0_made_at = _reservation_made_at(alice_store, alice_oid)
        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        _insert_ended_unpaid(
            alice_store, env["alice_chain"].deployment.escrow, "0x" + "77" * 20, 256,
            made_at=r0_made_at + 1, until=int(env["now"]()), prefix="cc",
        )
        alice_store.close()
        alice_store = None

        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        env["signal"](owner_active=False)
        restarted_guard.tick()
        env["offset"][0] += 2
        env["signal"](owner_active=False)
        restarted_guard.tick()
        st1 = restarted_svc.status()
        assert st1["paused"] is True and restarted_store.setting("paused") == 1
        assert st1["idle"]["open"] is False and st1["idle"]["releasing"] is True
        assert st1["idle"]["handoff_complete"] is False
        assert restarted_guard.reasons == ["the shared hardware is in use"]
        with pytest.raises(Refused) as err:
            restarted_svc.resume(guard=True)
        assert err.value.code == "still_paused"
        assert restarted_store.setting("paused") == 1
        _refused(lambda: env["buyer"].request_offer(env["alice_url"], PRICE), "paused")

        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", real_write)
        env["offset"][0] += 2
        assert env["now"]() < kept.expiresAt
        env["signal"](owner_active=False)
        restarted_guard.tick()
        st2 = restarted_svc.status()
        assert st2["paused"] is False and st2["idle"]["open"] is True
        assert st2["idle"]["releasing"] is False
        assert st2["capacity"]["inference"]["pending_releases"] == 0
        assert st2["capacity"]["inference"]["reserved"] == 0
        assert st2["capacity"]["inference"]["free"] == 1
        assert env["pool"].state()[:2] == (0, 0)
        assert env["now"]() < kept.expiresAt
        _settle_on_alice(env, env["buyer"], env["buyer_key"])

        # Part B: owner manual pause (paused_by_guard=0) cleans stale R1 but NEVER auto-resumes.
        offer2 = env["rival"].request_offer(env["alice_url"], PRICE)
        kept2 = env["rival"].reserve(env["alice_url"], offer2)
        oid2 = digest(offer2.quote, env["alice_chain"].deployment.escrow)
        r1_made_at = _reservation_made_at(restarted_store, oid2)
        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        restarted_svc.pause()
        restarted_svc.close_for_owner(retry=True)
        assert restarted_store.setting("paused") == 1
        assert restarted_store.setting("paused_by_guard") == 0
        _insert_ended_unpaid(
            restarted_store, env["alice_chain"].deployment.escrow, "0x" + "88" * 20, 256,
            made_at=r1_made_at + 1, until=int(env["now"]()), prefix="bb",
        )
        restarted_store.close()
        restarted_store = None

        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        env["offset"][0] += 1
        assert env["now"]() < kept2.expiresAt
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        assert restarted_store.setting("paused_by_guard") == 0

        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", real_write)
        env["signal"](owner_active=False)
        restarted_guard.tick()
        env["offset"][0] += 2
        env["signal"](owner_active=False)
        restarted_guard.tick()
        st3 = restarted_svc.status()
        assert st3["paused"] is True and restarted_store.setting("paused") == 1
        assert restarted_store.setting("paused_by_guard") == 0
        assert st3["idle"]["open"] is False and st3["idle"]["releasing"] is False
        assert st3["idle"]["handoff_complete"] is True
        assert st3["capacity"]["inference"]["pending_releases"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        _refused(lambda: env["buyer"].request_offer(env["alice_url"], PRICE), "paused")
        _settle_on_bob(env, env["buyer"], env["buyer_key"])

        # Only after explicit owner resume() does the guard reopen Alice.
        restarted_svc.resume()
        assert restarted_store.setting("paused_by_guard") == 1
        env["offset"][0] += 2
        env["signal"](owner_active=False)
        restarted_guard.tick()
        assert restarted_svc.open_by_guard is True
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_resume_recovery_preserves_other_node_prolonged_paid_and_refund_boundary(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        # 1. Bob's active reservation is untouched when Alice reconciles after unreadable pool.
        alice_svc.close_for_owner()
        now_int = int(env["now"]())
        _insert_ended_unpaid(
            alice_store, env["alice_chain"].deployment.escrow, "0x" + "77" * 20, 256,
            made_at=now_int - 1, until=now_int - 1, prefix="aa",
        )
        alice_store.close()
        alice_store = None

        bob_offer = env["rival"].request_offer(env["bob_url"], PRICE)
        env["rival"].reserve(env["bob_url"], bob_offer)
        assert env["pool"].state()[:2] == (0, 1)

        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        env["offset"][0] += 1
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        with pytest.raises(Refused) as err:
            restarted_svc.resume(guard=True)
        assert err.value.code == "still_paused"
        assert restarted_store.setting("paused") == 1

        monkeypatch.setattr(Pool, "_read", real_read)
        env["signal"](owner_active=False)
        restarted_guard.tick()
        env["offset"][0] += 2
        env["signal"](owner_active=False)
        restarted_guard.tick()
        assert restarted_svc.status()["capacity"]["inference"]["pending_releases"] == 0
        assert restarted_svc.paused is True
        assert restarted_guard.reasons == ["the shared hardware is in use"]
        assert env["pool"].state()[:2] == (0, 1)
        _settle_on_bob(env, env["rival"], env["rival_key"], reservation_offer=bob_offer)
        assert env["pool"].state()[:2] == (0, 0)

        # Immediately after Bob settles (no 300s wait), Alice opens and settles cleanly.
        env["signal"](owner_active=False)
        restarted_guard.tick()
        assert restarted_svc.open_by_guard is True
        _settle_on_alice(env, env["buyer"], env["buyer_key"])

        # 2. Prolonged reservation for Alice's old order_id and a running task are untouched by reconcile.
        offer = env["rival"].request_offer(env["alice_url"], PRICE)
        kept = env["rival"].reserve(env["alice_url"], offer)
        alice_oid = digest(offer.quote, env["alice_chain"].deployment.escrow)
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        restarted_guard.tick()
        assert env["pool"].state()[:2] == (0, 0)
        newer_until = kept.expiresAt + 60
        with env["pool"]._look() as (_, holds, runs):
            env["pool"]._write({**holds, alice_oid: newer_until}, runs)
        restarted_svc.sweep()
        assert env["pool"].state()[:2] == (0, 1)
        assert env["pool"].cancel(alice_oid, expected_until=newer_until) is True
        assert env["pool"].state()[:2] == (0, 0)

        ticket = env["bob_svc"]._slots.acquire()
        assert ticket is not None
        try:
            restarted_svc.sweep()
            assert env["pool"].state()[:2] == (1, 0)
        finally:
            env["bob_svc"]._slots.release(ticket)
        assert env["pool"].state()[:2] == (0, 0)

        # 3. Refund boundary preserved: quote paid on-chain during pause is refunded by resume().
        env["open_alice"](restarted_guard, restarted_svc)
        paid_offer = env["rival"].request_offer(env["alice_url"], PRICE)
        paid_oid = digest(paid_offer.quote, env["alice_chain"].deployment.escrow)
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        restarted_guard.tick()
        assert restarted_svc.paused is True

        rival_bal_before = env["rival"].chain.balance(env["rival_key"].address)
        alice_bal_before = env["buyer_chain"].balance(env["alice_chain"].account.address)
        env["rival"].chain.approve(paid_offer.quote.amount)
        env["rival"].chain.fund_offer(paid_offer)
        assert env["buyer_chain"].order(paid_oid).state == "Funded"

        env["offset"][0] += 2
        env["open_alice"](restarted_guard, restarted_svc)
        assert env["buyer_chain"].order(paid_oid).state == "Refunded"
        assert env["rival"].chain.balance(env["rival_key"].address) == rival_bal_before
        assert env["buyer_chain"].balance(env["alice_chain"].account.address) == alice_bal_before
        _settle_on_alice(env, env["buyer"], env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()
