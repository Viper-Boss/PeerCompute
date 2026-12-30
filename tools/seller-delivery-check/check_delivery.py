#!/usr/bin/env python3
"""Isolated local acceptance harness for concurrent fixed + by-use seller deliveries.

Starts an ephemeral local Anvil test chain (127.0.0.1), deploys test contracts,
runs the unmodified ``ProviderService`` / ``Streams`` over loopback HTTP, and checks:
  - each order triggers inference exactly once (fixed_runs == 1, stream_runs == 1),
  - no extra payments are created (funded_events == 2 per round),
  - both orders deliver and settle without delivery_not_committed/delivery_pending warnings,
  - buyer spend, seller net income, per-order 1% floor fee (or 0 direct), and escrow==0 conserve exactly.

Three explicitly separated modes:
  - serial_control: fixed order then metered order sequentially
  - natural_parallel: entry-point Barrier(2) only (no backend alignment)
  - synthetic_barrier_stress: entry-point Barrier(2) plus backend completion Barrier(2)
    (never modifies transaction logic and never forges errors)

Emits sanitized aggregate metrics only: no addresses, signatures, order IDs, tx hashes,
per-order raw records, keys, raw logs, or local paths.
"""

from __future__ import annotations

import argparse
import json
import logging
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from peercompute import devchain  # noqa: E402
from peercompute.backends import SimulatedBackend  # noqa: E402
from peercompute.buyer import BuyerService  # noqa: E402
from peercompute.chain import Chain  # noqa: E402
from peercompute.config import ProviderConfig  # noqa: E402
from peercompute.local import load_or_create_key  # noqa: E402
from peercompute.metered import MeteredBuyer  # noqa: E402
from peercompute.provider import ProviderService, public_app  # noqa: E402
from peercompute.store import Store  # noqa: E402

START_BALANCE = 5_000_000
FIXED_PRICE = 250_001  # odd amount so 1% floor rounding is exercised (250_001 -> fee 2_500, net 247_501)
METERED_INPUT_PRICE = 100_003
METERED_OUTPUT_PRICE = 400_033
METERED_MAX_OUTPUT = 100
STREAM_PIECES = ("你好，", "世界", "!")
FIXED_PROMPT = "hello"
METERED_PROMPT = "hello"
MODE_MAP = {
    "serial": "serial_control",
    "natural": "natural_parallel",
    "stress": "synthetic_barrier_stress",
}
MODE_KIND = {
    "serial_control": "serial_control",
    "natural_parallel": "natural_parallel",
    "synthetic_barrier_stress": "synthetic_stress",
}
MODE_ZH = {
    "serial_control": "串行对照（serial_control）",
    "natural_parallel": "自然并发·仅业务入口同步（natural_parallel）",
    "synthetic_barrier_stress": "合成压力·后端完成前对齐（synthetic_barrier_stress）",
}
WAY_ZH = {
    "market": "市场逐单 1% 向下取整",
    "direct": "直连 0 手续费",
}
KNOWN_REFUSALS = frozenset((
    "chain_unavailable",
    "busy",
    "running",
    "not_started",
    "not_funded",
    "inference_failed",
    "too_late",
    "rate_limited",
    "paused",
    "erased",
))
MAX_ROUNDS = 20


class CheckError(RuntimeError):
    """Sanitized harness error safe for CLI and strict JSON output."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise CheckError(message)


def _dumps_strict_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)


class _SanitizedArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: ARG002
        raise CheckError("invalid command-line arguments")


class _WarningCounter(logging.Handler):
    """Counts sanitized warning categories without retaining raw messages or identifiers."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._lock = threading.Lock()
        self.delivery_not_committed = 0
        self.delivery_pending = 0
        self.other_warnings = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            msg = ""
        with self._lock:
            if "delivery not committed" in msg:
                self.delivery_not_committed += 1
            elif "delivery pending" in msg:
                self.delivery_pending += 1
            else:
                self.other_warnings += 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "delivery_not_committed": self.delivery_not_committed,
                "delivery_pending": self.delivery_pending,
                "other_warnings": self.other_warnings,
            }


class _SyncEvidence:
    """Explicit per-round proof that both backend workers arrived and passed the completion barrier."""

    def __init__(self, *, required: bool, timeout_s: float = 15.0) -> None:
        self.required = required
        self.timeout_s = timeout_s
        self._lock = threading.Lock()
        self._barrier = threading.Barrier(2, timeout=timeout_s) if required else None
        self.fixed_arrived = False
        self.metered_arrived = False
        self.fixed_passed = False
        self.metered_passed = False
        self.party_indices: set[int] = set()
        self.broken = False
        self.timed_out = False
        self.unexpected_error = False

    def has_arrived(self, role: str) -> bool:
        with self._lock:
            return self.fixed_arrived if role == "fixed" else self.metered_arrived

    def abort(self) -> None:
        with self._lock:
            self.broken = True
            barrier = self._barrier
        if barrier is not None:
            barrier.abort()

    def arrive_and_wait(self, role: str) -> bool:
        if not self.required:
            return True
        if role not in ("fixed", "metered"):
            with self._lock:
                self.unexpected_error = True
            return False
        with self._lock:
            if role == "fixed":
                self.fixed_arrived = True
            else:
                self.metered_arrived = True
            barrier = self._barrier
        if barrier is None:
            with self._lock:
                self.unexpected_error = True
            return False
        started = time.monotonic()
        try:
            party_index = barrier.wait()
        except threading.BrokenBarrierError:
            elapsed = time.monotonic() - started
            with self._lock:
                self.broken = True
                if elapsed >= max(0.0, self.timeout_s - 0.05):
                    self.timed_out = True
            return False
        except Exception:
            with self._lock:
                self.unexpected_error = True
            return False
        with self._lock:
            self.party_indices.add(party_index)
            if role == "fixed":
                self.fixed_passed = True
            else:
                self.metered_passed = True
        return True

    def snapshot(self) -> dict[str, Any]:
        if not self.required:
            return {
                "required": False,
                "status": "not_applicable",
                "synchronized": None,
                "fixed_arrived": False,
                "metered_arrived": False,
                "fixed_passed": False,
                "metered_passed": False,
            }
        with self._lock:
            barrier_broken = bool(self._barrier is not None and self._barrier.broken)
            all_arrived = self.fixed_arrived and self.metered_arrived
            all_passed = self.fixed_passed and self.metered_passed
            distinct_parties = self.party_indices == {0, 1}
            if (
                all_arrived
                and all_passed
                and distinct_parties
                and not self.broken
                and not barrier_broken
                and not self.timed_out
                and not self.unexpected_error
            ):
                status = "synchronized"
                synchronized = True
            elif self.timed_out:
                status = "timed_out"
                synchronized = False
            elif self.broken or barrier_broken:
                status = "broken"
                synchronized = False
            elif not all_arrived:
                status = "incomplete_arrival"
                synchronized = False
            else:
                status = "unknown"
                synchronized = False
            return {
                "required": True,
                "status": status,
                "synchronized": synchronized,
                "fixed_arrived": self.fixed_arrived,
                "metered_arrived": self.metered_arrived,
                "fixed_passed": self.fixed_passed,
                "metered_passed": self.metered_passed,
            }


class _CountingBackend(SimulatedBackend):
    """Deterministic simulated backend counting calls; optional completion barrier for stress mode."""

    def __init__(self, pieces: tuple[str, ...]) -> None:
        self._lock = threading.Lock()
        self._pieces = pieces
        self.fixed_calls = 0
        self.stream_calls = 0
        self._sync = _SyncEvidence(required=False)

    def reset_counts(self, sync: _SyncEvidence) -> None:
        with self._lock:
            self.fixed_calls = 0
            self.stream_calls = 0
            self._sync = sync

    def generate(self, prompt: str, max_tokens: int, temperature: float, seed: int):
        with self._lock:
            self.fixed_calls += 1
            sync = self._sync
        sync.arrive_and_wait("fixed")
        return super().generate(prompt, max_tokens, temperature, seed)

    def stream(self, prompt: str, max_tokens: int, temperature: float, seed: int):
        with self._lock:
            self.stream_calls += 1
            sync = self._sync
        for piece in self._pieces[:-1]:
            yield piece
        sync.arrive_and_wait("metered")
        yield self._pieces[-1]


class _LoopbackServer:
    def __init__(self, app) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if time.monotonic() >= deadline:
                self.stop()
                raise CheckError("local seller server failed to start")
            time.sleep(0.01)
        self.url = f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)
        if self.thread.is_alive():
            self.server.force_exit = True
            self.thread.join(timeout=5)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _fee_floor(gross: int, market: bool) -> int:
    return (gross * 100 // 10_000) if market else 0


def _sanitize_refusal(status_code: int, code: str | None) -> str:
    safe_code = code if code in KNOWN_REFUSALS else "other_refusal"
    return f"http_{status_code}_{safe_code}"


def _build_provider_config() -> ProviderConfig:
    return ProviderConfig.model_validate({
        "server": {"public_port": 0, "admin_port": 0, "requests_per_minute": 600},
        "offer": {
            "price": FIXED_PRICE,
            "quote_ttl": 120,
            "delivery_window": 120,
            "review_window": 120,
            "max_concurrency": 4,
            "max_open_orders": 20,
            "inference_timeout": 30,
            "reservation_ttl": 60,
        },
        "terms": {
            "model": "simulated",
            "revision": "none",
            "weights_sha256": "none",
            "quantization": "none",
            "license": "none",
            "backend": "simulated",
            "max_prompt_chars": 8000,
            "max_output_tokens": 512,
        },
        "metered": {
            "input_price": METERED_INPUT_PRICE,
            "output_price": METERED_OUTPUT_PRICE,
            "max_output_chars": 1000,
            "step_chars": 6,
            "confirm_wait": 3,
            "earlier_rule": True,
        },
    })


def _funded_count(chain: Chain) -> int:
    return sum(
        len(c.escrow.events.Funded.get_logs(from_block=0))
        for c in (*chain.contracts(), *chain.by_use())
    )


def _escrow_total_balance(chain: Chain) -> int:
    return sum(
        chain.balance(c.deployment.escrow)
        for c in (*chain.contracts(), *chain.by_use())
    )


def _run_fixed_once(url: str, purchase) -> dict[str, Any]:
    """Send POST /v0/inference exactly ONCE without auto-retry."""
    with httpx.Client(trust_env=False, timeout=30) as http:
        try:
            resp = http.post(url + "/v0/inference", json=purchase.sent.model_dump())
        except httpx.HTTPError:
            return {"ok": False, "error": "http_transport_error"}
    if resp.status_code != 200:
        code = None
        try:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("error"), str):
                code = body["error"]
        except ValueError:
            pass
        return {"ok": False, "error": _sanitize_refusal(resp.status_code, code)}
    return {"ok": True, "error": None}


def _run_metered_once(url: str, buyer: MeteredBuyer, stream, service: ProviderService) -> dict[str, Any]:
    """Start metered order once, wait for stream thread only (NO sweeper retry), and read NDJSON once."""
    with httpx.Client(trust_env=False, timeout=30) as http:
        try:
            start_resp = http.post(url + "/v0/metered/start", json=stream.sent.model_dump())
        except httpx.HTTPError:
            return {"ok": False, "error": "http_transport_error", "has_deliver_tx": False, "output_len": 0}
        if start_resp.status_code != 200:
            code = None
            try:
                body = start_resp.json()
                if isinstance(body, dict) and isinstance(body.get("error"), str):
                    code = body["error"]
            except ValueError:
                pass
            return {
                "ok": False,
                "error": _sanitize_refusal(start_resp.status_code, code),
                "has_deliver_tx": False,
                "output_len": 0,
            }

        # Wait strictly for the streaming worker thread (never invoke sweep() to mask delivery failure).
        service.streams.wait(timeout=20)
        end_obj = None
        try:
            read_req = buyer._fetch(stream.order_id) if hasattr(buyer, "_fetch") else None
        except Exception:
            read_req = None
        if read_req is None:
            from peercompute.protocol import SignedRead, StreamRead, sign
            req = StreamRead(orderId=stream.order_id, offset=0, issuedAt=int(time.time()))
            read_req = SignedRead(request=req, signature=sign(req, buyer.escrow, buyer.chain.account)).model_dump()
        try:
            with http.stream("POST", url + "/v0/metered/read", json=read_req, timeout=5) as resp:
                if resp.status_code != 200:
                    return {"ok": False, "error": _sanitize_refusal(resp.status_code, None), "has_deliver_tx": False, "output_len": 0}
                for line in resp.iter_lines():
                    if not line:
                        continue
                    item = json.loads(line)
                    if "end" in item:
                        end_obj = item["end"]
                        break
                    if item.get("failed"):
                        return {"ok": False, "error": "stream_failed", "has_deliver_tx": False, "output_len": 0}
        except (httpx.HTTPError, ValueError):
            return {"ok": False, "error": "stream_read_incomplete", "has_deliver_tx": False, "output_len": 0}

    has_tx = bool(isinstance(end_obj, dict) and end_obj.get("deliver_tx"))
    out_units = int(end_obj["receipt"]["outputUnits"]) if isinstance(end_obj, dict) and "receipt" in end_obj else 0
    return {
        "ok": has_tx,
        "error": None if has_tx else "missing_deliver_tx",
        "has_deliver_tx": has_tx,
        "output_len": out_units,
    }


def evaluate_round_outcome(
    *,
    fixed_result: dict[str, Any],
    metered_result: dict[str, Any],
    fixed_runs: int,
    stream_runs: int,
    funded_delta: int,
    fixed_delivered: bool,
    metered_delivered: bool,
    fixed_settled: bool,
    metered_settled: bool,
    warnings_delta: dict[str, int],
    balances_conserved: bool,
    fees_exact: bool,
    sync_required: bool = False,
    backend_sync: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify one acceptance round strictly without masking errors, warnings, or failed sync."""
    reasons: list[str] = []
    if not fixed_result["ok"]:
        reasons.append(f"fixed_{fixed_result['error']}")
    if not metered_result["ok"]:
        reasons.append(f"metered_{metered_result['error']}")
    if fixed_runs != 1:
        reasons.append("fixed_inference_count_mismatch")
    if stream_runs != 1:
        reasons.append("metered_inference_count_mismatch")
    if funded_delta != 2:
        reasons.append("payment_count_mismatch")
    if not fixed_delivered:
        reasons.append("fixed_not_delivered")
    if not metered_delivered:
        reasons.append("metered_not_delivered")
    if warnings_delta.get("delivery_not_committed", 0) > 0:
        reasons.append("warning_delivery_not_committed")
    if warnings_delta.get("delivery_pending", 0) > 0:
        reasons.append("warning_delivery_pending")
    if not fixed_settled:
        reasons.append("fixed_not_settled")
    if not metered_settled:
        reasons.append("metered_not_settled")
    if not balances_conserved:
        reasons.append("balance_conservation_mismatch")
    if not fees_exact:
        reasons.append("fee_rounding_mismatch")
    sync_status = "not_applicable"
    sync_ok: bool | None = None
    if sync_required:
        if backend_sync is None or backend_sync.get("required") is not True:
            sync_status = "unknown"
            sync_ok = False
            reasons.append("backend_sync_unknown")
        elif backend_sync.get("synchronized") is True:
            sync_status = "synchronized"
            sync_ok = True
        else:
            raw_status = backend_sync.get("status")
            if raw_status in ("broken", "timed_out", "incomplete_arrival"):
                sync_status = raw_status
                reasons.append(f"backend_sync_{raw_status}")
            else:
                sync_status = "unknown"
                reasons.append("backend_sync_unknown")
            sync_ok = False
    return {
        "passed": not reasons,
        "failure_reasons": sorted(set(reasons)),
        "sync_status": sync_status,
        "sync_ok": sync_ok,
    }


def aggregate_mode_results(mode: str, way: str, round_outcomes: list[dict[str, Any]], totals: dict[str, int]) -> dict[str, Any]:
    passed = sum(1 for r in round_outcomes if r["passed"])
    failed = len(round_outcomes) - passed
    reason_counts: dict[str, int] = {}
    sync_status_counts: dict[str, int] = {}
    sync_required = mode == "synthetic_barrier_stress"
    sync_ok_rounds = 0
    for r in round_outcomes:
        for reason in r["failure_reasons"]:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        st = r.get("sync_status", "unknown" if sync_required else "not_applicable")
        sync_status_counts[st] = sync_status_counts.get(st, 0) + 1
        if r.get("sync_ok") is True:
            sync_ok_rounds += 1
    backend_sync_summary: dict[str, Any] = (
        {
            "required": True,
            "synchronized_rounds": sync_ok_rounds,
            "failed_sync_rounds": len(round_outcomes) - sync_ok_rounds,
            "status_counts": dict(sorted(sync_status_counts.items())),
        }
        if sync_required
        else {
            "required": False,
            "synchronized_rounds": None,
            "failed_sync_rounds": 0,
            "status_counts": {"not_applicable": len(round_outcomes)},
        }
    )
    return {
        "mode": mode,
        "mode_kind": MODE_KIND[mode],
        "label_zh": MODE_ZH[mode],
        "way": way,
        "way_zh": WAY_ZH[way],
        "rounds": len(round_outcomes),
        "passed_rounds": passed,
        "failed_rounds": failed,
        "ok": failed == 0,
        "failure_reason_counts": dict(sorted(reason_counts.items())),
        "inferences_per_order_exact": totals["fixed_runs"] == len(round_outcomes) and totals["stream_runs"] == len(round_outcomes),
        "no_extra_payments": totals["funded_events"] == 2 * len(round_outcomes),
        "backend_sync": backend_sync_summary,
        "warnings": {
            "delivery_not_committed": totals["warn_not_committed"],
            "delivery_pending": totals["warn_pending"],
        },
        "accounting": {
            "total_buyer_spend": str(totals["buyer_spend"]),
            "total_seller_net": str(totals["seller_net"]),
            "total_fee": str(totals["fee"]),
            "expected_fee": str(totals["expected_fee"]),
            "escrow_remaining": str(totals["escrow_remaining"]),
            "exact_conservation": totals["conservation_ok"] == len(round_outcomes),
        },
    }


def _run_mode_on_way(mode: str, way: str, rounds: int) -> dict[str, Any]:
    is_market = way == "market"
    port = _free_port()
    rpc = f"http://127.0.0.1:{port}"
    anvil = devchain.start_anvil(port)
    server: _LoopbackServer | None = None
    store: Store | None = None
    warn_handler = _WarningCounter()
    prov_log = logging.getLogger("peercompute.provider")
    stream_log = logging.getLogger("peercompute.streaming")
    prov_log.addHandler(warn_handler)
    stream_log.addHandler(warn_handler)
    try:
        with tempfile.TemporaryDirectory(prefix="peercompute-delivery-check-") as td:
            tmp = Path(td)
            deployment = devchain.deploy(rpc)
            seller_key = load_or_create_key(tmp / "seller")
            devchain.faucet(rpc, deployment, seller_key.address, 0)
            root_seller = Chain(rpc, deployment, seller_key)
            seller_chain = root_seller.market() if is_market else root_seller
            config = _build_provider_config()
            backend = _CountingBackend(STREAM_PIECES)
            store = Store(tmp / "seller" / "orders.sqlite")
            service = ProviderService(config, seller_chain, backend, store)
            service.recovery.done = True
            server = _LoopbackServer(public_app(service))

            # Distinct fictional buyers so buyer nonces never interfere with the seller wallet test.
            fixed_buyer_key = load_or_create_key(tmp / "buyer-fixed")
            metered_buyer_key = load_or_create_key(tmp / "buyer-metered")
            devchain.faucet(rpc, deployment, fixed_buyer_key.address, START_BALANCE)
            devchain.faucet(rpc, deployment, metered_buyer_key.address, START_BALANCE)

            fb_root = Chain(rpc, deployment, fixed_buyer_key)
            fb_chain = fb_root.market() if is_market else fb_root
            mb_root = Chain(rpc, deployment, metered_buyer_key)
            mb_way = mb_root.market() if is_market else mb_root
            mb_metered_chain = mb_way.metered()
            _require(mb_metered_chain is not None, "metered contract unavailable")

            fixed_buyer = BuyerService(fb_chain, tmp / "buyer-fixed", client=httpx.Client(trust_env=False))
            metered_buyer = MeteredBuyer(mb_metered_chain, tmp / "buyer-metered", httpx.Client(trust_env=False))

            outcomes: list[dict[str, Any]] = []
            totals = {
                "fixed_runs": 0,
                "stream_runs": 0,
                "funded_events": 0,
                "warn_not_committed": 0,
                "warn_pending": 0,
                "buyer_spend": 0,
                "seller_net": 0,
                "fee": 0,
                "expected_fee": 0,
                "escrow_remaining": 0,
                "conservation_ok": 0,
            }

            for _ in range(rounds):
                funded_before = _funded_count(fb_chain)
                b_fixed_before = fb_chain.balance(fixed_buyer_key.address)
                b_metered_before = fb_chain.balance(metered_buyer_key.address)
                seller_before = fb_chain.balance(seller_key.address)
                maint_before = fb_chain.balance(deployment.maintenance)
                warn_before = warn_handler.snapshot()

                offer_fixed = fixed_buyer.request_offer(server.url, FIXED_PRICE, seller_key.address)
                purchase = fixed_buyer.fund(server.url, offer_fixed, FIXED_PROMPT, 8)
                offer_metered = metered_buyer.quote(server.url, seller_key.address, len(METERED_PROMPT), METERED_MAX_OUTPUT, 50_000)
                stream = metered_buyer.buy(server.url, offer_metered, METERED_PROMPT)

                sync = _SyncEvidence(required=(mode == "synthetic_barrier_stress"), timeout_s=15.0)
                backend.reset_counts(sync)

                if mode == "serial_control":
                    fixed_res = _run_fixed_once(server.url, purchase)
                    metered_res = _run_metered_once(server.url, metered_buyer, stream, service)
                else:
                    entry_barrier = threading.Barrier(2, timeout=15)

                    def do_fixed():
                        try:
                            entry_barrier.wait()
                            return _run_fixed_once(server.url, purchase)
                        finally:
                            if sync.required and not sync.has_arrived("fixed"):
                                sync.abort()

                    def do_metered():
                        try:
                            entry_barrier.wait()
                            return _run_metered_once(server.url, metered_buyer, stream, service)
                        finally:
                            if sync.required and not sync.has_arrived("metered"):
                                sync.abort()

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        f_fix = pool.submit(do_fixed)
                        f_met = pool.submit(do_metered)
                        fixed_res = f_fix.result(timeout=45)
                        metered_res = f_met.result(timeout=45)

                sync_snap = sync.snapshot()
                warn_after = warn_handler.snapshot()
                warn_delta = {
                    k: warn_after[k] - warn_before[k]
                    for k in ("delivery_not_committed", "delivery_pending")
                }

                fixed_order_del = fb_chain.order(purchase.order_id)
                metered_order_del = mb_metered_chain.order(stream.order_id)
                fixed_delivered = fixed_order_del.state == "Delivered"
                metered_delivered = metered_order_del.state == "Delivered"

                if fixed_delivered:
                    fb_chain.close("confirm", purchase.order_id)
                if metered_delivered:
                    mb_metered_chain.close("confirm", stream.order_id)

                fixed_settled = fb_chain.order(purchase.order_id).state == "Settled"
                metered_settled = mb_metered_chain.order(stream.order_id).state == "Settled"

                # Cleanup any undelivered orders via refund ONLY AFTER recording failure status
                # so subsequent rounds start cleanly without altering this round's verdict.
                funded_delta = _funded_count(fb_chain) - funded_before
                spend_fixed = b_fixed_before - fb_chain.balance(fixed_buyer_key.address)
                spend_metered = b_metered_before - fb_chain.balance(metered_buyer_key.address)
                seller_delta = fb_chain.balance(seller_key.address) - seller_before
                maint_delta = fb_chain.balance(deployment.maintenance) - maint_before
                escrow_left = _escrow_total_balance(fb_chain)

                expected_metered_gross = (
                    METERED_INPUT_PRICE * len(METERED_PROMPT)
                    + METERED_OUTPUT_PRICE * len("".join(STREAM_PIECES))
                ) // 1000
                expected_fee_fixed = _fee_floor(FIXED_PRICE, is_market)
                expected_fee_metered = _fee_floor(expected_metered_gross, is_market)
                expected_total_fee = expected_fee_fixed + expected_fee_metered
                expected_total_gross = FIXED_PRICE + expected_metered_gross

                balances_conserved = (
                    escrow_left == 0
                    and spend_fixed == FIXED_PRICE
                    and spend_metered == expected_metered_gross
                    and spend_fixed + spend_metered == seller_delta + maint_delta
                    and seller_delta == expected_total_gross - expected_total_fee
                )
                fees_exact = maint_delta == expected_total_fee

                outcome = evaluate_round_outcome(
                    fixed_result=fixed_res,
                    metered_result=metered_res,
                    fixed_runs=backend.fixed_calls,
                    stream_runs=backend.stream_calls,
                    funded_delta=funded_delta,
                    fixed_delivered=fixed_delivered,
                    metered_delivered=metered_delivered,
                    fixed_settled=fixed_settled,
                    metered_settled=metered_settled,
                    warnings_delta=warn_delta,
                    balances_conserved=balances_conserved,
                    fees_exact=fees_exact,
                    sync_required=sync.required,
                    backend_sync=sync_snap,
                )
                outcomes.append(outcome)

                totals["fixed_runs"] += backend.fixed_calls
                totals["stream_runs"] += backend.stream_calls
                totals["funded_events"] += funded_delta
                totals["warn_not_committed"] += warn_delta["delivery_not_committed"]
                totals["warn_pending"] += warn_delta["delivery_pending"]
                totals["buyer_spend"] += spend_fixed + spend_metered
                totals["seller_net"] += seller_delta
                totals["fee"] += maint_delta
                totals["expected_fee"] += expected_total_fee
                totals["escrow_remaining"] = escrow_left
                if balances_conserved and fees_exact:
                    totals["conservation_ok"] += 1

            return aggregate_mode_results(mode, way, outcomes, totals)
    finally:
        prov_log.removeHandler(warn_handler)
        stream_log.removeHandler(warn_handler)
        if server is not None:
            server.stop()
        if store is not None:
            store.close()
        devchain.stop_anvil(anvil)


def run_acceptance(
    *,
    modes: list[str] | None = None,
    ways: list[str] | None = None,
    rounds: int = 2,
) -> dict[str, Any]:
    _require(type(rounds) is int and 1 <= rounds <= MAX_ROUNDS, f"rounds must be integer in 1..{MAX_ROUNDS}")
    mode_list = list(MODE_MAP.values()) if modes is None else modes
    way_list = ["market"] if ways is None else ways
    for m in mode_list:
        _require(m in MODE_ZH, "unknown mode")
    for w in way_list:
        _require(w in WAY_ZH, "unknown way")

    results = [
        _run_mode_on_way(mode, way, rounds)
        for way in way_list
        for mode in mode_list
    ]
    overall_ok = all(r["ok"] for r in results)
    return {
        "ok": overall_ok,
        "simulated": True,
        "local_anvil_only": True,
        "auto_retry_used": False,
        "rounds_per_mode": rounds,
        "results": results,
        "boundaries": [
            "仅使用本地回环 Anvil 模拟链、虚构账户、模拟 USDC 与合成后端，未修改任何交易源码。",
            "未启用自动重试或 sweeper 补偿掩盖失败；任何拒绝、告警、额外推理/付款或账目不平均判失败并返回非零退出码。",
            "natural_parallel 仅同步业务请求入口；synthetic_barrier_stress 额外在后端返回前对齐，用于区分自然复现与合成压力。",
            "输出仅含脱敏汇总统计，不包含地址、签名、订单号、交易哈希、逐单原始记录、密钥、日志或本地路径。",
        ],
    }


def render_zh(report: dict[str, Any]) -> str:
    lines = [
        "【卖家并行交付验收报告 · 仅本地合成模拟，无自动重试】",
        f"总体结果：{'通过' if report['ok'] else '失败'} | 每模式轮数：{report['rounds_per_mode']} | 启用自动重试：{report['auto_retry_used']}",
        "",
    ]
    for r in report["results"]:
        acc = r["accounting"]
        bs = r["backend_sync"]
        if bs["required"]:
            sync_text = f"后端同步成功 {bs['synchronized_rounds']}/{r['rounds']} 轮（失败 {bs['failed_sync_rounds']} 轮，状态={bs['status_counts']}）"
        elif r["mode_kind"] == "natural_parallel":
            sync_text = "后端同步=不适用（普通并行，仅入口同步）"
        else:
            sync_text = "后端同步=不适用（串行对照）"
        lines.append(f"- {r['label_zh']} / {r['way_zh']}：{'通过' if r['ok'] else '失败'}（{r['passed_rounds']}/{r['rounds']} 轮通过）")
        lines.append(f"  {sync_text}")
        lines.append(
            f"  每笔仅推理一次={r['inferences_per_order_exact']} | 无额外付款={r['no_extra_payments']} "
            f"| 告警(not_committed={r['warnings']['delivery_not_committed']}, pending={r['warnings']['delivery_pending']})"
        )
        lines.append(
            f"  买家净支出={acc['total_buyer_spend']} | 卖家净收入={acc['total_seller_net']} "
            f"| 实收手续费={acc['total_fee']}（预期={acc['expected_fee']}） | 托管余额={acc['escrow_remaining']} | 守恒={acc['exact_conservation']}"
        )
        if r["failure_reason_counts"]:
            lines.append(f"  失败原因计数={r['failure_reason_counts']}")
    lines.append("")
    lines.append("边界与限制：")
    for note in report["boundaries"]:
        lines.append(f"- {note}")
    return "\n".join(lines)


def _emit_error(message: str, want_json: bool) -> int:
    if want_json:
        print(_dumps_strict_json({"ok": False, "errors": [message]}))
    else:
        print(f"FAIL: {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv

    parser = _SanitizedArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("all", "serial", "natural", "stress"), default="all")
    parser.add_argument("--way", choices=("market", "direct", "both"), default="market")
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--list-modes", action="store_true")
    parser.add_argument("--json", action="store_true")

    try:
        args = parser.parse_args(raw_argv)
    except CheckError as exc:
        return _emit_error(str(exc), want_json)

    try:
        if args.list_modes:
            items = [{"cli": k, "mode": v, "label_zh": MODE_ZH[v]} for k, v in MODE_MAP.items()]
            if args.json:
                print(_dumps_strict_json({"ok": True, "modes": items}))
            else:
                for item in items:
                    print(f"{item['cli']}: {item['label_zh']}")
            return 0

        modes = list(MODE_MAP.values()) if args.mode == "all" else [MODE_MAP[args.mode]]
        ways = ["market", "direct"] if args.way == "both" else [args.way]
        report = run_acceptance(modes=modes, ways=ways, rounds=args.rounds)
        if args.json:
            print(_dumps_strict_json(report))
        else:
            print(render_zh(report))
        return 0 if report["ok"] else 1
    except CheckError as exc:
        return _emit_error(str(exc), want_json)
    except Exception:
        return _emit_error("internal delivery check error", want_json)


if __name__ == "__main__":
    raise SystemExit(main())
