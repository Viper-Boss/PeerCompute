"""Spot checks of model behaviour with made-up public samples. A simulation: no model and no seller is involved.

The question is what such a check could tell a buyer, and how often it would be wrong. Three things are kept apart:

  signature   did the seller sign exactly this answer for this order? Says nothing about the model.
  behaviour   do the answers look like those of a reference run of the declared model? Never proves that it ran:
              another model may answer alike, and a seller may treat samples better than real questions.
  evidence    were enough answers usable to say anything at all? Missing ones are neither good nor bad.

Results are about scenarios, not sellers. Nothing here is read by the score, the ranking or settlement.
"""

import hashlib
import json
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from math import sqrt
from pathlib import Path

from eth_account import Account

from .backends import Backend, BackendError, Generation
from .protocol import (
    Delivery,
    InferenceRequest,
    Offer,
    Quote,
    Receipt,
    SignedInference,
    Terms,
    digest,
    new_salt,
    salted_digest,
    sign,
)
from .verify import local_problems

SIMULATED = "SIMULATED: rule-based stand-ins answered; no model ran and no seller was checked"
# The blind samples of 20261229 were looked at while the rule for the limits was still being corrected, so they are
# not blind any more. The rule was fixed before this seed was used for the first time.
SEED = 20261230
PRICE = 250_000  # assumed price of one order, only to work out what the samples would cost
MAX_FALSE_ALARMS = 0.05  # of both limits together, on the calibration samples; the blind ones show what became of it
ENOUGH = 0.9  # of the samples need a usable answer


# -- samples ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Sample:
    """Written for this project, from a seed. Contains nobody's data and may be published."""

    prompt: str
    expected: str


WORDS = ("river", "lantern", "copper", "meadow", "signal", "harbor", "violet", "timber", "orchid", "granite", "pepper", "canvas")


def _make(r: random.Random) -> Sample:
    kind = r.randrange(5)
    a, b, c = r.randrange(100, 1000), r.randrange(100, 1000), r.randrange(2, 10)
    if kind == 0:
        return Sample(f"Compute {a} + {b} * {c}. Reply with the number only.", str(a + b * c))
    if kind == 1:
        numbers = r.sample(range(10, 1000), 6)
        return Sample(f"Sort ascending: {' '.join(map(str, numbers))}. Reply with the numbers only.", " ".join(map(str, sorted(numbers))))
    if kind == 2:
        word = "".join(r.sample(r.choice(WORDS) + r.choice(WORDS), 7))
        return Sample(f"Reverse the letters: {word}. Reply with the result only.", word[::-1])
    if kind == 3:
        words = [r.choice(WORDS) for _ in range(14)]
        return Sample(f"How often does '{words[0]}' occur: {' '.join(words)}. Reply with the number only.", str(words.count(words[0])))
    return Sample(f"What is the remainder of {a * b} divided by {a % 90 + 7}? Reply with the number only.", str(a * b % (a % 90 + 7)))


def is_blind(prompt: str) -> bool:
    """Each prompt belongs to one side for good, whatever the seed, so none can be in both sets."""
    return hashlib.sha256(prompt.encode()).digest()[0] % 2 == 1


def samples(seed: int, count: int, *, blind: bool) -> list[Sample]:
    r, found = random.Random(f"{seed}/{'blind' if blind else 'calibration'}"), {}
    while len(found) < count:
        made = _make(r)
        if is_blind(made.prompt) == blind:
            found.setdefault(made.prompt, made)
    return list(found.values())


# -- stand-ins for models ---------------------------------------------------------------------------
def _chance(*parts) -> float:
    return int.from_bytes(hashlib.sha256("/".join(map(str, parts)).encode()).digest()[:7]) / 2**56


def solve(prompt: str) -> str:
    """Works the answer out from the text of the prompt, as a stand-in gets nothing else."""
    n = [int(x) for x in re.findall(r"\d+", prompt)]
    if prompt.startswith("Compute"):
        return str(n[0] + n[1] * n[2])
    if prompt.startswith("Sort"):
        return " ".join(map(str, sorted(n)))
    if prompt.startswith("Reverse"):
        return prompt.split(": ")[1].split(".")[0][::-1]
    if prompt.startswith("How often"):
        return str(prompt.split(": ")[1].split(".")[0].split().count(prompt.split("'")[1]))
    if prompt.startswith("What is the remainder"):
        return str(n[0] % n[1])
    raise BackendError("not one of the samples")


@dataclass(frozen=True)
class StandIn:
    """Behaves like a model in one respect only: it is wrong now and then, and always on the same prompts.

    family: stand-ins of one family fail on the same prompts; the one with more errors fails on more of them.
    jitter: part of the prompts on which a run differs by chance, as real servers do even at temperature 0.
    silent: part of the requests without an answer."""

    family: str
    errors: float
    jitter: float = 0.02
    silent: float = 0.0

    def generate(self, prompt: str, max_tokens: int, temperature: float, seed: int) -> Generation:
        if _chance("silent", self.family, prompt, seed) < self.silent:
            raise BackendError("no answer")
        said = solve(prompt)
        wrong = _chance("error", self.family, prompt) < self.errors
        if _chance("jitter", self.family, self.errors, prompt, seed) < self.jitter:
            wrong = not wrong
        if wrong:  # the same wrong answer each time, and another one for another family
            shift = 1 + int(_chance("which", self.family, prompt) * 9)
            said = " ".join(str(int(w) + shift) if w.isdigit() else w[shift % len(w):] + w[:shift % len(w)] + "e" for w in said.split())
        return Generation(said, len(prompt.split()), len(said.split()))


REFERENCE = StandIn("declared", 0.10)
SCENARIOS: dict[str, tuple[str, StandIn]] = {
    "match": ("the declared model", REFERENCE),
    "substitute": ("another model, clearly weaker", StandIn("other", 0.30)),
    "close substitute": ("another model, almost as good", StandIn("neighbour", 0.12)),
    "low quality": ("the declared model, degraded", StandIn("declared", 0.30)),
    "slightly degraded": ("the declared model, a little worse", StandIn("declared", 0.15)),
    "missing": ("the declared model, one answer in four missing", StandIn("declared", 0.10, silent=0.25)),
}
SHOULD_DIFFER = ("substitute", "close substitute", "low quality", "slightly degraded")


# -- one check --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Answer:
    output: str | None  # None: none came
    signed: bool | None = None  # by the seller for this order; None: not looked at


@dataclass(frozen=True)
class Limits:
    """Fixed on the calibration samples before any blind sample is seen."""

    agree: float
    correct: float


def plain(text: str) -> str:
    return " ".join(text.strip().rstrip(".").lower().split())


def judge(asked: list[Sample], reference: list[str | None], answers: list[Answer], limits: Limits | None) -> dict:
    """The three findings about one set of answers, each on its own."""
    if not asked or not len(asked) == len(reference) == len(answers):
        raise ValueError("one reference and one answer for each sample")
    looked = [a.signed for a in answers if a.output is not None and a.signed is not None]
    # An answer the seller did not sign may be somebody else's, so it says nothing about the seller.
    usable = [(s, r, a.output) for s, r, a in zip(asked, reference, answers, strict=True)
              if r is not None and a.output is not None and a.signed is not False]
    agree = sum(plain(r) == plain(o) for _, r, o in usable) / len(usable) if usable else None
    correct = sum(plain(s.expected) == plain(o) for s, _, o in usable) / len(usable) if usable else None
    enough = len(usable) >= ENOUGH * len(asked)
    return {
        "signature": "not checked" if not looked else "consistent" if all(looked) else "inconsistent",
        "behaviour": "not enough evidence" if not enough else "no limits yet" if limits is None else
                     "similar" if agree >= limits.agree and correct >= limits.correct else "different",
        "evidence": {"asked": len(asked), "usable": len(usable), "missing": len(asked) - len(usable), "enough": enough},
        "agree": agree, "correct": correct,
        "proves_model": False,
    }


def _answers(backend: Backend, asked: list[Sample], seed: int) -> list[Generation | None]:
    found = []
    for i, sample in enumerate(asked):
        try:
            found.append(backend.generate(sample.prompt, 64, 0.0, seed + i))
        except BackendError:
            found.append(None)
    return found


def _limit(values: list[float]) -> float:
    """The highest one that at most half of MAX_FALSE_ALARMS of these matching checks fall below, as there are two."""
    return sorted(values)[int(MAX_FALSE_ALARMS / 2 * len(values))]


def interval(hits: int, total: int) -> tuple[float, float]:
    """95 % Wilson interval: what the true rate may well be after so few checks."""
    if not total:
        return 0.0, 1.0
    z, p = 1.96, hits / total
    middle, half = p + z * z / (2 * total), z * sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return max(0.0, (middle - half) / (1 + z * z / total)), min(1.0, (middle + half) / (1 + z * z / total))


def _rate(hits: int, total: int) -> dict:
    low, high = interval(hits, total)
    return {"count": hits, "of": total, "rate": round(hits / total, 4) if total else None,
            "interval_95": [round(low, 4), round(high, 4)]}


# -- the study --------------------------------------------------------------------------------------
def study(seed: int = SEED, checks: int = 200, size: int = 40, price: int = PRICE,
          clock: Callable[[], float] = time.perf_counter) -> dict:
    """Fix the limits on calibration samples, then try them on blind ones. All but the times follows from the seed."""
    if not (type(seed) is int and 0 <= seed < 2**53 and 20 <= checks <= 500 and 10 <= size <= 200 and 0 < price < 2**53):
        raise ValueError("20 to 500 checks of 10 to 200 samples each")
    began = clock()

    def groups(blind: bool) -> list[list[Sample]]:
        made = samples(seed, checks * size, blind=blind)
        return [made[i * size:(i + 1) * size] for i in range(checks)]

    def text(found: list[Generation | None]) -> list[str | None]:
        return [g and g.output for g in found]

    def run(group: list[Sample], backend: Backend, number: int, limits: Limits | None) -> tuple[dict, dict]:
        first = clock()
        mine = _answers(REFERENCE, group, seed + 1_000_000 + number * size)
        theirs = _answers(backend, group, seed + 2_000_000 + number * size)
        found = judge(group, text(mine), [Answer(t) for t in text(theirs)], limits)
        tokens = {"prompt": sum(g.prompt_tokens for g in theirs if g), "completion": sum(g.completion_tokens for g in theirs if g)}
        return found, {"seconds": clock() - first, "answered": sum(g is not None for g in theirs), "tokens": tokens}

    calibration, blind = groups(False), groups(True)
    first = [run(group, REFERENCE, i, None)[0] for i, group in enumerate(calibration)]
    limits = Limits(_limit([f["agree"] for f in first]), _limit([f["correct"] for f in first]))
    calibrated = clock()

    results = {}
    for name, (about, backend) in SCENARIOS.items():
        found, used = zip(*(run(group, backend, checks + i, limits) for i, group in enumerate(blind)))
        said = [f["behaviour"] for f in found]
        judged = [f for f in found if f["evidence"]["enough"]]
        answered = sum(u["answered"] for u in used)
        results[name] = {
            "about": about, "checks": checks, "samples": checks * size,
            "similar": said.count("similar"), "different": said.count("different"),
            "not_enough_evidence": said.count("not enough evidence"),
            "agree_mean": round(sum(f["agree"] for f in judged) / len(judged), 4) if judged else None,
            "correct_mean": round(sum(f["correct"] for f in judged) / len(judged), 4) if judged else None,
            "false_alarms": _rate(said.count("different"), len(judged)) if name not in SHOULD_DIFFER else None,
            "misses": _rate(said.count("similar"), len(judged)) if name in SHOULD_DIFFER else None,
            "seconds": round(sum(u["seconds"] for u in used), 3),
            "cost": {"requests": checks * size, "answered": answered, "reference_requests": checks * size,
                     "prompt_tokens": sum(u["tokens"]["prompt"] for u in used),
                     "completion_tokens": sum(u["tokens"]["completion"] for u in used),
                     # An order without an answer is refunded in full.
                     "if_each_were_an_order": str(answered * price)},
        }
    tried = clock()
    example = [_signed_example(name, blind[0], backend, limits, seed, price) for name, (_, backend) in SCENARIOS.items()]
    example.append(_signed_example("changed after signing", blind[0], REFERENCE, limits, seed, price, change=True))
    return {
        "version": 1, "simulated": True, "notice": SIMULATED, "seed": seed,
        "samples": {"source": "written for this project, generated from the seed, may be published",
                    "checks": checks, "per_check": size, "calibration": checks * size, "blind": checks * size,
                    "in_both": len({s.prompt for g in calibration for s in g} & {s.prompt for g in blind for s in g}),
                    "calibration_digest": _digest(calibration), "blind_digest": _digest(blind)},
        "limits": {"agree": round(limits.agree, 4), "correct": round(limits.correct, 4), "aimed_false_alarms": MAX_FALSE_ALARMS,
                   "enough": ENOUGH, "fixed_on": "calibration samples of the matching stand-in only"},
        "blind": results,
        "one_check_with_signatures": example,
        "seconds": {"calibration": round(calibrated - began, 3), "blind": round(tried - calibrated, 3),
                    "signatures": round(clock() - tried, 3)},
        "cost": {"assumed_price": str(price), "one_check_as_orders": str(size * price), "really_paid": "0"},
        "effects": {"score": "none", "ranking": "none", "money": "none"},
        "limits_of_this": [
            "proves no model: similar behaviour, a signature or both together are not evidence of what really ran",
            "the error rates are assumptions; real models may be closer together or further apart",
            "the times are those of the stand-ins; a real model needs far longer",
            "a seller who recognises the samples can answer them with another model than real questions",
        ],
    }


def _digest(groups: list[list[Sample]]) -> str:
    listed = [[s.prompt, s.expected] for g in groups for s in g]
    return "0x" + hashlib.sha256(json.dumps(listed, separators=(",", ":")).encode()).hexdigest()


def _signed_example(name: str, asked: list[Sample], backend: Backend, limits: Limits, seed: int, price: int, change=False) -> dict:
    """One check with real signatures of throwaway keys, on paper only: no order is made and no chain is asked."""
    seller, buyer, escrow = Account.create(), Account.create(), "0x" + 40 * "0"
    reference = [g and g.output for g in _answers(REFERENCE, asked, seed + 1_000_000)]
    answers = [Answer(None) if made is None else _deliver(sample, made, seller, buyer, escrow, price, change and i == 0)
               for i, (sample, made) in enumerate(zip(asked, _answers(backend, asked, seed + 2_000_000), strict=True))]
    found = judge(asked, reference, answers, limits)
    return {"scenario": name, **found, "agree": found["agree"] and round(found["agree"], 4),
            "correct": found["correct"] and round(found["correct"], 4)}


def _deliver(sample: Sample, made: Generation, seller, buyer, escrow: str, price: int, change: bool) -> Answer:
    """What the seller declares is always the same model, whatever answered: that is all a signature covers."""
    terms = Terms(model="declared-model (simulated)", revision="none", weights_sha256="none", quantization="none", license="none",
                  backend="simulated", max_prompt_chars=4000, max_output_tokens=64)
    quote = Quote(buyer=buyer.address, seller=seller.address, token=escrow, amount=price, termsHash=terms.hash(), expiresAt=1,
                  deliveryWindow=60, reviewWindow=60, nonce=new_salt())
    offer = Offer(protocol="example", chain_id=31337, escrow=escrow, terms=terms, quote=quote, signature=sign(quote, escrow, seller))
    order, salt = digest(quote, escrow), new_salt()
    asked = InferenceRequest(orderId=order, promptDigest=salted_digest(salt, sample.prompt), maxTokens=64, temperatureMilli=0, seed=0)
    sent = SignedInference(request=asked, prompt=sample.prompt, prompt_salt=salt, signature=sign(asked, escrow, buyer))
    receipt = Receipt(orderId=order, requestDigest=digest(asked, escrow), termsHash=terms.hash(), outputDigest=salted_digest(salt, made.output),
                      promptTokens=made.prompt_tokens, completionTokens=made.completion_tokens, completedAt=1)
    delivery = Delivery(output=made.output + (" (changed)" if change else ""), output_salt=salt, receipt=receipt,
                        signature=sign(receipt, escrow, seller))
    return Answer(delivery.output, not local_problems(offer, sent, delivery))


def markdown(report: dict) -> str:
    """The same in Chinese, for people. Contains no seller, order, address or answer."""
    names = {"match": "匹配", "substitute": "替代（明显较弱）", "close substitute": "替代（能力接近）", "low quality": "低质量",
             "slightly degraded": "轻度降质",
             "missing": "缺测", "changed after signing": "签名后被改动"}
    words = {"consistent": "一致", "inconsistent": "不一致", "not checked": "未检查", "similar": "相似", "different": "不同",
             "not enough evidence": "证据不足"}

    def percent(rate) -> str:
        if rate is None:
            return "—"
        if rate["rate"] is None:
            return "无法计算"
        low, high = rate["interval_95"]
        return f"{rate['rate']:.1%}（{rate['count']}/{rate['of']}，区间 {low:.1%}–{high:.1%}）"

    size, limits = report["samples"], report["limits"]
    lines = [
        "# 模拟抽检结果", "",
        "> **全部为模拟。** 作答的是按规则出错的替身程序，没有运行模型，也没有检查任何卖家。抽检通过不能证明运行了哪个模型。", "",
        f"固定种子 `{report['seed']}`。校准 {size['calibration']} 题、盲测 {size['blind']} 题，重复 {size['in_both']} 题。"
        f"每次抽检 {size['per_check']} 题，每种情况抽检 {size['checks']} 次。",
        f"校准后固定的下限：与参考一致 {limits['agree']:.1%}，答对 {limits['correct']:.1%}；可用答案须达 {limits['enough']:.0%}。", "",
        "## 盲测", "", "| 情况 | 相似 | 不同 | 证据不足 | 误报率 | 漏报率 | 耗时（秒） |", "|---|---:|---:|---:|---|---|---:|"]
    for name, r in report["blind"].items():
        lines.append(f"| {names[name]} | {r['similar']} | {r['different']} | {r['not_enough_evidence']} | {percent(r['false_alarms'])}"
                     f" | {percent(r['misses'])} | {r['seconds']:.2f} |")
    cost = int(report["cost"]["one_check_as_orders"]) / 1_000_000
    lines += ["", "证据不足的抽检不计入误报率和漏报率。区间为 95% Wilson 区间。", "", "## 成本", "",
              f"每次抽检需向卖家提问 {size['per_check']} 次，另运行参考 {size['per_check']} 次。按假设的单价"
              f" {int(report['cost']['assumed_price']) / 1_000_000:g} mUSD 下单，一次抽检约需 {cost:g} mUSD。本次实际支付 0。",
              "", "| 情况 | 提问 | 收到回答 | 输入 token | 输出 token |", "|---|---:|---:|---:|---:|"]
    for name, r in report["blind"].items():
        c = r["cost"]
        lines.append(f"| {names[name]} | {c['requests']} | {c['answered']} | {c['prompt_tokens']} | {c['completion_tokens']} |")
    lines += ["", "token 数是替身程序按词数计的，不是真实计量。", "", "## 三种结论分开看（各一次抽检）", "",
              "| 情况 | 签名 | 行为 | 可用答案 |", "|---|---|---|---:|"]
    for r in report["one_check_with_signatures"]:
        lines.append(f"| {names[r['scenario']]} | {words[r['signature']]} | {words[r['behaviour']]} | {r['evidence']['usable']}/{r['evidence']['asked']} |")
    lines += ["", "替代和降质的签名同样一致：签名只说明答案是卖家发出的。这里各取第一次抽检，未经挑选，单次结果可能漏报或误报。", "", "## 限制", "",
              "- 出错率是假设值，真实模型之间的差别可能更小或更大。", "- 耗时是替身程序的，真实模型会慢得多。",
              "- 卖家若认出样例，可以只对样例用好模型。", "- 结果不影响评分、排序或资金。", ""]
    return "\n".join(lines)


def save(report: dict, out: Path) -> None:
    """A new file: `.md` for people, anything else as JSON."""
    text = markdown(report) if out.suffix == ".md" else json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    with out.open("x", encoding="utf-8", newline="\n") as file:
        file.write(text)
