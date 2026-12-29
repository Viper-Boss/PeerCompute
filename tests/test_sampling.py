"""Spot checks: reproducible, calibration and blind samples apart, three findings apart, and no way into the score."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from peercompute import cli, sampling
from peercompute.backends import BackendError
from peercompute.sampling import Answer, Limits, Sample, StandIn, judge


@pytest.fixture(scope="module")
def report():
    return sampling.study()


def without_times(value):
    if isinstance(value, dict):
        return {k: without_times(v) for k, v in value.items() if k != "seconds"}
    return [without_times(v) for v in value] if isinstance(value, list) else value


# -- samples ----------------------------------------------------------------------------------------
def test_samples_follow_from_the_seed_and_the_two_sets_never_meet():
    first, blind = sampling.samples(1, 500, blind=False), sampling.samples(1, 500, blind=True)
    assert first == sampling.samples(1, 500, blind=False) != sampling.samples(2, 500, blind=False)
    # Not even across seeds: which side a prompt belongs to does not depend on the seed.
    calibration = {s.prompt for seed in range(5) for s in sampling.samples(seed, 500, blind=False)}
    assert not calibration & {s.prompt for seed in range(5) for s in sampling.samples(seed, 500, blind=True)}
    assert len({s.prompt for s in blind}) == 500


def test_a_stand_in_without_errors_solves_every_sample_from_the_prompt_alone():
    perfect = StandIn("x", 0.0, jitter=0.0)
    for s in sampling.samples(3, 400, blind=True):
        assert perfect.generate(s.prompt, 64, 0, 0).output == s.expected
    with pytest.raises(BackendError):
        perfect.generate("tell me something else", 64, 0, 0)


def test_stand_ins_err_as_often_as_stated_and_on_the_same_prompts():
    asked = sampling.samples(4, 3000, blind=False)

    def wrong(stand_in, seed=0):
        return {s.prompt for s in asked if stand_in.generate(s.prompt, 64, 0, seed).output != s.expected}

    little, much, other = (wrong(StandIn(f, e, jitter=0)) for f, e in (("a", 0.1), ("a", 0.3), ("b", 0.1)))
    assert 0.08 < len(little) / 3000 < 0.12 and 0.27 < len(much) / 3000 < 0.33
    assert little < much and len(little & other) < len(little) / 3
    assert wrong(StandIn("a", 0.1), 1) != wrong(StandIn("a", 0.1), 2)  # chance differs from run to run


# -- three findings ---------------------------------------------------------------------------------
ASKED = [Sample(str(i), str(i)) for i in range(20)]
RIGHT = [s.expected for s in ASKED]
LIMITS = Limits(0.9, 0.8)


def found(outputs, signed=True, limits=LIMITS, reference=RIGHT):
    signed = signed if isinstance(signed, list) else [signed] * len(outputs)
    said = judge(ASKED, reference, [Answer(o, s) for o, s in zip(outputs, signed, strict=True)], limits)
    assert said["proves_model"] is False
    return said["signature"], said["behaviour"], said["evidence"]["usable"]


def test_the_three_findings_do_not_depend_on_each_other():
    assert found(RIGHT) == ("consistent", "similar", 20)
    assert found(["x"] * 20) == ("consistent", "different", 20)
    assert found(RIGHT, None) == ("not checked", "similar", 20)
    # Unsigned answers are not the seller's; too many of them leave nothing to say, neither good nor bad.
    assert found(RIGHT, False) == ("inconsistent", "not enough evidence", 0)
    assert found(RIGHT, [False, False, *[True] * 18]) == ("inconsistent", "similar", 18)


@pytest.mark.parametrize("missing, behaviour", [(2, "similar"), (3, "not enough evidence"), (20, "not enough evidence")])
def test_missing_answers_are_neither_right_nor_wrong(missing, behaviour):
    assert found([None] * missing + RIGHT[missing:])[1:] == (behaviour, 20 - missing)
    assert found(RIGHT, reference=[None] * missing + RIGHT[missing:])[1:] == (behaviour, 20 - missing)


def test_limits():
    assert found(["x"] * 2 + RIGHT[2:])[1] == "similar" and found(["x"] * 3 + RIGHT[3:])[1] == "different"
    same_mistakes = ["x"] * 5 + RIGHT[5:]
    assert found(same_mistakes, reference=same_mistakes)[1] == "different"  # alike, but too often wrong
    assert found([f" {r}. " for r in RIGHT])[1] == "similar"
    assert found(RIGHT, limits=None)[1] == "no limits yet"
    with pytest.raises(ValueError):
        judge(ASKED, RIGHT[1:], [Answer("1")] * 20, LIMITS)
    with pytest.raises(ValueError):
        judge([], [], [], LIMITS)


def test_calibration_leaves_out_at_most_half_of_the_aimed_rate_for_each_limit():
    values = [i / 200 for i in range(200)]
    limit = sampling._limit(values)
    assert sum(v < limit for v in values) == 5 == sampling.MAX_FALSE_ALARMS / 2 * 200


def test_interval():
    assert sampling.interval(0, 0) == (0.0, 1.0)
    low, high = sampling.interval(10, 100)
    assert (round(low, 4), round(high, 4)) == (0.0552, 0.1744)  # published value for Wilson
    assert sampling.interval(0, 60)[0] == 0 < sampling.interval(0, 60)[1] < 0.07


# -- the study --------------------------------------------------------------------------------------
def test_the_same_seed_gives_the_same_report_but_for_the_times(report):
    assert without_times(sampling.study()) == without_times(report)
    assert without_times(sampling.study(5, checks=20, size=10)) != without_times(sampling.study(6, checks=20, size=10))


def test_what_the_report_says(report):
    assert report["simulated"] and report["seed"] == sampling.SEED and report["samples"]["in_both"] == 0
    assert report["samples"]["calibration"] == report["samples"]["blind"] == 200 * 40
    for name, r in report["blind"].items():
        assert r["similar"] + r["different"] + r["not_enough_evidence"] == r["checks"] == 200
        assert (r["misses"] is None) == (r["false_alarms"] is not None) == (name in ("match", "missing"))
        rate, judged = r["misses"] or r["false_alarms"], r["checks"] - r["not_enough_evidence"]
        assert rate["of"] == judged and rate["count"] == (r["similar"] if r["misses"] else r["different"])
        assert r["cost"]["if_each_were_an_order"] == str(r["cost"]["answered"] * 250_000)
    assert report["blind"]["missing"]["not_enough_evidence"] > 190
    assert report["blind"]["missing"]["cost"]["answered"] < 8000 == report["blind"]["match"]["cost"]["answered"]
    # A small loss of quality is mostly missed. That is a finding, and must not be hidden.
    assert report["blind"]["slightly degraded"]["misses"]["rate"] > 0.5 > report["blind"]["substitute"]["misses"]["rate"]
    signed = {r["scenario"]: (r["signature"], r["behaviour"]) for r in report["one_check_with_signatures"]}
    assert signed["match"] == ("consistent", "similar") and signed["substitute"] == ("consistent", "different")
    # Whatever answered, the signature is fine. (This one check of the degraded stand-in happens to be a miss.)
    assert signed["low quality"][0] == signed["slightly degraded"][0] == "consistent"
    assert signed["missing"] == ("consistent", "not enough evidence") and signed["changed after signing"][0] == "inconsistent"
    assert report["effects"] == {"score": "none", "ranking": "none", "money": "none"} and report["cost"]["really_paid"] == "0"


def test_the_blind_samples_do_not_move_the_limits(monkeypatch, report):
    """The limits are the same however the blind part turns out."""
    monkeypatch.setattr(sampling, "SCENARIOS", {"match": ("x", StandIn("other", 0.9))})
    assert sampling.study()["limits"] == report["limits"]


def test_nobody_is_named(report):
    text = json.dumps(report) + sampling.markdown(report)
    for private in ("prompt\"", "Compute", "Sort ascending", "address", "buyer"):
        assert private not in text
    assert "0x" not in text.replace(report["samples"]["calibration_digest"], "").replace(report["samples"]["blind_digest"], "")
    words = sampling.markdown(report)
    assert "没有运行模型" in words and "不能证明" in words and "85.0%" in words


@pytest.mark.parametrize("bad", [{"seed": -1}, {"seed": 1.5}, {"checks": 19}, {"checks": 501}, {"size": 9}, {"size": 201}, {"price": 0}])
def test_limits_of_the_study(bad):
    with pytest.raises(ValueError):
        sampling.study(**bad)


def test_nothing_that_ranks_or_pays_reads_the_result():
    source = Path(sampling.__file__).parent
    users = {p.name for p in source.glob("*.py") if "sampling" in p.read_text(encoding="utf-8")}
    assert users == {"hall.py", "cli.py", "adaptive.py"}
    assert "sampling." not in (source / "hall.py").read_text(encoding="utf-8").replace(
        "sampling.SEED", "").replace("return sampling.study(seed)", "")


def test_command(tmp_path):
    run = CliRunner()
    options = ["check", "simulate", "--checks", "20", "--size", "10"]
    out = [part for name in ("a.json", "a.md") for part in ("--out", str(tmp_path / name))]
    done = run.invoke(cli.app, options + out)
    assert done.exit_code == 0 and "SIMULATED" in done.output
    assert json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))["samples"]["per_check"] == 10
    assert (tmp_path / "a.md").read_text(encoding="utf-8").startswith("# 模拟抽检结果")
    assert isinstance(run.invoke(cli.app, options + out).exception, cli.BuyerError)  # never overwritten
    assert "模拟抽检结果" in run.invoke(cli.app, options).output


def test_a_rate_is_of_the_checks_that_could_be_judged(monkeypatch):
    monkeypatch.setattr(sampling, "SCENARIOS", {
        "match": ("x", sampling.REFERENCE), "substitute": ("x", StandIn("other", 0.3, silent=0.1))})
    found = sampling.study(3, checks=40, size=20)["blind"]["substitute"]
    assert 0 < found["not_enough_evidence"] < 40 == found["checks"]
    assert found["misses"]["of"] == 40 - found["not_enough_evidence"]
