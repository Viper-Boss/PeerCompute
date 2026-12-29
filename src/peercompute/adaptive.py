"""Spot checks in stages: go on asking only while the answers so far say too little. A simulation, like sampling.py.

A check of 40 samples missed a small loss of quality 85 times out of 100. More samples find it, but cost more, so this
compares ways to spend them. All of them see the same blind answers:

  rule of 40   the check of sampling.py, unchanged
  fixed 40     as many samples, but counting only what matters here (see `worse`)
  fixed mean   always as many samples as the staged check needs on average
  fixed most   always as many as the staged check may use at most
  staged       40 at a time; stops when the evidence is clear, at the most, or when the budget is used up

`worse` is an answer that is wrong where the reference run was right. How often that happens by chance is measured on
the calibration samples. From it alone follow all limits, by exact calculation: the blind samples have no part in them.

No verdict is one of the results and is counted as such: whoever gives fewer verdicts does not look better for it. A
finding is about answers, never about which model ran. The score, the ranking and settlement do not read any of this.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from math import comb, exp, log
from pathlib import Path

from . import sampling
from .sampling import ENOUGH, REFERENCE, Answer, Limits, Sample, StandIn, interval, judge, plain, samples

# Decided before the first blind sample of this seed was made. Nothing below may be changed for the same seed.
SEED = 20261231
MAX_FALSE_ALARMS = 0.05  # aimed at, for all looks of a check together
MAX_MISSES = 0.10  # aimed at, for a loss of MARGIN
MARGIN = 0.05  # the smallest loss worth finding: this much more often worse than chance
STAGE, STAGES = 40, 6
MOST = STAGE * STAGES
CALIBRATION = 24_000  # samples
CHECKS = 1000  # blind checks of each scenario
SHORT = 60  # samples that a budget pays for that is too small

ARMS = ("rule of 40", "fixed 40", "fixed mean", "fixed most", "staged")
WORSE, SLIGHT, CLOSE = "different", "slightly degraded", "close substitute"
# name: what answers, and for how many samples the budget is enough
SCENARIOS: dict[str, tuple[StandIn, int]] = {
    "match": (REFERENCE, MOST),
    SLIGHT: (sampling.SCENARIOS[SLIGHT][1], MOST),
    CLOSE: (sampling.SCENARIOS[CLOSE][1], MOST),
    "missing": (sampling.SCENARIOS["missing"][1], MOST),
    "short budget, match": (REFERENCE, SHORT),
    "short budget, slightly degraded": (sampling.SCENARIOS[SLIGHT][1], SHORT),
}
SHOULD_DIFFER = {SLIGHT, CLOSE, "short budget, slightly degraded"}


# -- the plan ---------------------------------------------------------------------------------------
@cache
def _chances(count: int, rate: float) -> list[float]:
    return [comb(count, k) * rate**k * (1 - rate)**(count - k) for k in range(count + 1)]


@dataclass(frozen=True)
class Plan:
    """All limits. Follows from the calibration samples and the constants above, and from nothing else."""

    chance: float  # how often an answer is worse by chance, at most
    stop: float  # evidence at which the check ends early with "different"
    clear: float  # evidence at which it ends early with "similar"
    last: float  # evidence that is enough for "different" once all samples are used
    mean: int  # samples of `fixed mean`
    fixed: dict[int, int]  # samples -> number of worse answers from which a fixed check says "different"
    old: Limits

    def evidence(self, worse: int, usable: int) -> float:
        """Logarithm of how many times better a loss of MARGIN explains the answers than chance does."""
        a, b = self.chance, self.chance + MARGIN
        return worse * log(b / a) + (usable - worse) * log((1 - b) / (1 - a))

    def look(self, worse: int, usable: int, last: bool) -> str | None:
        """The verdict after a stage, or None to go on."""
        found = self.evidence(worse, usable)
        if found >= self.stop or last and found >= self.last:
            return "different"
        return "similar" if found <= self.clear or last else None

    def expected(self, rate: float) -> dict:
        """Exactly what the staged check does if answers are worse this often: no samples, only arithmetic."""
        going, said, mean = {0: 1.0}, {"different": 0.0, "similar": 0.0}, 0.0
        for stage in range(1, STAGES + 1):
            after: dict[int, float] = {}
            for worse, weight in going.items():
                for more, chance in enumerate(_chances(STAGE, rate)):
                    after[worse + more] = after.get(worse + more, 0.0) + weight * chance
            mean += STAGE * sum(going.values())
            going = {}
            for worse, weight in after.items():
                if verdict := self.look(worse, stage * STAGE, stage == STAGES):
                    said[verdict] += weight
                else:
                    going[worse] = weight
        return {**said, "mean": mean}

    def digest(self) -> str:
        def short(value):  # the last digits differ between computers
            return round(value, 9) if isinstance(value, float) else value

        rules = {"seed": SEED, "aims": [MAX_FALSE_ALARMS, MAX_MISSES, MARGIN], "stages": [STAGE, STAGES], "enough": ENOUGH,
                 **{k: short(getattr(self, k)) for k in ("chance", "stop", "clear", "last", "mean")}, "old": [short(self.old.agree), short(self.old.correct)], "fixed": sorted(self.fixed.items())}
        return "0x" + hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()


def _from(count: int, chance: float) -> int:
    """The fewest worse answers that chance alone reaches in at most MAX_FALSE_ALARMS of the checks."""
    left = 1.0
    for worse, weight in enumerate(_chances(count, chance)):
        if left <= MAX_FALSE_ALARMS:
            return worse
        left -= weight
    return count + 1


def make_plan(worse: int, of: int, old: Limits) -> Plan:
    chance = interval(worse, of)[1]  # rather too high than too low, or there would be too many false alarms
    # The two early ends are Wald's. What they leave of the false alarms is used for the last look.
    stop, clear = log((1 - MAX_MISSES) / MAX_FALSE_ALARMS), log(MAX_MISSES / (1 - MAX_FALSE_ALARMS))
    draft = Plan(chance, stop, clear, stop, 0, {}, old)
    for k in range(MOST + 1):
        plan = Plan(chance, stop, clear, draft.evidence(k, MOST), 0, {}, old)
        if plan.last > clear and plan.expected(chance)["different"] <= MAX_FALSE_ALARMS:
            break
    # Whichever needs more, an honest seller or one with the loss: so `fixed mean` is never given less than `staged`.
    mean = int(max(plan.expected(r)["mean"] for r in (chance, chance + MARGIN))) + 1
    return Plan(chance, stop, clear, plan.last, mean, {n: _from(n, chance) for n in (STAGE, mean, MOST)}, old)


# -- one check --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Result:
    finding: str  # similar, different, uncertain
    why: str  # clear, all samples used, missing answers, budget
    asked: int
    answered: int  # only these cost anything: an order without an answer is refunded
    looks: tuple[dict, ...] = ()

    @property
    def strength(self) -> str:
        """Of the evidence, not of the seller. Without a verdict there is none, and that counts against nobody."""
        return "none" if self.finding == "uncertain" else "strong" if self.why == "clear" else "limited"


@dataclass(frozen=True)
class Pair:
    """The reference run and the seller about one sample. None: no answer."""

    sample: Sample
    reference: str | None
    answer: str | None

    @property
    def usable(self) -> bool:
        return self.reference is not None and self.answer is not None

    @property
    def worse(self) -> bool:
        right = plain(self.sample.expected)
        return self.usable and plain(self.reference) == right != plain(self.answer)


def _count(pairs: list[Pair]) -> tuple[int, int, int]:
    return sum(p.worse for p in pairs), sum(p.usable for p in pairs), sum(p.answer is not None for p in pairs)


def staged(plan: Plan, pairs: list[Pair], budget: int, price: int) -> Result:
    """`budget` and `price` in base units. A stage begins only if all of it can be paid for."""
    looks, asked = [], 0
    while True:
        if (asked + STAGE) * price > budget:
            return Result("uncertain", "budget", asked, looks[-1]["answered"] if looks else 0, tuple(looks))
        asked += STAGE
        worse, usable, answered = _count(pairs[:asked])
        looks.append({"asked": asked, "usable": usable, "answered": answered, "worse": worse, "spent": str(answered * price),
                      "times": round(exp(plan.evidence(worse, usable)), 3) if usable else None})
        if usable < ENOUGH * asked:
            return Result("uncertain", "missing answers", asked, answered, tuple(looks))
        if verdict := plan.look(worse, usable, asked == MOST):
            early = not plan.clear < plan.evidence(worse, usable) < plan.stop
            return Result(verdict, "clear" if early else "all samples used", asked, answered, tuple(looks))


def fixed(plan: Plan, pairs: list[Pair], size: int, budget: int, price: int) -> Result:
    if size * price > budget:  # known beforehand, so nothing is spent
        return Result("uncertain", "budget", 0, 0)
    worse, usable, answered = _count(pairs[:size])
    if usable < ENOUGH * size:
        return Result("uncertain", "missing answers", size, answered)
    return Result("different" if worse >= plan.fixed[size] else "similar", "all samples used", size, answered)


def rule_of_40(plan: Plan, pairs: list[Pair], budget: int, price: int) -> Result:
    if STAGE * price > budget:
        return Result("uncertain", "budget", 0, 0)
    first = pairs[:STAGE]
    said = judge([p.sample for p in first], [p.reference for p in first], [Answer(p.answer) for p in first], plan.old)
    answered = _count(first)[2]
    if said["behaviour"] == "not enough evidence":
        return Result("uncertain", "missing answers", STAGE, answered)
    return Result(said["behaviour"], "all samples used", STAGE, answered)


def run(arm: str, plan: Plan, pairs: list[Pair], budget: int, price: int) -> Result:
    if arm == "staged":
        return staged(plan, pairs, budget, price)
    if arm == "rule of 40":
        return rule_of_40(plan, pairs, budget, price)
    return fixed(plan, pairs, {"fixed 40": STAGE, "fixed mean": plan.mean, "fixed most": MOST}[arm], budget, price)


# -- the study --------------------------------------------------------------------------------------
def _ask(who: StandIn, asked: list[Sample], seed: int) -> list[str | None]:
    return [g and g.output for g in sampling._answers(who, asked, seed)]


def calibrate(seed: int = SEED) -> tuple[Plan, list[Sample], int]:
    """Uses calibration samples only. Also returns how many answers of the matching stand-in were worse by chance."""
    asked = samples(seed, CALIBRATION, blind=False)
    pairs = [Pair(*p) for p in zip(asked, _ask(REFERENCE, asked, seed + 1_000_000), _ask(REFERENCE, asked, seed + 2_000_000), strict=True)]
    found = []
    for i in range(0, CALIBRATION, STAGE):
        group = pairs[i:i + STAGE]
        found.append(judge([p.sample for p in group], [p.reference for p in group], [Answer(p.answer) for p in group], None))
    old = Limits(sampling._limit([f["agree"] for f in found]), sampling._limit([f["correct"] for f in found]))
    worse = _count(pairs)[0]
    return make_plan(worse, CALIBRATION, old), asked, worse


def _quantile(values: list[int], part: float) -> int:
    """The smallest value that at least this part of the checks stays within."""
    return sorted(values)[max(0, -int(-part * len(values) // 1) - 1)]


def _summary(name: str, results: list[Result], price: int) -> dict:
    total = len(results)

    def rate(hits: int) -> dict:
        return sampling._rate(hits, total)  # of all checks, so that giving no verdict improves nothing

    said = [r.finding for r in results]
    asked, paid = [r.asked for r in results], [r.answered * price for r in results]
    differs = name in SHOULD_DIFFER
    return {
        "false_alarms": None if differs else rate(said.count("different")),
        "misses": rate(said.count("similar")) if differs else None,
        "uncertain": rate(said.count("uncertain")),
        "found": rate(said.count("different")) if differs else None,
        "cleared": None if differs else rate(said.count("similar")),
        "why_uncertain": {w: sum(r.why == w and r.finding == "uncertain" for r in results) for w in ("missing answers", "budget")},
        "strength": {s: sum(r.strength == s for r in results) for s in ("strong", "limited", "none")},
        "samples": {"mean": round(sum(asked) / total, 1), **{f"p{q}": _quantile(asked, q / 100) for q in (50, 90, 95)}, "most": max(asked)},
        "cost": {"mean": str(round(sum(paid) / total)), "p95": str(_quantile(paid, 0.95)), "most": str(max(paid)),
                 "reference_runs_mean": round(sum(asked) / total, 1)},
    }


def study(seed: int = SEED, checks: int = CHECKS, price: int = sampling.PRICE, watch: Callable[[str], None] = lambda step: None) -> dict:
    """The limits first, from calibration samples; only then are blind samples made. The same seed gives the same report,
    and fewer checks give the first ones of it."""
    if not (type(seed) is int and 0 <= seed < 2**53 and type(checks) is int and 20 <= checks <= CHECKS and 0 < price < 2**53):
        raise ValueError(f"20 to {CHECKS} checks")
    plan, known, worse = calibrate(seed)
    fixed_as = plan.digest()
    watch("limits fixed")
    blind = samples(seed, checks * MOST, blind=True)
    watch("blind samples made")
    reference = _ask(REFERENCE, blind, seed + 3_000_000)
    answers = {who: _ask(who, blind, seed + 6_000_000) for who in dict.fromkeys(w for w, _ in SCENARIOS.values())}
    results, examples = {}, []
    for name, (who, affordable) in SCENARIOS.items():
        pairs = [Pair(*p) for p in zip(blind, reference, answers[who], strict=True)]
        groups = [pairs[i:i + MOST] for i in range(0, len(pairs), MOST)]
        budget = affordable * price
        by_arm = {arm: [run(arm, plan, g, budget, price) for g in groups] for arm in ARMS}
        results[name] = {arm: _summary(name, found, price) for arm, found in by_arm.items()}
        first = by_arm["staged"][0]
        examples.append({"scenario": name, "finding": first.finding, "why": first.why, "strength": first.strength,
                         "budget": str(budget), "looks": list(first.looks), "proves_model": False})
    if plan.digest() != fixed_as:
        raise RuntimeError("the limits changed after they were fixed")
    chance = plan.expected(plan.chance)
    return {
        "version": 1, "simulated": True, "notice": sampling.SIMULATED, "seed": seed, "checks": checks,
        "plan": {
            "aims": {"false_alarms": MAX_FALSE_ALARMS, "misses": MAX_MISSES, "smallest_loss": MARGIN},
            "stage": STAGE, "stages": STAGES, "most": MOST, "enough": ENOUGH,
            "worse_by_chance": sampling._rate(worse, CALIBRATION), "chance_used": round(plan.chance, 5),
            "ends_early_from": {"different": round(exp(plan.stop), 2), "similar": round(exp(plan.clear), 4)},
            "last_look_from": round(exp(plan.last), 3), "fixed_from": {str(n): k for n, k in sorted(plan.fixed.items())},
            "rule_of_40": {"agree": plan.old.agree, "correct": plan.old.correct},
            "calculated": {"false_alarms": round(chance["different"], 4),
                           "misses": round(plan.expected(plan.chance + MARGIN)["similar"], 4),
                           "mean_if_nothing_is_lost": round(chance["mean"], 1),
                           "mean_with_the_smallest_loss": round(plan.expected(plan.chance + MARGIN)["mean"], 1)},
            "fixed_on": "calibration samples of the matching stand-in only", "digest": fixed_as},
        "samples": {"calibration": CALIBRATION, "blind": len(blind), "in_both": len({s.prompt for s in known} & {s.prompt for s in blind}),
                    "calibration_digest": sampling._digest([known]), "blind_digest": sampling._digest([blind])},
        "sizes": {"rule of 40": STAGE, "fixed 40": STAGE, "fixed mean": plan.mean, "fixed most": MOST, "staged": f"{STAGE}-{MOST}"},
        "cost": {"assumed_price": str(price), "limit": str(MOST * price), "short_budget": str(SHORT * price), "really_paid": "0"},
        "blind": results, "one_check": examples,
        "effects": {"score": "none", "ranking": "none", "money": "none"}, "proves_model": False,
    }


# -- for people -------------------------------------------------------------------------------------
NAMES = {"match": "正常", SLIGHT: "轻度降质", CLOSE: "近似替代", "missing": "缺测", "short budget, match": "预算不足（正常）",
         "short budget, slightly degraded": "预算不足（轻度降质）"}
WAYS = {"rule of 40": "原规则 40 题", "fixed 40": "新指标 40 题", "fixed mean": "固定（同平均题数）", "fixed most": "固定（同上限）",
        "staged": "分阶段加测"}
FINDINGS = {"similar": "未见变差", "different": "明显变差", "uncertain": "不确定"}
WHY = {"clear": "证据已足够，提前结束", "all samples used": "题数用完后判断", "missing answers": "缺少回答", "budget": "预算不够再测一轮"}
STRENGTH = {"strong": "强", "limited": "有限", "none": "不足"}


def _money(units: str) -> str:
    return f"{int(units) / 1_000_000:.2f}"


def markdown(report: dict) -> str:
    """The same in Chinese. Contains no seller, order, address, question or answer."""
    plan, size, cost = report["plan"], report["samples"], report["cost"]

    def percent(rate) -> str:
        return "—" if rate is None else f"{rate['rate']:.1%}（{rate['interval_95'][0]:.1%}–{rate['interval_95'][1]:.1%}）"

    lines = [
        "# 分阶段抽检：模拟对照结果", "",
        "> **全部为模拟。** 作答的是按规则出错的替身程序，没有运行模型，也没有检查任何卖家。结果不能证明运行了哪个模型，也不影响评分、排序或资金。", "",
        f"种子 `{report['seed']}`。校准 {size['calibration']} 题，盲测 {size['blind']} 题，重复 {size['in_both']} 题。"
        f"每种情况抽检 {report['checks']} 次，各方案看到的是同一批回答。", "",
        "## 盲测前固定的规则", "", "| 项目 | 值 |", "|---|---|",
        f"| 误报目标 | 不超过 {plan['aims']['false_alarms']:.0%}，包括全部阶段 |",
        f"| 漏报目标 | 变差多出 {plan['aims']['smallest_loss']:.0%} 时，不超过 {plan['aims']['misses']:.0%} |",
        f"| 每阶段与上限 | {plan['stage']} 题，最多 {plan['stages']} 阶段共 {plan['most']} 题 |",
        f"| 费用上限 | {_money(cost['limit'])} mUSD（假设单价 {_money(cost['assumed_price'])}） |",
        f"| 提前判为变差 | 证据达到 {plan['ends_early_from']['different']:g} 倍 |",
        f"| 提前判为未见变差 | 证据降到 {plan['ends_early_from']['similar']:.3f} 倍 |",
        f"| 用完题数后判为变差 | 证据达到 {plan['last_look_from']:.2f} 倍 |",
        f"| 可用回答 | 不到 {plan['enough']:.0%} 就不判断 |",
        f"| 规则摘要 | `{plan['digest']}` |", "",
        f"计算值：误报 {plan['calculated']['false_alarms']:.1%}，漏报 {plan['calculated']['misses']:.1%}。", ""]
    for name, arms in report["blind"].items():
        wrong = "漏报" if name in SHOULD_DIFFER else "误报"
        lines += [f"## {NAMES[name]}", "", f"| 方案 | {wrong}（95% 区间） | 不确定（95% 区间） | 平均题数 | 中位 | 九成以内 | 95% 以内 | 平均成本 | 95% 以内成本 |",
                  "|---|---|---|---:|---:|---:|---:|---:|---:|"]
        for arm, r in arms.items():
            n = r["samples"]
            lines.append(f"| {WAYS[arm]} | {percent(r['misses'] or r['false_alarms'])} | {percent(r['uncertain'])} | {n['mean']:g} | {n['p50']}"
                         f" | {n['p90']} | {n['p95']} | {_money(r['cost']['mean'])} | {_money(r['cost']['p95'])} |")
        lines.append("")
    lines += ["比例的分母是全部抽检，不确定的也在内。成本单位为 mUSD，只计收到的回答，另需自己运行同样题数的参考。本次实际支付 0。", "",
              "## 限制", "", "- 出错率是假设值，不来自真实模型。", "- 只统计“参考答对而卖家答错”。更好或同样好的另一个模型不会被发现。",
              "- 卖家若认出样例，可以只对样例用好模型。", "- 卖家少答一成以上，只会得到“不确定”。", ""]
    return "\n".join(lines)


def save(report: dict, out: Path) -> None:
    """A new file: `.md` or `.svg` for people, anything else as JSON."""
    text = markdown(report) if out.suffix == ".md" else picture(report) if out.suffix == ".svg" else \
        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    with out.open("x", encoding="utf-8", newline="\n") as file:
        file.write(text)


COLOURS = {"different": "#257de0", "similar": "#f47230", "uncertain": "#8a8f98"}
SHOWN = ("match", SLIGHT, CLOSE)


def picture(report: dict) -> str:
    """How often each way was right, wrong or without a verdict, and what it needed."""
    left, wide, right, row, top = 190, 420, 660, 26, 112
    out, y = [], top
    for name in SHOWN:
        out.append(f'<text x="24" y="{y + 14}" class="h">{NAMES[name]}</text>'
                   f'<text x="{left}" y="{y + 14}" class="d">{"应判为明显变差，橙色为漏报" if name in SHOULD_DIFFER else "应判为未见变差，蓝色为误报"}</text>')
        y += 24
        for arm in ARMS:
            r = report["blind"][name][arm]
            of = {"different": r["found"] or r["false_alarms"], "similar": r["misses"] or r["cleared"], "uncertain": r["uncertain"]}
            out.append(f'<text x="{left - 10}" y="{y + 14}" class="e{" b" if arm == "staged" else ""}">{WAYS[arm]}</text>')
            x = float(left)
            for kind, rate in of.items():
                w = rate["rate"] * wide
                if w > 0:
                    out.append(f'<rect x="{x:.1f}" y="{y + 2}" width="{max(w - 2, 1):.1f}" height="16" fill="{COLOURS[kind]}"/>')
                x += w
            wrong = r["misses"] or r["false_alarms"]
            out.append(f'<text x="{left + wide + 6}" y="{y + 14}">{wrong["rate"]:.1%}</text>'
                       f'<text x="{right + 100}" y="{y + 14}" class="n">{r["samples"]["mean"]:.0f}</text>'
                       f'<text x="{right + 150}" y="{y + 14}" class="n">{r["samples"]["p95"]}</text>'
                       f'<text x="{right + 215}" y="{y + 14}" class="n">{_money(r["cost"]["mean"])}</text>')
            y += row
        y += 16
    legend = "".join(f'<rect x="{24 + i * 120}" y="66" width="12" height="12" fill="{COLOURS[k]}"/><text x="{42 + i * 120}" y="77">{FINDINGS[k]}</text>'
                     for i, k in enumerate(COLOURS))
    heads = "".join(f'<text x="{x}" y="{top - 8}" class="{c}">{t}</text>' for x, t, c in (
        (left + wide + 6, "误判率", "d"), (right + 100, "平均题数", "n d"), (right + 150, "95%", "n d"), (right + 215, "成本", "n d")))
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 900 {y + 34}" width="900" height="{y + 34}" role="img" aria-label="五种抽检方案的模拟对照">
<style>text{{font:13px "Segoe UI","Microsoft YaHei","PingFang SC","Noto Sans CJK SC",sans-serif;fill:#191919}}.h{{font-size:15px;font-weight:600}}.t{{font-size:18px;font-weight:600}}.d{{fill:#666;font-size:12px}}.e,.n{{text-anchor:end}}.b{{font-weight:700}}</style>
<rect width="100%" height="100%" fill="#fff"/>
<text x="24" y="32" class="t">分阶段抽检与固定抽检对照（模拟）</text>
<text x="24" y="52" class="d">每种情况盲测 {report["checks"]} 次，种子 {report["seed"]}。没有运行模型，也没有检查任何卖家。</text>
{legend}{heads}
{chr(10).join(out)}
<text x="24" y="{y + 16}" class="d">成本为每次抽检的平均值，单位 mUSD，按假设单价计算，不含自己运行参考的开销。95%：这一比例的抽检不超过该题数。</text>
</svg>
'''
