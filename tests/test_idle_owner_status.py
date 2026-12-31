"""Seller local idle status distinctions, coexistence, UTC rollover, compatibility, and public privacy."""

import json
import time

from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from test_idle import CALM, RULES
from test_market import Router
from test_nodes import CARD

from peercompute import devchain, idle, load_report, nodes
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerService
from peercompute.card import CardPool
from peercompute.chain import Chain, ChainError
from peercompute.config import CardConfig, ProviderConfig
from peercompute.load_report import LoadReport
from peercompute.local import load_or_create_key
from peercompute.nodes import Pool
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

PRIVATE_HOURS = ["03:17-03:19"]
FORBIDDEN_PUBLIC_TERMS = (
    "03:17-03:19",
    "03:17",
    "03:19",
    "status_reasons",
    "listing_changes_limit",
    "listing_budget_exhausted",
    "listing_changes_today",
    "releasing",
    "handoff_complete",
    "pending_releases",
    "manual_pause",
    "chain_unreachable",
    "owner_unreachable",
    "shared_hardware_in_use",
    "shared_pool_unavailable",
    "outside_hours",
    "paused_by_owner",
    "last_guard_error",
    "max_changes_per_day",
    "pool_folder",
)
LEGACY_KEYS = {
    "open": bool,
    "reasons": list,
    "simulated_signals": bool,
    "releasing": bool,
    "handoff_complete": bool,
    "listed_until": (int, type(None)),
    "listing_changes_today": int,
}


def _build_env(rpc, tmp_path, monkeypatch, *, pool_concurrency=1, hours=None, max_changes_per_day=2):
    real_time = time.time
    offset = [0.0]
    base = [real_time()]
    minute_of_day = [0]

    def now() -> float:
        return base[0] + offset[0]

    monkeypatch.setattr(time, "time", now)
    monkeypatch.setattr(load_report, "time", now)

    deployment, router = devchain.deploy(rpc), Router()
    base[0] = real_time()
    pool_dir = (tmp_path / "shared-card-sentinel").resolve()
    buyer_key = load_or_create_key(tmp_path / "buyer")
    rival_key = load_or_create_key(tmp_path / "rival")
    alice_key = load_or_create_key(tmp_path / "alice")
    bob_key = load_or_create_key(tmp_path / "bob")
    for key, amount in ((buyer_key, START), (rival_key, START), (alice_key, 0), (bob_key, 0)):
        devchain.faucet(rpc, deployment, key.address, amount)

    sig_file = tmp_path / "signals.json"
    card_cfg = {**CARD, "pool_concurrency": pool_concurrency}
    idle_cfg = {
        **RULES,
        "settle_seconds": 1,
        "signals_file": str(sig_file),
        "max_changes_per_day": max_changes_per_day,
        **({"hours": hours} if hours is not None else {}),
    }
    alice_cfg = ProviderConfig.model_validate({
        **CONFIG,
        "node": {**card_cfg, "id": "node-a", "pool_folder": str(pool_dir)},
        "idle": idle_cfg,
        "offer": {**CONFIG["offer"], "reservation_ttl": 30},
        "server": {"public_port": 9051, "requests_per_minute": 10000},
    })
    bob_cfg = ProviderConfig.model_validate({
        **CONFIG,
        "node": {**card_cfg, "id": "node-b", "pool_folder": str(pool_dir)},
        "offer": {**CONFIG["offer"], "reservation_ttl": 30},
        "server": {"public_port": 9052, "requests_per_minute": 10000},
    })

    alice_chain = Chain(rpc, deployment, alice_key).node_market()
    bob_chain = Chain(rpc, deployment, bob_key).node_market()
    buyer_chain = Chain(rpc, deployment, buyer_key).node_market()
    rival_chain = Chain(rpc, deployment, rival_key).node_market()
    nodes.register(alice_chain, alice_cfg)
    nodes.register(bob_chain, bob_cfg)

    alice_dir = tmp_path / "alice"
    alice_store = Store(alice_dir / "orders.sqlite")
    alice_svc = ProviderService(alice_cfg, alice_chain, SimulatedBackend(), alice_store)
    idle.allow(alice_dir, alice_cfg, alice_key.address)
    alice_guard = idle.IdleGuard(
        alice_svc, alice_cfg, alice_dir, clock=lambda: offset[0], minute=lambda: minute_of_day[0], wall=now
    )
    router.apps[9051] = TestClient(public_app(alice_svc), base_url="http://127.0.0.1")

    bob_store = Store(tmp_path / "bob" / "orders.sqlite")
    bob_svc = ProviderService(bob_cfg, bob_chain, SimulatedBackend(), bob_store)
    router.apps[9052] = TestClient(public_app(bob_svc), base_url="http://127.0.0.1")

    def signal(**changes):
        idle.write_signals(sig_file, at=now(), **{**CALM, **changes})

    def settle_and_tick():
        signal()
        alice_guard.tick()
        offset[0] += 2
        signal()
        alice_guard.tick()

    def set_wall(ts: float):
        offset[0] += ts - now()

    def set_budget(day: int, used: int):
        alice_store.put("idle_day", day)
        alice_store.put("idle_changes", used)

    return {
        "alice_store": alice_store,
        "alice_svc": alice_svc,
        "alice_guard": alice_guard,
        "alice_chain": alice_chain,
        "alice_cfg": alice_cfg,
        "alice_dir": alice_dir,
        "bob_store": bob_store,
        "bob_svc": bob_svc,
        "buyer": BuyerService(buyer_chain, tmp_path / "buyer", client=router),
        "rival": BuyerService(rival_chain, tmp_path / "rival", client=router),
        "buyer_key": buyer_key,
        "pool": Pool(pool_dir, pool_concurrency, clock=now),
        "pool_dir": pool_dir,
        "pool_id": alice_svc._pool_id,
        "alice_url": "http://127.0.0.1:9051",
        "bob_url": "http://127.0.0.1:9052",
        "router": router,
        "now": now,
        "offset": offset,
        "minute": minute_of_day,
        "signal": signal,
        "settle_and_tick": settle_and_tick,
        "set_wall": set_wall,
        "set_budget": set_budget,
    }


def _assert_legacy_schema(view: dict) -> None:
    for key, expected in LEGACY_KEYS.items():
        assert key in view, f"missing legacy key {key}"
        assert isinstance(view[key], expected), f"wrong type for {key}: {type(view[key])}"
    assert view["simulated_signals"] is True
    assert view["status_reasons"] == list(dict.fromkeys(view["status_reasons"]))


def _assert_public_clean(env, *, expect_quote_ok: bool) -> None:
    app = env["router"].apps[9051]
    info_resp = app.get("/v0/info")
    assert info_resp.status_code == 200
    quote_resp = app.post(f"/v0/quotes/{env['buyer_key'].address}")
    assert quote_resp.status_code == (200 if expect_quote_ok else 503)
    pool_id = env["pool_id"]
    for text in (info_resp.text, quote_resp.text):
        for term in FORBIDDEN_PUBLIC_TERMS:
            assert term not in text, f"leaked {term!r} in public response"
        assert "shared-card-sentinel" not in text
        assert str(env["pool_dir"]) not in text
        assert pool_id not in text


def _fail_pool_write(monkeypatch, pool_dir):
    real_write = Pool._write

    def boom(self, holds, runs):
        if self.folder == pool_dir:
            raise OSError("simulated pool write failure")
        return real_write(self, holds, runs)

    monkeypatch.setattr(Pool, "_write", boom)
    return real_write


def test_individual_status_reasons(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch, hours=PRIVATE_HOURS, max_changes_per_day=2)
    try:
        # 1. Outside hours alone.
        env["minute"][0] = 600  # outside 03:17-03:19
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert v["open"] is False
        assert v["reasons"] == ["outside the hours"]
        assert v["status_reasons"] == ["outside_hours"]
        assert v["listing_changes_limit"] == 2
        assert v["listing_budget_exhausted"] is False
        _assert_public_clean(env, expect_quote_ok=False)

        # 2. Daily listing-change budget exhausted while open.
        env["minute"][0] = 3 * 60 + 18  # inside 03:17-03:19
        today = int(env["now"]()) // idle.DAY
        env["set_budget"](today, 2)
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert v["open"] is True
        assert v["listing_changes_today"] == 2
        assert v["listing_changes_limit"] == 2
        assert v["listing_budget_exhausted"] is True
        assert v["status_reasons"] == ["listing_budget_exhausted"]
        _assert_public_clean(env, expect_quote_ok=True)

        # 3. Manual pause alone (budget cleared).
        env["set_budget"](today, 0)
        env["alice_svc"].pause()
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert env["alice_svc"].paused_by_owner is True
        assert env["alice_svc"].last_guard_error == "owner_paused"
        assert v["open"] is False
        assert v["reasons"] == ["paused by the owner"]
        assert v["status_reasons"] == ["manual_pause"]
        _assert_public_clean(env, expect_quote_ok=False)

        # 4. Chain unreachable alone.
        env["alice_svc"].resume()
        assert env["alice_svc"].paused_by_owner is False
        real_height = env["alice_chain"].height

        def down_height():
            raise ChainError("simulated rpc outage")

        monkeypatch.setattr(env["alice_chain"], "height", down_height)
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert env["alice_svc"].last_guard_error == "chain_unavailable"
        assert v["open"] is False
        assert v["reasons"] == ["the chain cannot be reached"]
        assert v["status_reasons"] == ["chain_unreachable"]
        monkeypatch.setattr(env["alice_chain"], "height", real_height)
        _assert_public_clean(env, expect_quote_ok=False)

        # 5. Owner unreachable alone.
        env["alice_svc"].owner_reachable = lambda: False
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert env["alice_svc"].last_guard_error == "owner_unreachable"
        assert v["open"] is False
        assert v["reasons"] == ["the admin port has ended"]
        assert v["status_reasons"] == ["owner_unreachable"]
        env["alice_svc"].owner_reachable = lambda: True
        _assert_public_clean(env, expect_quote_ok=False)
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


def test_releasing_vs_other_node_and_coexistence(rpc, tmp_path, monkeypatch):
    # Two-slot pool so own pending release and another node's active hold can coexist simultaneously.
    env = _build_env(rpc, tmp_path, monkeypatch, pool_concurrency=2, hours=PRIVATE_HOURS, max_changes_per_day=1)
    try:
        env["minute"][0] = 3 * 60 + 18
        env["settle_and_tick"]()
        assert env["alice_svc"].open_by_guard is True

        # A. Own pending release ONLY (no rival hold on shared pool).
        alice_offer = env["buyer"].request_offer(env["alice_url"], PRICE)
        env["buyer"].reserve(env["alice_url"], alice_offer)
        assert env["pool"].state()[:2] == (0, 1)

        real_write = _fail_pool_write(monkeypatch, env["pool_dir"])
        env["alice_svc"].close_for_owner(retry=True)
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert v["open"] is False
        assert v["releasing"] is True
        assert v["handoff_complete"] is False
        assert v["reasons"] == ["the shared hardware is in use"]
        assert "releasing" in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=False)

        # B. Coexistence: own pending release AND another node using shared card simultaneously.
        monkeypatch.setattr(Pool, "_write", real_write)
        bob_offer = env["rival"].request_offer(env["bob_url"], PRICE)
        bob_kept = env["rival"].reserve(env["bob_url"], bob_offer)
        assert env["pool"].state()[:2] == (0, 2)

        _fail_pool_write(monkeypatch, env["pool_dir"])
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert v["open"] is False
        assert v["releasing"] is True
        assert v["reasons"] == ["the shared hardware is in use"]
        assert "releasing" in v["status_reasons"]
        assert "shared_hardware_in_use" in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=False)

        # C. Manual pause + outside hours + budget exhausted + releasing + shared card in use all at once.
        today = int(env["now"]()) // idle.DAY
        env["set_budget"](today, 1)
        env["minute"][0] = 600
        env["alice_svc"].pause()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert {
            "manual_pause",
            "outside_hours",
            "listing_budget_exhausted",
            "releasing",
            "shared_hardware_in_use",
        }.issubset(set(v["status_reasons"]))
        assert v["listing_budget_exhausted"] is True
        _assert_public_clean(env, expect_quote_ok=False)

        # D. Clear own pending release; only rival holds shared slot.
        monkeypatch.setattr(Pool, "_write", real_write)
        env["alice_svc"].close_for_owner(retry=True)
        assert env["alice_svc"].releasing_reservations is False
        assert env["pool"].state()[:2] == (0, 1)
        env["rival"].release(env["bob_url"], bob_kept.orderId)
        assert env["pool"].state()[:2] == (0, 0)
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


def test_other_node_alone_on_shared_card(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch, pool_concurrency=1)
    try:
        bob_offer = env["rival"].request_offer(env["bob_url"], PRICE)
        bob_kept = env["rival"].reserve(env["bob_url"], bob_offer)
        assert env["pool"].state()[:2] == (0, 1)

        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert v["open"] is False
        assert v["releasing"] is False
        assert v["reasons"] == ["the shared hardware is in use"]
        assert "shared_hardware_in_use" in v["status_reasons"]
        assert "releasing" not in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=False)

        env["rival"].release(env["bob_url"], bob_kept.orderId)
        env["settle_and_tick"]()
        assert env["alice_svc"].open_by_guard is True
        assert env["alice_svc"].status()["idle"]["status_reasons"] == []
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


def test_coexisting_manual_pause_outside_hours_and_budget_exhausted_with_utc_midnight_rollover(
    rpc, tmp_path, monkeypatch
):
    env = _build_env(rpc, tmp_path, monkeypatch, hours=PRIVATE_HOURS, max_changes_per_day=2)
    try:
        day = int(env["now"]()) // idle.DAY
        at_235959 = (day + 1) * idle.DAY - 1
        env["set_wall"](at_235959)
        env["set_budget"](day, 2)
        env["minute"][0] = 600  # outside 03:17-03:19
        env["signal"]()
        env["alice_svc"].pause()

        before = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(before)
        assert before["open"] is False
        assert before["listing_changes_today"] == 2
        assert before["listing_changes_limit"] == 2
        assert before["listing_budget_exhausted"] is True
        assert {"manual_pause", "outside_hours", "listing_budget_exhausted"}.issubset(set(before["status_reasons"]))
        _assert_public_clean(env, expect_quote_ok=False)

        # Advance 1 second to 00:00:00 UTC without calling tick() or _spend().
        env["set_wall"]((day + 1) * idle.DAY)
        env["signal"]()
        after = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(after)
        assert after["listing_changes_today"] == 0
        assert after["listing_changes_limit"] == 2
        assert after["listing_budget_exhausted"] is False
        assert "listing_budget_exhausted" not in after["status_reasons"]
        assert "manual_pause" in after["status_reasons"]
        assert "outside_hours" in after["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=False)

        # Also verify open + budget exhausted clears at UTC midnight while open.
        env["alice_svc"].resume()
        env["minute"][0] = 3 * 60 + 18
        env["set_budget"](day + 1, 2)
        env["settle_and_tick"]()
        open_before = env["alice_svc"].status()["idle"]
        assert open_before["open"] is True
        assert open_before["listing_budget_exhausted"] is True
        assert open_before["status_reasons"] == ["listing_budget_exhausted"]

        env["set_wall"]((day + 2) * idle.DAY)
        env["signal"]()
        open_after = env["alice_svc"].status()["idle"]
        assert open_after["open"] is True
        assert open_after["listing_changes_today"] == 0
        assert open_after["listing_budget_exhausted"] is False
        assert open_after["status_reasons"] == []
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


def test_fake_service_double_and_obstacle_codes(tmp_path):
    class FakeStore:
        def __init__(self):
            self.data = {}

        def setting(self, key):
            return self.data.get(key)

        def put(self, key, value):
            self.data[key] = value

    class FakeService:
        """Old-style double lacking paused_by_owner, last_guard_error, and other_pool_in_use."""

        address = "0x" + "11" * 20
        chain = None
        releasing_reservations = False
        handoff_complete = True
        open_by_guard = False

        def __init__(self):
            self.store = FakeStore()
            self.pool_is_free = True

        def close_for_owner(self, *, retry=True):
            self.open_by_guard = False

        def pool_free(self):
            return self.pool_is_free

        def open_for_guard(self):
            return False

    sig_file = tmp_path / "signals.json"
    cfg = ProviderConfig.model_validate({
        **CONFIG,
        "idle": {**RULES, "settle_seconds": 1, "signals_file": str(sig_file), "max_changes_per_day": 3},
    })
    now = [1_700_000_000.0]
    clock = [0.0]
    svc = FakeService()
    guard = idle.IdleGuard(svc, cfg, tmp_path, wall=lambda: now[0], clock=lambda: clock[0], minute=lambda: 0)

    # Without consent -> not_allowed.
    idle.write_signals(sig_file, at=now[0], **CALM)
    v = guard.view()
    _assert_legacy_schema(v)
    assert v["status_reasons"] == ["not_allowed"]

    # Give consent; stale signal -> no_fresh_signal.
    idle.allow(tmp_path, cfg, svc.address)
    idle.write_signals(sig_file, at=now[0] - 100, **CALM)
    assert guard.view()["status_reasons"] == ["no_fresh_signal"]

    # All obstacle codes simultaneously and deduplicated.
    idle.write_signals(
        sig_file,
        at=now[0],
        owner_active=True,
        idle_seconds=1,
        other_jobs=2,
        vram_available_gb=1,
        power_w=999,
        temperature_c=99,
    )
    assert set(guard.view()["status_reasons"]) == {
        "owner_active",
        "not_idle_long_enough",
        "other_work",
        "low_vram",
        "high_power",
        "high_temperature",
    }

    # Steady-state waiting -> settling.
    idle.write_signals(sig_file, at=now[0], **CALM)
    guard.tick()
    assert guard.reasons == ["waiting for a steady state"]
    assert guard.view()["status_reasons"] == ["settling"]

    # Fallback message for fake double lacking paused_by_owner / last_guard_error.
    clock[0] += 2
    guard.tick()
    assert guard.reasons == ["paused by the owner, or the chain cannot be reached"]
    v = guard.view()
    _assert_legacy_schema(v)
    assert v["listing_changes_limit"] == 3
    assert v["listing_budget_exhausted"] is False

    # Fake pool without active_holds() works cleanly in LoadReport.other_pool_in_use().
    class MinimalPool:
        limit = 1

        def state(self):
            return (0, 1, None)

    report = LoadReport(1, pool=MinimalPool())
    assert report.other_pool_in_use() is True
    assert report.pool_diagnosis() == load_report.PoolDiagnosis(
        unavailable=False, other_in_use=True, pool_full=True
    )

    # Fake pool whose active_holds() explicitly returns None -> shared_pool_unavailable, not other_in_use.
    class UnavailablePool:
        limit = 1

        def active_holds(self, max_entries=None):
            return None

        def state(self):
            return (1, 0, None)

    unavail_report = LoadReport(1, pool=UnavailablePool())
    assert unavail_report.other_pool_in_use() is False
    assert unavail_report.pool_diagnosis() == load_report.PoolDiagnosis(
        unavailable=True, other_in_use=False, pool_full=True
    )


def test_shared_pool_unavailable_recovery_and_readonly_state(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch, pool_concurrency=1)
    try:
        state_path = env["pool_dir"] / "state.json"
        env["pool_dir"].mkdir(parents=True, exist_ok=True)

        # 1. Expired hold in state.json: diagnostic reads MUST NOT prune or touch bytes/mtime.
        expired_payload = json.dumps({"holds": {"expired-other": int(env["now"]()) - 60}, "runs": {}})
        state_path.write_text(expired_payload, encoding="utf-8")
        before_bytes = state_path.read_bytes()
        before_mtime_ns = state_path.stat().st_mtime_ns

        write_calls = []
        real_write = Pool._write

        def spy_write(self, holds, runs):
            if self.folder == env["pool_dir"]:
                write_calls.append((holds, runs))
            return real_write(self, holds, runs)

        monkeypatch.setattr(Pool, "_write", spy_write)
        v_status = env["alice_svc"].status()["idle"]
        v_view = env["alice_guard"].view()
        _assert_legacy_schema(v_status)
        _assert_legacy_schema(v_view)
        assert write_calls == []
        assert state_path.read_bytes() == before_bytes
        assert state_path.stat().st_mtime_ns == before_mtime_ns
        assert "shared_pool_unavailable" not in v_status["status_reasons"]
        assert "shared_hardware_in_use" not in v_status["status_reasons"]
        monkeypatch.setattr(Pool, "_write", real_write)

        # 2. Corrupt state.json -> shared_pool_unavailable (never shared_hardware_in_use).
        state_path.write_text("{corrupt", encoding="utf-8")
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert v["open"] is False
        assert "shared_pool_unavailable" in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=False)

        # 3. Recover state.json -> clears shared_pool_unavailable.
        state_path.write_text(json.dumps({"holds": {}, "runs": {}}), encoding="utf-8")
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert v["open"] is True
        assert "shared_pool_unavailable" not in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=True)

        # 4. active_holds() returning None -> shared_pool_unavailable (never shared_hardware_in_use).
        real_active_holds = Pool.active_holds
        monkeypatch.setattr(Pool, "active_holds", lambda self, max_entries=None: None)
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert "shared_pool_unavailable" in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=True)
        monkeypatch.setattr(Pool, "active_holds", real_active_holds)
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


def test_full_pool_own_hold_vs_other_node(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch, pool_concurrency=1)
    try:
        env["settle_and_tick"]()
        assert env["alice_svc"].open_by_guard is True

        # Own hold fills the single-slot pool -> neither shared_pool_unavailable nor shared_hardware_in_use.
        alice_offer = env["buyer"].request_offer(env["alice_url"], PRICE)
        alice_kept = env["buyer"].reserve(env["alice_url"], alice_offer)
        assert env["pool"].state()[:2] == (0, 1)
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert "shared_pool_unavailable" not in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]

        # Own running slot fills the single-slot pool -> neither shared_pool_unavailable nor shared_hardware_in_use.
        ticket = env["alice_svc"]._slots.acquire(key=alice_kept.orderId)
        assert ticket is not None
        assert env["pool"].state()[:2] == (1, 0)
        v = env["alice_svc"].status()["idle"]
        assert "shared_pool_unavailable" not in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]
        env["alice_svc"]._slots.release(ticket)
        assert env["pool"].state()[:2] == (0, 0)

        # Other node fills the single-slot pool -> shared_hardware_in_use.
        bob_offer = env["rival"].request_offer(env["bob_url"], PRICE)
        bob_kept = env["rival"].reserve(env["bob_url"], bob_offer)
        assert env["pool"].state()[:2] == (0, 1)
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert "shared_hardware_in_use" in v["status_reasons"]
        assert "shared_pool_unavailable" not in v["status_reasons"]
        env["rival"].release(env["bob_url"], bob_kept.orderId)
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


def test_unreadable_coexistence_with_releasing_and_manual_pause(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch, pool_concurrency=2)
    try:
        env["settle_and_tick"]()
        alice_offer = env["buyer"].request_offer(env["alice_url"], PRICE)
        env["buyer"].reserve(env["alice_url"], alice_offer)
        assert env["pool"].state()[:2] == (0, 1)

        real_write = _fail_pool_write(monkeypatch, env["pool_dir"])
        env["alice_svc"].close_for_owner(retry=True)
        assert env["alice_svc"].releasing_reservations is True

        # releasing + unreadable -> BOTH releasing AND shared_pool_unavailable (never shared_hardware_in_use).
        state_path = env["pool_dir"] / "state.json"
        saved_state = state_path.read_text(encoding="utf-8")
        state_path.write_text("{broken", encoding="utf-8")
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert "releasing" in v["status_reasons"]
        assert "shared_pool_unavailable" in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=False)

        # manual_pause + releasing + unreadable -> all three present, no shared_hardware_in_use.
        env["alice_svc"].pause()
        v = env["alice_svc"].status()["idle"]
        _assert_legacy_schema(v)
        assert {"manual_pause", "releasing", "shared_pool_unavailable"}.issubset(set(v["status_reasons"]))
        assert "shared_hardware_in_use" not in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=False)

        # Restore state.json while still releasing and manually paused -> clears shared_pool_unavailable.
        state_path.write_text(saved_state, encoding="utf-8")
        v = env["alice_svc"].status()["idle"]
        assert "manual_pause" in v["status_reasons"]
        assert "releasing" in v["status_reasons"]
        assert "shared_pool_unavailable" not in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]

        # Clean up pending release so teardown is tidy.
        monkeypatch.setattr(Pool, "_write", real_write)
        env["alice_svc"].close_for_owner(retry=True)
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


def test_stale_last_guard_error_cleared_across_transitions(rpc, tmp_path, monkeypatch):
    env = _build_env(rpc, tmp_path, monkeypatch, pool_concurrency=1, hours=PRIVATE_HOURS)
    try:
        real_height = env["alice_chain"].height
        state_path = env["pool_dir"] / "state.json"

        def trigger_chain_unreachable():
            env["minute"][0] = 3 * 60 + 18  # inside PRIVATE_HOURS
            env["alice_svc"].resume()
            monkeypatch.setattr(env["alice_chain"], "height", lambda: (_ for _ in ()).throw(ChainError("rpc down")))
            env["settle_and_tick"]()
            v = env["alice_svc"].status()["idle"]
            assert env["alice_svc"].last_guard_error == "chain_unavailable"
            assert v["status_reasons"] == ["chain_unreachable"]
            monkeypatch.setattr(env["alice_chain"], "height", real_height)

        # (a) chain_unreachable -> manual pause
        trigger_chain_unreachable()
        env["alice_svc"].pause()
        assert env["alice_svc"].last_guard_error is None
        v = env["alice_svc"].status()["idle"]
        assert "manual_pause" in v["status_reasons"]
        assert "chain_unreachable" not in v["status_reasons"]

        # (b) chain_unreachable -> outside_hours
        trigger_chain_unreachable()
        env["minute"][0] = 600  # outside 03:17-03:19
        env["settle_and_tick"]()
        assert env["alice_svc"].last_guard_error is None
        v = env["alice_svc"].status()["idle"]
        assert "outside_hours" in v["status_reasons"]
        assert "chain_unreachable" not in v["status_reasons"]

        # (c) chain_unreachable -> shared_pool_unavailable
        trigger_chain_unreachable()
        env["pool_dir"].mkdir(parents=True, exist_ok=True)
        state_path.write_text("{corrupt", encoding="utf-8")
        env["settle_and_tick"]()
        assert env["alice_svc"].last_guard_error is None
        v = env["alice_svc"].status()["idle"]
        assert "shared_pool_unavailable" in v["status_reasons"]
        assert "chain_unreachable" not in v["status_reasons"]
        assert "shared_hardware_in_use" not in v["status_reasons"]
        _assert_public_clean(env, expect_quote_ok=False)
        state_path.write_text(json.dumps({"holds": {}, "runs": {}}), encoding="utf-8")

        # (d) chain_unreachable -> shared_hardware_in_use
        trigger_chain_unreachable()
        bob_offer = env["rival"].request_offer(env["bob_url"], PRICE)
        bob_kept = env["rival"].reserve(env["bob_url"], bob_offer)
        env["settle_and_tick"]()
        assert env["alice_svc"].last_guard_error is None
        v = env["alice_svc"].status()["idle"]
        assert "shared_hardware_in_use" in v["status_reasons"]
        assert "chain_unreachable" not in v["status_reasons"]
        env["rival"].release(env["bob_url"], bob_kept.orderId)

        # (e) chain_unreachable -> manual resume/reopen
        trigger_chain_unreachable()
        env["alice_svc"].resume()
        env["settle_and_tick"]()
        assert env["alice_svc"].open_by_guard is True
        assert env["alice_svc"].last_guard_error is None
        assert "chain_unreachable" not in env["alice_svc"].status()["idle"]["status_reasons"]

        # Also verify _status_reasons never reports chain_unreachable when paused_by_owner is True
        # even if a double leaves last_guard_error == "chain_unavailable".
        env["alice_svc"].pause()
        env["alice_svc"]._last_guard_error = "chain_unavailable"
        v = env["alice_svc"].status()["idle"]
        assert "manual_pause" in v["status_reasons"]
        assert "chain_unreachable" not in v["status_reasons"]
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


def test_card_pool_readonly_snapshot_corrupt_card_json(tmp_path):
    now = [1_700_000_000.0]
    rules = CardConfig(
        simulated=True,
        folder=tmp_path / "card-pool",
        memory_gb=24,
        model_gb=12,
        seats=1,
        load_seconds=5,
        stay_seconds=10,
    )
    cp = CardPool(rules, "model-a", own=1, timeout=30, clock=lambda: now[0])
    cp.require_same()
    report = LoadReport(1, pool=cp, wall=lambda: now[0])

    state_path = rules.folder / "state.json"
    card_path = rules.folder / "card.json"
    state_path.write_text(json.dumps({"holds": {"expired": int(now[0]) - 5}, "runs": {}}), encoding="utf-8")
    state_before, state_mtime = state_path.read_bytes(), state_path.stat().st_mtime_ns
    card_before, card_mtime = card_path.read_bytes(), card_path.stat().st_mtime_ns

    diag = report.pool_diagnosis()
    assert diag == load_report.PoolDiagnosis(unavailable=False, other_in_use=False, pool_full=False)
    assert state_path.read_bytes() == state_before
    assert state_path.stat().st_mtime_ns == state_mtime
    assert card_path.read_bytes() == card_before
    assert card_path.stat().st_mtime_ns == card_mtime

    # Corrupt card.json -> unavailable (not other_in_use).
    card_path.write_text("{bad-card", encoding="utf-8")
    assert report.pool_diagnosis() == load_report.PoolDiagnosis(
        unavailable=True, other_in_use=False, pool_full=True
    )
    assert report.other_pool_in_use() is False
