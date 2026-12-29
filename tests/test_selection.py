"""What fits, what does not, and why. Nothing unknown is ever taken for zero or for good."""

import pytest

from peercompute.selection import Wish, latency, select, sources

NOW = 1_800_000_000


def row(name, price=100, score=47.5, *, state="available", verified=False, model="Model A 8B", seen=NOW, new=True, **load):
    return {"node": f"{name}/chat", "model": model, "price": price, "score": score, "verified": verified, "state": state,
            "observed_at": seen, "load": load, "new": new, "stable": name, "identity_mode": "mock" if verified else None}


def measured(seconds, samples=20):
    return {"end_to_end_seconds_p50": seconds, "samples_at_least": samples, "sampled_until": NOW - 5}


def picked(rows, **wish):
    found = select(rows, Wish(**wish), NOW, 7)
    return [v["node"][0] for v in found["chosen"]], {v["node"][0]: (v["because"], v["unknown"]) for v in found["excluded"]}, found


def test_everything_that_does_not_fit_says_why():
    chosen, excluded, found = picked([
        row("a"), row("b", model="other"), row("c", price=101), row("d", state="busy"), row("e", state="unreachable"),
        row("f", state="capacity unknown"), row("g", seen=NOW - 16), row("h", seen=None), row("i", state="paused"),
        row("j", state="differs from listing")], model="model a", budget=100)
    assert chosen == ["a"]
    assert excluded == {"b": ("model", False), "c": ("budget", False), "d": ("available", False), "e": ("available", False),
                        "f": ("available", True), "g": ("available", True), "h": ("available", True),
                        "i": ("available", False), "j": ("available", False)}
    both = select([row("k", price=200, state="busy")], Wish(budget=100), NOW)["excluded"][0]
    assert [c["ok"] for c in both["checks"]] == [True, False, False] and both["because"] == "budget", "all reasons are kept"
    [late] = [v for v in found["excluded"] if v["node"][0] == "g"]
    assert late["checks"][2]["have"] == "stale"


@pytest.mark.parametrize("load, seconds", [
    ({}, None), ({"end_to_end_seconds_p50": 3.0}, None), ({"samples_at_least": 20}, None),
    ({"samples_at_least": 20, "wait_seconds_p50": 0}, None), (measured(3.0), 3.0), ({"slow_finish_s": 9}, 9),
    ({**measured(3.0), "slow_finish_s": 9}, 9), ({**measured(12.0), "slow_finish_s": 9}, 12.0)])
def test_time_is_the_slowest_known_figure_or_unknown(load, seconds):
    found = latency(row("a", **load))
    assert (found and found["seconds"]) == seconds
    assert found is None or found["source"] == "seller", "nobody else measured it"


def test_unmeasured_is_not_fast():
    rows = [row("a", price=1), row("b", **measured(5.0)), row("c", **measured(6.1))]
    assert picked(rows, max_seconds=6)[:2] == (["b"], {"a": ("time", True), "c": ("time", False)})
    chosen, excluded, found = picked(rows, max_seconds=6, allow_unmeasured=True)
    assert (chosen, excluded) == (["b", "a"], {"c": ("time", False)}), "allowed, but after the measured ones although cheaper"
    assert found["chosen"][0]["ahead_because"] == "measured" and found["chosen"][1]["time"] is None
    assert picked(rows)[0] == ["a", "b", "c"], "without a limit the time decides nothing"


def test_order_and_its_reasons():
    rows = [row("e", 90, 60), row("d", 80, 60), row("c", 80, 60), row("b", 999, 40, verified=True), row("a", 1, 50)]
    chosen, _, found = picked(rows)
    assert chosen == ["b", "c", "d", "e", "a"], "a valid certification comes first, whatever it costs"
    assert [v["ahead_because"] for v in found["chosen"]] == ["certified", "tie", "price", "score", None]
    assert picked(rows, budget=500)[0] == ["c", "d", "e", "a"], "but only among what fits"
    assert picked(rows[::-1])[0] == chosen


def test_no_price_and_another_seller():
    found = select([row("0xAb")], Wish(not_seller="0xaB"), NOW, unpriced=[{"node": "z/chat", "model": "m"}])
    assert [(v["because"], v["unknown"]) for v in found["excluded"]] == [("other_seller", False), ("budget", True)]
    assert found["chosen"] == []


def test_sources_are_named():
    found = sources(row("a", verified=True, **measured(4.0)), 7)
    assert found["score"] == {"from": "chain", "block": 7, "history": False}
    assert found["identity"] == {"from": "verifier", "mode": "mock"} and found["load"]["from"] == "seller"
    assert found["time"]["samples_at_least"] == 20 and found["capacity"] == {"from": None, "simulated": None, "hours": 0}
    assert sources(row("a"), 7)["time"] is None and sources(row("a"), 7)["load"]["from"] is None


def test_a_certification_comes_first_only_if_the_buyer_likes():
    rows = [row("a", 100, 60), row("b", 90, 40, verified=True), row("c", 80, 60)]
    assert picked(rows)[0] == ["b", "c", "a"]
    chosen, _, found = picked(rows, prefer_certified=False)
    assert chosen == ["c", "a", "b"] and [v["ahead_because"] for v in found["chosen"]] == ["price", "score", None]
