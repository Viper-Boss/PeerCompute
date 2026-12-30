"""Deterministic slot accounting, aggregation and estimate tests. No network or sleeps."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from peercompute import load_report
from peercompute.card import Slots
from peercompute.load_report import LoadReport

PROFILE = "opaque-model-version-do-not-expose"
RATE_FIELDS = {
    "backend_seconds_p50",
    "backend_seconds_p95",
    "request_output_tokens_per_s_p50",
    "completed_output_tokens_per_s",
}


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def setup_slots(n=1):
    clock = Clock()
    return LoadReport(n, clock=clock, wall=lambda: 1_800_000_000 + clock.now), clock


def report(slots, **changes):
    return slots.report(
        **{
            "profile": PROFILE,
            "output_tokens": 100,
            "timeout": 8,
            "deadline": 12,
            "accepting": True,
            **changes,
        }
    )


def exercise(slots, clock, *, count=20, concurrent=1, elapsed=1.0, tokens=100):
    for _ in range(count):
        tickets = [slots.acquire(tokens, PROFILE) for _ in range(concurrent)]
        clock.now += elapsed
        for ticket in tickets:
            assert slots.completed(ticket, elapsed, tokens)
        for ticket in tickets:
            assert slots.release(ticket)


def test_admission_counts_and_release_ownership():
    slots, _ = setup_slots(2)
    first = slots.acquire(100, PROFILE)
    second = slots.acquire()
    assert first and second and slots.used == 2
    assert not slots.acquire(100, PROFILE)
    assert slots.release() and not slots.release(second)
    assert not slots.release() and slots.used == 1
    assert not slots.release(object()) and slots.used == 1
    assert slots.release(first) and not slots.release(first)
    assert not slots.completed(first, 1, 100) and slots.used == 0


def test_competing_requests_do_not_leak_or_overallocate():
    slots, _ = setup_slots(3)
    entered, leave = Barrier(13, timeout=15), Barrier(13, timeout=15)

    def hold():
        ticket = slots.acquire(100, PROFILE)
        entered.wait()
        leave.wait()
        if ticket:
            assert slots.release(ticket)
        return ticket

    with ThreadPoolExecutor(12) as pool:
        work = [pool.submit(hold) for _ in range(12)]
        entered.wait()
        busy = report(slots)
        leave.wait()
        tickets = {job.result() for job in work}
    assert len(tickets - {None}) == 3 and slots.used == 0
    assert busy["running"] == 3 and busy["admission"] == "busy"
    assert busy["queued"] == 0 and busy["estimated_wait_s"] is None and busy["retry_after_s"] is None


def test_small_sample_and_expiry_do_not_release_per_request_data():
    slots, clock = setup_slots()
    exercise(slots, clock, count=19)
    clock.now = 60
    a = report(slots)
    assert a["sample_state"] == "insufficient"
    assert RATE_FIELDS.isdisjoint(a) and a["deadline_risk"] is None
    exercise(slots, clock)
    assert report(slots)["sample_state"] == "insufficient"
    clock.now = 120
    b = report(slots)
    assert b["sample_state"] == "estimated" and RATE_FIELDS <= b.keys()
    assert b["observed_at"] == 1_800_000_120
    assert PROFILE not in str(b)
    assert not {"tokens", "profile", "order", "ticket", "prompt", "sample_count"}.intersection(b)
    assert b["request_output_tokens_per_s_p50"] == 100
    assert b["completed_output_tokens_per_s"] == 33.3
    assert b["backend_seconds_p50"] == b["backend_seconds_p95"] == 1.0
    assert RATE_FIELDS.isdisjoint(report(slots, profile="another-workload"))
    clock.now = 180
    assert RATE_FIELDS.isdisjoint(report(slots))


def test_full_load_uses_per_slot_speed_and_remaining_time():
    slots, clock = setup_slots(2)
    exercise(slots, clock, concurrent=2, count=9, elapsed=2)
    exercise(slots, clock, concurrent=2, count=1, elapsed=4)
    clock.now = 60
    a = report(slots)
    assert a["admission"] == "available" and a["estimated_wait_s"] is None
    assert a["estimated_finish_s"] == 2 and a["slow_finish_s"] == 4
    assert a["deadline_risk"] is False
    assert report(slots, timeout=3)["deadline_risk"] is True
    assert report(slots, deadline=3)["deadline_risk"] is True
    job1 = slots.acquire(100, PROFILE)
    clock.now += 1
    job2 = slots.acquire(100, PROFILE)
    b = report(slots, deadline=6)
    assert b["admission"] == "busy"
    assert b["queued"] == 0 and b["estimated_wait_s"] is None
    assert b["retry_after_s"] == 1 and b["slow_retry_after_s"] == 3
    assert b["estimated_finish_s"] == 3 and b["slow_finish_s"] == 7
    assert b["deadline_risk"] is True
    assert report(slots, accepting=False)["admission"] == "closed"
    assert report(slots, accepting=False)["retry_after_s"] is None
    clock.now += 1
    overdue = report(slots)
    assert overdue["sample_state"] == "descriptive" and overdue["retry_after_s"] is None
    assert slots.release(job1) and slots.release(job2)


def test_partial_and_incomparable_measurements_are_not_predictive():
    slots, clock = setup_slots(2)
    exercise(slots, clock)  # all samples came from just one active slot
    clock.now = 60
    partial = report(slots)
    assert partial["sample_state"] == "descriptive" and partial["estimated_finish_s"] is None
    exercise(slots, clock, concurrent=2, count=10)
    clock.now = 120
    assert report(slots)["sample_state"] == "estimated"
    assert report(slots, output_tokens=201)["estimated_finish_s"] is None
    assert report(slots, deadline=0)["estimated_finish_s"] is None
    assert report(slots, timeout=None)["estimated_finish_s"] is None
    slots.acquire(100, PROFILE)
    slots.acquire()
    assert report(slots)["retry_after_s"] is None


def test_short_overlap_cannot_turn_a_light_load_into_a_full_load():
    slots, clock = setup_slots(2)
    for _ in range(20):
        a = slots.acquire(100, PROFILE)
        clock.now += 1
        b = slots.acquire(100, PROFILE)
        clock.now += 0.2
        assert slots.completed(a, 1.2, 100)
        assert slots.release(a) and slots.release(b)
    clock.now = 60
    assert report(slots)["sample_state"] == "descriptive"


def test_finished_slots_are_not_treated_as_busy_model_work():
    slots, clock = setup_slots(2)
    for _ in range(10):
        a, b = slots.acquire(100, PROFILE), slots.acquire(100, PROFILE)
        clock.now += 0.1
        assert slots.completed(a, 0.1, 100)
        clock.now += 1
        assert slots.completed(b, 1.1, 100)
        slots.release(a)
        slots.release(b)
    clock.now = 60
    # Only the ten short requests saw full occupancy, so there is no twenty-sample forecast.
    assert report(slots)["backend_seconds_p95"] == 1.1
    assert report(slots)["sample_state"] == "descriptive"


def test_bucket_overflow_suppresses_metrics_and_recovery_is_automatic(monkeypatch):
    monkeypatch.setattr(load_report, "MAX_SAMPLES", 20)
    slots, clock = setup_slots()
    exercise(slots, clock, count=21)
    clock.now = 60
    assert RATE_FIELDS.isdisjoint(report(slots))
    exercise(slots, clock, count=20)
    clock.now = 120
    assert report(slots)["sample_state"] == "estimated"
    clock.now = 600
    assert report(slots)["sample_state"] == "insufficient"


def test_model_timeout_does_not_include_time_waiting_for_settlement():
    slots, clock = setup_slots()
    for _ in range(20):
        ticket = slots.acquire(100, PROFILE)
        clock.now += 1
        assert slots.completed(ticket, 1, 100)
        clock.now += 1
        slots.release(ticket)
    clock.now = 60
    measured = report(slots, timeout=1, deadline=3)
    assert measured["estimated_finish_s"] == 2
    assert measured["backend_seconds_p50"] == 1
    assert measured["deadline_risk"] is False
    assert report(slots, timeout=1, deadline=1)["deadline_risk"] is True


def test_aggregate_never_uses_mixed_model_load_for_a_forecast():
    slots, clock = setup_slots(2)
    for _ in range(20):
        a = slots.acquire(100, PROFILE)
        b = slots.acquire(100, "other")
        clock.now += 1
        for ticket in (a, b):
            slots.completed(ticket, 1, 100)
            slots.release(ticket)
    clock.now = 60
    assert report(slots)["sample_state"] == "descriptive"
    assert report(slots, profile="other")["sample_state"] == "descriptive"


def test_provider_publication_opt_in_and_comparison_view():
    from conftest import CONFIG

    from peercompute.chain import ChainError
    from peercompute.comparison import workload
    from peercompute.config import ProviderConfig
    from peercompute.provider import ProviderService

    config = ProviderConfig.model_validate(CONFIG)
    store = SimpleNamespace(open_offers=list, setting=lambda _: None, counts=dict, open_count=lambda: 0, held=lambda _: [],
                            _run=lambda *_: 0, _all=lambda *_: [])
    def no_chain(**_):
        raise ChainError("the chain does not answer")

    chain = SimpleNamespace(
        account=SimpleNamespace(address="seller"),
        balance=lambda _: 0,
        height=no_chain,
        contracts=lambda: [SimpleNamespace(escrow=SimpleNamespace(events=SimpleNamespace(Funded=SimpleNamespace(get_logs=no_chain))))],
        by_use=list,
        deployment=SimpleNamespace(escrow="market", market="market", node_market=None, token="test"),
        bound=False,
        metered=lambda: None,
        staged=lambda: None,
        fee_bps=100,
        base_escrow="direct",
    )
    provider = ProviderService(config, chain, None, store)
    assert provider.recovery.holds, "nothing is promised before the records were compared with the chain"
    provider.recovery.done = True  # as if the chain had answered at the start
    clock = Clock()
    provider._slots = slots = Slots(1, clock=clock, wall=lambda: 1_800_000_000 + clock.now)
    maximum, profile = config.terms.max_output_tokens, config.terms.hash()
    for _ in range(20):
        ticket = slots.acquire(maximum, profile)
        clock.now += 2
        slots.completed(ticket, 2, maximum)
        slots.release(ticket)
    clock.now = 60
    assert "load" not in provider.info()
    assert provider.status()["load"]["estimated_finish_s"] == 2
    config.server.publish_load = True
    slots.acquire(maximum, profile)
    info = provider.info()
    assert info["can_start"] is False and info["has_free_place"] is True
    assert info["announcements"] == [], "nothing is said about a notice board that cannot be read"
    observed = info["load"]["observed_at"]
    projected = workload(info, observed, slots.limit)
    assert projected["queued"] == 0 and projected["retry_after_s"] == 2
    assert projected["estimated_finish_s"] == 4 and profile not in str(projected)
    assert workload(info, observed + 16, slots.limit) == {}


@pytest.mark.parametrize("elapsed,tokens", [(0, 1), (1, 0), (1, 101), (float("nan"), 1), (1, True)])
def test_bad_or_replayed_completion_is_not_counted(elapsed, tokens):
    slots, clock = setup_slots()
    exercise(slots, clock, count=19)
    ticket = slots.acquire(100, PROFILE)
    clock.now += 1
    assert not slots.completed(ticket, elapsed, tokens)
    assert not slots.completed(ticket, 1, 100) and slots.release(ticket)
    clock.now = 60
    assert RATE_FIELDS.isdisjoint(report(slots))


def test_invalid_slot_counts_and_bounds():
    for limit in (-1, 0, 65, True):
        with pytest.raises(ValueError):
            LoadReport(limit)
    slots, _ = setup_slots()
    for bad in (0, -1, True, 2**64):
        with pytest.raises(ValueError):
            slots.acquire(bad, PROFILE)
    assert slots.used == 0
