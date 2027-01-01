"""UTC-midnight crossing combined with restart recovery, unreleased shared-pool holds, and owner manual pause."""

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

from peercompute import idle
from peercompute.nodes import Pool
from peercompute.protocol import digest, fee_on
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


def _wait_barrier(event: threading.Event, worker: _Worker, message: str, timeout: float = 5.0) -> None:
    if not event.wait(timeout):
        if worker.error is not None:
            raise worker.error
        raise TimeoutError(message)


def _sync_chain_clock(env) -> None:
    target_ts = int(env["now"]())
    latest = env["buyer_chain"].w3.eth.get_block("latest")["timestamp"]
    if target_ts > latest:
        env["buyer_chain"].w3.provider.make_request("evm_setNextBlockTimestamp", [target_ts])
        env["buyer_chain"].w3.provider.make_request("evm_mine", [])


def _align_before_midnight(env, seconds_before: int = 10) -> tuple[int, int]:
    """Jump controlled wall clock and Anvil block clock to `seconds_before` UTC midnight."""
    current = env["now"]()
    latest = env["buyer_chain"].w3.eth.get_block("latest")["timestamp"]
    anchor = max(current, latest)
    day = int(anchor) // idle.DAY
    target = (day + 1) * idle.DAY - seconds_before
    if target <= anchor + 5:
        day += 1
        target = (day + 1) * idle.DAY - seconds_before
    env["offset"][0] += target - current
    _sync_chain_clock(env)
    midnight = (day + 1) * idle.DAY
    assert int(env["now"]()) // idle.DAY == day
    return day, midnight


def _advance(env, seconds: float) -> None:
    env["offset"][0] += seconds
    _sync_chain_clock(env)


def _assert_public_closed(svc) -> None:
    resp = TestClient(public_app(svc), base_url="http://127.0.0.1").get("/v0/info")
    assert resp.status_code == 200
    body = resp.json()
    assert body["accepting"] is False
    assert body["can_start"] is False
    assert "capacity" not in body and "pending_releases" not in resp.text


def _assert_unpaid_refused_paused(env) -> None:
    chain = env["buyer_chain"]
    tx0 = chain.w3.eth.get_transaction_count(env["buyer_key"].address)
    bal0 = chain.balance(env["buyer_key"].address)
    _refused(lambda: env["buyer"].request_offer(env["alice_url"], PRICE), "paused")
    assert chain.w3.eth.get_transaction_count(env["buyer_key"].address) == tx0
    assert chain.balance(env["buyer_key"].address) == bal0


def _assert_manually_paused(store, svc) -> None:
    assert svc.paused is True
    assert svc.open_by_guard is False
    assert store.setting("paused") == 1
    assert store.setting("paused_by_guard") == 0


def _alice_tx_count(env) -> int:
    return env["alice_chain"].w3.eth.get_transaction_count(env["alice_chain"].account.address)


def test_utc_midnight_restart_with_unreleased_hold_and_manual_pause_blocks_reopen_and_no_double_release(
    rpc, tmp_path, monkeypatch
):
    env = _build_env(rpc, tmp_path, monkeypatch)
    day, midnight = _align_before_midnight(env, seconds_before=10)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        # 1. Alice opens and publishes listing before UTC midnight.
        env["open_alice"](alice_guard, alice_svc)
        assert int(env["now"]()) // idle.DAY == day
        assert alice_store.setting("idle_day") == day
        assert alice_store.setting("idle_changes") == 1
        assert (alice_store.setting("idle_listed_until") or 0) > int(env["now"]())
        tx_after_open = _alice_tx_count(env)

        # 2. Rival reserves R0 spanning UTC midnight; Pool._write fails; owner manually pauses.
        offer = env["rival"].request_offer(env["alice_url"], PRICE)
        kept = env["rival"].reserve(env["alice_url"], offer)
        assert kept.expiresAt > midnight
        alice_oid = digest(offer.quote, env["alice_chain"].deployment.escrow)
        r0_made_at = _reservation_made_at(alice_store, alice_oid)
        assert env["pool"].state()[:2] == (0, 1)

        real_write = _fail_pool_method(monkeypatch, "_write", env["pool_dir"])
        _advance(env, 1)
        assert int(env["now"]()) // idle.DAY == day
        alice_svc.pause()
        alice_svc.close_for_owner(retry=True)
        _assert_manually_paused(alice_store, alice_svc)
        assert alice_svc.status()["idle"]["handoff_complete"] is False
        assert env["pool"].state()[:2] == (0, 1)

        _insert_ended_unpaid(
            alice_store,
            env["alice_chain"].deployment.escrow,
            "0x" + "77" * 20,
            256,
            made_at=r0_made_at + 1,
            until=int(env["now"]()),
            prefix="ee",
        )
        alice_store.close()
        alice_store = None

        # 3. Cross UTC midnight into day + 1 (still before R0.expiresAt) and restart with unreadable pool.
        _advance(env, 11)
        assert int(env["now"]()) // idle.DAY == day + 1
        assert env["now"]() < kept.expiresAt
        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])

        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        st = restarted_svc.status()
        _assert_manually_paused(restarted_store, restarted_svc)
        assert st["idle"]["releasing"] is True
        assert st["idle"]["handoff_complete"] is False
        assert st["capacity"]["inference"]["pending_releases"] == 1
        assert st["capacity"]["inference"]["reserved"] == 1
        _assert_public_closed(restarted_svc)
        _assert_public_info_clean(restarted_svc)
        _assert_unpaid_refused_paused(env)

        # 4. Restore pool I/O and instrument Pool._write to count removals of R0 from holds.
        r0_removals = 0

        def counting_write(self, holds, runs):
            nonlocal r0_removals
            if self.folder == env["pool_dir"]:
                try:
                    prev_holds, _ = real_read(self)
                except FileNotFoundError:
                    prev_holds = {}
                if alice_oid in prev_holds and alice_oid not in holds:
                    r0_removals += 1
            return real_write(self, holds, runs)

        monkeypatch.setattr(Pool, "_read", real_read)
        monkeypatch.setattr(Pool, "_write", counting_write)

        # Run multiple calm ticks + sweep + another restart across day + 1 (within withdraw_after).
        for _ in range(3):
            env["signal"](owner_active=False)
            restarted_guard.tick()
            restarted_svc.sweep()
            _advance(env, 2)

        assert r0_removals == 1
        done = restarted_svc.status()
        _assert_manually_paused(restarted_store, restarted_svc)
        assert done["idle"]["releasing"] is False
        assert done["idle"]["handoff_complete"] is True
        assert done["capacity"]["inference"]["pending_releases"] == 0
        assert done["capacity"]["inference"]["reserved"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        _assert_unpaid_refused_paused(env)

        restarted_store.close()
        restarted_store = None
        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        for _ in range(2):
            env["signal"](owner_active=False)
            restarted_guard.tick()
            restarted_svc.sweep()
            _advance(env, 2)

        assert r0_removals == 1
        after = restarted_svc.status()
        _assert_manually_paused(restarted_store, restarted_svc)
        assert after["idle"]["releasing"] is False
        assert after["idle"]["handoff_complete"] is True
        assert after["capacity"]["inference"]["pending_releases"] == 0
        assert after["capacity"]["inference"]["reserved"] == 0
        assert env["pool"].state()[:2] == (0, 0)
        assert int(env["now"]()) // idle.DAY == day + 1
        assert restarted_store.setting("idle_day") == day
        assert restarted_store.setting("idle_changes") == 1
        assert _alice_tx_count(env) == tx_after_open
        _assert_public_closed(restarted_svc)
        _assert_unpaid_refused_paused(env)

        # 5. Bob settles cleanly with exact 1% fee conservation while Alice stays manually paused.
        _settle_on_bob(env, env["buyer"], env["buyer_key"])
        _assert_manually_paused(restarted_store, restarted_svc)
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()


def test_utc_midnight_manual_pause_preserves_running_paid_and_other_node_rights(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch)
    day, _ = _align_before_midnight(env, seconds_before=10)
    alice_store, alice_svc, alice_guard = env["start_alice"]()
    restarted_store = None
    try:
        # (a) Running order started before UTC midnight finishes and settles after manual pause across midnight.
        env["open_alice"](alice_guard, alice_svc)
        assert int(env["now"]()) // idle.DAY == day

        entered, release = threading.Event(), threading.Event()
        real_generate = alice_svc.backend.generate
        calls = []

        def gated_generate(*args):
            calls.append(1)
            entered.set()
            if not release.wait(5):
                raise TimeoutError("timed out waiting to release backend barrier")
            return real_generate(*args)

        monkeypatch.setattr(alice_svc.backend, "generate", gated_generate)

        chain, parties = env["buyer_chain"], env["parties"]
        before = tuple(chain.balance(addr) for addr in parties)
        purchase = env["buyer"].fund(
            env["alice_url"], env["buyer"].request_offer(env["alice_url"], PRICE), "hello", 16, reserve=True
        )
        results = []
        worker = _Worker(lambda: results.append(env["buyer"].collect(purchase, wait=5)))
        worker.start()
        try:
            _wait_barrier(entered, worker, "running order never entered backend.generate")
            _advance(env, 12)
            assert int(env["now"]()) // idle.DAY == day + 1
            alice_svc.pause()
            alice_svc.close_for_owner(retry=True)
            _assert_manually_paused(alice_store, alice_svc)
            _assert_unpaid_refused_paused(env)
        finally:
            release.set()
            worker.join(timeout=5)
            monkeypatch.setattr(alice_svc.backend, "generate", real_generate)
        worker.raise_if_failed()

        assert len(results) == 1 and results[0].ok
        assert calls == [1]
        env["buyer"].close("confirm", purchase.order_id)
        assert chain.order(purchase.order_id).state == "Settled"
        assert len(chain.escrow.events.Funded.get_logs(
            argument_filters={"orderId": purchase.order_id}, from_block=0
        )) == 1
        after = tuple(chain.balance(addr) for addr in parties)
        deltas = tuple(now - old for old, now in zip(before, after, strict=True))
        fee = fee_on(PRICE, chain.fee_bps)
        assert fee == PRICE // 100 == 2500
        assert deltas[0] == -PRICE and deltas[2] == PRICE - fee and deltas[4] == fee
        assert deltas[1] == 0 and deltas[5] == 0 and sum(deltas) == 0

        env["signal"](owner_active=False)
        alice_guard.tick()
        _advance(env, 2)
        env["signal"](owner_active=False)
        alice_guard.tick()
        _assert_manually_paused(alice_store, alice_svc)

        # (b) Paid-but-not-started order during manual pause before midnight is refunded once after midnight.
        day2, _ = _align_before_midnight(env, seconds_before=10)
        alice_svc.resume()
        assert alice_store.setting("paused_by_guard") == 1
        env["open_alice"](alice_guard, alice_svc)
        assert int(env["now"]()) // idle.DAY == day2

        paid_offer = env["rival"].request_offer(env["alice_url"], PRICE)
        paid_oid = digest(paid_offer.quote, env["alice_chain"].deployment.escrow)
        alice_svc.pause()
        alice_svc.close_for_owner(retry=True)
        _assert_manually_paused(alice_store, alice_svc)

        rival_bal_before = env["rival"].chain.balance(env["rival_key"].address)
        alice_bal_before = chain.balance(env["alice_chain"].account.address)
        env["rival"].chain.approve(paid_offer.quote.amount)
        env["rival"].chain.fund_offer(paid_offer)
        assert chain.order(paid_oid).state == "Funded"

        alice_store.close()
        alice_store = None
        _advance(env, 12)
        assert int(env["now"]()) // idle.DAY == day2 + 1

        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        _assert_manually_paused(restarted_store, restarted_svc)
        restarted_svc.sweep()

        assert chain.order(paid_oid).state == "Refunded"
        closed_logs = env["alice_chain"].escrow.events.Closed.get_logs(
            argument_filters={"orderId": paid_oid}, from_block=0
        )
        assert len(closed_logs) == 1
        assert closed_logs[0]["args"]["state"] == 4
        assert closed_logs[0]["args"]["toBuyer"] == PRICE
        assert closed_logs[0]["args"]["toSeller"] == 0
        assert env["rival"].chain.balance(env["rival_key"].address) == rival_bal_before
        assert chain.balance(env["alice_chain"].account.address) == alice_bal_before

        # Repeated sweep, calm ticks, and restart never refund twice or reopen Alice.
        restarted_svc.sweep()
        env["signal"](owner_active=False)
        restarted_guard.tick()
        _advance(env, 2)
        restarted_store.close()
        restarted_store = None

        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        restarted_svc.sweep()
        _assert_manually_paused(restarted_store, restarted_svc)
        assert len(env["alice_chain"].escrow.events.Closed.get_logs(
            argument_filters={"orderId": paid_oid}, from_block=0
        )) == 1
        assert env["rival"].chain.balance(env["rival_key"].address) == rival_bal_before
        assert chain.balance(env["alice_chain"].account.address) == alice_bal_before

        # (c) Bob's reservation spanning midnight survives Alice's unreadable-pool restart and manual pause.
        day3, midnight3 = _align_before_midnight(env, seconds_before=4)
        now_int = int(env["now"]())
        _insert_ended_unpaid(
            restarted_store,
            env["alice_chain"].deployment.escrow,
            "0x" + "99" * 20,
            256,
            made_at=now_int - 1,
            until=now_int - 1,
            prefix="aa",
        )
        restarted_store.close()
        restarted_store = None

        bob_offer = env["buyer"].request_offer(env["bob_url"], PRICE)
        bob_kept = env["buyer"].reserve(env["bob_url"], bob_offer)
        assert bob_kept.expiresAt > midnight3
        assert env["pool"].state()[:2] == (0, 1)

        real_read = _fail_pool_method(monkeypatch, "_read", env["pool_dir"])
        _advance(env, 6)
        assert int(env["now"]()) // idle.DAY == day3 + 1
        assert env["now"]() < bob_kept.expiresAt

        restarted_store, restarted_svc, restarted_guard = env["start_alice"]()
        st = restarted_svc.status()
        _assert_manually_paused(restarted_store, restarted_svc)
        assert st["idle"]["releasing"] is True
        assert st["idle"]["handoff_complete"] is False

        monkeypatch.setattr(Pool, "_read", real_read)
        restarted_svc.pause()
        restarted_svc.close_for_owner(retry=True)
        env["signal"](owner_active=False)
        restarted_guard.tick()
        _advance(env, 2)
        env["signal"](owner_active=False)
        restarted_guard.tick()

        reconciled = restarted_svc.status()
        _assert_manually_paused(restarted_store, restarted_svc)
        assert reconciled["idle"]["releasing"] is False
        assert reconciled["idle"]["handoff_complete"] is True
        assert reconciled["capacity"]["inference"]["reserved"] == 0
        assert reconciled["capacity"]["inference"]["pending_releases"] == 0
        assert reconciled["load"]["pool"]["reserved"] == 1
        assert env["pool"].state()[:2] == (0, 1)

        _settle_on_bob(env, env["buyer"], env["buyer_key"], reservation_offer=bob_offer)
        assert env["pool"].state()[:2] == (0, 0)

        env["signal"](owner_active=False)
        restarted_guard.tick()
        _advance(env, 2)
        env["signal"](owner_active=False)
        restarted_guard.tick()
        _assert_manually_paused(restarted_store, restarted_svc)
        _assert_unpaid_refused_paused(env)
    finally:
        if alice_store is not None:
            alice_store.close()
        if restarted_store is not None:
            restarted_store.close()
        env["bob_store"].close()
