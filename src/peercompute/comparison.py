"""Read-only buyer comparisons. Operator history, identity and provider claims stay distinct."""

import json
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from math import isfinite

from . import market
from .buyer import BuyerError
from .evidence import trade_signals
from .insights import (
    Segment,
    Trade,
    evaluate,
    forecast,
    market_order,
    snapshot,
    volume_bucket,
)


def workload(info, now, capacity):
    """Whitelist small, fixed, comparable values. No arbitrary strings from the provider."""
    data = info.get("load")
    if not isinstance(data, dict):
        return {}
    when = data.get("observed_at")
    slots, used = data.get("slots"), data.get("running")
    if (
        type(when) is not int
        or not -2 <= now - when <= 15
        or type(slots) is not int
        or slots != capacity
        or type(used) is not int
        or not 0 <= used <= slots
        or type(data.get("queued")) is not int
        or data["queued"] != 0
        or (info.get("can_start") is True and used == slots)
    ):
        return {}
    result = {"slots": slots, "running": used, "queued": 0, "reported_at": when}
    sample = data.get("sample_state")
    if sample in ("insufficient", "descriptive", "estimated"):
        result["sample_state"] = sample
    reference = data.get("reference_tokens")
    if type(reference) is int and 0 < reference < 2**53:
        result["reference_tokens"] = reference
    if sample == "estimated" and type(data.get("deadline_risk")) is bool:
        result["deadline_risk"] = data["deadline_risk"]
        for k, slow_key in (("retry_after_s", "slow_retry_after_s"), ("estimated_finish_s", "slow_finish_s")):
            a, b = data.get(k), data.get(slow_key)
            if type(a) is int and type(b) is int and 0 < a <= b <= 604800:
                result[k] = a
                result[slow_key] = b
    if sample not in ("estimated", "descriptive"):
        return result
    for key in (
        "backend_seconds_p50",
        "backend_seconds_p95",
        "request_output_tokens_per_s_p50",
        "completed_output_tokens_per_s",
    ):
        v = data.get(key)
        if type(v) in (int, float) and 0 < v < 1e9 and isfinite(v):
            result[key] = v
    return result


def _probe(service, entry):
    try:
        info = service.info(entry.listing.url, timeout=3)
        return market.readiness(entry, info), info, int(time.time())
    except (BuyerError, ConnectionError):
        return "unreachable", {}, int(time.time())


def _label(text):
    return "".join(c if unicodedata.category(c)[0] != "C" else " " for c in text)[:100]


def _row(
    node,
    model,
    price,
    revision,
    trades,
    events,
    now,
    *,
    verified=False,
    segments=(),
    state="unchecked",
    load=None,
):
    credit = evaluate(trades, segments, now, verified=verified)
    counts = Counter(t.state for t in trades)
    summary = volume_bucket(trades, now - (now - 345600) % 604800 - 604800, now)
    # Do not export order keys, buyers, internal identifiers, individual usage or free text.
    return {
        "node": node,
        "model": _label(model),
        "price": price,
        "revision": revision,
        "fee": price // 100,
        "state": state,
        "load": load or {},
        "verified": verified,
        "identity_mode": "mock" if verified else None,
        "identity_expires_at": None,
        "signals": [],
        "score": credit["score"],
        "raw": credit["raw"],
        "performance": credit["performance"],
        "sparse": credit["sparse"],
        "missing": credit["missing"],
        "risk": credit["risk"],
        "parts": [round(100 * p, 1) for p in credit["parts"]],
        "new": not trades,
        "issues": len(events),
        "weekly": summary,
        "refunds": counts["Refunded"],
        "rejections": counts["Rejected"],
        "settled_percent": round(100 * counts["Settled"] / len(trades), 1) if summary else None,
        "recent_events": [
            {"block": b, "index": i, "state": s} for b, i, s in sorted(events, reverse=True)[:6]
        ],
    }


def compare(chain, service=None, *, model="", max_price=None):
    """Take one chain snapshot. Default mode never contacts listings or requests a quote."""
    block = chain.height()
    anchor = chain.w3.eth.get_block(block)
    groups, events, now = snapshot(chain, block)
    candidates = market.choose(market.read_board(chain, block=block)[0], model, max_price)
    # A listing may assert any URL allowed by the local test network. Never follow it unless requested.
    if service is not None:
        with ThreadPoolExecutor(8) as pool:
            probed = list(pool.map(lambda e: _probe(service, e), candidates))
    else:
        probed = [("unchecked", {}, None) for _ in candidates]
    clock = int(time.time())
    rows = []
    signals = {}
    for e, (state, info, observed) in zip(candidates, probed, strict=True):
        data = workload(info, clock, e.listing.capacity)
        if state == "available" and (
            ("load" in info and not data) or observed is None or not 0 <= clock - observed <= 15
        ):
            state = "stale"
        if e.expires_at <= now:
            continue
        rows.append(
            _row(
                e.ref,
                e.listing.terms.model,
                e.listing.price,
                e.revision,
                groups[e.seller],
                events[e.seller],
                now,
                state=state,
                load=data,
            )
        )
        if e.seller not in signals:
            signal = trade_signals(groups, e.seller, now)
            signals[e.seller] = [k for k in ("concentrated", "reciprocal") if signal[k] is True]
        rows[-1].update(expires_at=e.expires_at, observed_at=observed, signals=signals[e.seller])
    if chain.w3.eth.get_block(block)["hash"] != anchor["hash"]:
        raise ValueError("market snapshot changed, retry")
    ranked = market_order(rows)
    return {
        "demo": False,
        "block": block,
        "timestamp": now,
        "scope": "seller",
        "rows": sorted(ranked, key=lambda r: r["state"] not in ("available", "unchecked")),
    }


def demo():
    """All observations below are synthetic. They describe no real GPU or World ID proof."""
    now = 1741564800  # Monday, UTC
    rows = []
    for name, price, n, ok, refund, checked, slow, verified, running, slots, behind, speed, ratio in [
        ("Aurora", 250000, 218, 213, 3, 210, 9, True, 3, 4, 0, 87, 0.72),
        ("Boreal", 190000, 96, 90, 3, 88, 19, True, 4, 4, 3, 65, 0.84),
        ("Cedar", 160000, 73, 69, 3, 68, 18, True, 2, 3, 0, 104, 2.3),
        ("Delta", 210000, 362, 358, 3, 356, 9, False, 2, 4, 0, 99, 0.91),
        ("Ember", 140000, 3, 3, 0, 3, 0, False, 2, 2, 0, 50, None),
        ("Flint", 120000, 65, 43, 14, 48, 25, False, 2, 2, 8, 30, 1.63),
    ]:
        trades = []
        events = []
        for i in range(n):
            result = "Settled" if i < ok else "Refunded" if i < ok + refund else "Rejected"
            if result != "Settled":
                events.append((42000 + i * 3, 1, result))
            trades.append(
                Trade(
                    str(i),
                    str(i % 109),
                    result,
                    price,
                    now - 550000 + i * 1000,
                    i < checked,
                    1600 if i < slow else 400,
                )
            )
        spans = (
            []
            if ratio is None
            else [
                Segment(
                    now - (i + 1) * 3600,
                    now - i * 3600,
                    1,
                    1000,
                    round(4500000 * (ratio if i < 3 else 0.71)),
                    True,
                )
                for i in range(24)
            ]
        )
        load = {
            "slots": slots,
            "running": running,
            "queued": behind,
            "request_output_tokens_per_s_p50": speed,
            "completed_output_tokens_per_s": round(speed * running * 0.92, 1),
            "backend_seconds_p50": round(512 / speed + 0.6, 2),
            "backend_seconds_p95": round(512 / speed * 1.5 + 1, 2),
        }
        r = _row(
            name,
            "Simulated · 8B",
            price,
            1,
            trades,
            events,
            now,
            verified=verified,
            segments=spans,
            state="queue" if running == slots else "available",
            load=load,
        )
        r["plans"] = [
            forecast(
                [300 + 100 * k for k in range(running)],
                [(0.6, 512)] * behind,
                (0.6, tokens),
                slots=slots,
                typical=speed,
                slow=speed * 0.66,
                deadline=30,
            )
            for tokens in (256, 512, 1024, 2048)
        ]
        if name == "Flint":
            r["signals"] = ["concentrated", "reciprocal"]
        rows.append(r)
    return {"demo": True, "block": None, "timestamp": now, "scope": "synthetic", "rows": market_order(rows)}


def render(report):
    page = files("peercompute").joinpath("comparison.html").read_text(encoding="utf-8")
    # The JSON is data, never HTML. Eliminate HTML end tags and retain exact integer amounts.
    data = {**report, "rows": []}
    for row in report["rows"]:
        clean = {**row, "price": str(row["price"]), "fee": str(row["fee"])}
        if row["weekly"]:
            clean["weekly"] = {**row["weekly"], "volume": str(row["weekly"]["volume"])}
        data["rows"].append(clean)
    payload = json.dumps(data, allow_nan=False, ensure_ascii=True, separators=(",", ":")).replace(
        "<", "\\u003c"
    )
    return page.replace("%%REPORT%%", payload)
