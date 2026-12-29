"""Prices that follow finished orders. Whole numbers only, and no clock, network or chain in here.

Rule 1. A seller chooses a base, how far the price may move up and down from it, a floor and a cap. Everybody who
reads the same chain gets the same price: time is cut into hours, and the price of an hour depends only on what was
in blocks before that hour began. No server is asked.

  market  the base is a median of what other sellers were paid for exactly the same service in the last 24 hours. It
          moves by at most an eighth each hour. With too few or only old orders there is no price at all.
  anchor  the base is the seller's own number.

Within the band, demand moves the price as in EIP-1559: when more than half of the capacity was busy in the last hour
it goes up, otherwise down, by at most an eighth of the band each hour. Nothing is burnt, and the fee of the market is
the same as for fixed prices. Many invented accounts that trade among themselves can still move a median; floor, cap
and the buyer's own limit are what protects then.

Rule 2 is the same for `market` with stricter limits, see `GUARDED`: more independent traders, orders from several
hours, fresher ones, and no more than a quarter up or down within a day, because an eighth in each hour would still be
seventeen times the price after one day. Where the market says too little, the seller's own `fallback` is charged and
named as such, or nothing is sold. Listings that name rule 1 keep it, digest and all.
"""

import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Literal

from eth_utils import keccak
from pydantic import Field, model_validator

from .protocol import Message

HOUR = 3600
WINDOW = 24  # hours
FRESH = 6  # hours: with no order since then, a market price is out of date
STEP = 8  # at most one eighth in an hour
FULL = 10_000  # basis points
TARGET = 5_000  # of the capacity
MIN_SELLERS, MIN_BUYERS, MIN_PAIRS = 3, 5, 8
OWN_ORDERS, OWN_BUYERS = 5, 3


@dataclass(frozen=True)
class Limits:
    """What the orders of others must be like to make a price."""

    sellers: int
    buyers: int
    pairs: int
    fresh: int  # hours
    hours: int = 1  # different ones in which the orders ended, so that one burst makes no market
    day: int | None = None  # at most one part in so many within a day


OPEN = Limits(MIN_SELLERS, MIN_BUYERS, MIN_PAIRS, FRESH)
GUARDED = Limits(5, 10, 20, 3, 3, 4)
Amount = Annotated[int, Field(gt=0, lt=2**256, strict=True)]
Points = Annotated[int, Field(ge=0, le=FULL, strict=True)]


class PriceRule(Message):
    """Part of a listing, so it is public and cannot change without a new revision."""

    rule: Literal[1] = 1
    mode: Literal["market", "anchor"]
    anchor: Amount | None = None
    up_bps: Points = 0
    down_bps: Points = 0
    floor: Amount
    cap: Amount
    negotiable: bool = False

    @model_validator(mode="after")
    def _fits(self):
        if self.floor > self.cap:
            raise ValueError("floor must not be above cap")
        if (self.anchor is not None) != (self.mode == "anchor"):
            raise ValueError("an anchor belongs to the mode `anchor`, and only there")
        if self.anchor is not None and not self.floor <= self.anchor <= self.cap:
            raise ValueError("the anchor must lie between floor and cap")
        return self

    def digest(self) -> str:
        text = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"))
        return "0x" + keccak(text=text).hex()


class GuardedRule(PriceRule):
    """Another type and not only another number: a field more would change the digest of every rule 1."""

    rule: Literal[2]
    mode: Literal["market"]
    fallback: Amount | None = None  # the seller's own price for as long as the market makes none

    @model_validator(mode="after")
    def _fallback_fits(self):
        if self.fallback is not None and not self.floor <= self.fallback <= self.cap:
            raise ValueError("the fallback must lie between floor and cap")
        return self


@dataclass(frozen=True)
class Sale:
    """An order that ended with the full payment. Times are those of the blocks."""

    order: str
    buyer: str
    seller: str
    service: str  # exactly the same terms and deadlines; token, unit (one request) and fee are always the same
    amount: int
    funded: int
    delivered: int
    closed: int


@dataclass(frozen=True)
class Supply:
    """What one node, or a seller without one, had listed from `start` until `end`."""

    owner: str
    unit: str
    service: str
    slots: int
    start: int
    end: int


@dataclass(frozen=True)
class Sample:
    """The orders of others behind a price, or those there are if they are not enough for one."""

    sellers: int = 0
    buyers: int = 0
    orders: int = 0
    newest: int | None = None

    @classmethod
    def of(cls, sales: list[Sale]) -> "Sample":
        return cls(len({s.seller for s in sales}), len({s.buyer for s in sales}), len(sales), max((s.closed for s in sales), default=None))


@dataclass(frozen=True)
class Market:
    """What an hour's prices are based on, for one seller and one service."""

    period: int
    index: int | None  # None: no price that follows the market
    demand: int  # -10000 to 10000
    own_demand: int
    status: str  # "ok" or why there is no index
    seen: int | None = None  # the median itself; the index is still on its way there if the two differ
    sample: Sample = Sample()
    guarded: "Market | None" = None  # the same by rule 2

    def by(self, rule: PriceRule) -> "Market":
        return self.guarded if rule.rule == 2 and self.guarded else self

    def base(self, rule: PriceRule) -> int | None:
        if rule.mode == "anchor":
            return rule.anchor
        index = self.by(rule).index
        return getattr(rule, "fallback", None) if index is None else index

    def push(self, rule: PriceRule) -> int:
        return self.by(rule).demand if rule.mode == "market" else self.own_demand

    def source(self, rule: PriceRule) -> str | None:
        """Whose number the price starts from. None: there is no price."""
        if rule.mode == "anchor":
            return "own"
        return "market" if self.by(rule).index is not None else "fallback" if self.base(rule) else None

    def reason(self, rule: PriceRule) -> str:
        return self.by(rule).status if rule.mode == "market" else "ok"

    def price(self, rule: PriceRule) -> int | None:
        return price(rule, self.base(rule), self.push(rule))


def price(rule: PriceRule, base: int | None, demand: int) -> int | None:
    if base is None:
        return None
    band = rule.up_bps if demand >= 0 else rule.down_bps
    change = base * band * abs(demand) // (FULL * FULL)
    return max(rule.floor, min(rule.cap, base + change if demand >= 0 else base - change))


def _median(values: Iterable[int]) -> int:
    """The lower one of two: in doubt for the buyer."""
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2]


def reference(window: list[Sale], everything: list[Sale], limits: Limits = OPEN) -> tuple[int | None, str, list[Sale]]:
    """A median that one account cannot move by trading a lot: many orders of the same two parties count as one.

    window: orders for one service. everything: all orders of the same time, to find those who trade both ways.
    Returns the price, why there is none, and the orders that were used, or that are there but not enough."""
    sold = {(s.seller, s.buyer) for s in everything}
    pairs = defaultdict(list)
    for s in window:
        if (s.buyer, s.seller) not in sold and s.buyer != s.seller:
            pairs[s.seller, s.buyer].append(s.amount)
    prices = {pair: _median(amounts) for pair, amounts in pairs.items()}
    there = [s for s in window if (s.seller, s.buyer) in prices]
    if not prices:
        return None, "no orders", []
    middle = _median(prices.values())
    prices = {pair: p for pair, p in prices.items() if middle <= 2 * p and p <= 2 * middle}
    by_seller = defaultdict(list)
    for (seller, _), p in prices.items():
        by_seller[seller].append(p)
    by_seller = {seller: found for seller, found in by_seller.items() if len(found) >= 2}
    used = {pair for pair in prices if pair[0] in by_seller}
    if len(by_seller) < limits.sellers or len({b for _, b in used}) < limits.buyers or len(used) < limits.pairs:
        return None, "too few independent orders", there
    sales = [s for s in window if (s.seller, s.buyer) in used]
    if len({s.closed // HOUR for s in sales}) < limits.hours:
        return None, "all within a short time", there
    return _median(map(_median, by_seller.values())), "ok", sales


def utilisation(sales: list[Sale], supply: list[Supply], start: int) -> int | None:
    """Busy part of the listed capacity in the hour from `start`, in basis points. None if no capacity is known.

    Only capacity of those who really sold counts, and of one seller no more than of all others together, so nobody
    can push prices down by listing slots. One buyer counts for a quarter at most, so nobody can push them up alone."""
    end, sellers, slots = start + HOUR, {s.seller for s in sales}, defaultdict(int)
    for s in supply:
        if s.owner in sellers and s.start <= start and s.end > start:
            slots[s.owner, s.unit] = max(slots[s.owner, s.unit], s.slots)  # other names for the same slots
    listed = defaultdict(int)
    for (owner, _), n in slots.items():
        listed[owner] += n
    total = sum(listed.values())
    capacity = HOUR * sum(min(n, total - n) if len(listed) > 1 else n for n in listed.values())
    if not capacity:
        return None
    busy = defaultdict(int)
    for s in (s for s in sales if s.seller in listed):
        busy[s.buyer] += max(0, min(s.delivered, end) - max(s.funded, start))
    return min(FULL, sum(min(b, capacity // 4) for b in busy.values()) * FULL // capacity)


def _pushed(demand: int, busy: int | None) -> int:
    if busy is None:
        return demand
    change = FULL * (busy - TARGET) // (TARGET * STEP)
    return max(-FULL, min(FULL, demand + change))


def replay(sales: Iterable[Sale], supply: Iterable[Supply], seller: str, service: str, period: int) -> Market:
    """From the first order on, hour by hour, so everybody arrives at the same result whenever they start.

    The seller's own orders never count for the market it follows, only for the demand around its own anchor."""
    start = period * HOUR
    everything = list({s.order: s for s in sales if s.closed < start}.values())
    supply = [s for s in supply if s.service == service]
    same = [s for s in everything if s.service == service]
    others, own = [s for s in same if s.seller != seller], [s for s in same if s.seller == seller]
    own_demand = 0
    for hour, window in _hours(own, period):
        known = len(window) >= OWN_ORDERS and len({s.buyer for s in window}) >= OWN_BUYERS
        own_demand = _pushed(own_demand, utilisation(window, supply, (hour - 1) * HOUR)) if known else 0
    windows = [(hour, window, _within(everything, hour)) for hour, window in _hours(others, period)]
    guarded = Market(period, *_follow(windows, supply, own_demand, GUARDED))
    return Market(period, *_follow(windows, supply, own_demand, OPEN), guarded)


def _follow(windows: list[tuple], supply: list[Supply], own_demand: int, limits: Limits) -> tuple:
    """The fields of `Market` from the index on."""
    index, demand, status, seen, sample, before = None, 0, "no orders", None, Sample(), []
    for hour, window, everything in windows:
        seen, status, used = reference(window, everything, limits)
        sample = Sample.of(used)
        if seen is not None and sample.newest < (hour - limits.fresh) * HOUR:
            seen, status = None, "out of date"
        if seen is None:
            demand = 0  # the index is kept: a gap must not become a way around the limits
            continue
        found = seen
        if index is not None:
            most = max(1, index // STEP)
            found = max(index - most, min(index + most, found))
            if limits.day:  # compared with every index of the last day, the one it began with included
                past = [i for h, i in before if h > hour - WINDOW] or [index]
                past += [i for h, i in before if h <= hour - WINDOW][-1:]
                low, high = min(past), max(past)
                found = max(high - max(1, high // limits.day), min(low + max(1, low // limits.day), found))
        index = found
        before.append((hour, index))
        demand = _pushed(demand, utilisation(used, supply, (hour - 1) * HOUR))
    return index if status == "ok" else None, demand, own_demand, status, seen, sample


def _within(sales: list[Sale], hour: int) -> list[Sale]:
    return [s for s in sales if (hour - WINDOW) * HOUR <= s.closed < hour * HOUR]


def _hours(sales: list[Sale], last: int):
    """Each hour with its window, up to `last`, without hours in which nothing can have changed any more."""
    if not sales:
        return
    marks = sorted({s.closed // HOUR + 1 for s in sales})
    wanted = {h for mark in marks for h in range(mark, min(mark + WINDOW + 1, last + 1))} | {last}
    for hour in sorted(wanted):
        yield hour, _within(sales, hour)
