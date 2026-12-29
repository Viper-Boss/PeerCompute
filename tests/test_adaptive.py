"""Spot checks in stages: limits fixed before the blind samples, a budget that holds, and no verdict counted as one."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from peercompute import adaptive, cli, sampling
from peercompute.adaptive import MARGIN, MOST, STAGE, Pair, Plan
from peercompute.sampling import Sample, StandIn

PRICE = sampling.PRICE
FIXED_FIRST = "0x2fa56b162b606a745f550c2de060a9f969b78e62e1b43c0a2b9f19da25a67e6b"


@pytest.fixture(scope="module")
def plan():
    return adaptive.calibrate()[0]


def pairs(worse=(), missing=(), count=MOST):
    """All right, except that the seller is wrong or silent at these places."""
    return [Pair(Sample(str(i), "1"), "1", None if i in missing else "2" if i in worse else "1") for i in range(count)]


def finding(plan, asked, arm="staged", budget=MOST * PRICE):
    r = adaptive.run(arm, plan, asked, budget, PRICE)
    return r.finding, r.why, r.asked


# -- the rule ---------------------------------------------------------------------------------------
def test_the_rule_is_the_one_that_was_published_before_the_blind_samples(plan):
    """If this fails, the rule was changed: then the blind samples of this seed are used up, and a new seed is needed."""
    assert (adaptive.SEED, plan.digest()) == (20261231, FIXED_FIRST)


def test_the_aims_are_met_by_exact_calculation(plan):
    chance, loss = plan.expected(plan.chance), plan.expected(plan.chance + MARGIN)
    assert 0.02 < chance["different"] <= adaptive.MAX_FALSE_ALARMS and loss["similar"] <= adaptive.MAX_MISSES
    for said in (chance, loss):
        assert said["different"] + said["similar"] == pytest.approx(1) and STAGE < said["mean"] < plan.mean <= MOST
    # A lower last limit would have too many false alarms, so nothing was given away either.
    k = next(k for k in range(MOST) if plan.evidence(k, MOST) >= plan.last)
    lower = Plan(**{**plan.__dict__, "last": plan.evidence(k - 1, MOST)})
    assert lower.expected(plan.chance)["different"] > adaptive.MAX_FALSE_ALARMS
    for size, least in plan.fixed.items():
        tail = [sum(adaptive._chances(size, plan.chance)[k:]) for k in (least - 1, least)]
        assert tail[0] > adaptive.MAX_FALSE_ALARMS >= tail[1]


def test_calculation_agrees_with_an_independent_count(plan):
    """By playing it with a coin instead of adding up chances."""
    import random
    r, tries, rate, different, used = random.Random(1), 4000, plan.chance + MARGIN, 0, 0
    for _ in range(tries):
        said = adaptive.staged(plan, pairs({i for i in range(MOST) if r.random() < rate}), MOST * PRICE, PRICE)
        different += said.finding == "different"
        used += said.asked
    exact = plan.expected(rate)
    assert different / tries == pytest.approx(exact["different"], abs=0.02) and used / tries == pytest.approx(exact["mean"], rel=0.05)


def test_the_blind_samples_have_no_part_in_the_limits(monkeypatch):
    sides, real = [], adaptive.samples
    monkeypatch.setattr(adaptive, "samples", lambda seed, count, *, blind: sides.append(blind) or real(seed, count, blind=blind))
    adaptive.calibrate(7)
    assert sides == [False]
    steps = []
    said = adaptive.study(7, checks=20, watch=lambda step: steps.append((step, sides[1:].count(True))))
    assert steps == [("limits fixed", 0), ("blind samples made", 1)] and said["samples"]["in_both"] == 0
    # However the blind part turns out, the limits stay.
    monkeypatch.setattr(adaptive, "SCENARIOS", {"match": (StandIn("other", 0.9), MOST)})
    assert adaptive.study(7, checks=20)["plan"] == said["plan"]


# -- one check --------------------------------------------------------------------------------------
def test_when_it_stops(plan):
    assert finding(plan, pairs(range(10))) == ("different", "clear", 40)
    clear = finding(plan, pairs())
    assert clear[:2] == ("similar", "clear") and STAGE <= clear[2] < MOST
    # Wrong answers that come slowly keep it going up to the most, and then there is a verdict.
    slowly = {i for i in range(MOST) if i % 23 == 0}
    kept = finding(plan, pairs(slowly))
    assert kept[1:] == ("all samples used", MOST) and kept[0] in ("similar", "different")
    asked = adaptive.staged(plan, pairs(slowly), MOST * PRICE, PRICE)
    assert [look["asked"] for look in asked.looks] == list(range(STAGE, MOST + 1, STAGE)) and asked.strength == "limited"


def test_later_answers_do_not_matter_once_it_has_ended(plan):
    first = adaptive.staged(plan, pairs(range(10)), MOST * PRICE, PRICE)
    assert first == adaptive.staged(plan, pairs(range(10), missing=range(40, MOST)), MOST * PRICE, PRICE)


def test_only_what_the_reference_got_right_counts():
    s = Sample("q", "1")
    assert Pair(s, "1", "2").worse and not Pair(s, "2", "2").worse and not Pair(s, "2", "3").worse
    assert not Pair(s, "2", "1").worse and not Pair(s, "1", " 1. ").worse
    assert not Pair(s, "1", None).worse and not Pair(s, None, "2").usable


@pytest.mark.parametrize("arm", adaptive.ARMS)
def test_missing_answers_are_nobodys_fault(plan, arm):
    assert finding(plan, pairs(missing=range(0, MOST, 4)), arm)[:2] == ("uncertain", "missing answers")
    # Even if all that did come were wrong.
    assert finding(plan, pairs(range(MOST), missing=range(0, MOST, 4)), arm)[0] == "uncertain"
    few = adaptive.run(arm, plan, pairs(missing=(1, 2, 3)), MOST * PRICE, PRICE)
    assert few.finding == "similar" and few.answered == few.asked - 3


def test_the_budget_is_never_passed(plan):
    slowly = pairs({i for i in range(MOST) if i % 23 == 0})
    for affordable in range(0, MOST + 1, 10):
        for arm in adaptive.ARMS:
            r = adaptive.run(arm, plan, slowly, affordable * PRICE, PRICE)
            assert r.asked <= affordable
            if arm == "staged" and affordable < MOST:
                assert (r.finding, r.why, r.strength) == ("uncertain", "budget", "none") and r.asked == affordable // STAGE * STAGE
    assert finding(plan, slowly, "fixed most", MOST * PRICE - 1) == ("uncertain", "budget", 0)
    # Clear evidence within a small budget is still a verdict.
    assert finding(plan, pairs(range(10)), budget=60 * PRICE) == ("different", "clear", 40)


def test_strength_is_about_the_evidence(plan):
    strong, none = adaptive.staged(plan, pairs(range(10)), MOST * PRICE, PRICE), adaptive.staged(plan, pairs(), 0, PRICE)
    assert strong.strength == "strong" and strong.looks[0]["times"] > 18
    assert (none.strength, none.looks, none.asked) == ("none", (), 0)


# -- the study --------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def small():
    return adaptive.study(7, checks=40)


def test_every_check_is_counted(small):
    for name, arms in small["blind"].items():
        assert set(arms) == set(adaptive.ARMS)
        for r in arms.values():
            parts = [r[k] for k in ("false_alarms", "misses", "uncertain", "found", "cleared") if r[k]]
            assert len(parts) == 3 and sum(p["count"] for p in parts) == 40 and {p["of"] for p in parts} == {40}
            assert sum(r["why_uncertain"].values()) == r["uncertain"]["count"] == r["strength"]["none"]
            assert sum(r["strength"].values()) == 40 and (r["misses"] is None) == (name not in adaptive.SHOULD_DIFFER)
            assert r["samples"]["p50"] <= r["samples"]["p90"] <= r["samples"]["p95"] <= r["samples"]["most"] <= MOST
            assert int(r["cost"]["most"]) <= int(small["cost"]["limit"])
        if name.startswith("short budget"):
            assert max(r["samples"]["most"] for r in arms.values()) <= adaptive.SHORT
            assert arms["fixed most"]["uncertain"]["count"] == 40 and arms["fixed most"]["cost"]["most"] == "0"
    assert small["blind"]["missing"]["staged"]["uncertain"]["rate"] > 0.9


def test_fewer_checks_are_the_first_ones(small):
    again = adaptive.study(7, checks=20)
    assert again["one_check"] == small["one_check"] and again["plan"] == small["plan"] != adaptive.study(8, checks=20)["plan"]
    assert adaptive.study(7, checks=20) == again


def test_quantiles():
    assert [adaptive._quantile(list(range(1, 11)), q) for q in (0.5, 0.9, 0.95, 1.0)] == [5, 9, 10, 10]
    assert adaptive._quantile([7], 0.5) == 7


@pytest.mark.parametrize("bad", [{"seed": -1}, {"seed": 1.0}, {"checks": 19}, {"checks": 1001}, {"checks": 20.0}, {"price": 0}])
def test_bounds(bad):
    with pytest.raises(ValueError):
        adaptive.study(**bad)


def test_nothing_that_ranks_or_pays_reads_the_result():
    source = Path(adaptive.__file__).parent
    users = {p.name for p in source.glob("*.py") if "adaptive" in p.read_text(encoding="utf-8")} - {"adaptive.py"}
    assert users <= {"hall.py", "cli.py"}


def test_nothing_private_and_no_claim_about_the_model(small):
    text = json.dumps(small) + adaptive.markdown(small) + adaptive.picture(small)
    for private in ("Compute", "Sort ascending", "address", "buyer"):
        assert private not in text
    assert small["proves_model"] is False and not any(x["proves_model"] for x in small["one_check"])
    assert small["effects"] == {"score": "none", "ranking": "none", "money": "none"} and small["cost"]["really_paid"] == "0"
    assert "没有运行模型" in adaptive.markdown(small) and "不能证明" in adaptive.markdown(small) and "没有运行模型" in adaptive.picture(small)


def test_command(tmp_path):
    out = [tmp_path / f"a.{kind}" for kind in ("json", "md", "svg")]
    options = ["check", "stages", "--checks", "20", *(part for path in out for part in ("--out", str(path)))]
    done = CliRunner().invoke(cli.app, options)
    assert done.exit_code == 0 and "SIMULATED" in done.output
    assert json.loads(out[0].read_text(encoding="utf-8"))["checks"] == 20
    assert out[1].read_text(encoding="utf-8").startswith("# 分阶段抽检") and out[2].read_text(encoding="utf-8").startswith("<svg")
    assert isinstance(CliRunner().invoke(cli.app, options).exception, cli.BuyerError)  # never overwritten


# -- the published result ---------------------------------------------------------------------------
DOCS = Path(__file__).resolve().parents[1] / "docs"


@pytest.fixture(scope="module")
def published():
    return json.loads((DOCS / "results" / "adaptive.json").read_text(encoding="utf-8"))


def test_the_published_result_can_be_made_again(published):
    """All of it, with every blind check."""
    assert adaptive.study() == published and published["plan"]["digest"] == FIXED_FIRST
    assert (DOCS / "results" / "adaptive.zh-CN.md").read_text(encoding="utf-8") == adaptive.markdown(published)
    assert (DOCS / "images" / "adaptive.svg").read_text(encoding="utf-8") == adaptive.picture(published)


def test_what_the_published_result_says(published):
    """The aims were met, and the ways it is not better are not hidden either."""
    match, slight, close = (published["blind"][n] for n in ("match", "slightly degraded", "close substitute"))
    assert match["staged"]["false_alarms"]["rate"] <= 0.05 and slight["staged"]["misses"]["rate"] <= 0.10
    assert all(arms["staged"]["uncertain"]["count"] == 0 for arms in (match, slight, close)), "not by giving no verdict"
    assert slight["staged"]["found"]["rate"] > 0.9 > 2 * slight["rule of 40"]["found"]["rate"]
    assert slight["fixed most"]["misses"]["rate"] < slight["staged"]["misses"]["rate"] < slight["fixed mean"]["misses"]["rate"]
    assert int(slight["staged"]["cost"]["mean"]) > int(slight["rule of 40"]["cost"]["mean"])
    assert close["fixed 40"]["misses"]["rate"] > close["rule of 40"]["misses"]["rate"]
