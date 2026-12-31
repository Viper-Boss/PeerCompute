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
from peercompute.provider import ProviderService, public_app
from peercompute.store import FORMAT, Store


def _refused(action, code: str) -> None:
    with pytest.raises(ProviderRefused) as caught:
        action()
    assert caught.value.code == code


def _build_env(rpc, tmp_path, monkeypatch):
    real_time = time.time
    offset = [0.0]

    def now() -> float:
        return real_time() + offset[0]

    monkeypatch.setattr(time, "time", now)
    monkeypatch.setattr(load_report, "time", now)

    deployment, router = devchain.deploy(rpc), Router()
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
