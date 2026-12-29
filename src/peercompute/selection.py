"""Which offers fit what a buyer asked for, which do not, and why. Pure: no network, no key, no money.

First everything that does not fit is left out: another model, above the budget, not able to start now, too slow.
What was not measured is unknown. It is never taken for zero, so with a time limit it leaves an offer out unless the
buyer allows it, and then such offers come after the measured ones. Only then the rest is put in order: a valid
certification first, which is voluntary, then the score, then the price. A buyer may do without that preference.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

FRESH = 15  # seconds after which an answer of a seller about its load is no longer believed
CHECKS = ("other_seller", "model", "budget", "available", "time")
KEYS = ("certified", "measured", "score", "price", "tie")


@dataclass(frozen=True)
class Wish:
    model: str = ""
    budget: int | None = None  # for the whole order, fee included
    max_seconds: int | None = None  # from the payment to the answer
    allow_unmeasured: bool = False
    not_seller: str | None = None  # of the order that is to be replaced
    prefer_certified: bool = True


def latency(row: Mapping) -> dict | None:
    """The slowest thing that is known about the time until the answer, or None. All of it comes from the seller."""
    load, found = row.get("load") or {}, []
    if load.get("slow_finish_s"):
        found.append({"seconds": load["slow_finish_s"], "kind": "estimate", "samples_at_least": None,
                      "until": load.get("reported_at")})
    if load.get("samples_at_least") and load.get("end_to_end_seconds_p50"):
        found.append({"seconds": load["end_to_end_seconds_p50"], "kind": "median", "until": load.get("sampled_until"),
                      "samples_at_least": load["samples_at_least"]})
    return {**max(found, key=lambda f: f["seconds"]), "source": "seller"} if found else None


def _state(row: Mapping, now: int) -> str:
    seen = row.get("observed_at")
    if row["state"] == "available" and (seen is None or not -2 <= now - seen <= FRESH):
        return "stale"
    return row["state"]


def checks(row: Mapping, wish: Wish, now: int) -> list[dict]:
    """Every condition with what was asked for and what was found. `ok` is None where nobody knows."""
    state, time = _state(row, now), latency(row)
    price = row.get("price")
    found = [{"check": "other_seller", "want": None, "have": None,
              "ok": row["node"].partition("/")[0].lower() != wish.not_seller.lower()}] if wish.not_seller else []
    found += [
        {"check": "model", "ok": wish.model.casefold() in row["model"].casefold(), "want": wish.model or None,
         "have": row["model"]},
        {"check": "budget", "ok": None if price is None else wish.budget is None or price <= wish.budget,
         "want": wish.budget and str(wish.budget), "have": price and str(price)},
        {"check": "available", "ok": True if state == "available" else None if state in (
            "stale", "unchecked", "capacity unknown", "unconfirmed", "cut off") else False, "want": "available", "have": state},
    ]
    if wish.max_seconds is not None:
        found.append({"check": "time", "ok": time and time["seconds"] <= wish.max_seconds, "want": wish.max_seconds,
                      "have": time and time["seconds"]})
    return found


def sources(row: Mapping, block: int | None) -> dict:
    """Where each figure comes from, so that nobody takes the word of a seller for a measurement."""
    evidence, load = row.get("evidence") or {}, row.get("load") or {}
    mode = (row.get("pricing") or {}).get("mode", "fixed")
    return {
        "price": {"from": "listing" if mode == "fixed" else "computed here from the chain", "block": block},
        "score": {"from": "chain", "block": block, "history": not row["new"]},
        "identity": {"from": "verifier" if row["verified"] else None, "mode": row.get("identity_mode")},
        "load": {"from": "seller" if load else None, "at": row.get("observed_at")},
        "time": latency(row),
        "capacity": {"from": "meter" if evidence.get("complete_hours") else None,
                     "simulated": evidence.get("simulated"), "hours": evidence.get("complete_hours", 0)},
    }


def _key(row: Mapping, wish: Wish) -> tuple:
    return (wish.prefer_certified and not row["verified"], wish.max_seconds is not None and latency(row) is None, -row["score"], row["price"],
            row.get("stable") or row["node"])


def select(rows: Sequence[Mapping], wish: Wish, now: int, block: int | None = None,
           unpriced: Sequence[Mapping] = ()) -> dict:
    """`chosen`, best first, and `excluded`. Each with all its checks; for an excluded one `because` names the first
    that decided. Among the chosen, `ahead_because` says what puts one before the next."""
    chosen, excluded = [], []
    for row in rows:
        found = checks(row, wish, now)
        failed = [c for c in found if not c["ok"] and not (
            c["check"] == "time" and c["ok"] is None and wish.allow_unmeasured)]
        view = {"node": row["node"], "checks": found, "time": latency(row), "sources": sources(row, block)}
        if failed:
            first = failed[0]
            excluded.append({**view, "because": first["check"], "unknown": first["ok"] is None})
        else:
            chosen.append((_key(row, wish), view))
    for row in unpriced:
        excluded.append({"node": row["node"], "checks": [], "time": None, "sources": None, "because": "budget", "unknown": True,
                         "price_status": (row.get("pricing") or {}).get("status")})
    chosen.sort(key=lambda pair: pair[0])
    ranked = []
    for place, (key, view) in enumerate(chosen):
        after = chosen[place + 1][0] if place + 1 < len(chosen) else None
        ranked.append({**view, "rank": place + 1, "ahead_because": after and next(
            name for name, a, b in zip(KEYS, key, after, strict=True) if a != b)})
    return {"chosen": ranked, "excluded": excluded}
