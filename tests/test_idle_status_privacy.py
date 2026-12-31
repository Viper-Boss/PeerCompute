"""Public HTTP and market-node privacy tests for idle owner status and recovery."""

import json
import re
import time

import pytest
from conftest import START
from fastapi.testclient import TestClient
from test_idle import CALM, RULES
from test_market import Router
from test_nodes import CARD

from peercompute import devchain, idle, load_report, nodes
from peercompute import market as trading
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerService
from peercompute.chain import Chain
from peercompute.config import ProviderConfig
from peercompute.local import load_or_create_key
from peercompute.nodes import Pool
from peercompute.protocol import digest, fee_on
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

ORDER_PRICE = 175_201  # odd price; seller worst loss = 87_601 <= MAX_LOSS_CANARY, 1% floor fee = 1_752
HIGH_PRICE = 250_001  # seller worst loss = 125_001 > MAX_LOSS_CANARY
PRIVATE_HOURS = ["03:17-04:29"]
SIGNALS_NAME_CANARY = "canary_sig_75_path.json"
POOL_DIR_CANARY = "canary_pool_75_dir"
NODE_ID_CANARY = "canary-node-75"
NODE_POOL_CANARY = "canary-pool-75"
MAX_CHANGES_CANARY = 77
MAX_LOSS_CANARY = 88_887

FORBIDDEN_OWNER_KEYS_AND_CODES = (
    "status_reasons",
    "listing_changes_limit",
    "listing_budget_exhausted",
    "listing_changes_today",
    "shared_pool_unavailable",
    "shared_hardware_in_use",
    "releasing",
    "handoff_complete",
    "pending_releases",
    "manual_pause",
    "chain_unreachable",
    "owner_unreachable",
    "outside_hours",
    "signals_file",
    "paused_by_owner",
    "last_guard_error",
    "max_changes_per_day",
    "max_loss",
    "pool_folder",
)

STRING_CANARIES = (
    SIGNALS_NAME_CANARY,
    "03:17-04:29",
    "03:17",
    "04:29",
    POOL_DIR_CANARY,
    NODE_ID_CANARY,
    NODE_POOL_CANARY,
)

LISTING_ALLOWED_FIELDS = {
    "version",
    "name",
    "url",
    "market",
    "price",
    "capacity",
    "delivery_window",
    "review_window",
    "terms",
    "binding",
    "pricing",
}

_HEX_TOKEN = re.compile(r"0x[0-9a-fA-F]+")
_CHANGES_WORD = re.compile(rf"\b{MAX_CHANGES_CANARY}\b")
_LOSS_WORD = re.compile(rf"\b{MAX_LOSS_CANARY}\b")


def _walk_json_keys_and_values(value, keys: set[str], strings: list[str], ints: list[int]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            keys.add(str(k))
            _walk_json_keys_and_values(v, keys, strings, ints)
    elif isinstance(value, list):
        for item in value:
            _walk_json_keys_and_values(item, keys, strings, ints)
    elif isinstance(value, str):
        strings.append(value)
    elif type(value) is int:
        ints.append(value)


def _assert_surface_clean(label: str, raw_text: str, extra_canaries: tuple[str, ...] = (), payload=None) -> None:
    for term in (*FORBIDDEN_OWNER_KEYS_AND_CODES, *STRING_CANARIES, *extra_canaries):
        assert term not in raw_text, f"{label} leaked {term!r}"

    non_hex_text = _HEX_TOKEN.sub("", raw_text)
    assert not _LOSS_WORD.search(non_hex_text), f"{label} leaked max_loss canary"

    if payload is not None:
        keys: set[str] = set()
        strings: list[str] = []
        ints: list[int] = []
        _walk_json_keys_and_values(payload, keys, strings, ints)
        for forbidden in FORBIDDEN_OWNER_KEYS_AND_CODES:
            assert forbidden not in keys, f"{label} leaked owner key {forbidden!r}"
        assert MAX_CHANGES_CANARY not in ints, f"{label} leaked max_changes_per_day int canary"
        assert MAX_LOSS_CANARY not in ints, f"{label} leaked max_loss int canary"
        for text in strings:
            if _HEX_TOKEN.fullmatch(text):
                continue
            stripped = _HEX_TOKEN.sub("", text)
            assert not _CHANGES_WORD.search(stripped), f"{label} leaked max_changes_per_day string canary"
            assert not _LOSS_WORD.search(stripped), f"{label} leaked max_loss string canary"


def _build_market_env(rpc, tmp_path, monkeypatch, *, publish_load: bool):
    real_time = time.time
    offset = [0.0]
    base = [real_time()]
    minute_of_day = [3 * 60 + 20]  # inside 03:17-04:29

    def now() -> float:
        return base[0] + offset[0]

    monkeypatch.setattr(time, "time", now)
    monkeypatch.setattr(load_report, "time", now)

    deployment, router = devchain.deploy(rpc), Router()
    base[0] = real_time()
    pool_dir = (tmp_path / POOL_DIR_CANARY).resolve()
    sig_file = tmp_path / SIGNALS_NAME_CANARY

    buyer_key = load_or_create_key(tmp_path / "buyer")
    rival_key = load_or_create_key(tmp_path / "rival")
    alice_key = load_or_create_key(tmp_path / "alice")
    bob_key = load_or_create_key(tmp_path / "bob")
    for key, amount in ((buyer_key, START), (rival_key, START), (alice_key, 0), (bob_key, 0)):
        devchain.faucet(rpc, deployment, key.address, amount)

    base_offer = {
        "price": ORDER_PRICE,
        "quote_ttl": 60,
        "delivery_window": 60,
        "review_window": 60,
        "result_ttl": 100,
        "inference_timeout": 5,
        "reservation_ttl": 30,
    }
    base_terms = {
        "model": "simulated",
        "revision": "none",
        "weights_sha256": "none",
        "quantization": "none",
        "license": "none",
        "backend": "simulated",
        "max_prompt_chars": 100,
        "max_output_tokens": 64,
    }
    idle_cfg = {
        **RULES,
        "settle_seconds": 1,
        "signals_file": str(sig_file),
        "hours": PRIVATE_HOURS,
        "max_changes_per_day": MAX_CHANGES_CANARY,
        "min_change_interval": 0,
    }
    alice_cfg = ProviderConfig.model_validate({
        "offer": base_offer,
        "terms": base_terms,
        "node": {
            **CARD,
            "id": NODE_ID_CANARY,
            "pool": NODE_POOL_CANARY,
            "pool_concurrency": 1,
            "pool_folder": str(pool_dir),
        },
        "idle": idle_cfg,
        "limits": {"max_loss": MAX_LOSS_CANARY},
        "server": {"public_port": 9051, "requests_per_minute": 10000, "publish_load": publish_load},
    })
    bob_cfg = ProviderConfig.model_validate({
        "offer": base_offer,
        "terms": base_terms,
        "node": {
            **CARD,
            "id": "rival-node-75",
            "pool": NODE_POOL_CANARY,
            "pool_concurrency": 1,
            "pool_folder": str(pool_dir),
        },
        "server": {"public_port": 9052, "requests_per_minute": 10000, "publish_load": publish_load},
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
    alice_svc.announcer._wall = now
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

    def set_budget(day: int, used: int):
        alice_store.put("idle_day", day)
        alice_store.put("idle_changes", used)

    return {
        "alice_store": alice_store,
        "alice_svc": alice_svc,
        "alice_guard": alice_guard,
        "alice_chain": alice_chain,
        "alice_cfg": alice_cfg,
        "alice_key": alice_key,
        "bob_store": bob_store,
        "buyer": BuyerService(buyer_chain, tmp_path / "buyer", client=router),
        "buyer_chain": buyer_chain,
        "buyer_key": buyer_key,
        "rival": BuyerService(rival_chain, tmp_path / "rival", client=router),
        "pool_dir": pool_dir,
        "sig_file": sig_file,
        "pool_id": alice_svc._pool_id,
        "alice_url": "http://127.0.0.1:9051",
        "bob_url": "http://127.0.0.1:9052",
        "router": router,
        "now": now,
        "minute": minute_of_day,
        "settle_and_tick": settle_and_tick,
        "set_budget": set_budget,
        "publish_load": publish_load,
    }


def _check_all_public_surfaces(
    env,
    *,
    phase: str,
    expect_quote_ok: bool,
    refusal_order_id: str | None = None,
    expect_listed: bool = True,
) -> None:
    app = env["router"].apps[9051]
    extra = (str(env["sig_file"]), str(env["pool_dir"]), env["pool_id"])

    # 1. GET /v0/info (including announcements and load when publish_load=True).
    info_resp = app.get("/v0/info")
    assert info_resp.status_code == 200, f"{phase}: /v0/info returned {info_resp.status_code}"
    info_json = info_resp.json()
    _assert_surface_clean(f"{phase}:GET /v0/info", info_resp.text, extra, payload=info_json)
    if env["publish_load"]:
        assert "load" in info_json, f"{phase}: expected load in /v0/info"
        assert "announcements" in info_json, f"{phase}: expected announcements in /v0/info"
        assert len(info_json["announcements"]) >= 1, f"{phase}: expected signed announcement"
        _assert_surface_clean(
            f"{phase}:announcements",
            json.dumps(info_json["announcements"]),
            extra,
            payload=info_json["announcements"],
        )
    else:
        assert "load" not in info_json
        assert "announcements" not in info_json

    # 2. POST /v0/quotes/{buyer} (and refusal body).
    quote_resp = app.post(f"/v0/quotes/{env['buyer_key'].address}")
    assert quote_resp.status_code == (200 if expect_quote_ok else 503), f"{phase}: quote {quote_resp.status_code}"
    quote_json = quote_resp.json()
    if not expect_quote_ok:
        assert quote_json["error"] == "paused"
    _assert_surface_clean(f"{phase}:POST /v0/quotes", quote_resp.text, extra, payload=quote_json)

    # 3. POST /v0/reservations refusal body (signed request against a valid prior quote).
    if refusal_order_id is not None:
        slot_req = env["buyer"]._slot_request(refusal_order_id, False)
        reserve_resp = app.post("/v0/reservations", json=slot_req)
        assert reserve_resp.status_code == 503, f"{phase}: reserve {reserve_resp.status_code}: {reserve_resp.text}"
        reserve_json = reserve_resp.json()
        assert reserve_json["error"] == "paused"
        _assert_surface_clean(f"{phase}:POST /v0/reservations", reserve_resp.text, extra, payload=reserve_json)

    # 4. On-chain Listing / market.own_listing serialized JSON & bytes.
    chain = env["alice_chain"]
    if expect_listed:
        entry = trading.own_listing(chain, env["alice_cfg"].idle.listing)
        assert entry.state == "active"
        assert entry.listing is not None
        dumped = entry.listing.model_dump(exclude_none=True)
        assert set(dumped.keys()).issubset(LISTING_ALLOWED_FIELDS)
        _assert_surface_clean(
            f"{phase}:Listing.model_dump_json", entry.listing.model_dump_json(), extra, payload=dumped
        )
        raw_bytes = entry.listing.to_bytes().decode("utf-8")
        _assert_surface_clean(f"{phase}:Listing.to_bytes", raw_bytes, extra, payload=json.loads(raw_bytes))

    # 5. Raw on-chain Listed and Configured event bytes.
    height = chain.height()
    listed_raw = b"".join(log["args"]["data"] for log in chain.logs(height, chain.board.events.Listed)).decode(
        "utf-8", errors="replace"
    )
    _assert_surface_clean(f"{phase}:Listed events", listed_raw, extra)
    configured_raw = b"".join(
        log["args"]["data"] for log in chain.logs(height, chain.nodes.events.Configured)
    ).decode("utf-8", errors="replace")
    _assert_surface_clean(f"{phase}:Configured events", configured_raw, extra)


@pytest.mark.parametrize("publish_load", [True, False])
def test_idle_status_public_privacy_lifecycle(rpc, tmp_path, monkeypatch, publish_load):
    env = _build_market_env(rpc, tmp_path, monkeypatch, publish_load=publish_load)
    try:
        # Phase 1: Normal idle open & listed.
        env["settle_and_tick"]()
        open_view = env["alice_svc"].status()["idle"]
        assert open_view["open"] is True
        assert open_view["status_reasons"] == []
        assert open_view["listing_changes_limit"] == MAX_CHANGES_CANARY
        assert open_view["listing_budget_exhausted"] is False

        prior_offer = env["buyer"].request_offer(env["alice_url"], ORDER_PRICE)
        prior_order_id = digest(prior_offer.quote, env["alice_svc"].escrow)
        _check_all_public_surfaces(env, phase="open_listed", expect_quote_ok=True)

        # Phase 2: Outside private hours.
        env["minute"][0] = 600  # outside 03:17-04:29
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        assert v["open"] is False
        assert "outside_hours" in v["status_reasons"]
        _check_all_public_surfaces(
            env, phase="outside_hours", expect_quote_ok=False, refusal_order_id=prior_order_id
        )

        # Phase 3: Manual pause.
        env["minute"][0] = 3 * 60 + 20
        env["alice_svc"].pause()
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        assert v["open"] is False
        assert "manual_pause" in v["status_reasons"]
        _check_all_public_surfaces(
            env, phase="manual_pause", expect_quote_ok=False, refusal_order_id=prior_order_id
        )

        # Phase 4: Daily listing budget exhausted while open.
        today = int(env["now"]()) // idle.DAY
        env["set_budget"](today, MAX_CHANGES_CANARY)
        env["alice_svc"].resume()
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        assert v["open"] is True
        assert v["listing_changes_today"] == MAX_CHANGES_CANARY
        assert v["listing_changes_limit"] == MAX_CHANGES_CANARY
        assert v["listing_budget_exhausted"] is True
        assert v["status_reasons"] == ["listing_budget_exhausted"]
        _check_all_public_surfaces(env, phase="budget_exhausted", expect_quote_ok=True)

        # Phase 5: Other node holding the shared card (while closed and waiting to reopen).
        env["set_budget"](today, 0)
        env["alice_svc"].close_for_owner(retry=True)
        bob_offer = env["rival"].request_offer(env["bob_url"], ORDER_PRICE)
        bob_kept = env["rival"].reserve(env["bob_url"], bob_offer)
        env["settle_and_tick"]()
        v = env["alice_svc"].status()["idle"]
        assert v["open"] is False
        assert "shared_hardware_in_use" in v["status_reasons"]
        _check_all_public_surfaces(
            env, phase="other_node_busy", expect_quote_ok=False, refusal_order_id=prior_order_id
        )
        env["rival"].release(env["bob_url"], bob_kept.orderId)

        # Phase 6: Pending release (releasing / pending_releases / handoff_complete=False).
        env["settle_and_tick"]()
        assert env["alice_svc"].open_by_guard is True
        held_offer = env["buyer"].request_offer(env["alice_url"], ORDER_PRICE)
        env["buyer"].reserve(env["alice_url"], held_offer)
        real_write = Pool._write

        def fail_write(self, holds, runs):
            if self.folder == env["pool_dir"]:
                raise OSError("simulated pool write failure")
            return real_write(self, holds, runs)

        monkeypatch.setattr(Pool, "_write", fail_write)
        env["alice_svc"].close_for_owner(retry=True)
        owner_status = env["alice_svc"].status()
        assert owner_status["idle"]["releasing"] is True
        assert owner_status["idle"]["handoff_complete"] is False
        assert "releasing" in owner_status["idle"]["status_reasons"]
        assert owner_status["capacity"]["inference"]["pending_releases"] >= 1
        _check_all_public_surfaces(
            env, phase="releasing", expect_quote_ok=False, refusal_order_id=prior_order_id
        )
        monkeypatch.setattr(Pool, "_write", real_write)
        env["alice_svc"].close_for_owner(retry=True)
        assert env["alice_svc"].releasing_reservations is False

        # Phase 7: Unreadable shared pool (corrupt state.json).
        state_path = env["pool_dir"] / "state.json"
        env["pool_dir"].mkdir(parents=True, exist_ok=True)
        state_path.write_text("{corrupt", encoding="utf-8")
        env["settle_and_tick"]()
        unreadable_view = env["alice_svc"].status()["idle"]
        assert unreadable_view["open"] is False
        assert unreadable_view["listing_changes_limit"] == MAX_CHANGES_CANARY
        assert "shared_pool_unavailable" in unreadable_view["status_reasons"]
        assert "shared_hardware_in_use" not in unreadable_view["status_reasons"]
        _check_all_public_surfaces(
            env, phase="shared_pool_unavailable", expect_quote_ok=False, refusal_order_id=prior_order_id
        )

        # Phase 8: Recovered shared pool + full Market order completion (1% floor fee).
        state_path.write_text(json.dumps({"holds": {}, "runs": {}}), encoding="utf-8")
        env["settle_and_tick"]()
        recovered_view = env["alice_svc"].status()["idle"]
        assert recovered_view["open"] is True
        assert "shared_pool_unavailable" not in recovered_view["status_reasons"]
        assert "shared_hardware_in_use" not in recovered_view["status_reasons"]
        _check_all_public_surfaces(env, phase="recovered", expect_quote_ok=True)

        market = env["buyer_chain"]
        parties = (
            env["buyer_key"].address,
            env["alice_key"].address,
            market.maintenance,
            market.deployment.escrow,
        )
        before = tuple(market.balance(a) for a in parties)
        fresh_offer = env["buyer"].request_offer(env["alice_url"], ORDER_PRICE)
        purchase = env["buyer"].fund(env["alice_url"], fresh_offer, "privacy recovery check", 16, reserve=True)
        delivery = env["buyer"].collect(purchase, wait=15)
        assert delivery.ok
        assert market.order(purchase.order_id).state == "Delivered"
        env["buyer"].close("confirm", purchase.order_id)
        assert market.order(purchase.order_id).state == "Settled"

        after = tuple(market.balance(a) for a in parties)
        deltas = tuple(now - old for old, now in zip(before, after, strict=True))
        expected_fee = fee_on(ORDER_PRICE, market.fee_bps)
        assert expected_fee == ORDER_PRICE // 100 == 1_752
        assert deltas == (-ORDER_PRICE, ORDER_PRICE - expected_fee, expected_fee, 0)
        assert sum(deltas) == 0

        # Phase 9: Seller loss limit refusal leaks neither max_loss canary nor key name.
        higher_cfg = env["alice_cfg"].model_copy(
            update={"offer": env["alice_cfg"].offer.model_copy(update={"price": HIGH_PRICE})}
        )
        env["alice_svc"].adopt(higher_cfg)
        refused_quote = env["router"].apps[9051].post(f"/v0/quotes/{env['buyer_key'].address}")
        assert refused_quote.status_code == 409
        assert refused_quote.json()["error"] == "seller_loss_limit"
        _assert_surface_clean(
            "seller_loss_limit:POST /v0/quotes",
            refused_quote.text,
            (str(env["sig_file"]), str(env["pool_dir"]), env["pool_id"]),
            payload=refused_quote.json(),
        )
        env["alice_svc"].adopt(env["alice_cfg"])
    finally:
        env["alice_store"].close()
        env["bob_store"].close()


@pytest.mark.parametrize("publish_load", [True, False])
def test_direct_order_privacy_and_zero_fee(rpc, tmp_path, publish_load):
    deployment = devchain.deploy(rpc)
    seller_key = load_or_create_key(tmp_path / "seller")
    buyer_key = load_or_create_key(tmp_path / "buyer")
    devchain.faucet(rpc, deployment, seller_key.address, 0)
    devchain.faucet(rpc, deployment, buyer_key.address, START)

    cfg = ProviderConfig.model_validate({
        "offer": {
            "price": ORDER_PRICE,
            "quote_ttl": 60,
            "delivery_window": 60,
            "review_window": 60,
            "result_ttl": 100,
            "inference_timeout": 5,
            "reservation_ttl": 30,
        },
        "terms": {
            "model": "simulated",
            "revision": "none",
            "weights_sha256": "none",
            "quantization": "none",
            "license": "none",
            "backend": "simulated",
            "max_prompt_chars": 100,
            "max_output_tokens": 64,
        },
        "limits": {"max_loss": MAX_LOSS_CANARY},
        "server": {"public_port": 9061, "requests_per_minute": 10000, "publish_load": publish_load},
    })
    seller_chain = Chain(rpc, deployment, seller_key)
    buyer_chain = Chain(rpc, deployment, buyer_key)
    assert buyer_chain.fee_bps == 0
    store = Store(tmp_path / "seller" / "orders.sqlite")
    try:
        svc = ProviderService(cfg, seller_chain, SimulatedBackend(), store)
        app = TestClient(public_app(svc), base_url="http://127.0.0.1")
        buyer = BuyerService(buyer_chain, tmp_path / "buyer", client=app)

        # Open Direct /v0/info & prior quote.
        info = app.get("/v0/info")
        assert info.status_code == 200
        info_json = info.json()
        assert "announcements" not in info_json
        assert ("load" in info_json) is publish_load
        _assert_surface_clean("direct:open:GET /v0/info", info.text, payload=info_json)

        prior_offer = buyer.request_offer("http://127.0.0.1", ORDER_PRICE)
        prior_id = digest(prior_offer.quote, svc.escrow)

        # Paused Direct refusal bodies on quote and reservation.
        svc.pause()
        p_info = app.get("/v0/info")
        assert p_info.status_code == 200 and p_info.json()["accepting"] is False
        _assert_surface_clean("direct:paused:GET /v0/info", p_info.text, payload=p_info.json())
        p_quote = app.post(f"/v0/quotes/{buyer_key.address}")
        assert p_quote.status_code == 503 and p_quote.json()["error"] == "paused"
        _assert_surface_clean("direct:paused:POST /v0/quotes", p_quote.text, payload=p_quote.json())
        p_res = app.post("/v0/reservations", json=buyer._slot_request(prior_id, False))
        assert p_res.status_code == 503 and p_res.json()["error"] == "paused"
        _assert_surface_clean("direct:paused:POST /v0/reservations", p_res.text, payload=p_res.json())

        # Resume and complete Direct order with 0% fee.
        svc.resume()
        parties = (buyer_key.address, seller_key.address, deployment.escrow)
        before = tuple(buyer_chain.balance(a) for a in parties)
        offer = buyer.request_offer("http://127.0.0.1", ORDER_PRICE)
        purchase = buyer.fund("http://127.0.0.1", offer, "direct privacy check", 16, reserve=True)
        delivery = buyer.collect(purchase, wait=15)
        assert delivery.ok
        assert buyer_chain.order(purchase.order_id).state == "Delivered"
        buyer.close("confirm", purchase.order_id)
        assert buyer_chain.order(purchase.order_id).state == "Settled"
        after = tuple(buyer_chain.balance(a) for a in parties)
        deltas = tuple(now - old for old, now in zip(before, after, strict=True))
        assert deltas == (-ORDER_PRICE, ORDER_PRICE, 0)
        assert sum(deltas) == 0
    finally:
        store.close()
