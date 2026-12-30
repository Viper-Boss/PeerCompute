"""Waiting, inference and the whole way are told apart, and so are estimates, bounds, measurements and gaps."""

import json
import threading
import time

import pytest
from conftest import PRICE, URL
from test_reservations import another, offer_to
from typer.testing import CliRunner

from peercompute import cli, comparison
from peercompute.buyer import ProviderRefused
from peercompute.load_report import LoadReport
from peercompute.performance import Performance


def test_waiting_is_measured_on_both_sides(world, monkeypatch):
    """Somebody else's work holds the only slot for a while after the payment."""
    order = world.buy()
    slots = world.provider._slots
    ticket = slots.acquire()
    assert ticket is not None
    orig_acquire = slots.acquire
    refusals = 0
    release_ready = threading.Event()
    released = threading.Event()
    release_lock = threading.Lock()

    def release_once():
        with release_lock:
            if not released.is_set():
                slots.release(ticket)
                released.set()

    def watched_acquire(*args, **kwargs):
        nonlocal refusals
        got = orig_acquire(*args, **kwargs)
        if got is None and not released.is_set():
            refusals += 1
            if refusals >= 2:
                release_ready.set()
        return got

    def hold():
        release_ready.wait(timeout=10)
        release_once()

    monkeypatch.setattr(slots, "acquire", watched_acquire)
    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    began = time.monotonic()
    try:
        assert world.buyer.collect(order, wait=15).ok
    finally:
        release_ready.set()
        release_once()
        holder.join(timeout=5)
    whole = time.monotonic() - began
    assert not holder.is_alive() and refusals >= 2
    assert 1 <= order.busy_seconds <= whole
    times = world.buyer.seller_times(order)
    assert 1 <= times["waited_s"] <= times["end_to_end_s"] <= whole + 0.1
    assert 0 <= times["inference_s"] < 1, "waiting is not inference"
    summary = world.provider.status()["performance"]
    assert summary["wait_seconds_p50"] >= 1 and summary["end_to_end_seconds_p50"] >= summary["wait_seconds_p50"]
    assert summary["answered_count"] == 1 and abs(summary["updated_at"] - time.time()) < 5
    assert summary["basis"] == "measured" and summary["ttft_ms"] is None


def test_times_of_an_order_are_for_its_buyer_only(world):
    order = world.buy()
    assert world.buyer.seller_times(order) is None, "nothing was measured yet"
    assert world.buyer.collect(order, wait=5).ok
    assert world.buyer.seller_times(order)["waited_s"] < 1
    with pytest.raises(ProviderRefused, match="bad_signature"):
        stranger = another(world)
        stranger._call("POST", URL + "/v0/timing", stranger._fetch(order.order_id))
    world.restart()
    assert world.buyer.seller_times(order) is None, "kept in memory only, and then unknown rather than zero"


@pytest.mark.parametrize("answer", [
    {}, {"waited_s": 1, "inference_s": 5, "end_to_end_s": 2}, {"waited_s": -1, "inference_s": 1, "end_to_end_s": 2},
    {"waited_s": True, "inference_s": 1, "end_to_end_s": 2}, {"waited_s": float("nan"), "inference_s": 1, "end_to_end_s": 2},
])
def test_nonsense_from_the_seller_is_unknown(world, monkeypatch, answer):
    order = world.buy()
    monkeypatch.setattr(world.buyer, "_call", lambda *_, **__: answer)
    assert world.buyer.seller_times(order) is None


def test_purchase_shows_schedule_before_and_times_after(world, monkeypatch):
    world.provider.config.server.publish_load = True
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    done = CliRunner().invoke(cli.app, [
        "buyer", "buy", URL, "--max-spend", str(PRICE), "--prompt", "x", "--max-tokens", "16", "--yes"])
    assert done.exit_code == 0, done.output
    before, after = done.output.split("funded in")
    assert '"start": "a slot is free now"' in before and "before anything is paid" in before
    assert '"estimate": null' in before and '"measured_by_seller": null' in before
    for word in ('"end_to_end_s"', '"waited_for_a_slot_s": 0.0', '"reported_by_seller"', '"measured_at"', '"samples": 1',
                 '"ttft_ms": null', "needs a streaming answer"):
        assert word in after, word


def ran(count, *, waited=0.5):
    """A complete minute with `count` answers of two seconds each."""
    now = [0.0]
    slots = LoadReport(1, clock=lambda: now[0], wall=lambda: 1000 + now[0], timeout=30)
    for _ in range(count):
        ticket = slots.acquire(8, "m", waited=waited)
        now[0] += 2
        slots.completed(ticket, 1.5, 8)
        slots.release(ticket)
    now[0] = 61
    return slots, now


def reported(slots, accepting=True):
    return slots.report(profile="m", output_tokens=8, deadline=60, timeout=30, accepting=accepting)


def test_published_times_say_how_many_and_how_old():
    slots, _ = ran(25)
    report = reported(slots)
    assert (report["wait_seconds_p50"], report["backend_seconds_p50"], report["end_to_end_seconds_p50"]) == (0.5, 1.5, 2.5)
    assert report["samples_at_least"] == 20, "not the exact number, which would add up to the seller's sales"
    assert report["sampled_until"] == 1060 and report["ttft_ms"] is None
    few, _ = ran(19)
    assert "samples_at_least" not in reported(few) and "wait_seconds_p50" not in reported(few)


def test_reserved_is_not_free_and_not_estimated():
    slots, _ = ran(25)
    assert reported(slots)["sample_state"] == "estimated" and reported(slots)["free_within_s"] is None
    slots.reserve("a", 1100)
    held = reported(slots)
    assert (held["admission"], held["running"], held["reserved"], held["queued"]) == ("busy", 0, 1, 0)
    assert held["free_within_s"] == 39 and held["retry_after_s"] is None, "a bound is not an estimate"
    assert reported(slots, accepting=False)["free_within_s"] is None


def test_buyer_view_keeps_only_what_makes_sense():
    slots, _ = ran(25)
    slots.reserve("a", 1100)
    info = {"load": reported(slots), "can_start": False, "reservations": {"seconds": 60}}
    shown = comparison.schedule(info, 1061)
    assert shown["start"] == "no slot is free now" and shown["free_within_s"] == 39 and shown["estimate"] is None
    assert shown["measured_by_seller"]["samples_at_least"] == 20 and shown["ttft_ms"] is None
    assert shown["reserved_for_you"].startswith("not yet")
    old = {**info, "load": {**info["load"], "sampled_until": 500}}
    assert comparison.schedule(old, 1061)["measured_by_seller"] is None, "too old to be the last minute"
    assert comparison.schedule({}, 1061)["start"] == "unknown"
    assert comparison.schedule({}, 1061)["reserved_for_you"].startswith("no")
    for bad in ({"reserved": 2}, {"reserved": -1}, {"reserved": "x"}):
        assert comparison.workload({**info, "load": {**info["load"], **bad}}, 1061, 1) == {}
    free = {**info, "can_start": True}
    assert comparison.workload(free, 1061, 1) == {}, "free and reserved at once"
    assert "order" not in json.dumps(shown)


def test_answers_leave_the_window():
    now = [0.0]
    seen = Performance(clock=lambda: now[0], wall=lambda: 5000)
    assert seen.summary()["updated_at"] is None and seen.summary()["wait_seconds_p50"] is None
    seen.completed(1, 5)
    seen.answered(0.25, 2)
    assert (seen.summary()["wait_seconds_p95"], seen.summary()["end_to_end_seconds_p95"]) == (0.25, 2)
    now[0] = 61
    late = seen.summary()
    assert late["wait_seconds_p50"] is None and late["answered_count"] == 0 and late["updated_at"] == 5000
