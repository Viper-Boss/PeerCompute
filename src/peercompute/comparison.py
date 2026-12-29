"""Read-only buyer comparisons. Operator history, identity and provider claims stay distinct."""

import json
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib.resources import files
from math import isfinite

from . import counterparties, disputes, market, metering, nodes, worldid
from .buyer import BuyerError
from .compat import Incompatible
from .evidence import HOUR, pool_report, trade_signals
from .insights import (
    Segment,
    Trade,
    evaluate,
    forecast,
    market_order,
    snapshot,
    volume_bucket,
    sample,
)
from .metered import Tariff


def workload(info, now, capacity):
    """Whitelist small, fixed, comparable values. No arbitrary strings from the provider."""
    data = info.get("load")
    if not isinstance(data, dict):
        return {}
    when = data.get("observed_at")
    slots, used, kept = data.get("slots"), data.get("running"), data.get("reserved", 0)
    if (
        type(when) is not int
        or not -2 <= now - when <= 15
        or type(slots) is not int
        or slots != capacity
        or type(used) is not int
        or type(kept) is not int
        or not 0 <= used <= used + kept <= slots
        or type(data.get("queued")) is not int
        or data["queued"] != 0
        or (info.get("can_start") is True and used + kept == slots)
    ):
        return {}
    result = {"slots": slots, "running": used, "reserved": kept, "queued": 0, "reported_at": when}
    if "pool" in data:
        shared = data["pool"] if isinstance(data["pool"], dict) else {}
        limit, busy, held = shared.get("slots"), shared.get("running"), shared.get("reserved", 0)
        if (any(type(n) is not int for n in (limit, busy, held))
                or not (used <= busy <= busy + held <= limit <= 64 and kept <= held)
                or (info.get("can_start") is True and busy + held == limit)):
            return {}
        result["pool"] = {"slots": limit, "running": busy, "reserved": held}
    bound = data.get("free_within_s")
    if type(bound) is int and 0 < bound <= 86400 and info.get("can_start") is not True:
        result["free_within_s"] = bound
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
        "wait_seconds_p50",
        "end_to_end_seconds_p50",
    ):
        v = data.get(key)
        if type(v) in (int, float) and (0 < v or key == "wait_seconds_p50" and v == 0) and v < 1e9 and isfinite(v):
            result[key] = v
    count, until = data.get("samples_at_least"), data.get("sampled_until")
    if type(count) is int and 20 <= count <= 10_000 and type(until) is int and now - 125 <= until <= now + 2:
        result.update(samples_at_least=count, sampled_until=until)
    return result


def seats(info, now):
    """What a seller with several machines says about the seats they share, or {}. Checked for shape only."""
    data = info.get("fleet")
    if not isinstance(data, dict):
        return {}
    whole = lambda name, most: type(data.get(name)) is int and 0 <= data[name] <= most  # noqa: E731
    if not (whole("seats", 64) and whole("machines", 15) and whole("needed", 15) and whole("answering", data["machines"])
            and type(data.get("confirmed")) is bool and whole("as_of", now + 5)):
        return {}
    sure = data["confirmed"] and whole("free", data["seats"]) and now - data["as_of"] <= 15
    return {"seats": data["seats"], "machines": data["machines"], "needed": data["needed"], "answering": data["answering"],
            "confirmed": sure, "free": data["free"] if sure else None, "simulated": data.get("simulated") is True,
            "free_within_s": data["free_within_s"] if sure and whole("free_within_s", 2**31) else None,
            "as_of": data["as_of"], "age_s": max(0, now - data["as_of"])}


def streaming(info, now):
    """What a seller says about its streamed answers of the last day, or {}. Checked for shape only."""
    data = info.get("streaming")
    if not isinstance(data, dict):
        return {}
    count, until = data.get("samples_at_least"), data.get("sampled_until")
    if type(count) is not int or not 20 <= count <= 10**6 or type(until) is not int or not now - 90_000 <= until <= now + 5:
        return {}
    first, late = (n if type(n) is int and 0 <= n <= 10**7 else None for n in (data.get("first_ms_p50"), data.get("first_ms_p95")))

    def paces(said):
        half, slow = (n if type(n) in (int, float) and isfinite(n) and 0 < n < 10**7 else None
                      for n in (said.get("chars_per_s_p50"), said.get("chars_per_s_p5")))
        return {"chars_per_s_p50": half, "chars_per_s_p5": slow if None not in (half, slow) and slow <= half else None}

    windows = data.get("windows") if isinstance(data.get("windows"), list) else []
    return {"first_ms_p50": first, "first_ms_p95": late if None not in (first, late) and late >= first else None, **paces(data),
            "windows": [{"from": w["from"], **paces(w)} for w in windows[:5] if isinstance(w, dict) and type(w.get("from")) is int],
            "samples_at_least": count, "sampled_until": until}


WHY_WAIT = ("now", "loading", "seats", "other model", "unknown")


def queue(info, now):
    """What a seller foretells about the start of one more order and what it measured before, or {}. Shape only."""
    data = info.get("queue")

    def seconds(where, name):
        n = where.get(name)
        return n if type(n) in (int, float) and isfinite(n) and 0 <= n <= 86400 else None

    if not isinstance(data, dict) or type(data.get("observed_at")) is not int or not -2 <= now - data["observed_at"] <= 15:
        return {}
    usual, latest = seconds(data, "start_typical_s"), seconds(data, "start_within_s")
    result = {"start_typical_s": usual if None not in (usual, latest) and usual <= latest else None, "start_within_s": latest,
              "why": data["why"] if data.get("why") in WHY_WAIT else "unknown", "simulated": data.get("simulated") is True,
              "observed_at": data["observed_at"], "past": None}
    past = data.get("past")
    if isinstance(past, dict):
        count, until = past.get("samples_at_least"), past.get("sampled_until")
        kept = past.get("in_time_percent")
        if type(count) is int and 20 <= count <= 10**6 and type(until) is int and now - 90_000 <= until <= now + 5:
            result["past"] = {**{k: seconds(past, k) for k in ("foreseen_p50", "foreseen_p95", "wait_p50", "wait_p95")},
                              "in_time_percent": kept if type(kept) is int and 0 <= kept <= 100 else None,
                              "samples_at_least": count, "sampled_until": until}
    return result


def schedule(info, now):
    """For somebody about to buy: what is known about the start and the end of an order, and how it is known."""
    raw = info.get("load") if isinstance(info.get("load"), dict) else {}
    load = workload(info, now, raw.get("slots"))
    can_reserve = isinstance(info.get("reservations"), dict)
    start = {True: "a slot is free now", False: "no slot is free now"}.get(info.get("can_start"), "unknown")
    if load:
        busy = load["running"] + load["reserved"] >= load["slots"]
        start = "no slot is free now" if busy or start.startswith("no") else "a slot is free now"
    estimated = load.get("sample_state") == "estimated"
    return {
        "start": start,
        "reserved_for_you": "not yet; after you agree and before anything is paid" if can_reserve
                            else "no: this seller runs an earlier version",
        "slots": {k: load[k] for k in ("slots", "running", "reserved")} if load else None,
        "free_within_s": load.get("free_within_s"),
        "estimate": {"retry_after_s": load.get("retry_after_s"), "finish_s": load.get("estimated_finish_s"),
                     "slow_finish_s": load.get("slow_finish_s")} if estimated else None,
        "measured_by_seller": {
            **{k: load.get(k) for k in ("wait_seconds_p50", "backend_seconds_p50", "end_to_end_seconds_p50",
                                        "request_output_tokens_per_s_p50", "samples_at_least", "sampled_until")},
        } if "samples_at_least" in load else None,
        "machines": seats(info, now) or None,
        "ttft_ms": None,
        "reported_at": load.get("reported_at"),
    }


class History:
    """Finished orders of one chain at one block, over all market contracts, from the events alone.

    An order for a node counts for that node, and for its seller. One without a node counts for the seller only:
    which hardware did it is not known, and is not guessed.

    Orders paid by use count if they were confirmed in steps; those of the earlier rule never did. A rejection of such
    an order is left out once the buyer took it back or `reviewers`, whom this reader trusts, contradict it. However
    many entries there are about an order, it counts once at most.

    Orders of customers who are linked to the seller are marked, and then do not raise its score.
    """

    def __init__(self, chain, block, reviewers=(), evidence=()):
        self.trades, self.events = defaultdict(list), defaultdict(list)
        self.without_node, self.time = {}, None
        for contract in chain.markets():
            trades, events, self.time = snapshot(contract, block)
            for owner, found in trades.items():
                self.trades[owner] += found
            for owner, found in events.items():
                self.events[owner] += found
            if not contract.bound:
                self.without_node = trades
        if staged := chain.market().staged():
            known = {node: versions[0].seller for node, versions in nodes.read_nodes(chain.node_market(), block).items()
                     } if chain.deployment.node_market else {}
            cases = disputes.Register(chain, staged=True).cases(block) if chain.deployment.staged_disputes else {}
            over = {order for order, case in cases.items() if case.leaves_out(reviewers)}
            trades, events, self.time = snapshot(staged, block, over, known)
            for owner, found in events.items():
                self.events[owner] += found
            for owner, found in trades.items():
                self.trades[owner] += found
            with_node = {t.key for owner in trades if owner in known for t in trades[owner]}
            self.without_node = {**self.without_node, **{
                seller: self.without_node.get(seller, []) + [t for t in found if t.key not in with_node]
                for seller, found in trades.items() if seller not in known}}
        self.links = counterparties.Links(chain, block, self.time, self.trades, evidence, reviewers)

    def of(self, entry):
        """What a listing is judged by. A seller cannot hide a node's history by listing without the node."""
        owner, linked = entry.node or entry.seller, self.links.counted(entry.seller)
        return [replace(t, linked=True) if t.buyer in linked else t for t in self.trades[owner]], self.events[owner]

    def countable(self, entry):
        """Orders whose volume may be shown: those of a node, or those without one. As these never overlap,
        nobody can subtract one total from another to get at a small number that was withheld."""
        return self.trades[entry.node] if entry.node else self.without_node.get(entry.seller, [])

    def score(self, entry, certified=False, factor=1.0):
        return round(evaluate(self.of(entry)[0], (), self.time, verified=certified)["score"] * factor, 1)

    def record(self, owner, *, settled=True):
        """Bad ends are always counted, good ones only in numbers that give no single customer away."""
        counts = Counter(t.state for t in self.trades[owner])
        done = [t for t in self.trades[owner] if t.state == "Settled"]
        enough = len(done) >= 20 and len({t.buyer for t in done}) >= 10
        corrected = sum(state == "Corrected" for _, _, state in self.events[owner])
        return {"refunded": counts["Refunded"], "rejected": counts["Rejected"],
                **({"corrected_rejections": corrected} if corrected else {}),
                **({"settled": len(done) if enough else None} if settled else {})}


UNMEASURED = {"status": "unknown", "risk": {"factor": 1.0, "warning": False, "band": None}, "hours": []}


class Capacity:
    """Independent measurements, by node. Rebuilt from the chain and the evidence each time; nothing is stored.

    A node answers for every pool it was in during the last day, so neither another configuration nor another
    pool, let alone another name, leaves a measurement behind.
    """

    def __init__(self, chain, block, now, *, files=(), trust=None, reviewed=(), corrected=True):
        """chain: of the node market, or None without one."""
        self.known = nodes.read_nodes(chain, block) if chain else {}
        configs = market.pool_configs(chain, block) if chain else []
        self.account, self.trail = None, []
        if files:
            checked, self.account = metering.check(
                files, trust, configs, now, chain.deployment.nodes if chain else "", corrected, self.trail)
            reviewed = [*reviewed, *checked]
        self.pools, self.lately, self.flagged = {}, {}, defaultdict(set)
        declared = defaultdict(set)
        for versions in self.known.values():
            declared[versions[-1].pool].add(versions[-1].hardware)
        # Without one agreed declaration there is nothing to measure against; that must not go unnoticed.
        self.contradictory = {pool for pool, kinds in declared.items() if len(kinds) > 1}
        first = now // HOUR * HOUR - 24 * HOUR
        for node, versions in self.known.items():
            self.lately[node] = [v.pool for v in versions if v.until is None or v.until > first]
            for pool in {v.pool for v in versions}:
                if pool not in self.pools:
                    self.pools[pool] = pool_report(pool, now, configs=configs, reviewed=reviewed, details=True)
                if self.pools[pool]["risk"]["factor"] < 1:
                    self.flagged[versions[0].seller].add(pool)

    def of(self, node):
        """Report and pool that decide for a node: the current pool, unless another one weighs more."""
        if node is None:
            return UNMEASURED, None
        current = self.known[node][-1].pool
        worst = min([current, *self.lately[node]], key=lambda p: (self.pools[p]["risk"]["factor"], p != current))
        return self.pools[worst], worst

    def factor(self, node):
        return self.of(node)[0]["risk"]["factor"]

    def view(self, node, raw):
        """The grounds for a score, for people: which hours, how much, what that did."""
        report, pool = self.of(node)
        hours, factor = report["hours"], report["risk"]["factor"]
        return {
            "status": report["status"],
            "simulated": self.account["simulated"] if self.account and hours else None,
            "complete_hours": len(hours),
            "above_capacity": [h for h in hours if h["ratio"] > 1],
            "pool": pool,
            "earlier_pool": bool(pool) and pool != self.known[node][-1].pool,
            "score_before": raw,
            "factor": factor,
            "score_after": round(raw * factor, 1),
            "rule": "3 hours of 24 at 2 times the conservative capacity: x 0.35; at 1.5 times: x 0.60",
        }


def _probe(service, entry):
    try:
        info = service.info(entry.listing.url, timeout=3)
        return market.readiness(entry, info), info, int(time.time())
    except (BuyerError, ConnectionError):
        return "unreachable", {}, int(time.time())


def _by_use(info, deployment):
    try:
        return Tariff.best(info, deployment)
    except Incompatible:
        return None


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
    countable=None,
    pool=None,
):
    credit = evaluate(trades, segments, now, verified=verified)
    if pool is not None:  # only independent measurements can lower a score, see evidence.pool_report
        credit["risk"] = {"hours": None, "peak": None, "status": pool["status"], **pool["risk"]}
        credit["score"] = round(credit["raw"] * pool["risk"]["factor"], 1)
    countable = trades if countable is None else countable
    finished = Counter(t.state for t in countable)
    counts = Counter(t.state for t in trades)
    summary = volume_bucket(countable, now - (now - 345600) % 604800 - 604800, now)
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
        "score_rule": credit["rule"],
        "raw": credit["raw"],
        "range": [round(n * credit["risk"]["factor"], 1) for n in credit["range"]],
        "performance": credit["performance"],
        "sparse": credit["sparse"],
        "sample": sample(trades),  # roughly, as the explanation of the score says it
        "missing": credit["missing"],
        "risk": credit["risk"],
        "parts": [round(100 * p, 1) for p in credit["parts"]],
        "new": not trades,
        "issues": sum(state != "Corrected" for _, _, state in events),
        "corrected": sum(state == "Corrected" for _, _, state in events),
        "weekly": summary,
        "refunds": counts["Refunded"],
        "rejections": counts["Rejected"],
        "settled_percent": round(100 * finished["Settled"] / len(countable), 1) if summary else None,
        "recent_events": [
            {"block": b, "index": i, "state": s} for b, i, s in sorted(events, reverse=True)[:6]
        ],
    }


def compare(chain, service=None, *, model="", max_price=None, trust=None, evidence=(), reviewed=(), relay=None):
    """Take one chain snapshot. Default mode never contacts listings or requests a quote.

    trust: which verifiers of operators, and which meters, this buyer believes (worldid.Trust).
    evidence: metering.Evidence; only statements of trusted meters that fit the chain are used.
    reviewed: evidence.ReviewedHour that the caller has checked otherwise. What sellers say must never be passed
    here. Without either, capacity remains unknown.
    relay: relay.Relay, the simulated passing on of listings. It can only turn an available offer into one that is not.
    """
    block = chain.height()
    anchor = chain.w3.eth.get_block(block)
    history = History(chain, block, trust.reviewers if trust else (), evidence)
    now = history.time
    bound = chain.node_market() if chain.deployment.node_market else None
    capacity = Capacity(bound, block, now, files=evidence, trust=trust, reviewed=reviewed)
    known = capacity.known
    checked = worldid.certifications(bound, trust, block) if bound else {}
    board = [e for e in market.read_board(chain, block=block)[0] if e.state == "active"]
    candidates = market.choose(board, model, max_price)
    # A listing may assert any URL allowed by the local test network. Never follow it unless requested.
    if service is not None:
        with ThreadPoolExecutor(8) as pool:
            probed = list(pool.map(lambda e: _probe(service, e), candidates))
    else:
        probed = [("unchecked", {}, None) for _ in candidates]
    heard = [None] * len(candidates)
    if relay is not None and service is not None:
        heard = relay.look(candidates, [info for _, info, _ in probed], board)
        # Whoever is on the other side of the cut could not have answered.
        probed = [p if h["reached"] else ("cut off", {}, None) for p, h in zip(probed, heard, strict=True)]
    clock = int(time.time())
    rows = []
    signals = {}
    for e, (state, info, observed), passed_on in zip(candidates, probed, heard, strict=True):
        data = workload(info, clock, e.listing.capacity)
        if state == "available" and (
            ("load" in info and not data) or observed is None or not 0 <= clock - observed <= 15
        ):
            state = "stale"
        if state == "available" and passed_on and not passed_on["may_order"]:
            state = "unconfirmed"
        if e.expires_at <= now:
            continue
        current = known[e.node][-1] if e.node else None
        check = checked.get(e.node)
        trades, events = history.of(e)
        rows.append(
            _row(
                e.ref,
                e.listing.terms.model,
                e.price,
                e.revision,
                trades,
                events,
                now,
                state=state,
                load=data,
                verified=check is not None and check.status == "certified",
                countable=history.countable(e),
                pool=capacity.of(e.node)[0],
            )
        )
        if e.seller not in signals:
            signal = trade_signals(history.trades, e.seller, now)
            signals[e.seller] = [k for k in ("concentrated", "reciprocal") if signal[k] is True]
        rows[-1].update(expires_at=e.expires_at, observed_at=observed, signals=signals[e.seller],
                        stable=e.stable, scope="node" if e.node else "seller")
        if passed_on:
            rows[-1]["relay"] = passed_on
        if pace := streaming(info, clock):
            rows[-1]["streaming"] = pace
        if waits := queue(info, clock):
            rows[-1]["queue"] = waits
        if shared := seats(info, clock):
            rows[-1]["fleet"] = shared
        if info and (tariff := _by_use(info, chain.deployment)):
            rows[-1]["metered"] = tariff.public()
        rows[-1]["pricing"] = market.price_view(e)
        rows[-1]["evidence"] = capacity.view(e.node, rows[-1]["raw"])
        if capacity.flagged[e.seller] - set(capacity.lately.get(e.node, ())):
            # Nobody knows whether the same hardware is at work here, so this lowers no score.
            rows[-1]["signals"] = [*signals[e.seller], "other_pool"]
        if current and current.pool in capacity.contradictory:
            rows[-1]["signals"] = [*rows[-1]["signals"], "contradictory_pool"]
        if check:
            rows[-1].update(identity_mode="verified" if check.environment == "production" else "mock",
                            identity_status=check.status, identity_expires_at=check.expires_at)
        if current:
            declared, seller = current.hardware, history.record(e.seller, settled=False)
            rows[-1]["hardware"] = {
                "node": e.node,
                "configuration": current.version,
                "since": current.since,
                "pool": current.pool,
                "pool_listings": sum(
                    c.node is not None and known[c.node][-1].pool == current.pool for c in board),
                "declared": declared and {k: _label(v) if type(v) is str else v
                                          for k, v in declared.model_dump(exclude={"version"}).items()},
                "seller_refunds": seller["refunded"],
                "seller_rejections": seller["rejected"],
            }
    if chain.w3.eth.get_block(block)["hash"] != anchor["hash"]:
        raise ValueError("market snapshot changed, retry")
    ranked = market_order(rows)
    return {
        "demo": False,
        "block": block,
        "timestamp": now,
        "scope": "node, or seller without one",
        "evidence": capacity.account,
        "without_a_price": sum(e.price is None for e in board),
        "unpriced": [{"node": e.ref, "model": _label(e.listing.terms.model), "pricing": market.price_view(e)} for e in board if e.price is None],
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
            "reserved": 0,
            "wait_seconds_p50": round(behind * 1.4, 1),
            "end_to_end_seconds_p50": round(behind * 1.4 + 512 / speed + 1.1, 2),
            "samples_at_least": 20,
            "sampled_until": now,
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


def exact(report):
    """Amounts as text, since a browser would round large numbers."""
    data = {**report, "rows": []}
    for row in report["rows"]:
        clean = {**row, "price": str(row["price"]), "fee": str(row["fee"])}
        if "pricing" in row:
            clean["pricing"] = {k: str(v) if k in market.PRICES and v is not None else v
                                for k, v in row["pricing"].items()}
        if row["weekly"]:
            clean["weekly"] = {**row["weekly"], "volume": str(row["weekly"]["volume"])}
        data["rows"].append(clean)
    return data


def render(report):
    page = files("peercompute").joinpath("comparison.html").read_text(encoding="utf-8")
    # The JSON is data, never HTML. Eliminate HTML end tags and retain exact integer amounts.
    payload = json.dumps(exact(report), allow_nan=False, ensure_ascii=True, separators=(",", ":")).replace(
        "<", "\\u003c"
    )
    return page.replace("%%REPORT%%", payload)
