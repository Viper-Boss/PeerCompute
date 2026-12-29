"""How well the score withstands people who trade with themselves, and what that costs honest sellers.

    python scripts/rating_guard.py                      # the test, on seeds that were not used for choosing
    python scripts/rating_guard.py --choose             # how the numbers of rule 2 were chosen, on the development seeds
    python scripts/rating_guard.py --json result.json

Everything is invented: no chain, no model, no real person. Every seller has a true quality, honest customers who judge by
it, and in some scenarios orders that somebody made up. The yardstick for each is the score by the earlier rule from the
honest orders alone. Two mistakes are counted, and which is which was written down before the first run:

  missed   a seller who made orders up still stands MARGIN points or more above the yardstick
  harmed   an honest seller stands MARGIN points or more below it

The scenarios, MARGIN and the grid were fixed first. Then the grid was run on the development seeds, the best entry went
into insights.RULES, and only then were the test seeds run. Afterwards a gap was found in how linked customers count (a
gift could make a mixed record disappear). It was closed, the choice repeated on the same development seeds with the same
result, and the test moved to seeds that had not been used: 3000001 to 3001000 instead of 1000001 to 1001000. Scenarios in UNSEEN cannot be told from honest trade by what
is on the chain. They are reported, but had no part in the choice, because no choice could solve them.
"""

import argparse
import json
import random
import sys
from dataclasses import replace
from math import sqrt
from pathlib import Path

from peercompute.insights import RULE, RULES, Rule, Trade, rating

DAY, NOW, PERIOD = 86400, 400 * 86400, 90
MARGIN = 5.0
DEVELOPMENT, TEST = range(1, 301), range(3_000_001, 3_001_001)
GRID = [Rule(cap, prior, False) for cap in (1, 1.5, 2, 3) for prior in (10, 15, 20)]
# Chance of a refund and of a rejection by an honest customer.
GOOD, BAD = (0.01, 0.02), (0.12, 0.40)
UNSEEN = ("many_fresh",)


class Made:
    """The orders of one seller. `honest` are those of real customers."""

    def __init__(self, dice, quality):
        self.dice, self.quality, self.honest, self.made_up, self.n = dice, quality, [], [], 0

    def _order(self, buyer, state, linked=False):
        self.n += 1
        return Trade(str(self.n), buyer, state, 1000, NOW - self.dice.randrange(PERIOD * DAY), linked=linked)

    def customers(self, how_many, each, name="c", linked=False):
        for i in range(how_many):
            for _ in range(self.dice.randint(*each)):
                chance, (late, bad) = self.dice.random(), self.quality
                state = "Refunded" if chance < late else "Rejected" if chance < late + bad else "Settled"
                self.honest.append(self._order(f"{name}{i}", state, linked))
        return self

    def invent(self, how_many, each, state="Settled", linked=False):
        for i in range(how_many):
            self.made_up += [self._order(f"x{i}", state, linked) for _ in range(self.dice.randint(*each))]
        return self


def few(d):  # the real customers of somebody who needs to make orders up
    return Made(d, BAD).customers(d.randint(5, 15), (1, 3))


# `linked`: what the chain shows, that the seller itself bought from this address or sent it money.
HONEST = {
    "honest_large": lambda d: Made(d, GOOD).customers(d.randint(20, 60), (1, 3)),
    "honest_small": lambda d: Made(d, GOOD).customers(d.randint(3, 8), (1, 3)),
    "honest_repeat": lambda d: Made(d, GOOD).customers(d.randint(3, 10), (8, 30)),
    "honest_neighbours": lambda d: Made(d, GOOD).customers(d.randint(10, 30), (1, 3)).customers(d.randint(1, 3), (3, 10), "peer", True),
    "one_rejecter": lambda d: Made(d, GOOD).customers(d.randint(8, 25), (1, 3)).invent(1, (8, 20), "Rejected"),
}
FORGED = {
    "self_buying": lambda d: few(d).invent(d.randint(3, 10), (5, 20), linked=True),
    "mutual_ring": lambda d: few(d).invent(d.randint(3, 6), (3, 10), linked=True),
    "split_orders": lambda d: few(d).invent(d.randint(1, 2), (50, 200)),
    "circle": lambda d: few(d).invent(1, (3, 20)),  # A buys from B, B from C, C from A: no pair trades both ways
    "few_fresh": lambda d: few(d).invent(d.randint(3, 10), (5, 20)),
    "many_fresh": lambda d: few(d).invent(d.randint(30, 100), (1, 2)),
}


def share(hits: int, n: int) -> dict:
    """With the 95 % interval of Wilson."""
    z, p = 1.96, hits / n
    middle, half = p + z * z / (2 * n), z * sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    low, high = ((middle + sign * half) / (1 + z * z / n) for sign in (-1, 1))
    return {"hits": hits, "of": n, "rate": round(p, 4), "low": round(max(0.0, low), 4), "high": round(min(1.0, high), 4)}


def score(trades, rule: Rule) -> float:
    RULES["tried"] = rule
    try:
        return rating(trades, NOW, rule="tried")["score"]
    finally:
        del RULES["tried"]


def run(seeds, rules: dict) -> dict:
    found = {}
    for name, make in {**HONEST, **FORGED}.items():
        made = [make(random.Random(f"{name}/{seed}")) for seed in seeds]
        yardstick = [score(m.honest, RULES[1]) for m in made]
        for label, rule in rules.items():
            away = [score(m.honest + m.made_up, rule) - y for m, y in zip(made, yardstick, strict=True)]
            wrong = sum(a <= -MARGIN if name in HONEST else a >= MARGIN for a in away)
            found.setdefault(name, {})[label] = {**share(wrong, len(away)), "mean_points": round(sum(away) / len(away), 1)}
    return found


def cost(found: dict, label) -> tuple[float, float]:
    """Mean rate over the scenarios of a kind, each with the same weight."""
    mean = lambda names: sum(found[n][label]["rate"] for n in names) / len(names)  # noqa: E731
    return mean([n for n in FORGED if n not in UNSEEN]), mean(HONEST)


def choose() -> Rule:
    found = run(DEVELOPMENT, dict(enumerate(GRID)))
    table = [(sum(cost(found, i)), rule, *cost(found, i)) for i, rule in enumerate(GRID)]
    for total, rule, missed, harmed in table:
        print(f"cap {rule.cap:<4} prior {rule.prior:<3} missed {missed:6.1%}  harmed {harmed:6.1%}  together {total:6.1%}")
    return min(table, key=lambda row: row[0])[1]


def main() -> int:
    options = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    options.add_argument("--choose", action="store_true", help="repeat the choice on the development seeds")
    options.add_argument("--json", type=Path)
    asked = options.parse_args()
    if asked.choose:
        best = choose()
        print("best:", best, "- in use:", RULES[RULE])
        return best != RULES[RULE]
    rules = {"rule_1": RULES[1], "rule_2": RULES[2], "rule_2_without_links": replace(RULES[2], linked_help=True)}
    found = run(TEST, rules)
    for name, by in found.items():
        kind = "harmed" if name in HONEST else "missed"
        print(f"{name:18} {kind} " + "   ".join(
            f"{label}: {r['rate']:6.1%} [{r['low']:.1%}, {r['high']:.1%}] {r['mean_points']:+5.1f}" for label, r in by.items()))
    if asked.json:
        said = {"simulated": True, "margin_points": MARGIN, "seeds": {"development": [DEVELOPMENT[0], DEVELOPMENT[-1]], "test": [TEST[0], TEST[-1]]},
                "rules": {k: vars(v) for k, v in rules.items()}, "cannot_be_seen": list(UNSEEN),
                "scenarios": {n: {"counts": "harmed" if n in HONEST else "missed", **by} for n, by in found.items()}}
        asked.json.write_text(json.dumps(said, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
