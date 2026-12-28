from dataclasses import replace

import pytest

from peercompute.insights import (
    Segment,
    Trade,
    assess,
    canonical,
    evaluate,
    market_order,
    rating,
    read_escrow,
    volume_bucket,
)

T = 345600 + 604800
GOOD = Trade("0", "buyer", "Settled", 100, T - 1, True, 900)


def orders(n=100):
    return [replace(GOOD, key=str(i), buyer=str(i)) for i in range(n)]


def hours(n, ratio=2, attested=True):
    return [
        Segment(T - (i + 1) * 3600, T - i * 3600, 1, 1000, int(4500000 * ratio), attested) for i in range(n)
    ]


def test_new_and_repeat():
    fresh = rating([], T)
    assert fresh["score"] == 47.5 and fresh["sparse"] and len(fresh["missing"]) == 4
    assert rating([GOOD], T)["score"] < 55
    spam = rating([replace(t, buyer="same") for t in orders()], T)
    assert spam["history"] <= 3 and spam["score"] < 60 < rating(orders(), T)["score"]


def test_history():
    assert rating(orders(), T + 7776000)["history"] == pytest.approx(rating(orders(), T)["history"] / 2)
    assert rating(orders()[::-1], T) == rating(orders() * 2, T)
    with pytest.raises(ValueError):
        canonical([GOOD, replace(GOOD, state="Rejected")], T)


def test_disputes():
    missing = replace(GOOD, quality=None, ttft=None)
    c, d, q, l = rating([replace(missing, state="Rejected")], T)["parts"]
    assert c == q == l == 0.5 and d < 0.5
    c, d, q, l = rating([replace(missing, state="Refunded")], T)["parts"]
    assert c < 0.5 and d == 0.5
    assert rating([replace(GOOD, ttft=1001, quality=False)], T)["score"] < rating([GOOD], T)["score"]


def test_sort():
    rows = [
        dict(rating(orders(n), T, verified=w), price=p, node=name)
        for n, w, p, name in [
            (100, False, 1, "A"),
            (0, True, 4, "B"),
            (2, True, 9, "C"),
            (2, True, 8, "D"),
            (2, True, 8, "E"),
        ]
    ]
    assert [i["node"] for i in market_order(rows[::-1])] == list("DECBA")


def test_aggregate():
    rows = orders(20)
    for state in ("Refunded", "Rejected"):
        rows.append(replace(GOOD, key=state, state=state))
    assert volume_bucket(rows * 2, T - 604800, T) == {"settled": 20, "volume": 2000}
    assert volume_bucket(rows[1:], T - 604800, T) is None
    assert volume_bucket([replace(t, buyer="same") for t in rows], T - 604800, T) is None
    with pytest.raises(ValueError):
        volume_bucket(rows, T - 604799, T)


@pytest.mark.parametrize("n,r,expected", [(3, 1.49, 1), (3, 1.5, 0.6), (3, 2, 0.35), (1, 9, 1), (2, 2, 1)])
def test_risk(n, r, expected):
    a = evaluate(orders(), hours(n, r) * 5, T, verified=True)
    assert a["risk"]["factor"] == expected and a["score"] == round(a["raw"] * expected, 1)


def test_gaps_and_expiry():
    samples = hours(3)
    assert assess(samples, T + 86400)["factor"] == 1
    for edit in ({"attested": False}, {"ceiling": None}, {"cards": 2}):
        assert assess([replace(t, **edit) for t in samples], T)["factor"] == 1
    assert assess(samples + hours(3, 3), T)["hours"] == 0
    assert assess([replace(t, start=t.start + 1) for t in samples], T)["hours"] == 0


def test_config_change():
    parts = []
    for s in hours(3):
        parts.extend(
            [
                replace(s, end=s.start + 1800, generated=2000000),
                replace(s, start=s.start + 1800, cards=4, generated=7000000),
            ]
        )
    assert assess(parts, T)["peak"] == pytest.approx(0.8)


def test_refunds_do_not_reward_delivery_or_speed():
    r = rating([replace(GOOD, state="Refunded")], T)
    assert r["parts"][2:] == (0.5, 0.5) and {"Q", "L"} <= set(r["missing"])


@pytest.mark.parametrize("bad", [True, float("inf"), float("nan"), 1e-320, 10**400])
def test_unusable_ceiling(bad):
    with pytest.raises(ValueError):
        assess([replace(hours(1)[0], ceiling=bad)], T)


def test_cached_retry_and_missing_meter():
    from peercompute.insights import Output, meter

    schedule = hours(3, 0)
    events = [Output(str(i), h.start, 4500000, False, True) for i, h in enumerate(schedule)]
    cached = [replace(o, chunk="cache" + o.chunk, cached=True) for o in events]
    assert assess(meter(schedule, events * 10 + cached), T)["peak"] == 1
    assert assess(meter(schedule, [replace(o, checked=False) for o in events]), T)["hours"] == 0
    with pytest.raises(ValueError):
        meter(schedule, events + [replace(events[0], tokens=1)])
    with pytest.raises(ValueError):
        meter(schedule, [replace(events[0], at=T)])


def test_local_history(world):
    for action in ("confirm", "reject", "refund"):
        order = world.buy()
        if action == "refund":
            world.advance(61)
        else:
            assert world.buyer.collect(order).ok
        world.buyer.close(action, order.order_id)
    world.buy()  # still funded
    block = world.chain.w3.eth.block_number
    a = read_escrow(world.chain, world.seller, block)
    assert a == read_escrow(world.chain, world.seller, block)
    rows, history, ts = a
    assert sorted(t.state for t in rows) == ["Refunded", "Rejected", "Settled"]
    assert [h[2] for h in history] == ["Rejected", "Refunded"]
    assert read_escrow(world.chain, world.buyer_address, block)[0] == []
    monday = ts - (ts - 345600) % 604800
    assert volume_bucket(rows, monday, monday + 604800) is None
    assert rating(rows, ts)["missing"] == ["Q", "L"]
    print(
        "local replay OK: 1 settled, 1 rejected, 1 refunded, 1 pending excluded; 2 negative logs; QoS missing"
    )


def test_frontier():
    from peercompute.insights import forecast

    kw = {"slots": 2, "typical": 50, "slow": 25, "deadline": 90}
    assert forecast([100], [], (1, 100), **kw)["status"] == "ready"
    a = forecast([100, 200], [(1, 100)], (1, 100), **kw)
    assert a["status"] == "queue" and (a["wait"], a["slow_wait"]) == (4, 8)
    assert forecast([100, 200], [(1, 100)], (1, 2200), **kw)["status"] == "deadline_risk"
    assert forecast([], [], (1, 1), age=16, **kw)["status"] == "unknown"
    assert forecast([100, 200], [], (1, 100), **kw)["wait"] == 2
    assert forecast([], [(2, 50), (3, 50)], (1, 100), **kw)["wait"] == 3


def test_telemetry():
    from peercompute.insights import telemetry

    assert telemetry(5, 100) == {
        "elapsed": 5,
        "ttft": None,
        "effective": 20,
        "decode": None,
        "aggregate": None,
    }
    x = telemetry(6, 101, first=1, last=5, window=60, total=6000)
    assert x["aggregate"] == 100 and x["decode"] == 25 and x["ttft"] == 1
    assert telemetry(1, 1, first=0.1, last=0.1)["decode"] is None
    with pytest.raises(ValueError):
        telemetry(1, 1, first=0.9, last=0.1)
