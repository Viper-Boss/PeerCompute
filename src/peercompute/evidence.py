"""Local evidence boundary for buyer-side risk indicators. No network or persistent state.

Finalized configuration bindings and independently checked complete meter slices must
come from trusted local adapters. Never unpack seller JSON into that evidence channel.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from itertools import chain

from .insights import Output, Segment, assess, canonical, meter

HOUR = 3600
WEEK = 7 * 24 * HOUR


def trade_signals(groups, seller: str, now: int) -> dict:
    """Previous completed UTC week. Output is deliberately coarse and does not change a score."""
    start = now - (now - 345600) % WEEK - WEEK
    by_account = defaultdict(list)
    for account, trades in groups.items():
        by_account[account.casefold()].append(trades)
    owner = seller.casefold()

    def buyers(account):
        return Counter(
            row.buyer.casefold()
            for row in canonical(chain.from_iterable(by_account[account]), now)
            if row.state == "Settled"
            and start <= row.closed < start + WEEK
            and row.buyer.casefold() != account
        )

    orders = buyers(owner)
    total = orders.total()
    if total < 20 or len(orders) < 10:
        return {"status": "insufficient", "concentrated": None, "reciprocal": None}
    matched = [min(count, buyers(peer)[owner]) for peer, count in orders.items() if peer in by_account]
    return {
        "status": "sampled",
        "concentrated": 2 * max(orders.values()) >= total,
        "reciprocal": sum(n > 0 for n in matched) >= 3 and 10 * sum(matched) >= 3 * total,
    }


@dataclass(frozen=True)
class PoolConfig:
    """Historical binding. Profile identifies the complete comparable inference workload."""

    pool: str
    version: str
    start: int
    end: int
    cards: int
    profile: str
    listings: frozenset[str]
    workloads: tuple[str, ...] = ()  # one for each model, if several are sold on this hardware


@dataclass(frozen=True)
class Chunk:
    """A generation, identified across retries and aliases by the metering source."""

    pool: str
    listing: str
    version: str
    key: str
    at: int
    tokens: int
    cached: bool = False


@dataclass(frozen=True)
class ReviewedHour:
    """Independent audit of the full intersection of one clock hour and one configuration.

    The ceiling is *aggregate* generated output tokens per second per card under the
    matching workload. An absent record does not mean zero output.
    """

    hour: int
    config: PoolConfig
    ceiling: float
    outputs: frozenset[Chunk]
    workload: str = ""  # one of `config.workloads`, if this is only about the output of one model


def _together(checks, config) -> tuple[float, list[Chunk]] | None:
    """Ceiling and output of one hour, or None if it is not known completely and without contradiction.

    Several models on one card share its time, and a small one writes faster than a big one. So the output of each
    counts by the share of its own ceiling: half of what the one can and half of what the other can is a full card."""
    by_model = {c.workload: c for c in checks}
    if len(by_model) != len(checks) or any(
        type(c.ceiling) not in (int, float) or not 1e-9 <= c.ceiling <= 1e15 for c in checks
    ):
        return None
    if set(by_model) == {""}:
        return by_model[""].ceiling, list(by_model[""].outputs)
    if set(by_model) != set(config.workloads) or len(config.workloads) < 2:
        return None  # a model that nobody measured may have taken any part of the hour
    top = max(c.ceiling for c in checks)
    return top, [
        replace(row, tokens=round(row.tokens * top / c.ceiling)) if _uint(row.tokens, 128) else row
        for c in checks for row in c.outputs
    ]


def _uint(n, bits=64):
    return type(n) is int and 0 <= n < 2**bits


def _band(peak):
    if peak is None:
        return None
    if peak >= 2:
        return "severe"
    if peak >= 1.5:
        return "elevated"
    return "above" if peak > 1 else "within"


def pool_report(pool: str, now: int, *, configs=(), chunks=(), reviewed=(), details=False) -> dict:
    """Compute risk for a single shared pool. Rebuild from corrected inputs on each call.

    The chunks argument contains untrusted reports. These can only show that claims exist.
    Only reviewed can supply independently checked outputs, coverage and benchmarks.
    With details, also the ratio of each complete hour, which is what the factor is based on.
    """
    if not pool or not _uint(now):
        raise ValueError("invalid snapshot")
    stop = now // HOUR * HOUR
    first = stop - 24 * HOUR
    declarations, other_pools = set(), defaultdict(list)
    for c in configs:
        if type(c) is not PoolConfig:
            raise TypeError("expected a finalized configuration")
        if not (_uint(c.start) and _uint(c.end) and c.start < c.end):
            raise ValueError("invalid configuration interval")
        if c.start >= stop or c.end <= first:
            continue
        if c.pool == pool:
            declarations.add(c)
        else:
            for name in c.listings:
                other_pools[name].append((c.start, c.end))
    versions = Counter(c.version for c in declarations)
    checked = defaultdict(set)
    for check in reviewed:
        if type(check) is not ReviewedHour:
            raise TypeError("expected an independent meter review")
        if (
            _uint(check.hour)
            and first <= check.hour < stop
            and check.hour % HOUR == 0
            and check.config in declarations
        ):
            checked[(check.hour, check.config)].add(check)

    segments, receipts, affected = defaultdict(list), defaultdict(list), set()
    owner = {}
    for h in range(first, stop, HOUR):
        for c in declarations:
            left, right = max(h, c.start), min(h + HOUR, c.end)
            if left >= right:
                continue
            found = _together(checked.get((h, c), ()), c)
            if (
                found is None
                or not c.profile
                or not c.listings
                or not c.version
                or versions[c.version] != 1
                or not _uint(c.cards, 32)
                or not c.cards
                or any(a < right and b > left for name in c.listings for a, b in other_pools[name])
            ):
                affected.add(h)
                continue
            ceiling, outputs = found
            segments[h].append(Segment(left, right, c.cards, ceiling, 0, True))
            for row in outputs:
                if (
                    row.pool != pool
                    or row.version != c.version
                    or row.listing not in c.listings
                    or not row.key
                    or not _uint(row.at)
                    or not left <= row.at < right
                    or type(row.cached) is not bool
                    or not _uint(row.tokens, 128)
                ):
                    affected.add(h)
                    continue
                if row.cached:
                    continue
                original = owner.setdefault(row.key, h)
                if original != h:  # same canonical chunk claimed in different hours
                    affected.update((original, h))
                receipts[h].append(Output(row.key, row.at, row.tokens, False, True))

    valid = []
    for h, spans in segments.items():
        if h not in affected:
            try:
                measured = meter(spans, receipts[h])
                if all(_uint(s.generated, 128) for s in measured):
                    valid.extend(measured)
            except ValueError:
                # Overlapping configurations or conflicting receipts invalidate the affected hour.
                continue
    risk = assess(valid, now)
    if risk["hours"]:
        status = "complete" if risk["incomplete"] == 0 else "partial"
    else:
        reported = any(
            type(c) is Chunk and c.pool == pool and _uint(c.at) and first <= c.at < stop for c in chunks
        )
        status = "unverified" if checked or reported else "unknown"
    more = {"hours": [{"hour": h, "ratio": round(r, 2)} for h, r in risk["by_hour"]]} if details else {}
    return {
        **more,
        "status": status,
        "risk": {"factor": risk["factor"], "warning": risk["warning"], "band": _band(risk["peak"])},
    }
