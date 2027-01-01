"""Concurrent verification of owner manual pause during post-restart pool recovery on #68."""

import threading

from conftest import PRICE
from fastapi.testclient import TestClient
from test_idle_restart_handoff import (
    _assert_public_info_clean,
    _build_env,
    _fail_pool_method,
    _insert_ended_unpaid,
    _refused,
    _reservation_made_at,
    _settle_on_bob,
)

from peercompute.nodes import Pool
from peercompute.protocol import digest
from peercompute.provider import public_app


class _Worker:
    """Run a target in a daemon thread and propagate any unhandled error or hang to the caller."""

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

    def join(self, timeout: float = 5.0) -> None:
        if self._thread.ident is not None:
            self._thread.join(timeout=timeout)

    def raise_if_failed(self) -> None:
        if self._thread.is_alive():
            raise TimeoutError("worker thread did not exit within timeout")
        if self.error is not None:
            raise self.error


def _wait_event(event: threading.Event, message: str, timeout: float = 5.0) -> None:
    if not event.wait(timeout):
        raise TimeoutError(message)


def _wait_barrier(event: threading.Event, worker: _Worker, message: str, timeout: float = 5.0) -> None:
    if not event.wait(timeout):
        if worker.error is not None:
            raise worker.error
        raise TimeoutError(message)


def _assert_unpaid_refused_paused(env) -> None:
    chain = env["buyer_chain"]
    tx0 = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    bal0 = chain.balance(env["buyer_key"].address)
    _refused(lambda: env["buyer"].request_offer(env["alice_url"], PRICE), "paused")
    assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) == tx0
    assert chain.balance(env["buyer_key"].address) == bal0


def _assert_public_closed(svc) -> None:
    resp = TestClient(public_app(svc), base_url="http://127.0.0.1").get("/v0/info")
    assert resp.status_code == 200
    body = resp.json()
    assert body["accepting"] is False
    assert body["can_start"] is False
    assert "capacity" not in body and "pending_releases" not in resp.text


def _assert_stays_paused_across_restart(env, start_alice) -> tuple:
    store, svc, guard = start_alice()
    assert svc.paused is True
    assert store.setting("paused") == 1
    assert store.setting("paused_by_guard") == 0
    env["signal"](owner_active=False)
    guard.tick()
    env["offset"][0] += 2
    env["signal"](owner_active=False)
    guard.tick()
    assert svc.paused is True
    assert svc.open_by_guard is False
    assert store.setting("paused") == 1
    assert store.setting("paused_by_guard") == 0
    _assert_public_closed(svc)
    _assert_unpaid_refused_paused(env)
    return store, svc, guard


def test_owner_manual_pause_during_post_restart_pool_reconcile_never_reopens(rpc, tmp_path, monkeypatch):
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
        _insert_ended_unpaid(
            alice_store, env["alice_chain"].deployment.escrow, "0x" + "77" * 20, 256,
            made_at=r0_made_at + 1, until=int(env["now"]()), prefix="ee",
        )
        alice_store.close()
        alice_store = None

        # Restart with unreadable pool, prime settle window, then restore pool read/write before TTL.
        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        env["offset"][0] += 1
        assert env["now"]() < kept.expiresAt
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        env["signal"](owner_active=False)
        restarted_guard.tick()
        env["offset"][0] += 2
        env["signal"](owner_active=False)
        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", real_write)
        assert env["now"]() < kept.expiresAt

        # Barrier A: owner calls pause() while guard.tick() is inside Pool.cancel during reconcile.
        in_cancel, release_cancel = threading.Event(), threading.Event()
        real_cancel = Pool.cancel
        hit_cancel = []

        def gated_cancel(self, *args, **kwargs):
            if self.folder == env["pool_dir"] and not hit_cancel:
                hit_cancel.append(True)
                in_cancel.set()
                _wait_event(release_cancel, "timed out waiting to release cancel barrier")
            return real_cancel(self, *args, **kwargs)

        monkeypatch.setattr(Pool, "cancel", gated_cancel)
        worker = _Worker(restarted_guard.tick)
        worker.start()
        try:
            _wait_barrier(in_cancel, worker, "guard tick never reached Pool.cancel")
            restarted_svc.pause()
            assert restarted_store.setting("paused") == 1
            assert restarted_store.setting("paused_by_guard") == 0
        finally:
            release_cancel.set()
            worker.join(timeout=5)
            monkeypatch.setattr(Pool, "cancel", real_cancel)
        worker.raise_if_failed()
        assert hit_cancel == [True]

        st = restarted_svc.status()
        assert st["paused"] is True and st["idle"]["open"] is False
        assert st["idle"]["releasing"] is False and st["idle"]["handoff_complete"] is True
        assert st["capacity"]["inference"]["pending_releases"] == 0
        assert st["capacity"]["inference"]["reserved"] == 0
        assert restarted_store.setting("paused") == 1
        assert restarted_store.setting("paused_by_guard") == 0
        assert env["pool"].state()[:2] == (0, 0)
        _assert_public_closed(restarted_svc)
        _assert_public_info_clean(restarted_svc)
        _assert_unpaid_refused_paused(env)
        _settle_on_bob(env, env["buyer"], env["buyer_key"])

        # Across restart, manual pause must persist and block automatic reopening.
        restarted_store.close()
        restarted_store = None
        restarted_store, restarted_svc, restarted_guard = _assert_stays_paused_across_restart(env, env["start_alice"])

        # Barrier C: owner calls pause() between pool_free() and open_for_guard() inside guard.tick().
        # `_assert_stays_paused_across_restart` already primed `_good_since` past `settle_seconds`.
        restarted_svc.resume()
        assert restarted_store.setting("paused_by_guard") == 1
        env["signal"](owner_active=False)

        in_pool_free, release_pool_free = threading.Event(), threading.Event()
        real_pool_free = restarted_svc.pool_free
        hit_free = []

        def gated_pool_free():
            result = real_pool_free()
            if not hit_free:
                hit_free.append(True)
                if result is not True:
                    raise AssertionError(f"expected pool_free() to return True before Barrier C, got {result!r}")
                in_pool_free.set()
                _wait_event(release_pool_free, "timed out waiting to release pool_free barrier")
            return result

        monkeypatch.setattr(restarted_svc, "pool_free", gated_pool_free)
        worker2 = _Worker(restarted_guard.tick)
        worker2.start()
        try:
            _wait_barrier(in_pool_free, worker2, "guard tick never reached pool_free")
            restarted_svc.pause()
            assert restarted_store.setting("paused") == 1
            assert restarted_store.setting("paused_by_guard") == 0
        finally:
            release_pool_free.set()
            worker2.join(timeout=5)
            monkeypatch.setattr(restarted_svc, "pool_free", real_pool_free)
        worker2.raise_if_failed()
        assert hit_free == [True]

        assert restarted_svc.paused is True
        assert restarted_svc.open_by_guard is False
        assert restarted_store.setting("paused") == 1
        assert restarted_store.setting("paused_by_guard") == 0
        _assert_public_closed(restarted_svc)
        _assert_unpaid_refused_paused(env)

        restarted_store.close()
        restarted_store = None
        restarted_store, restarted_svc, _ = _assert_stays_paused_across_restart(env, env["start_alice"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_owner_manual_pause_during_resume_chain_check_refunds_once_and_never_reopens(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        env["open_alice"](alice_guard, alice_svc)
        paid_offer = env["rival"].request_offer(env["alice_url"], PRICE)
        paid_oid = digest(paid_offer.quote, env["alice_chain"].deployment.escrow)
        r0_offer = env["buyer"].request_offer(env["alice_url"], PRICE)
        kept = env["buyer"].reserve(env["alice_url"], r0_offer)
        r0_oid = digest(r0_offer.quote, env["alice_chain"].deployment.escrow)
        r0_made_at = _reservation_made_at(alice_store, r0_oid)

        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        env["offset"][0] += 1
        env["signal"](owner_active=True)
        alice_guard.tick()
        _insert_ended_unpaid(
            alice_store, env["alice_chain"].deployment.escrow, "0x" + "88" * 20, 256,
            made_at=r0_made_at + 1, until=int(env["now"]()), prefix="dd",
        )

        # Buyer (rival) pays paid_offer while Alice is paused.
        rival_bal_before = env["rival"].chain.balance(env["rival_key"].address)
        alice_bal_before = env["buyer_chain"].balance(env["alice_chain"].account.address)
        env["rival"].chain.approve(paid_offer.quote.amount)
        env["rival"].chain.fund_offer(paid_offer)
        assert env["buyer_chain"].order(paid_oid).state == "Funded"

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
        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", real_write)
        assert env["now"]() < kept.expiresAt

        # Barrier B: hold guard.tick() inside resume()'s chain check while owner concurrently invokes pause().
        listed_before = restarted_store.setting("idle_listed_until")
        changes_before = restarted_store.setting("idle_changes") or 0
        in_chain_check, release_chain = threading.Event(), threading.Event()
        pause_started, pause_done = threading.Event(), threading.Event()
        real_paid_until = env["alice_chain"].paid_until
        hit_chain = []

        def gated_paid_until(block):
            if not hit_chain:
                hit_chain.append(True)
                in_chain_check.set()
                _wait_event(release_chain, "timed out waiting to release chain barrier")
            return real_paid_until(block)

        monkeypatch.setattr(env["alice_chain"], "paid_until", gated_paid_until)

        def run_owner_pause():
            pause_started.set()
            restarted_svc.pause()
            pause_done.set()

        tick_worker = _Worker(restarted_guard.tick)
        pause_worker = _Worker(run_owner_pause)
        tick_worker.start()
        try:
            _wait_barrier(in_chain_check, tick_worker, "resume never reached chain.paid_until")
            pause_worker.start()
            # `pause_started` only marks that pause_worker is about to call pause(); it does not
            # strictly prove pause() has already blocked on `_pausing` before release_chain.set().
            # `not pause_done.is_set()` only checks pause() did not return early while held.
            _wait_barrier(pause_started, pause_worker, "pause worker never started")
            if pause_done.is_set():
                raise AssertionError("pause() returned before the chain barrier was released")
        finally:
            release_chain.set()
            tick_worker.join(timeout=5)
            pause_worker.join(timeout=5)
            monkeypatch.setattr(env["alice_chain"], "paid_until", real_paid_until)
        tick_worker.raise_if_failed()
        pause_worker.raise_if_failed()
        assert hit_chain == [True]
        assert pause_done.is_set()

        assert restarted_svc.paused is True
        assert restarted_svc.open_by_guard is False
        assert restarted_store.setting("paused") == 1
        assert restarted_store.setting("paused_by_guard") == 0
        assert restarted_store.setting("idle_listed_until") == listed_before
        assert (restarted_store.setting("idle_changes") or 0) == changes_before
        assert env["pool"].state()[:2] == (0, 0)
        assert env["buyer_chain"].order(paid_oid).state == "Refunded"
        closed_logs = env["alice_chain"].escrow.events.Closed.get_logs(
            argument_filters={"orderId": paid_oid}, from_block=0
        )
        assert len(closed_logs) == 1
        assert closed_logs[0]["args"]["state"] == 4  # Refunded
        assert closed_logs[0]["args"]["toBuyer"] == paid_offer.quote.amount
        assert closed_logs[0]["args"]["toSeller"] == 0
        assert env["rival"].chain.balance(env["rival_key"].address) == rival_bal_before
        assert env["buyer_chain"].balance(env["alice_chain"].account.address) == alice_bal_before
        _assert_public_closed(restarted_svc)

        # Sweep and subsequent calm ticks must neither reopen nor refund twice.
        restarted_svc.sweep()
        env["signal"](owner_active=False)
        restarted_guard.tick()
        env["offset"][0] += 2
        env["signal"](owner_active=False)
        restarted_guard.tick()
        assert restarted_svc.paused is True
        assert restarted_store.setting("paused_by_guard") == 0
        assert len(env["alice_chain"].escrow.events.Closed.get_logs(
            argument_filters={"orderId": paid_oid}, from_block=0
        )) == 1
        _assert_unpaid_refused_paused(env)

        # Across restart, manual pause holds and Bob settles cleanly with zero oversell.
        restarted_store.close()
        restarted_store = None
        restarted_store, restarted_svc, _ = _assert_stays_paused_across_restart(env, env["start_alice"])
        _settle_on_bob(env, env["buyer"], env["buyer_key"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_owner_manual_pause_during_reconcile_preserves_other_node_reservation(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        alice_svc.close_for_owner()
        now_int = int(env["now"]())
        _insert_ended_unpaid(
            alice_store, env["alice_chain"].deployment.escrow, "0x" + "99" * 20, 256,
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
        env["signal"](owner_active=False)
        restarted_guard.tick()
        env["offset"][0] += 2
        env["signal"](owner_active=False)
        monkeypatch.setattr(Pool, "_read", real_read)

        # Barrier D: owner calls pause() while Alice is reading Pool.active_holds during reconcile.
        in_active_holds, release_active_holds = threading.Event(), threading.Event()
        real_active_holds = Pool.active_holds
        hit_holds = []

        def gated_active_holds(self, *args, **kwargs):
            if self.folder == env["pool_dir"] and not hit_holds:
                hit_holds.append(True)
                in_active_holds.set()
                _wait_event(release_active_holds, "timed out waiting to release active_holds barrier")
            return real_active_holds(self, *args, **kwargs)

        monkeypatch.setattr(Pool, "active_holds", gated_active_holds)
        worker = _Worker(restarted_guard.tick)
        worker.start()
        try:
            _wait_barrier(in_active_holds, worker, "guard tick never reached Pool.active_holds")
            restarted_svc.pause()
            assert restarted_store.setting("paused") == 1
            assert restarted_store.setting("paused_by_guard") == 0
        finally:
            release_active_holds.set()
            worker.join(timeout=5)
            monkeypatch.setattr(Pool, "active_holds", real_active_holds)
        worker.raise_if_failed()
        assert hit_holds == [True]

        st = restarted_svc.status()
        assert st["paused"] is True and st["idle"]["open"] is False
        assert st["idle"]["releasing"] is False and st["idle"]["handoff_complete"] is True
        assert st["capacity"]["inference"]["pending_releases"] == 0
        assert st["capacity"]["inference"]["reserved"] == 0
        assert restarted_store.setting("paused_by_guard") == 0
        _assert_public_closed(restarted_svc)

        # Bob's active reservation must remain completely intact and settle once with 1% fee.
        assert env["pool"].state()[:2] == (0, 1)
        _settle_on_bob(env, env["rival"], env["rival_key"], reservation_offer=bob_offer)
        assert env["pool"].state()[:2] == (0, 0)

        # Even once the shared pool is empty, Alice must remain paused across ticks and restarts.
        env["signal"](owner_active=False)
        restarted_guard.tick()
        env["offset"][0] += 2
        env["signal"](owner_active=False)
        restarted_guard.tick()
        assert restarted_svc.paused is True and restarted_svc.open_by_guard is False
        _assert_unpaid_refused_paused(env)

        restarted_store.close()
        restarted_store = None
        restarted_store, restarted_svc, _ = _assert_stays_paused_across_restart(env, env["start_alice"])
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()
