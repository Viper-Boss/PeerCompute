"""How much a provider takes on: open orders and inferences at the same time. Test chain and stand-ins only.

`pytest -rP` prints the capacity and the number of runs after each step.
"""

import threading

import pytest
from conftest import CONFIG, PRICE, START, URL
from fastapi.testclient import TestClient
from gated_model import GatedModel

from peercompute.backends import BackendError, OpenAIBackend
from peercompute.buyer import ProviderRefused
from peercompute.config import ProviderConfig
from peercompute.provider import admin_app

UNPAID, LOCKED = (START, 0, 0), (START - PRICE, 0, PRICE)
EXPIRED = CONFIG["offer"]["quote_ttl"] + 5


def status(world, step=""):
    client = TestClient(admin_app(world.provider, "local-test"))
    found = client.get("/status", headers={"Authorization": "Bearer local-test"}).json()
    if step:
        orders, slots = found["capacity"]["open_orders"], found["capacity"]["inference"]
        print(f"CAPACITY {step}: orders {orders['used']}/{orders['limit']} free={orders['free']}"
              f" slots {slots['used']}/{slots['limit']} runs={world.backend.calls}")
    return found


def places(world, step):
    orders = status(world, step)["capacity"]["open_orders"]
    return orders["used"], orders["free"]


def ask(world):
    reply = world.http.post(f"/v0/quotes/{world.buyer_address}")
    return reply.status_code, reply.json().get("error")


def infer(world, purchase):
    reply = world.http.post("/v0/inference", json=purchase.sent.model_dump())
    return reply.status_code, reply.json().get("error")


def at_once(*actions) -> list:
    results = []
    threads = [threading.Thread(target=lambda a=action: results.append(a())) for action in actions]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert len(results) == len(actions)
    return results


OK, BUSY = (200, None), (503, "busy")


# -- the last place ---------------------------------------------------------------------------------
@pytest.mark.parametrize("limit", [1, None], ids=["limit 1", "default limit"])
def test_two_requests_for_the_last_place(world, monkeypatch, limit):
    provider = world.restart(**({"max_open_orders": limit} if limit else {}))
    limit = limit or 1000
    assert provider.store._db.executemany(
        "INSERT INTO orders (id, offer, pay_by, forget_after) VALUES (?,'{}',4102444800,4102444800)",
        [(f"p{i}",) for i in range(limit - 1)],
    )
    both, real = threading.Barrier(2, timeout=20), provider.store.add_quote

    def together(*args):
        both.wait()  # both requests have seen the free place
        return real(*args)

    monkeypatch.setattr(provider.store, "add_quote", together)
    assert sorted(at_once(*[lambda: ask(world)] * 2)) == [OK, BUSY]
    assert places(world, "after the race") == (limit, 0)
    assert ask(world) == BUSY  # refused before it gets as far as the barrier
    assert provider.store.counts() == {"quoted": limit} and world.balances() == UNPAID


def test_checking_the_capacity_does_not_load_orders(world):
    seen = []
    world.provider.store._db.set_trace_callback(seen.append)
    assert ask(world) == OK
    world.provider.store._db.set_trace_callback(None)
    counting = [sql for sql in seen if "COUNT(" in sql]
    assert counting
    for sql in counting:
        plan = " ".join(row["detail"] for row in world.provider.store._all("EXPLAIN QUERY PLAN " + sql))
        assert plan.count("orders") == 2 and "COVERING INDEX open_orders" in plan, plan


def test_pause_is_the_reason_given_when_also_full(world):
    provider = world.restart(max_open_orders=1)
    assert ask(world) == OK
    assert provider.store.add_quote("another", "{}", 0, 0, 0, 1) == "full"
    provider.pause()
    assert provider.store.add_quote("another", "{}", 0, 0, 0, 1) == "paused"
    assert ask(world) == (503, "paused")
    assert provider.store.counts() == {"quoted": 1}


# -- places become free again -----------------------------------------------------------------------
def test_expired_quote_frees_its_place(world):
    world.restart(max_open_orders=1)
    assert ask(world) == OK and ask(world) == BUSY
    world.provider.sweep()
    assert places(world, "quoted, not yet expired") == (1, 0)
    world.advance(EXPIRED)
    world.provider.sweep()
    assert places(world, "expired and swept") == (0, 1)
    assert ask(world) == OK


@pytest.mark.parametrize("ending", ["confirm", "reject"])
def test_finished_order_frees_its_place(world, ending):
    world.restart(max_open_orders=1)
    purchase = world.buy()
    assert places(world, "paid") == (1, 0)
    assert world.buyer.collect(purchase, wait=5).ok
    world.provider.sweep()
    assert places(world, "delivered, in review") == (1, 0) and ask(world) == BUSY
    world.buyer.close(ending, purchase.order_id)
    world.provider.sweep()
    assert places(world, ending) == (0, 1)
    assert ask(world) == OK and world.backend.calls == 1


def test_refunded_order_frees_its_place(world):
    world.restart(max_open_orders=1)
    purchase = world.buy()
    world.advance(CONFIG["offer"]["delivery_window"])
    assert infer(world, purchase) == (409, "too_late")
    assert world.chain.order(purchase.order_id).state == "Refunded" and world.balances() == UNPAID
    assert places(world, "refunded") == (0, 1)
    assert ask(world) == OK and world.backend.calls == 0


# -- a full provider still serves what it sold ------------------------------------------------------
def test_full_provider_delivers_and_hands_out_results(world):
    world.restart(max_open_orders=1)
    purchase = world.buy()
    assert ask(world) == BUSY
    assert infer(world, purchase) == OK
    assert world.buyer.collect(purchase, wait=5).ok and world.backend.calls == 1
    assert world.chain.order(purchase.order_id).state == "Delivered" and world.balances() == LOCKED


def test_full_provider_refunds_during_a_pause(world):
    world.restart(max_open_orders=1)
    purchase = world.buy()
    world.provider.pause()
    world.provider.sweep()
    assert world.chain.order(purchase.order_id).state == "Refunded" and world.balances() == UNPAID
    assert places(world, "paused and refunded") == (0, 1)
    world.provider.resume()
    assert ask(world) == OK and world.backend.calls == 0


def test_lower_limit_keeps_existing_orders(world):
    delivered, paid = world.buy(), world.buy()
    unpaid = world.buyer.request_offer(URL, PRICE)
    assert world.buyer.collect(delivered, wait=5).ok
    assert places(world, "default limit") == (3, 997)
    for _ in range(2):  # lowered, then simply restarted
        world.restart(max_open_orders=1)
        world.provider.sweep()
        assert places(world, "limit lowered to 1") == (3, 0) and ask(world) == BUSY
    assert world.buyer.collect(delivered, wait=5).ok and world.backend.calls == 1, "the stored result, not a new run"
    late = world.buyer.fund(URL, unpaid, "hello", 32)
    for purchase in (paid, late):
        assert world.buyer.collect(purchase, wait=5).ok
    assert world.backend.calls == 3
    for number, purchase in enumerate((delivered, paid, late), 1):
        assert ask(world) == BUSY
        world.buyer.close("confirm", purchase.order_id)
        world.provider.sweep()
        assert places(world, f"{number} settled") == (3 - number, 1 if number == 3 else 0)
    assert ask(world) == OK
    assert world.balances() == (START - 3 * PRICE, 3 * PRICE, 0)


def test_restart_during_an_inference_frees_place_and_slot(world):
    interrupted, waiting = world.buy(), world.buy()
    assert world.provider.store.start(interrupted.order_id, "a request")  # as a crash leaves it behind
    world.restart(max_open_orders=1)
    assert places(world, "restarted with limit 1") == (2, 0)
    world.provider.sweep()
    assert places(world, "interrupted order refunded") == (1, 0) and ask(world) == BUSY
    assert world.chain.order(interrupted.order_id).state == "Refunded"
    assert infer(world, interrupted) == (502, "inference_failed")
    assert infer(world, waiting) == OK and world.backend.calls == 1
    assert world.balances() == LOCKED


# -- inferences at the same time --------------------------------------------------------------------
@pytest.fixture
def gated(world):
    model = GatedModel()
    model.hold()

    def use(**offer):
        world.restart(**offer)
        world.backend = model
        world.provider.backend = OpenAIBackend(model.url, "m", world.provider.config.offer.inference_timeout)
        return model

    yield use
    model.close()


def slots(world, step):
    inference = status(world, step)["capacity"]["inference"]
    return inference["used"], inference["free"]


def test_never_more_inferences_than_configured(world, gated):
    model = gated(max_concurrency=2, inference_timeout=40)
    orders = [world.buy() for _ in range(4)]
    assert slots(world, "four paid") == (0, 2)
    replies = []
    running = [threading.Thread(target=lambda o=o: replies.append(infer(world, o))) for o in orders[:2]]
    [t.start() for t in running]
    for _ in running:
        assert model.arrived.acquire(timeout=20)
    assert slots(world, "two running") == (2, 0)
    assert at_once(*[lambda o=o: infer(world, o) for o in orders[2:]]) == [BUSY, BUSY]
    assert at_once(*[lambda o=o: infer(world, o) for o in orders[:2]]) == [(409, "running")] * 2
    assert status(world)["quotes"]["open"] is True, "a quote may be taken while all slots are busy"
    assert model.calls == 2
    model.release()
    [t.join(30) for t in running]
    assert replies == [OK, OK] and slots(world, "both done") == (0, 2)
    assert at_once(*[lambda o=o: infer(world, o) for o in orders[2:]]) == [OK, OK]
    assert at_once(*[lambda o=o: infer(world, o) for o in orders]) == [OK] * 4, "stored results"
    assert (model.calls, model.peak) == (4, 2) and slots(world, "all four done") == (0, 2)
    assert {world.chain.order(o.order_id).state for o in orders} == {"Delivered"}


@pytest.mark.parametrize("error", [BackendError("model is down"), RuntimeError("unexpected")],
                         ids=lambda e: type(e).__name__)
def test_slot_is_free_after_an_error(world, monkeypatch, error):
    broken, fine = world.buy(), world.buy()

    def fail(*_):
        assert slots(world, "running") == (1, 0)
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(world.backend, "generate", fail)
        assert infer(world, broken) == (502, "inference_failed")
    assert slots(world, "after the error") == (0, 1)
    assert infer(world, fine) == OK and infer(world, broken) == (502, "inference_failed")
    assert world.backend.calls == 1 and world.balances() == LOCKED
    assert world.chain.order(broken.order_id).state == "Refunded"


def test_model_server_may_still_be_busy_after_a_timeout(world, gated):
    """The limit counts what the provider waits for, not what a model server does with abandoned requests."""
    model = gated(max_concurrency=1, inference_timeout=2)
    stuck, following, replies = world.buy(), world.buy(), []

    def counts(step):
        used = slots(world, step)[0]
        print(f"MODEL {step}: provider waits for {used}, model server has {model.active} open")
        return used, model.active

    assert infer(world, stuck) == (502, "inference_failed")
    assert counts("first order timed out") == (0, 1)
    assert world.chain.order(stuck.order_id).state == "Refunded"
    assert model.arrived.acquire(timeout=20)
    second = threading.Thread(target=lambda: replies.append(infer(world, following)))
    second.start()
    assert model.arrived.acquire(timeout=20)
    assert counts("second order running") == (1, 2)
    model.release()
    second.join(30)
    assert replies == [OK] and slots(world, "second order done") == (0, 1)
    assert world.chain.order(following.order_id).state == "Delivered"
    assert infer(world, stuck) == (502, "inference_failed"), "the abandoned answer is never used"
    assert (model.calls, model.peak) == (2, 2) and world.balances() == LOCKED
    assert "model server may keep working" in status(world)["capacity"]["inference"]["note"]


def test_slot_is_free_after_a_model_timeout(world, gated):
    model = gated(inference_timeout=1)
    stuck = world.buy()
    assert infer(world, stuck) == (502, "inference_failed") and model.calls == 1
    assert slots(world, "after the timeout") == (0, 1)
    assert world.chain.order(stuck.order_id).state == "Refunded" and world.balances() == UNPAID
    model.release()
    assert infer(world, world.buy()) == OK and model.calls == 2


# -- what the owner and others see ------------------------------------------------------------------
def test_status_explains_why_no_quotes_are_given(world, monkeypatch):
    provider = world.restart(max_open_orders=1)
    assert status(world)["quotes"] == {"open": True, "reason": None, "explanation": None}
    ask(world)
    full = status(world)
    assert full["quotes"]["open"] is False and full["quotes"]["reason"] == "full"
    assert "max_open_orders" in full["quotes"]["explanation"]
    assert full["capacity"]["inference"].pop("note")
    assert full["capacity"] == {"open_orders": {"limit": 1, "used": 1, "free": 0},
                                "inference": {"limit": 1, "used": 0, "reserved": 0, "pending_releases": 0,
                                              "free": 1, "timeout_seconds": 5}}
    provider.pause()
    assert status(world)["quotes"]["reason"] == "paused"
    provider._mode = "switching"
    assert status(world)["quotes"]["reason"] == "resuming"


def test_others_do_not_see_capacity(world):
    before = world.http.get("/v0/info").json()
    world.restart(max_open_orders=1, max_concurrency=3)
    ask(world)
    assert world.http.get("/v0/info").json() == before and before["accepting"] is True
    assert "capacity" not in before and "pending_releases" not in world.http.get("/v0/info").text
    refusal = world.http.post(f"/v0/quotes/{world.buyer_address}").json()
    assert set(refusal) == {"error", "message"} and not any(c.isdigit() for c in refusal["message"])
    assert world.http.get("/status").status_code == 404
    with pytest.raises(ProviderRefused):
        world.buyer.request_offer(URL, PRICE)
    assert world.balances() == UNPAID and not list((world.buyer_home / "orders").glob("0x*"))


def test_limit_in_the_configuration():
    def limit(**offer):
        return ProviderConfig.model_validate({**CONFIG, "offer": {**CONFIG["offer"], **offer}}).offer.max_open_orders

    assert limit() == 1000 and limit(max_open_orders=1) == 1
    for wrong in (0, -1, 100_001, 1.5):
        with pytest.raises(ValueError):
            limit(max_open_orders=wrong)
