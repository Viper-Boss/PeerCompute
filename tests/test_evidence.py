"""Synthetic snapshot fixtures. No wallet, GPU, meter or network access."""

import json
from dataclasses import replace

import pytest

from peercompute.evidence import (
    HOUR,
    WEEK,
    Chunk,
    PoolConfig,
    ReviewedHour,
    pool_report,
    trade_signals,
)
from peercompute.insights import Trade

T = 345600 + WEEK
C = PoolConfig("shared", "v1", T - 24 * HOUR, T, 1, "model-profile", frozenset({"a", "b"}))


def review(hour, config=C, tokens=9_000_000):
    at = max(hour, config.start)
    piece = Chunk(config.pool, "a", config.version, str(at), at, tokens)
    return ReviewedHour(hour, config, 1_000, frozenset({piece}))


def recent(n=3, config=C, tokens=9_000_000):
    return [review(T - i * HOUR, config, tokens) for i in range(1, n + 1)]


def check(rows, configs=(C,), now=T, claims=()):
    return pool_report("shared", now, configs=configs, chunks=claims, reviewed=rows)


def test_untrusted_inputs_never_affect_an_independent_meter():
    claims = [replace(next(iter(a.outputs)), tokens=10**12) for a in recent()]
    assert check([], claims=claims) == {
        "status": "unverified",
        "risk": {"factor": 1.0, "warning": False, "band": None},
    }
    assert check([])["status"] == "unknown"
    assert check([], claims=[{"pool": "shared", "attested": True}])["status"] == "unknown"
    assert check(recent(), claims=claims) == check(recent())
    assert check(recent(tokens=100), claims=claims)["risk"]["band"] == "within"
    with pytest.raises(TypeError):
        check([{"pool": "shared", "attested": True}])


def test_complete_day_and_redacted_report():
    data = recent(24)
    report = check(data + list(reversed(data)), configs=[C, C])
    assert report == {"status": "complete", "risk": {"factor": 0.35, "warning": True, "band": "severe"}}
    assert not any(secret in json.dumps(report) for secret in (C.pool, C.profile, "9000000"))
    assert check(data, now=T + 24 * HOUR)["risk"]["band"] is None


def test_shared_pool_sum_only_new_generation_across_listings():
    combined, replayed = [], []
    for audit in recent(tokens=4_500_000):
        (chunk,) = audit.outputs
        via_alias = replace(chunk, listing="b")
        cached = replace(chunk, at=chunk.at + 2, cached=True)
        combined.append(
            replace(audit, outputs=frozenset({chunk, replace(via_alias, key="other" + chunk.key)}))
        )
        replayed.append(replace(audit, outputs=frozenset({chunk, via_alias, cached})))
    assert check(combined)["risk"]["factor"] == 0.35
    assert check(replayed)["risk"] == {"factor": 1.0, "warning": False, "band": "within"}


def test_versioned_coverage_and_correction_without_doubling_capacity():
    boundary = T - 1800
    left = replace(C, end=boundary)
    right = replace(C, version="v2", start=boundary, cards=5)
    periods = [left, right]
    before = recent(2, left)
    third = review(T - 3 * HOUR, left)
    after = review(T - HOUR, right, 0)
    assert check([*before, third, after], periods)["risk"]["factor"] == 1.0
    # Correcting an independent meter must replace the affected input and replay from scratch.
    changed = review(T - HOUR, right, 18_000_000)
    assert check([*before, third, changed], periods)["risk"]["factor"] == 0.35
    assert check([*before, third, changed, after], periods)["risk"]["factor"] == 1.0
    assert check([*before, third], periods)["risk"]["factor"] == 1.0
    assert check([*before, third, after], periods)["risk"]["factor"] == 1.0


@pytest.mark.parametrize(
    "edit",
    [
        {"profile": "another"},
        {"pool": "elsewhere"},
        {"version": "before"},
        {"listings": frozenset({"a"})},
        {"cards": 2},
    ],
)
def test_mismatched_audit_does_not_transfer(edit):
    assert check(recent(config=replace(C, **edit)))["risk"]["factor"] == 1.0


@pytest.mark.parametrize(
    "edit",
    [
        {"at": T},
        {"at": T - 3601},
        {"tokens": True},
        {"key": ""},
        {"version": "v99"},
        {"listing": "other"},
        {"pool": "other"},
    ],
)
def test_bad_chunk_disqualifies_hour_only(edit):
    a, b, c = recent()
    (chunk,) = a.outputs
    wrong = replace(a, outputs=frozenset({replace(chunk, **edit)}))
    report = check([b, c, wrong])
    assert report["status"] == "partial"
    assert report["risk"]["factor"] == 1.0 and report["risk"]["warning"]


def test_conflicting_chunk_within_hour_or_across_hours():
    a, b, c = recent()
    (x,) = a.outputs
    (y,) = b.outputs
    duplicate = replace(a, outputs=frozenset({x, replace(x, tokens=5)}))
    assert check([duplicate, b, c])["risk"]["factor"] == 1.0
    copied = replace(b, outputs=frozenset({replace(y, key=x.key)}))
    assert check([a, copied, c])["risk"]["factor"] == 1.0


def test_duplicate_revision_and_inconsistent_capacity():
    other = replace(C, version="v2")
    assert check(recent() + recent(config=other), [C, other])["risk"]["band"] is None
    assert check(recent(), [C, replace(C, cards=2)])["risk"]["band"] is None
    assert check([replace(a, ceiling=True) for a in recent()])["risk"]["band"] is None


def test_ambiguous_listing_assignment_only_invalidates_overlapping_hours():
    another = replace(C, pool="other pool", start=T - HOUR, listings=frozenset({"b"}))
    assert check(recent(), [another, C])["risk"]["factor"] == 1.0
    assert check(recent(4), [another, C])["risk"]["factor"] == 0.35
    assert check(recent(), [replace(another, listings=frozenset({"c"})), C])["risk"]["factor"] == 0.35
    assert (
        check(recent(), [replace(another, start=T - 4 * HOUR, end=T - 3 * HOUR), C])["risk"]["factor"] == 0.35
    )
    with pytest.raises(ValueError, match="interval"):
        check(recent(), [replace(C, start=True)])
    with pytest.raises(TypeError, match="configuration"):
        check(recent(), [{"pool": "shared", "version": "v1"}])


@pytest.mark.parametrize("ceiling", [False, -1, 0, 1e-10, 1e15 + 1, float("nan"), float("inf"), 10**400])
def test_invalid_ceiling_withholds_hours(ceiling):
    assert check([replace(a, ceiling=ceiling) for a in recent()])["risk"]["band"] is None


def test_bounds_and_window_edges():
    for invalid in [0, True, 2**32]:
        config = replace(C, cards=invalid)
        assert check(recent(config=config), [config])["risk"]["band"] is None
    config = replace(C, cards=2**32 - 1)
    for limit in [1e-9, 1e15]:
        measured = [replace(a, ceiling=limit) for a in recent(config=config)]
        assert check(measured, [config])["status"] == "partial"
    assert check(recent(tokens=2**128))["risk"]["band"] is None
    assert check(recent(tokens=2**128 - 1))["risk"]["factor"] == 0.35
    rows = []
    for audit in recent(tokens=2**127):
        (chunk,) = audit.outputs
        rows.append(replace(audit, outputs=frozenset({chunk, replace(chunk, key="v" + chunk.key)})))
    assert check(rows)["risk"]["band"] is None
    assert check(recent(), now=T + 24 * HOUR)["status"] == "unknown"
    assert check(recent(), now=T - 1)["risk"]["factor"] == 1.0


@pytest.mark.parametrize(
    "tokens,band,factor",
    [
        (4500000, "within", 1.0),
        (4500001, "above", 1.0),
        (6750000, "elevated", 0.6),
        (8999999, "elevated", 0.6),
        (9000000, "severe", 0.35),
    ],
)
def test_three_hour_thresholds(tokens, band, factor):
    report = check(recent(tokens=tokens))["risk"]
    assert (report["band"], report["factor"]) == (band, factor)


def trades(buyers, time=T - 1, prefix="order"):
    return [Trade(f"{prefix}-{i}", buyer, "Settled", 100, time) for i, buyer in enumerate(buyers)]


def test_small_group_and_period_cuts_do_not_disclose_signals():
    rows = trades([f"a{i}" for i in range(10)] * 2)
    groups = {"seller": rows[:19] * 8}
    groups["seller"] += [
        replace(rows[-1], state="Rejected"),
        replace(rows[-1], key="current", closed=T),
        replace(rows[-1], key="previous", closed=T - WEEK - 1),
    ]
    assert trade_signals(groups, "seller", T) == {
        "status": "insufficient",
        "concentrated": None,
        "reciprocal": None,
    }
    rows = trades([f"a{i}" for i in range(9)] * 2 + ["A0", "A1"])
    assert trade_signals({"seller": rows}, "seller", T)["status"] == "insufficient"


def test_reciprocal_requires_multiple_peers_and_matched_counts():
    peers = [f"peer{i}" for i in range(10)]
    groups = {"seller": trades(peers * 2, T - WEEK)}
    for name in peers[:2]:
        groups[name] = trades(["SELLER"] * 20, prefix=name)
    assert trade_signals(groups, "Seller", T) == {
        "status": "sampled",
        "concentrated": False,
        "reciprocal": False,
    }
    groups[peers[2]] = trades(["seller"] * 2, prefix=peers[2])
    assert trade_signals(groups, "seller", T)["reciprocal"] is True


def test_customer_concentration_counts_addresses_once():
    buyers = ["Alice", "alice"] * 5 + [f"counterparty{i}" for i in range(10)]
    summary = trade_signals({"A": trades(buyers)}, "a", T)
    assert summary == {"status": "sampled", "concentrated": True, "reciprocal": False}
