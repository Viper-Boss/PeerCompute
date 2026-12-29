"""Several models on one made-up card, and how often a wait would be taken for missing capacity. Everything is simulated.

  uv run python scripts/card_sim.py                       # about a minute, prints tables
  uv run python scripts/card_sim.py --out results.json    # the same as a file

The program that shares the card, the forecast and the two comparisons are those of `peercompute`; only the clock, the
buyers, the owner's work and the speed of the models are made up here. The same seed gives the same numbers.
"""

import argparse
import heapq
import json
import math
import random
import tempfile
from collections import Counter
from pathlib import Path

from peercompute import idle, pace
from peercompute.card import CardPool, Slots
from peercompute.config import CardConfig, IdleConfig
from peercompute.evidence import HOUR, Chunk, PoolConfig, ReviewedHour, pool_report
from peercompute.performance import summary

SEED, START = 23, 1_800_000_000 // 86400 * 86400
MODELS = {"big": (16, 12.0, 14.0), "middle": (12, 9.0, 9.0), "small": (8, 6.0, 4.0)}  # GB, seconds to load, to answer
LIMIT, PATIENCE, RETRY = 60, 180, 2  # seconds: for one answer, of a buyer, between two tries


def schedule(seed: int, hours: float = 6, every: float = 22) -> dict:
    """Buyers come at random. The owner starts something big now and then, which takes the memory and the computer."""
    rng, now = random.Random(seed), [0.0]
    until, events, number = hours * HOUR, [], 0
    bursts = [(at, at + rng.uniform(300, 900)) for at in (rng.uniform(n + 0.2, n + 0.8) * HOUR for n in range(int(hours)))]

    def signal() -> idle.Signals:
        busy = any(a <= now[0] < b for a, b in bursts)
        return idle.Signals(simulated=True, at=START + now[0], owner_active=False, idle_seconds=9999, other_jobs=int(busy),
                            vram_available_gb=4 if busy else 24, power_w=300 if busy else 60, temperature_c=50)

    def closed() -> bool:
        return bool(idle.obstacles(rules, signal(), START + now[0], 0, is_open=True))

    rules = IdleConfig(signals_file=Path("none"), min_vram_gb=8, max_power_w=250, max_temperature_c=80, min_idle_seconds=60)
    count, over, during = Counter(), 0, Counter()
    with tempfile.TemporaryDirectory() as folder:
        slots = {}
        for name, (gb, load, _) in MODELS.items():
            card = CardConfig(simulated=True, folder=Path(folder) / "card", memory_gb=24, seats=2, model_gb=gb, load_seconds=load)
            pool = CardPool(card, name, timeout=LIMIT, clock=lambda: START + now[0], memory=lambda: signal().vram_available_gb)
            pool.require_same()
            slots[name] = Slots(1, pool=pool, timeout=LIMIT, clock=lambda: now[0], wall=lambda: START + now[0])

        def later(at, what, *more):
            nonlocal number
            heapq.heappush(events, (at, number := number + 1, what, more))

        at = 0.0
        while (at := at + rng.expovariate(1 / every)) < until:
            model = rng.choices(list(MODELS), (3, 3, 4))[0]
            later(at, "reserve" if rng.random() < 0.5 else "start", model, f"order-{number}", at)
        for began, ended in bursts:
            later(began, "burst")
        held, gone = {}, set()
        while events:
            now[0], _, what, more = heapq.heappop(events)
            if what == "burst":
                for name, key in list(held.values()):  # what `provider` does: unpaid ends, paid is refunded
                    slots[name].cancel(key)
                    gone.add(key)
                    count["reserved orders given back when the owner came"] += 1
                held.clear()
                for one in slots.values():
                    during["answers running when the owner came"] += one.used
                    one.leave()
                continue
            if what == "end":
                name, ticket, began = more
                slots[name].release(ticket)
                count["finished"] += 1
                during["of these finished"] += any(began < a <= now[0] for a, _ in bursts)
                continue
            name, key, came = more
            if key in gone:
                continue
            if closed():
                count["refused while the owner needed the computer"] += 1
                continue
            for one in slots.values():
                one.back()
            if what == "reserve":
                if slots[name].reserve(key, int(START + now[0]) + 120):
                    held[key] = name, key
                    later(now[0] + rng.uniform(3, 30), "start", name, key, came)
                elif now[0] - came < PATIENCE:
                    later(now[0] + RETRY, "reserve", name, key, came)
                else:
                    count["gave up"] += 1
                continue
            ticket = slots[name].acquire(key=key)
            if ticket is None:
                if now[0] - came < PATIENCE:
                    later(now[0] + RETRY, "start", name, key, came)
                else:
                    slots[name].cancel(key)
                    count["gave up"] += 1
                continue
            held.pop(key, None)
            used = {m["name"]: m["gb"] for m in slots[name].card.view()["models"]}
            over += sum(used.values()) > 24
            takes = min(LIMIT - 1, MODELS[name][2] * rng.lognormvariate(0, 0.35))
            later(now[0] + slots[name].switched(ticket) + takes, "end", name, ticket, now[0])
        waits = {name: s.waits(START, START + until + HOUR) for name, s in slots.items()}
        every_wait = Slots(1, clock=lambda: 0.0, wall=lambda: START)
        for one in slots.values():
            every_wait._past.extend(one._past)
    return {"hours": hours, "times the owner came": len(bursts), **dict(sorted((count + during).items())),
            "moments with more on the card than fits": over, "waits": {**waits, "all": every_wait.waits(START, START + until + HOUR)}}


# -- waiting or missing capacity, as one buyer sees it -----------------------------------------------
def day(rng, factor: float = 1.0, wait=None, slow_window: float = 1.0, burst: float = 0.0,
        rare: bool = False) -> tuple[list, dict]:
    """One seller, one model, one day. factor: how much faster they claim to be than they are. rare: two windows are slow,
    and hardly anybody but this buyer buys in them, so that the seller's own figures of the day do not show it."""
    speed, one = rng.uniform(20, 200), rng.randrange(4)
    slow = {one, (one + 1) % 4} if rare else {one}
    often = [1 if n in slow and rare else 40 for n in range(4)]

    def answer(window):
        value = speed * rng.lognormvariate(0, 0.15) * (slow_window if window in slow else 1) * (0.5 if rng.random() < burst else 1)
        start = rng.uniform(150, 600) + (1000 * wait(rng) if wait else 0)
        return START + window * pace.WINDOW + rng.uniform(0, pace.WINDOW - 1), start, value

    sold = [answer(rng.choices(range(4), often)[0]) for _ in range(200)]

    def said(answers):
        figures = summary([a[1:] for a in answers], START + 86400)
        return figures | {k: figures[k] and figures[k] * factor for k in ("chars_per_s_p50", "chars_per_s_p5")}

    by_window = {start: [a for a in sold if a[0] // pace.WINDOW * pace.WINDOW == start] for start in range(START, START + 86400, pace.WINDOW)}
    claim = said(sold) | {"windows": [{"from": start, **said(seen)} for start, seen in by_window.items() if len(seen) >= 20]}
    if factor > 1:
        claim |= {"first_ms_p50": 300, "first_ms_p95": 600}
    windows = sorted(slow) if rare else rng.sample(range(4), rng.randint(2, 4))
    return [answer(rng.choice(windows)) for _ in range(rng.randint(20, 50))], claim


def end_to_end(answers, claim, chars: int = 600) -> bool:
    """The plain rule, to compare with: characters by the whole time from the question to the last one."""
    rates = sorted(chars / (first / 1000 + chars / speed) for _, first, speed in answers)
    return rates[len(rates) // 2] < pace.MARGIN * claim["chars_per_s_p50"]


def queue_wait(rng):
    return rng.uniform(10, 90) if rng.random() < 0.7 else 0


def switch_wait(rng):
    return rng.uniform(6, 25) if rng.random() < 0.6 else 0


BUYERS = {
    "honest, quiet": {}, "honest, long queue": {"wait": queue_wait}, "honest, many changes of model": {"wait": switch_wait},
    "honest, one busy window at 60 % pace": {"slow_window": 0.6}, "honest, owner's load halves 5 % of the answers": {"burst": 0.05},
    "honest, all of it together": {"wait": queue_wait, "slow_window": 0.6, "burst": 0.05},
    "honest, slow only when hardly anybody else buys": {"slow_window": 0.6, "rare": True},
    **{f"claims {f} times the pace": {"factor": f} for f in (1.25, 1.5, 2, 3)},
    "claims 2 times the pace, and a queue": {"factor": 2, "wait": queue_wait},
}


def buyers(seed: int, days: int) -> dict:
    found = {}
    for name, how in BUYERS.items():
        rng, seen, plain = random.Random(f"{seed} {name}"), Counter(), 0
        for _ in range(days):
            answers, claim = day(rng, **how)
            seen[pace.judge(answers, claim)["status"]] += 1
            plain += end_to_end(answers, claim)
        found[name] = {"honest": how.get("factor", 1) == 1, "flagged_percent": round(100 * seen["slower than said"] / days, 1),
                       "not_enough_percent": round(100 * seen["unknown"] / days, 1), "plain_rule_percent": round(100 * plain / days, 1)}
    return found


# -- more output than the card can make, as an independent meter sees it -----------------------------
CEILINGS = {"big": 20.0, "small": 100.0}  # tokens per second of one card, all requests together
NOW = START + 86400
CARD = PoolConfig("card", "v", START, NOW, 1, "all", frozenset({"node"}), tuple(CEILINGS))


def metered(rng, times: float, mix: tuple[float, float]) -> dict[int, dict[str, float]]:
    """Tokens in each hour. times: of the whole card; mix: from where to where the part of the small model goes."""
    hours = {}
    for hour in range(START, NOW, HOUR):
        small, real = rng.uniform(*mix), rng.gauss(1, 0.05)
        busy = rng.uniform(0.3, 1) * 0.95 if times == 1 else 0.95  # five percent go into loading models
        hours[hour] = {"big": (1 - small) * busy * real * times * HOUR * CEILINGS["big"],
                       "small": small * busy * real * times * HOUR * CEILINGS["small"]}
    return hours


def judged(hours, ceilings: dict[str, float]) -> float:
    """ceilings: one for each model, or a single one for everything, under the name ""."""
    rows = []
    for hour, made in hours.items():
        for model, ceiling in ceilings.items():
            tokens = round(made[model] if model else sum(made.values()))
            rows.append(ReviewedHour(hour, CARD, ceiling, frozenset({Chunk("card", "node", "v", f"{hour}{model}", hour, tokens)}), model))
    return pool_report("card", NOW, configs=(CARD,), reviewed=rows)["risk"]["factor"]


def meters(seed: int, days: int) -> dict:
    found = {}
    for name, times, mix in [("honest, big model only", 1, (0, 0)), ("honest, both models", 1, (0.2, 0.8)),
                             ("honest, small model only", 1, (1, 1)),
                             *((f"{t} times the card, both models", t, (0.2, 0.8)) for t in (1.5, 2, 2.5, 3)),
                             ("3 times the card, big model only", 3, (0, 0))]:
        rng, seen = random.Random(f"{seed} {name}"), Counter()
        for _ in range(days):
            hours = metered(rng, times, mix)
            for rule, ceilings in (("each_model", CEILINGS), ("as_the_big_one", {"": CEILINGS["big"]}), ("as_the_small_one", {"": CEILINGS["small"]})):
                seen[rule] += judged(hours, ceilings) < 1
            seen["one_statement_missing"] += judged(hours, {"big": CEILINGS["big"]}) < 1
        found[name] = {"honest": times == 1, **{f"{rule}_percent": round(100 * seen[rule] / days, 1) for rule in (
            "each_model", "as_the_big_one", "as_the_small_one", "one_statement_missing")}}
    return found


def table(title: str, rows: dict) -> str:
    heads = list(next(iter(rows.values())))
    lines = [f"\n{title}", "| | " + " | ".join(heads) + " |", "|---|" + "---:|" * len(heads)]
    return "\n".join([*lines, *(f"| {name} | " + " | ".join(str(row[h]) for h in heads) + " |" for name, row in rows.items())])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--days", type=int, default=400, help="made-up days for each case")
    parser.add_argument("--hours", type=float, default=24, help="of the shared card")
    parser.add_argument("--out", type=Path, help="write the numbers into this file")
    options = parser.parse_args()
    if options.days < 1 or not (1 <= options.hours <= 200 and math.isfinite(options.hours)):
        parser.error("--days must be at least 1 and --hours between 1 and 200")
    found = {"simulated": True, "seed": options.seed, "days": options.days, "card": schedule(options.seed, options.hours),
             "buyer": buyers(options.seed, options.days), "meter": meters(options.seed, options.days)}
    print("SIMULATED: no model ran and no device was read.")
    print("\n".join(f"{name}: {value}" for name, value in found["card"].items() if name != "waits"))
    print(table("Seconds before an answer started: foreseen and measured", found["card"]["waits"]))
    print(table("Slower than said, by a buyer's own answers (percent of days)", found["buyer"]))
    print(table("More output than the card can make, by a meter (percent of days with a lower score)", found["meter"]))
    if options.out:
        options.out.write_text(json.dumps(found, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
