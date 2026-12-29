"""PeerCompute v0.1 buyer-side reference. One node, one service tier, one asset per snapshot.
Inputs come from a trusted, finalized replay. No external calls or identity proofs are accepted here.
"""

import itertools
from collections import defaultdict
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from math import fsum, isfinite, sqrt


@dataclass(frozen=True)
class Trade:
    key: str  # chain/escrow/orderId
    buyer: str  # ephemeral internal grouping only
    state: str
    gross: int  # asset base units
    closed: int  # timestamp
    quality: bool | None = None  # comparable independent benchmark
    ttft: int | None = None  # trusted first-token ms, same task class
    linked: bool = False  # the seller itself did business with this buyer the other way, see counterparties.py


@dataclass(frozen=True)
class Rule:
    """How much one customer can move a score, and how much evidence it takes to leave the neutral middle."""

    cap: float  # most orders' worth of evidence from one customer, relative to its newest order
    prior: float  # orders' worth of neutral evidence that everybody starts with
    linked_help: bool  # whether customers linked to the seller can raise the score


# Rule 1 was used until T20. It stays, so that a score of that time can still be computed and explained.
# The numbers of rule 2 were chosen on development seeds and then fixed: see scripts/rating_guard.py.
RULES = {1: Rule(3, 10, True), 2: Rule(2, 10, False)}
RULE = 2


def canonical(trades, now):
    seen = {}
    for t in trades:
        if not t.key or not t.buyer or t.state not in ("Settled", "Rejected", "Refunded"):
            raise ValueError("require a finalized trade")
        if type(t.closed) is not int or not 0 <= t.closed <= now or type(t.gross) is not int or t.gross <= 0:
            raise ValueError("invalid timestamp or principal")
        if t.quality is not None and type(t.quality) is not bool:
            raise ValueError("invalid check")
        if t.ttft is not None and (type(t.ttft) is not int or t.ttft <= 0):
            raise ValueError("invalid latency")
        if seen.setdefault(t.key, t) != t:
            raise ValueError("conflicting order history")
    return [seen[k] for k in sorted(seen)]


def estimate(rows, now, value, rule=RULES[RULE]):
    """One customer is one voice, however many orders it splits its business into."""
    groups, linked = defaultdict(list), {t.buyer for t in rows if t.linked and not rule.linked_help}
    for t in rows:
        x = value(t)
        if x is not None:
            groups[t.buyer].append((2 ** (-(now - t.closed) / 7776000), x))
    # The cap is relative to the newest observation.
    weights, wins, held = [], [], []
    for buyer, obs in groups.items():
        total = fsum(w for w, _ in obs)
        if not total:
            continue
        good = fsum(w * x for w, x in obs) / total
        mass = min(total, rule.cap * max(w for w, _ in obs))
        if buyer in linked:
            held.append((good, mass))
            continue
        weights.append(mass)
        wins.append(mass * good)
    # Linked ones count as far as they lower the result, the worst first. So a link never helps: not by what such a
    # customer says, and not by making it disappear, or a seller could send coins to whoever rejected an answer.
    for good, mass in sorted(held):
        if good >= (rule.prior / 2 + fsum(wins)) / (rule.prior + fsum(weights)):
            break
        weights.append(mass)
        wins.append(mass * good)
    n = fsum(weights)
    return (rule.prior / 2 + fsum(wins)) / (rule.prior + n), n


def rating(trades, now, *, verified=False, target_ms=1000, rule=RULE):
    """verified must be resolved by independent verifier at snapshot time, never a listing field."""
    if type(verified) is not bool or type(target_ms) is not int or target_ms <= 0:
        raise ValueError("invalid verifier result or service target")
    rows, by = canonical(trades, now), RULES[rule]

    def rate(excluded):
        return lambda t: None if t.state == excluded else int(t.state == "Settled")

    metrics = [
        rate("Rejected"),
        rate("Refunded"),
        lambda t: None if t.state == "Refunded" else t.quality,
        lambda t: None if t.state == "Refunded" or t.ttft is None else int(t.ttft <= target_ms),
    ]
    (c, d, q, l), mass = zip(*(estimate(rows, now, m, by) for m in metrics))
    base = 40 * c + 20 * d + 20 * q + 15 * l
    _, history = estimate(rows, now, lambda t: 1, by)
    # Of the two parts that the chain knows about: nine times in ten the record would come out in this range.
    spread = 1.645 * sqrt(sum((weight * weight * p * (1 - p) / (by.prior + n + 1)) for weight, p, n in ((40, c, mass[0]), (20, d, mass[1]))))
    return {
        "rule": rule,
        "range": (round(max(0.0, base - spread) + 5 * verified, 1), round(min(95.0, base + spread) + 5 * verified, 1)),
        "score": round(base + 5 * verified, 1),
        "performance": round(base * 100 / 95, 1),
        "verified": verified,
        "parts": (c, d, q, l),
        "mass": mass,
        "history": history,
        "sparse": history < 10,
        "missing": [m for m, n in zip("CDQL", mass) if n == 0],
    }


def market_order(items):
    """The caller supplies only eligible quotes with score recalculated from verified inputs."""
    return sorted(items, key=lambda i: (not i["verified"], -i["score"], i["price"], i.get("stable") or i["node"]))


HOW_MANY = ((0, "0"), (19, "1-19"), (49, "20-49"), (99, "50-99"), (499, "100-499"))
HOW_MANY_BUYERS = ((0, "0"), (9, "1-9"), (19, "10-19"), (49, "20-49"), (99, "50-99"))


def span(n: int, steps=HOW_MANY) -> str:
    """Roughly how many. Exact small numbers would help to find single customers."""
    return next((name for most, name in steps if n <= most), f"{steps[-1][0] + 1}+")


def sample(trades) -> dict:
    return {"orders": span(len(trades)), "buyer_addresses": span(len({t.buyer for t in trades}), HOW_MANY_BUYERS)}


def volume_bucket(trades, start, now):
    """One complete non-overlapping UTC calendar week. No free-form range or cumulative differencing.
    Privacy guard for the summary only. Cannot hide public transaction data.
    """
    week = 604800
    if (start - 345600) % week or start + week > now:
        raise ValueError("need one complete ISO week")
    rows = [t for t in canonical(trades, now) if start <= t.closed < start + week and t.state == "Settled"]
    if len(rows) < 20 or len({r.buyer for r in rows}) < 10:
        return None
    return {"settled": len(rows), "volume": sum(r.gross for r in rows)}


def snapshot(chain, block, corrected=frozenset(), nodes=None):
    """Replay a single escrow at one pinned block. Rebuild from source on every invocation.
    Buyer addresses stay in memory for contribution caps. Orders for a node are listed under the seller and
    under the node that the contract recorded when they were paid; others only under the seller.
    Orders paid by use name their node themselves: it counts if it belongs to the seller, who is `nodes[node]`.
    corrected: rejections that are over. They stay among the events, marked as such, and are no trade any more.
    """
    from .protocol import CHAIN_ID, STATES, fee_on

    w3, esc = chain.w3, chain.escrow
    if w3.eth.chain_id != CHAIN_ID or esc.address != chain.deployment.escrow:
        raise ValueError("local demo escrow only")
    anchor = w3.eth.get_block(block)
    groups, history, dates = defaultdict(list), defaultdict(list), {}

    def logs(event):
        entries = {}
        for log in event.get_logs(from_block=0, to_block=block):
            key = bytes(log["args"]["orderId"])
            if key in entries and entries[key] != log:
                raise ValueError("conflicting escrow events")
            entries[key] = log
        return entries

    funds = logs(esc.events.Funded)
    payouts = logs(esc.events.FeePaid) if chain.fee_bps else {}
    bound = logs(esc.events.Bound) if chain.bound else None
    placed = logs(esc.events.Placed) if nodes is not None else None
    if bound is not None and any(
        k not in bound or bound[k]["transactionHash"] != f["transactionHash"] for k, f in funds.items()
    ):
        raise ValueError("order without its node")
    for key, e in logs(esc.events.Closed).items():
        a = e["args"]
        if key not in funds:
            raise ValueError("missing funding event")
        f = funds[key]["args"]
        seller, amount = f["seller"], f["amount"]
        state = STATES[a["state"]]
        gross = {"Settled": amount, "Refunded": 0, "Rejected": amount // 2}.get(state)
        if placed is not None and state in ("Settled", "Rejected"):  # what was used, which the contract worked out
            gross = amount - a["toBuyer"]
        if gross is None or gross < 0 or amount - gross != a["toBuyer"]:
            raise ValueError("invalid outcome")
        fee = fee_on(gross, chain.fee_bps)
        if gross - fee != a["toSeller"]:
            raise ValueError("settlement mismatch")
        if chain.fee_bps and gross:
            p = payouts.pop(key, None)
            if (
                p is None
                or p["transactionHash"] != e["transactionHash"]
                or p["args"]["maintenance"] != chain.maintenance
                or p["args"]["gross"] != gross
                or p["args"]["fee"] != fee
            ):
                raise ValueError("fee event mismatch")
        number = e["blockNumber"]
        if number not in dates:
            dates[number] = w3.eth.get_block(number)["timestamp"]
        order_id = f"{CHAIN_ID}/{esc.address}/{key.hex()}"
        node = "0x" + bytes((bound or placed)[key]["args"]["node"]).hex() if bound or placed else None
        worth = max(1, gross) if placed is not None and state != "Refunded" else amount
        for owner in (seller, *((node,) if bound or placed and nodes.get(node) == seller else ())):
            if state == "Rejected" and "0x" + key.hex() in corrected:
                history[owner].append((number, e["logIndex"], "Corrected"))
                continue
            groups[owner].append(Trade(order_id, f["buyer"], state, worth, dates[number]))
            if state != "Settled":
                history[owner].append((number, e["logIndex"], state))
    if payouts:
        raise ValueError("unexpected fee event")
    if w3.eth.get_block(block)["hash"] != anchor["hash"]:
        raise ValueError("chain changed, rebuild")
    return groups, history, anchor["timestamp"]


def read_escrow(chain, seller, block):
    groups, events, now = snapshot(chain, block)
    return canonical(groups[seller], now), sorted(events[seller]), now


def seller_summary(chain, seller):
    """Of a seller, or in the node market of a node. A rejection is a unilateral decision."""
    block = chain.height()
    trades, events, now = read_escrow(chain, seller, block)
    last_week = now - (now - 345600) % 604800 - 604800
    r = rating(trades, now)
    return {
        "scope": "node" if chain.bound else "seller, market" if chain.fee_bps else "seller, direct",
        "block": block,
        "chain_id": chain.deployment.chain_id,
        "escrow": chain.deployment.escrow,
        "asset": chain.deployment.token,
        "score": r["score"] if trades else None,
        "score_rule": r["rule"],
        "low_evidence": r["sparse"],
        "missing": [
            k
            for k, label in (
                ("settled vs refunded", "C"),
                ("settled vs rejected", "D"),
                ("quality", "Q"),
                ("time to first token", "L"),
            )
            if label in r["missing"]
        ]
        + ["identity", "GPU metering"],
        "last_week_start_utc": last_week,
        "last_week_base_units": volume_bucket(trades, last_week, now),
        "adverse_events": [{"block": b, "log_index": i, "state": s} for b, i, s in events],
        "note": "Rejection is unilateral. Public chain data can reveal addresses and amounts. Null volume is withheld.",
    }


@dataclass(frozen=True)
class Segment:
    start: int
    end: int
    cards: int
    ceiling: float | None  # independent, matched aggregate output/s/card
    generated: int  # unique new output only, no replay, partitioned by generation time
    attested: bool  # trusted adapter checks hardware, workload, and usage


@dataclass(frozen=True)
class Output:
    # Canonical generation chunk ID across retries/listings, from trusted local metering.
    chunk: str
    at: int
    tokens: int
    cached: bool
    checked: bool


def meter(schedule, outputs):
    """Map distinct output chunks to disjoint capacity segments of a single pool.
    'at' describes generation, not settlement. Reject conflicts instead of counting twice.
    A complete feed and independent checks are external requirements.
    """
    spans = sorted(schedule, key=lambda s: s.start)
    if any(s.generated != 0 for s in spans) or any(a.end > b.start for a, b in itertools.pairwise(spans)):
        raise ValueError("need empty nonoverlapping schedule")
    seen = {}
    totals = [0] * len(spans)
    valid = [s.attested for s in spans]
    for o in outputs:
        if (
            not o.chunk
            or type(o.at) is not int
            or type(o.tokens) is not int
            or o.tokens < 0
            or type(o.cached) is not bool
            or type(o.checked) is not bool
        ):
            raise ValueError("invalid output evidence")
        if o.chunk in seen:
            if seen[o.chunk] != o:
                raise ValueError("conflicting output evidence")
            continue
        seen[o.chunk] = o
        for i, s in enumerate(spans):
            if s.start <= o.at < s.end:
                valid[i] &= o.checked
                if not o.cached and o.checked:
                    totals[i] += o.tokens
                break
        else:
            raise ValueError("missing capacity history")
    return [Segment(s.start, s.end, s.cards, s.ceiling, totals[i], valid[i]) for i, s in enumerate(spans)]


def assess(segments, now):
    """One resource pool across all listings. Require complete, comparable hourly coverage.
    Input segments split at UTC hour and hardware / benchmark changes. No extrapolation.
    """
    stop = now // 3600 * 3600
    hours = defaultdict(set)
    for s in segments:
        if (
            type(s.start) is not int
            or type(s.end) is not int
            or s.end <= s.start
            or s.start // 3600 != (s.end - 1) // 3600
            or type(s.generated) is not int
            or not 0 <= s.generated < 2**128
            or type(s.cards) is not int
            or not 1 <= s.cards < 2**32
            or type(s.attested) is not bool
            or (
                s.ceiling is not None
                and (type(s.ceiling) not in (int, float) or not 1e-9 <= s.ceiling <= 1e15)
            )
        ):
            raise ValueError("invalid segment")
        if stop - 86400 <= s.start < stop:
            hours[s.start // 3600 * 3600].add(s)
    ratios, found = [], []
    for h, parts in sorted(hours.items()):
        cursor = h
        capacity = 0
        actual = 0
        for s in sorted(parts, key=lambda p: p.start):
            if s.start != cursor or not s.attested or s.ceiling is None:
                break
            cursor = s.end
            capacity += s.cards * (s.end - s.start) * s.ceiling
            actual += s.generated
        else:
            if cursor == h + 3600:
                ratios.append(actual / (1.25 * capacity))
                found.append((h, ratios[-1]))
    severe = sum(r >= 2 for r in ratios)
    elevated = sum(r >= 1.5 for r in ratios)
    factor = 0.35 if severe >= 3 else 0.60 if elevated >= 3 else 1.0
    return {
        "factor": factor,
        "hours": len(ratios),
        "high": severe,
        "raised": elevated,
        "peak": max(ratios, default=None),
        "incomplete": 24 - len(ratios),
        "warning": any(r > 1 for r in ratios),
        "by_hour": found,
    }


def evaluate(trades, segments, now, **params):
    result = rating(trades, now, **params)
    risk = assess(segments, now)
    return dict(result, raw=result["score"], risk=risk, score=round(result["score"] * risk["factor"], 1))


def forecast(active, waiting, order, *, slots, typical, slow, deadline, age=0):
    """FCFS on equivalent slots. Inputs are estimates in seconds or remaining work tokens.
    Waiting jobs and the prospective order are (prefill seconds, estimated output tokens).
    Rates per slot at full concurrency, not the machine-wide benchmark. No reservation.
    """

    def number(x):
        return type(x) in (int, float) and isfinite(x) and x >= 0

    if (
        type(slots) is not int
        or slots < 1
        or len(active) > slots
        or not all(number(v) for v in (deadline, age, *active))
        or not all(number(p) and number(t) for p, t in [*waiting, order])
    ):
        raise ValueError("invalid scheduler snapshot")
    if age > 15 or typical is None or slow is None:
        return {"status": "unknown"}
    if not number(typical) or not number(slow) or not 0 < slow <= typical:
        raise ValueError("invalid full-load throughput")

    def run(rate):
        free = [remaining / rate for remaining in active] + [0.0] * (slots - len(active))
        heapify(free)
        for prefill, tokens in waiting:
            heappush(free, heappop(free) + prefill + tokens / rate)
        return free[0], free[0] + order[0] + order[1] / rate

    start, finish = run(typical)
    late, limit = run(slow)
    status = "deadline_risk" if limit > deadline else "queue" if late > 0 else "ready"
    return {
        "status": status,
        "wait": start,
        "slow_wait": late,
        "finish": finish,
        "slow_finish": limit,
        "running": len(active),
        "ahead": len(waiting),
    }


def telemetry(elapsed, output, *, first=None, last=None, window=None, total=None):
    """Local monotonic deltas in seconds. No first-token estimate from a nonstreaming reply."""
    if not isfinite(elapsed) or elapsed <= 0 or type(output) is not int or output < 0:
        raise ValueError("invalid end-to-end observation")
    if (first is None) != (last is None) or (first is not None and not 0 <= first <= last <= elapsed):
        raise ValueError("invalid token timing")
    if (window is None) != (total is None) or (
        window is not None and (not isfinite(window) or window <= 0 or type(total) is not int or total < 0)
    ):
        raise ValueError("invalid throughput window")
    return {
        "elapsed": elapsed,
        "ttft": first,
        "effective": output / elapsed,
        "decode": (output - 1) / (last - first) if output > 1 and last is not None and last > first else None,
        "aggregate": total / window if window is not None else None,
    }
