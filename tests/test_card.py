"""One made-up card for several models: what may run together, what a buyer is told, and what became of it."""

import json
import os
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_market import fair  # noqa: F401

from peercompute import card, comparison, idle, pace
from peercompute.backends import SimulatedBackend
from peercompute.buyer import ProviderRefused
from peercompute.card import CardBackend, CardPool, Slots, earliest
from peercompute.chain import ChainError
from peercompute.config import CardConfig, ProviderConfig
from peercompute.evidence import HOUR, Chunk, PoolConfig, ReviewedHour, pool_report
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

T0 = 1_800_000_000


class Clock:
    def __init__(self):
        self.now = 0.0

    def wall(self):
        return T0 + self.now


@pytest.fixture
def rig(tmp_path):
    """Programs that share one card with 24 GB. Their clock is moved by the test."""
    clock = Clock()

    def program(model, gb, *, own=1, seats=2, memory=24, load=10, stay=30, usable=None, folder="card", timeout=60):
        rules = CardConfig(simulated=True, folder=tmp_path / folder, memory_gb=memory, seats=seats, model_gb=gb,
                           load_seconds=load, stay_seconds=stay)
        pool = CardPool(rules, model, own=own, timeout=timeout, clock=clock.wall, memory=usable)
        pool.require_same()
        return Slots(own, pool=pool, timeout=timeout, clock=lambda: clock.now, wall=clock.wall)

    return SimpleNamespace(clock=clock, program=program, folder=tmp_path / "card")


def test_a_clock_that_goes_on_meanwhile(rig):
    """Every look at it gives a later time, as in reality."""
    slots = rig.program("m", 16)
    ticks = iter(range(10**6))
    slots.card._clock = lambda: T0 + next(ticks) / 1000
    assert slots.can_start() and slots.reserve("1", T0 + 99) and slots.acquire(key="1")


def models(slots):
    return [m["name"] for m in slots.card.view()["models"]]


# -- which models, and when -------------------------------------------------------------------------
@pytest.mark.parametrize("loaded, taken, expected", [
    ({}, [], (0, True)),
    ({"b": (16, -99)}, [], (0, True)),  # not needed: it goes
    ({"b": (16, -99)}, [("b", 40)], (40, True)),  # in use
    ({"b": (16, -99)}, [("b", None)], None),  # nobody knows until when
    ({"b": (16, -10)}, [], (20, True)),  # just loaded: it stays for 30 seconds
    ({"b": (8, -99)}, [("b", 40)], (0, True)),  # both fit
    ({"a": (16, -99), "b": (8, -99)}, [("b", 40)], (0, False)),
    ({"a": (16, -99)}, [("a", 7)], (7, False)),  # its own only place
    ({"b": (4, -99), "c": (4, -99)}, [("b", 40), ("c", 30)], (30, True)),  # memory, but no place
    ({"b": (16, -99), "c": (8, -99)}, [("c", 40)], (0, True)),
])
def test_earliest_start(loaded, taken, expected):
    assert earliest("a", 16, 0, seats=2, own=1, memory=24, stay=30, loaded=loaded, taken=taken) == expected


def test_two_that_do_not_fit_take_turns(rig):
    big, other = rig.program("big", 16), rig.program("other", 12)
    run = big.acquire(key="1")
    assert models(big) == ["big"] and big.card.loading() == 10
    assert not other.reserve("2", T0 + 100) and other.acquire(key="2") is None and not other.can_start()
    # one more place is free on the card, but not for this model; the bound is the time limit and the loading
    assert other.card.state()[0] == 2 and other.next_free() == 71
    said = other.plan()
    assert (said["why"], said["start_typical_s"], said["start_within_s"]) == ("other model", None, 81)
    rig.clock.now = 25
    assert big.release(run)
    assert not other.can_start() and other.next_free() == 5, "just loaded, so it stays for a while"
    rig.clock.now = 30
    ticket = other.acquire(key="2")
    assert ticket and models(big) == ["other"] and other.card.loading() == 10
    assert not big.can_start() and not big.reserve("3", T0 + 90)
    other.release(ticket)


def test_two_that_fit_run_together_but_load_one_after_the_other(rig):
    small, middle = rig.program("small", 8), rig.program("middle", 14)
    first = small.acquire(key="1")
    rig.clock.now = 4
    assert middle.can_start() and middle.plan()["start_within_s"] == 16 and middle.plan()["why"] == "loading"
    second = middle.acquire(key="2")
    assert small.card.loading() == 6 and middle.card.loading() == 16
    assert first and second and models(small) == ["middle", "small"]
    third = rig.program("third", 1)
    assert not third.can_start() and third.plan()["why"] == "seats"
    assert small.card.identity() and small.card.identity() == middle.card.identity()


def test_the_longest_unused_goes_first(rig):
    a, b, c = (rig.program(n, 10) for n in "abc")
    for n, slots in enumerate((a, b, a)):
        rig.clock.now = 40 * n
        slots.release(slots.acquire(key=str(n)))
    rig.clock.now = 200
    assert c.acquire(key="c") and models(a) == ["a", "c"]


def test_a_reservation_keeps_the_model_and_its_place(rig):
    paid, rival = rig.program("paid", 16), rig.program("rival", 16)
    assert paid.reserve("x", T0 + 120) and paid.reserve("x", T0 + 120)
    rig.clock.now = 60
    assert not rival.can_start() and rival.acquire(key="r") is None
    assert paid.card.loading() == 0, "loaded while the buyer was paying"
    ticket = paid.acquire(key="x")
    assert ticket and paid.switched(ticket) == 0
    paid.release(ticket)
    assert paid.reserve("y", T0 + 100) and not rival.can_start()
    paid.cancel("y")
    assert rival.can_start()


def test_less_memory_ends_new_starts_and_drops_what_is_not_needed(rig):
    room = [24.0]
    big, small = (rig.program(n, gb, usable=lambda: room[0]) for n, gb in (("big", 14), ("small", 8)))
    small.release(small.acquire(key="1"))
    rig.clock.now = 10
    run = big.acquire(key="2")
    room[0] = 8
    assert not big.can_start() and not small.can_start(), "the running answer keeps its memory"
    big.release(run)
    assert small.can_start() and not big.can_start() and big.next_free() is None
    small.release(small.acquire(key="3"))
    assert models(small) == ["small"], "also what was loaded a moment ago has to go"
    small.leave()
    assert models(small) == []


def test_owner_gets_the_memory_after_the_running_answer(rig):
    slots = rig.program("m", 16)
    run = slots.acquire(key="1")
    slots.leave()
    assert models(slots) == ["m"]
    slots.release(run)
    assert models(slots) == []


def test_a_start_that_came_too_late_does_not_keep_the_model(rig):
    """The owner comes back between the last check of the order and its slot."""
    slots = rig.program("m", 16)
    slots.leave()
    slots.release(slots.acquire(key="1"))  # let in, and then not started
    assert models(slots) == []
    slots.back()
    slots.release(slots.acquire(key="2"))
    assert models(slots) == ["m"]


def test_an_answer_that_ended_while_loading_is_no_example(rig):
    one, two = rig.program("one", 16, stay=0), rig.program("two", 16, stay=0)
    for n in range(5):
        run = one.acquire(key=str(n))
        rig.clock.now += 6
        one.release(run)
        one.leave()  # so that it is loaded once more
    one.acquire(key="5")
    assert two.plan()["start_typical_s"] is None and two.plan()["start_within_s"] == 81


def test_a_clock_that_is_set_back(rig):
    slots = rig.program("m", 16, load=10)
    run = slots.acquire(key="1")
    rig.clock.now = -5000
    assert slots.card.loading() == 10 and slots.loading() == 10 and slots.card.view()["models"][0]["loading_s"] == 10
    slots.release(run)
    assert slots.plan()["start_within_s"] <= 10


def test_many_at_once_sell_nothing_twice(rig):
    """Eight programs start at the same moment. Whatever comes first, all that runs fits, and nobody has the same slot."""
    sizes = [16, 12, 10, 8, 16, 12, 10, 8]
    programs = [rig.program(f"m{n}", gb, seats=3) for n, gb in enumerate(sizes)]
    for rounds in range(5):
        rig.clock.now += 100
        together, got = threading.Barrier(len(programs)), [None] * len(programs)

        def start(n):
            together.wait()
            got[n] = programs[n].acquire(key=f"{rounds} {n}")

        threads = [threading.Thread(target=start, args=(n,)) for n in range(len(programs))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [n for n, ticket in enumerate(got) if ticket]
        assert winners and len(winners) <= 3 and sum(sizes[n] for n in winners) <= 24
        assert {f"m{n}" for n in winners} == {m["name"] for m in programs[0].card.view()["models"] if m["running"]}
        for n in winners:
            programs[n].release(got[n])


def test_a_program_that_dies_leaves_nothing_behind(rig):
    dead, other = rig.program("dead", 16), rig.program("other", 16)
    ticket = dead.acquire(key="1")
    rig.clock.now = 31
    assert not other.can_start()
    os.close(dead._active[ticket].lease)  # as the system does it
    assert other.can_start() and other.acquire(key="2")


def test_what_nobody_can_read_is_full(rig):
    slots = rig.program("m", 16)
    path = rig.folder / "card.json"
    good = path.read_text(encoding="utf-8")
    for text in ("{", "[]", "{}", good.replace('"models": {}', '"models": {"m": ["x", 0, 0, 0]}')):
        path.write_text(text, encoding="utf-8")
        assert not slots.can_start() and slots.acquire(key="1") is None and not slots.reserve("1", T0 + 9), text
        assert slots.plan() == {"start_typical_s": None, "start_within_s": None, "loaded": None, "why": "unknown"}
        assert slots.card.view() is None
    path.write_text(good, encoding="utf-8")
    for other in ({"memory": 48}, {"seats": 3}):
        with pytest.raises(ChainError, match="describes this card"):
            rig.program("x", 16, **other)


# -- predicted and measured -------------------------------------------------------------------------
def test_forecast_and_what_became_of_it(rig):
    one, two = rig.program("one", 16, stay=0), rig.program("two", 16, stay=0)
    for n in range(5):  # so that a usual time is known
        run = one.acquire(key=f"o{n}")
        rig.clock.now += 14 if n == 0 else 4
        one.release(run)
    run = one.acquire(key="long")
    said = two.plan()
    assert (said["start_typical_s"], said["start_within_s"], said["why"]) == (14, 71, "other model"), "loaded already"
    assert two.acquire(key="buyer") is None
    rig.clock.now += 6
    one.release(run)
    ticket = two.acquire(key="buyer")
    assert two.switched(ticket) == 10
    past = two.view()["past"]
    assert past == {"foreseen_p50": 14, "foreseen_p95": None, "foreseen_percent": 100, "wait_p50": 16, "wait_p95": None, "in_time_percent": 100,
                    "switches_percent": 100, "answers": 1}
    assert one.view()["past"]["answers"] == 6 and "buyer" not in json.dumps(two.view())


def test_a_forecast_made_with_the_reservation_counts_from_the_payment(rig):
    slots = rig.program("m", 16, load=10)
    slots.reserve("x", T0 + 100)
    rig.clock.now = 4
    slots.release(slots.acquire(key="x"))
    past = slots.view()["past"]
    assert (past["foreseen_p50"], past["wait_p50"]) == (6, 6)


def test_buyers_see_full_hours_with_enough_answers_only(rig):
    slots = rig.program("m", 16, load=0)
    for n in range(19):
        slots.release(slots.acquire(key=str(n)))
    assert slots.view()["past"]["wait_p95"] is None
    rig.clock.now = HOUR
    assert "past" not in slots.public()
    rig.clock.now = 0
    slots.release(slots.acquire(key="last"))
    assert "past" not in slots.public(), "the hour is not over"
    rig.clock.now = HOUR
    said = slots.public()
    assert said["past"]["samples_at_least"] == 20 and said["past"]["wait_p95"] == 0 and "answers" not in said["past"]
    assert said["simulated"] is True and "models" not in json.dumps(said)
    rig.clock.now = 26 * HOUR
    assert "past" not in slots.public()


def test_without_a_card_nothing_is_said_to_be_simulated():
    clock = Clock()
    slots = Slots(1, timeout=30, clock=lambda: clock.now, wall=clock.wall)
    run = slots.acquire(key="1")
    assert slots.plan() == {"start_typical_s": None, "start_within_s": 30, "loaded": None, "why": "seats"}
    assert slots.acquire(key="2") is None
    clock.now = 7
    slots.release(run)
    slots.release(slots.acquire(key="2"))
    past = slots.view()
    assert past["simulated"] is False and past["card"] is None and past["past"]["wait_p50"] in (0, 7)


def test_backend_waits_for_the_model(rig):
    slots = rig.program("m", 16)
    slots.acquire(key="1")
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        rig.clock.now += seconds

    backend = CardBackend(SimulatedBackend(), slots.card, sleep)
    assert backend.generate("hello", 8, 0, 0).output and sum(slept) == 10
    assert "".join(backend.stream("hello", 8, 0, 0)) and sum(slept) == 10


# -- configuration ----------------------------------------------------------------------------------
CARD = {"simulated": True, "folder": "card", "memory_gb": 24, "model_gb": 16, "load_seconds": 1}
RULES = {"enabled": True, "min_idle_seconds": 600, "min_vram_gb": 16, "max_power_w": 200, "max_temperature_c": 70,
         "settle_seconds": 0, "min_change_interval": 0}


def test_configuration():
    assert ProviderConfig.model_validate({**CONFIG, "card": CARD}).card.stay_seconds == 30
    for wrong in ({"simulated": False}, {"model_gb": 25}, {"seats": 0}, {"load_seconds": 500}, {"gpu": 0}):
        with pytest.raises(ValidationError):
            ProviderConfig.model_validate({**CONFIG, "card": {**CARD, **wrong}})
    for more in ({"offer": {**CONFIG["offer"], "max_concurrency": 2}}, {"fleet": {"simulated": True}},
                 {"offer": {**CONFIG["offer"], "inference_timeout": 100, "delivery_window": 115}},
                 {"idle": {**RULES, "min_vram_gb": 8, "signals_file": "x"}}):
        with pytest.raises(ValidationError):
            ProviderConfig.model_validate({**CONFIG, "card": CARD, **more})


def test_a_consent_from_before_this_section_still_counts():
    import hashlib

    config = ProviderConfig.model_validate({**CONFIG, "idle": {**RULES, "signals_file": "x"}})
    before = {k: v for k, v in config.model_dump(mode="json").items() if k != "card"}
    text = json.dumps({"seller": "0x1", **before}, sort_keys=True)
    assert idle._about(config, "0x1") == hashlib.sha256(text.encode()).hexdigest()
    with_card = ProviderConfig.model_validate({**CONFIG, "card": CARD, "idle": {**RULES, "signals_file": "x"}})
    assert idle._about(with_card, "0x1") != idle._about(config, "0x1")


# -- two sellers' programs on one card, with a real test chain --------------------------------------
@pytest.fixture
def house(fair):  # noqa: F811
    """Two models of one owner, sold by two programs while the owner is away."""
    h, h.clock, h.programs = fair, 0.0, {}

    def signal(**changes):
        idle.write_signals(h.tmp / "signals.json", at=time.time(), **{
            "owner_active": False, "idle_seconds": 3600, "other_jobs": 0, "vram_available_gb": 24, "power_w": 50,
            "temperature_c": 40, **changes})

    def program(who, port, model, gb):
        config = ProviderConfig.model_validate({
            **CONFIG, "terms": {**CONFIG["terms"], "model": model},
            "card": {**CARD, "folder": str(h.tmp / "card"), "seats": 2, "model_gb": gb, "load_seconds": 0.2, "stay_seconds": 0},
            "idle": {**RULES, "min_vram_gb": gb, "signals_file": str(h.tmp / "signals.json"), "signal_timeout": 60},
            "server": {"public_port": port, "requests_per_minute": 10000, "publish_load": True}})
        backend = SimulatedBackend()
        service = ProviderService(config, who.chain, backend, Store(h.tmp / f"{port}.sqlite"))
        idle.allow(who.home, config, who.address)
        guard = idle.IdleGuard(service, config, who.home, clock=lambda: h.clock, minute=lambda: 0)
        h.router.apps[port] = TestClient(public_app(service), base_url="http://127.0.0.1")
        return SimpleNamespace(service=service, guard=guard, backend=backend, url=f"http://127.0.0.1:{port}")

    signal()
    h.signal = signal
    h.big, h.small = program(h.alice, 9061, "big", 16), program(h.bob, 9062, "small", 8)

    def tick():
        h.clock += 1
        for p in (h.big, h.small):
            p.guard.tick()
        return h.big.service.open_by_guard, h.small.service.open_by_guard

    h.tick = tick
    h.fund = lambda p, **more: h.buyer.fund(p.url, h.buyer.request_offer(p.url, PRICE), "hello", 16, **more)
    tick()
    assert tick() == (True, True)
    return h


def test_sudden_load_of_the_owner(house, monkeypatch):
    """The big model stops at once; the small one still fits. Running is finished, paid is refunded, reserved ends."""
    entered, go = threading.Event(), threading.Event()
    real = house.big.backend.generate
    monkeypatch.setattr(house.big.backend, "generate", lambda *a: (entered.set(), go.wait(20), real(*a))[-1])
    running = house.fund(house.big, reserve=True)
    results = []
    worker = threading.Thread(target=lambda: results.append(house.buyer.collect(running, wait=15)))
    worker.start()
    assert entered.wait(10)
    paid = house.fund(house.small, reserve=True)  # both fit
    house.signal(vram_available_gb=8)
    with pytest.raises(ProviderRefused, match="paused"):  # before any tick
        house.buyer.request_offer(house.big.url, PRICE)
    assert house.tick() == (False, True)
    house.signal(other_jobs=1)
    assert house.tick() == (False, False)
    house.small.service.sweep()
    assert house.chain.order(paid.order_id).state == "Refunded"
    assert [m["running"] for m in house.big.service.status()["queue"]["card"]["models"]] == [1], "and the small one is gone"
    go.set()
    worker.join()
    assert results[0].ok and house.chain.order(running.order_id).state == "Delivered"
    assert house.big.service.status()["queue"]["card"]["models"] == []
    assert house.chain.balance(house.address) == START - PRICE


def test_buyers_are_told_when_another_model_has_the_card(house):
    now = int(time.time())
    assert house.big.service._slots.reserve("x", now + 60)
    small = house.small.service
    info = small.info()
    assert small._slots.can_start() and info["queue"]["why"] in ("now", "loading")
    config = small.config.card.model_copy(update={"model_gb": 12})
    small._slots.pool.rules = config
    info = small.info()
    assert info["can_start"] is False and info["load"]["admission"] == "busy" and info["load"]["pool"]["running"] >= 0
    said = comparison.queue(info, now)
    assert said["why"] == "other model" and said["start_typical_s"] is None and said["start_within_s"] > 60
    assert "big" not in json.dumps(info), "what else the owner sells there is not told"
    of = lambda p: p.service.announcer._seats()[2]
    assert of(house.big) != of(house.small), "of two addresses"
    house.small.service.address = house.big.service.address
    assert of(house.big) == of(house.small), "the same seats, which count once"
    house.small.service.paused = True
    assert "queue" not in house.small.service.info()


def test_a_paid_order_starts_only_if_there_is_time_for_loading_too(house, monkeypatch):
    order = house.fund(house.big, reserve=True)
    monkeypatch.setattr(house.big.service._slots, "loading", lambda: CONFIG["offer"]["delivery_window"])
    with pytest.raises(ProviderRefused, match="not enough time left"):
        house.buyer.collect(order, wait=5)
    house.big.service.sweep()
    assert house.chain.order(order.order_id).state == "Refunded" and house.chain.balance(house.address) == START


@pytest.fixture
def streaming(rpc, tmp_path):
    from metered_world import make_world

    from peercompute import devchain

    w = make_world(rpc, tmp_path, devchain.deploy(rpc))
    yield w
    w.close()


def test_loading_is_neither_a_slow_answer_nor_one_that_takes_too_long(streaming, monkeypatch):
    w = streaming
    w.config.offer.__dict__["inference_timeout"] = 1  # the file would not allow so little for this time of loading
    write = w.backend.stream

    def slow(*args):  # as `card.CardBackend` does it
        time.sleep(1.3)
        for piece in write(*args):
            yield piece
            time.sleep(0.05)

    monkeypatch.setattr(w.backend, "stream", slow)
    monkeypatch.setattr(w.service._slots, "switched", lambda ticket: 1.3)
    stream = w.buyer().run(w.buy(w.buyer()))
    assert stream.problems == [] and stream.text
    [(first, pace_)] = w.streams.speeds(0, 2**40)
    assert first >= 1300 and pace_ > 10
    [row] = w.service.status()["metered"]["orders"]
    assert row["chars_per_s"] > 10


def test_figures_of_another_model_are_not_told_as_those_of_this_one(streaming):
    w = streaming
    w.buyer().run(w.buy(w.buyer()))
    assert len(w.streams.speeds(0, 2**40)) == 1
    w.service.config = w.config.model_copy(update={"terms": w.config.terms.model_copy(update={"model": "another"})})
    assert w.streams.speeds(0, 2**40) == [] and w.service.status()["speed"]["answers"] == 0


# -- what a seller says about the start -------------------------------------------------------------
def test_strange_reports_are_unknown():
    good = {"simulated": True, "observed_at": 1000, "start_typical_s": 2, "start_within_s": 5.5, "why": "seats", "past": {
        "foreseen_p50": 1, "foreseen_p95": 2, "wait_p50": 1, "wait_p95": 3, "in_time_percent": 97, "samples_at_least": 20,
        "sampled_until": 900}}
    said = comparison.queue({"queue": good}, 1000)
    assert said == good
    for bad in (None, 3, {**good, "observed_at": 900}, {**good, "observed_at": True}):
        assert comparison.queue({"queue": bad}, 1000) == {}
    odd = comparison.queue({"queue": {**good, "why": "<b>", "start_typical_s": 9, "start_within_s": float("nan"), "past": 1}}, 1000)
    assert (odd["why"], odd["start_typical_s"], odd["start_within_s"], odd["past"]) == ("unknown", None, None, None)
    assert comparison.queue({"queue": {**good, "start_typical_s": 9}}, 1000)["start_typical_s"] is None, "later than the latest"
    few = {**good, "past": {**good["past"], "samples_at_least": 19}}
    assert comparison.queue({"queue": few}, 1000)["past"] is None


# -- waiting is no missing capacity -----------------------------------------------------------------
UNTIL = 1_800_000_000 // pace.WINDOW * pace.WINDOW
PACE = {"chars_per_s_p50": 100.0, "chars_per_s_p5": 80.0}
CLAIM = {"first_ms_p50": 300, "first_ms_p95": 900, **PACE, "samples_at_least": 100, "sampled_until": UNTIL,
         "windows": [{"from": UNTIL - n * pace.WINDOW, **PACE} for n in range(1, 5)]}


def changed(n=None, **pace_):
    """The claim with another pace, in all windows or in the n-th newest."""
    return {**CLAIM, "windows": [{**w, **pace_} if n in (None, i) else w for i, w in enumerate(CLAIM["windows"])]}


def seen(*windows, first=300):
    """windows: the pace in the last six-hour windows, newest first, with ten answers each."""
    return [(UNTIL - (n + 1) * pace.WINDOW + i, first, speed) for n, speed in enumerate(windows) for i in range(10)]


def test_waiting_and_slow_writing_are_told_apart():
    waited = pace.judge(seen(100, 95, first=60_000), CLAIM)
    assert waited["status"] == "as said" and waited["waiting"] is True, "a queue or a change of model"
    slow = pace.judge(seen(40, 45), CLAIM)
    assert slow["status"] == "slower than said" and slow["waiting"] is False
    assert [w["slower"] for w in slow["windows"]] == [True, True] and slow["answers"] == 20
    for answers, why in ((seen(40, 100), "one slow window only"), (seen(40), "too few answers"), ([], "too few answers"),
                         (seen(40, 40)[:-1], "too few answers"), (seen(40, 40, 40)[::3], "too few answers")):
        assert (r := pace.judge(answers, CLAIM))["status"] == "unknown" and r["why"] == why, why
    for claim in (None, {}, {**CLAIM, "windows": []}, changed(chars_per_s_p50=None)):
        assert pace.judge(seen(40, 40), claim)["why"] == "no claim"


def test_each_window_against_what_is_said_about_it():
    evening = changed(0, chars_per_s_p50=50.0, chars_per_s_p5=42.0)
    assert pace.judge(seen(40, 100), evening)["status"] == "as said", "the seller says that it is slower then"
    assert pace.judge(seen(40, 40), evening)["why"] == "one slow window only"
    silent = {**CLAIM, "windows": CLAIM["windows"][1:]}
    result = pace.judge(seen(40, 40, 40), silent)
    assert result["status"] == "slower than said" and result["answers"] == 20
    assert pace.judge(seen(40, 40), silent)["why"] == "too few answers", "nothing is said about one of them"


def test_only_the_same_day_and_a_margin_count():
    old = [(at - pace.DAY, first, speed) for at, first, speed in seen(40, 40)]
    assert pace.judge(old, CLAIM)["answers"] == 0 and pace.judge([(UNTIL, 1, 40)] * 40, CLAIM)["answers"] == 0
    late = [(at - pace.DAY, 60_000, speed) for at, _, speed in seen(100, 100)]
    assert pace.judge(late, CLAIM)["waiting"] is None, "a queue of yesterday"
    assert pace.judge(seen(65, 65), CLAIM)["status"] == "as said", "within 80 % of what 95 of 100 keep to"
    assert pace.judge(seen(63, 63), CLAIM)["status"] == "slower than said"
    rough = changed(chars_per_s_p5=None)
    assert pace.judge(seen(41, 41), rough)["status"] == "as said" and pace.judge(seen(39, 39), rough)["status"] == "slower than said"
    assert not any(word in json.dumps(pace.judge(seen(40, 40), CLAIM)) for word in ("fraud", "fake", "cheat"))


# -- capacity of several models on one card ---------------------------------------------------------
NOW = 500 * HOUR
BOTH = PoolConfig("rig", "v", NOW - 24 * HOUR, NOW, 1, "mix", frozenset({"n"}), ("big", "small"))
CEILING = {"big": 20.0, "small": 100.0, "": 20.0}


def hours(shares, count=3, ceilings=CEILING):
    """shares: for each model the part of an hour of its own conservative capacity."""
    return [ReviewedHour(NOW - h * HOUR, BOTH, ceilings[m], frozenset({
        Chunk("rig", "n", "v", f"{h}{m}", NOW - h * HOUR, round(share * 1.25 * HOUR * ceilings[m]))}), m)
        for h in range(1, count + 1) for m, share in shares.items()]


def result(rows, configs=(BOTH,)):
    report = pool_report("rig", NOW, configs=configs, reviewed=rows, details=True)
    return report["risk"]["factor"], [h["ratio"] for h in report["hours"]]


def test_each_model_is_measured_against_itself():
    assert result(hours({"big": 0.3, "small": 0.6})) == (1.0, [0.9] * 3), "both together are less than one card"
    # The same output against one number for both would look like 3.3 times the card.
    output = 0.3 * 20 + 0.6 * 100
    assert result(hours({"": output / 20})) == (0.35, [3.3] * 3)
    assert result(hours({"big": 1.0, "small": 1.2})) == (0.35, [2.2] * 3), "one card cannot do both at full speed"
    assert result(hours({"big": 0.8, "small": 0.8})) == (0.6, [1.6] * 3)


def test_a_model_that_nobody_measured_makes_the_hour_unknown():
    assert result(hours({"big": 3})) == (1.0, [])
    assert result(hours({"big": 3, "small": 0, "": 3})) == (1.0, []), "two ways that contradict each other"
    twice = hours({"big": 3, "small": 0})
    assert result(twice)[0] == 0.35
    assert result([*twice, *hours({"big": 1})]) == (1.0, []), "two answers for one model"
    other = [replace(r, outputs=frozenset(replace(c, key="other " + c.key) for c in r.outputs)) for r in hours({"big": 1})]
    assert result([*twice, *other]) == (1.0, []), "also if they are about different output"
    assert result(hours({"big": 3, "small": 0, "third": 0}, ceilings={**CEILING, "third": 1.0})) == (1.0, [])
    assert result(hours({"big": 3, "small": 0}, ceilings={"big": 20.0, "small": 0.0})) == (1.0, [])


def test_statements_of_a_meter_for_each_model(fair):  # noqa: F811
    """From two listings on the chain to the score of a node."""
    from eth_account import Account
    from test_nodes import CARD as RIG

    from peercompute import market, metering
    from peercompute.worldid import Trust

    a = fair.seller("alice", 9071, node=RIG)
    b = fair.seller("alice", 9072, node={**RIG, "id": "second"})
    b.config = b.config.model_copy(update={"terms": b.config.terms.model_copy(update={"model": "another"})})
    a.publish(name="a", lifetime=30 * HOUR)
    chain = fair.chain.node_market()
    listing = market.listing_from(b.config, "b", b.chain)
    market.publish(b.chain, listing, 30 * HOUR)
    fair.advance(6 * HOUR)
    now, meter = chain.block_time(), Account.create()
    configs = market.pool_configs(chain, chain.height())
    [pool] = {c.pool for c in configs}
    assert {len(c.workloads) for c in configs if c.end == now // HOUR * HOUR} == {2}
    trust = Trust(environment="test", meters=[meter.address])

    def factor(evidence):
        used, account = metering.check([evidence], trust, configs, now, chain.deployment.nodes)
        return pool_report(pool, now, configs=configs, reviewed=used)["risk"]["factor"], account

    made = lambda times, *ceilings: metering.simulate(configs, pool, times, 3, now, chain.deployment.nodes, meter, ceilings)
    assert factor(made(0.9, 20, 100))[0] == 1.0
    lowered, account = factor(made(2.5, 20, 100))
    assert lowered == 0.35 and account["used"] == 6 and account["ignored"] == {}
    assert factor(made(2.5))[0] == 0.35, "one statement for all of it still counts"
    half = made(2.5, 20, 100)
    assert factor(half.model_copy(update={"hours": half.hours[::2]}))[0] == 1.0, "half of the statements prove nothing"
    with pytest.raises(ChainError, match="as many ceilings"):
        made(1, 20)


def test_factory_without_a_card_is_the_pool_of_the_node(tmp_path):
    plain = card.slots(ProviderConfig.model_validate(CONFIG))
    assert plain.pool is None and card.backend(ProviderConfig.model_validate(CONFIG), "x", plain) == "x"
