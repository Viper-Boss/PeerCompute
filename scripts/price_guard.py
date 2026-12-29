"""How far made-up trades can move a price that follows the market: plain average, rule 1, and rule 2 with its guard.

  uv run python scripts/price_guard.py [--seeds 20] [--out docs/results/price-guard.json]

Pure arithmetic with made-up orders. No chain, no network, no real market. The same seeds always give the same table.
"""

import argparse
import json
import random
from pathlib import Path
from statistics import median

from peercompute.pricing import HOUR, WINDOW, Sale, replay

TRUE = 250_000  # what honest traders pay, about
BEGIN = 72  # the hour in which the tricks begin; before that there are honest orders only
AFTER = (1, 6, 24, 72)  # hours later
FEE = 100  # one part in a hundred goes to maintenance: what each made-up order costs its maker


class World:
    def __init__(self, seed: int, sellers: int, buyers: int, per_hour: float, until: int = BEGIN + max(AFTER)):
        self.random, self.sales, self.made_up = random.Random(seed), [], []
        asked = {f"s{n}": round(TRUE * self.random.uniform(0.95, 1.05)) for n in range(sellers)}
        for hour in range(until):
            for _ in range(int(per_hour) + (self.random.random() < per_hour % 1)):
                seller = self.random.choice(sorted(asked))
                self._add(self.sales, seller, f"b{self.random.randrange(buyers)}", asked[seller], hour)

    def _add(self, to: list, seller: str, buyer: str, amount: float, hour: int) -> None:
        funded = hour * HOUR + self.random.randrange(3000)
        to.append(Sale(f"{len(self.sales)}-{len(self.made_up)}", buyer, seller, "s", round(amount), funded, funded + 60, funded + 120))

    def trick(self, sellers: int, buyers: int, times: float, hours: range, share: float = 1) -> None:
        for hour in hours:
            for s in range(sellers):
                for b in range(buyers):
                    if self.random.random() < share:
                        self._add(self.made_up, f"x{s}", f"y{b}", TRUE * times, hour)

    def one_pair(self) -> None:
        for _ in range(500):
            self._add(self.made_up, "s0", "b0", TRUE * 1.9, BEGIN)

    def outlier(self) -> None:
        self._add(self.made_up, "s0", "y", TRUE * 100, BEGIN)

    def circle(self) -> None:
        for a in range(8):
            for b in range(8):
                if a != b:
                    self._add(self.made_up, f"z{a}", f"z{b}", TRUE * 1.9, BEGIN)


def always(times: float, sellers: int = 12, buyers: int = 12):
    return lambda w: w.trick(sellers, buyers, times, range(BEGIN, BEGIN + max(AFTER)), 0.15)


BUSY, QUIET, NOBODY = (10, 30, 5), (4, 8, 0.8), (1, 1, 0)
CASES = {
    "honest": ("没有人作弊", BUSY, lambda w: None),
    "outlier": ("一笔 100 倍的天价单", BUSY, World.outlier),
    "one_pair": ("同一对买卖双方刷 500 笔，价格 1.9 倍", BUSY, World.one_pair),
    "circle": ("8 个账户互相买卖，价格 1.9 倍", BUSY, World.circle),
    "few": ("3 个假卖家、12 个假买家持续刷高价", BUSY, always(1.9, 3)),
    "burst": ("12 个假卖家、12 个假买家在一小时内刷高价", BUSY, lambda w: w.trick(12, 12, 1.9, range(BEGIN, BEGIN + 1))),
    "many_up": ("假卖家超过真卖家，持续刷高价", BUSY, always(1.9)),
    "many_down": ("假卖家超过真卖家，持续刷低价", BUSY, always(0.53)),
    "new_burst": ("没有真实成交的新市场，一小时内刷出 4 倍价", NOBODY, lambda w: w.trick(5, 10, 4, range(BEGIN, BEGIN + 1))),
    "new_always": ("没有真实成交的新市场，持续刷出 4 倍价", NOBODY, always(4)),
    "quiet": ("成交稀疏，没有人作弊", QUIET, lambda w: None),
}


def average(sales: list[Sale], hour: int) -> int | None:
    """What a naive program would do."""
    found = [s.amount for s in sales if (hour - WINDOW) * HOUR <= s.closed < hour * HOUR]
    return round(sum(found) / len(found)) if found else None


def run(name: str, seed: int) -> dict:
    _, honest, trick = CASES[name]
    world = World(seed, *honest)
    trick(world)
    sales, points = world.sales + world.made_up, []
    for after in AFTER:
        market = replay(sales, [], "me", "s", BEGIN + after)
        points.append({"after_h": after, "average": average(sales, BEGIN + after), "rule1": market.index,
                       "rule2": market.guarded.index, "why_not": None if market.guarded.index else market.guarded.status})
    return {"points": points, "made_up": len(world.made_up), "fee": sum(s.amount // FEE for s in world.made_up)}


def summary(seeds: int) -> dict:
    found = {}
    for name, (words, *_) in CASES.items():
        runs, rows = [run(name, seed) for seed in range(seeds)], []
        for n, after in enumerate(AFTER):
            row = {"after_h": after}
            for way in ("average", "rule1", "rule2"):
                prices = [p for r in runs if (p := r["points"][n][way]) is not None]
                changes = [round((p - TRUE) * 100 / TRUE, 1) for p in prices]
                row[way] = {"median_percent": round(median(changes), 1), "worst_percent": max(changes, key=abs),
                            "no_price_runs": seeds - len(prices)} if prices else {"no_price_runs": seeds}
            rows.append(row)
        found[name] = {"what": words, "made_up_orders": round(median(r["made_up"] for r in runs)),
                       "fee_paid_by_the_trickster": round(median(r["fee"] for r in runs)), "after": rows}
    return {"note": "made-up orders, seeded; percent: distance from what honest traders pay", "seeds": seeds,
            "honest_price": TRUE, "cases": found}


def as_table(said: dict) -> str:
    def cell(x: dict) -> str:
        if "worst_percent" not in x:
            return "没有报价"
        return f"{x['worst_percent']:+.1f}%" + (f"（{x['no_price_runs']} 次没有报价）" if x["no_price_runs"] else "")

    lines = ["| 情况 | 时间 | 直接取平均 | 原规则 1 | 加强保护 |", "|---|---|---|---|---|"]
    for case in said["cases"].values():
        for n, row in enumerate(case["after"]):
            if row["after_h"] != 6:
                lines.append(f"| {case['what'] if not n else ''} | {row['after_h']} 小时 | " + " | ".join(
                    cell(row[k]) for k in ("average", "rule1", "rule2")) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--out", type=Path)
    options = parser.parse_args()
    result = summary(options.seeds)
    if options.out:
        options.out.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(as_table(result))
