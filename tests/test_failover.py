"""Another seller only after the first order has ended for certain: no second payment, no question sent twice."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import PRICE, START
from test_hall import SECRET, Cut, Page, payments, sent
from test_market import ALICE, BOB, fair  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, devchain, failover
from peercompute.buyer import stored_purchase
from peercompute.chain import ChainError
from peercompute.config import ProviderConfig

DEAR = PRICE - 1  # what bob asks


@pytest.fixture
def two(fair):
    fair.alice.publish()
    fair.bob.publish()
    made = Page(fair)
    made.refs = {name: f"{getattr(fair, name).address}/chat" for name in ("alice", "bob")}

    def quote(page, name="bob", instead_of=None, status=200, budget=PRICE, revision=1):
        return page.post("quotes", {"listing": made.refs[name], "revision": revision, "budget": str(budget),
                                    **({"instead_of": instead_of} if instead_of else {})}, status)

    def pay(page, draft, prompt=SECRET, status=200, **changes):
        return page.post(f"quotes/{draft['id']}/pay", {
            "amount": draft["price"], "prompt": prompt, "max_tokens": 32, "agreed": True,
            **({"new_seller": draft["seller"]} if draft["instead_of"] else {}), **changes}, status)

    def reserved(page, *args, **more):
        return page.post(f"quotes/{quote(page, *args, **more)['id']}/reserve")

    def stuck():
        """Paid to alice, who then cannot be reached any more."""
        away = fair.router.apps[ALICE]
        fair.router.apps[ALICE] = Cut(away, "/v0/result", "/v0/inference")
        made.hall._collect = lambda *_: None
        order = pay(made, reserved(made, "alice"))["order"]
        until(lambda: fair.chain.order(order).state == "Funded" and made.hall._drafts == {} or
              all(d.state == "paid" for d in made.hall._drafts.values()))
        del made.hall._collect
        return order

    made.quote_, made.pay, made.reserved, made.stuck = quote, pay, reserved, stuck
    yield made
    made.hall.close()


def until(true, seconds=20):
    stop = time.monotonic() + seconds
    while not (found := true()):
        assert time.monotonic() < stop
        time.sleep(0.05)
    return found


def fund_attempts(fair):
    return payments(fair), fair.alice.backend.calls, fair.bob.backend.calls


# -- while the first order is open ------------------------------------------------------------------
def test_a_locked_order_is_only_asked_about(two, fair):
    order, count = two.stuck(), sent(fair)
    said = two.get(f"orders/{order}/switch")
    assert (said["allowed"], said["code"], said["state"]) == (False, "not_delivered", "Funded") and 0 < said["wait"] <= 61
    assert "question" not in said and SECRET not in json.dumps(said), "not offered as long as it must not be sent"
    assert two.post("pick", {"instead_of": order}, 409)["error"] == "not_delivered"
    assert two.quote_(two, instead_of=order, status=409)["error"] == "not_delivered"
    # Nor on the way around: an ordinary purchase of the same question, however it is spaced.
    draft = two.reserved(two)
    assert two.pay(two, draft, status=409)["error"] == "same_question"
    assert two.pay(two, draft, prompt=f"  {SECRET.replace(' ', '  ')} ", status=409)["error"] == "same_question"
    assert sent(fair) == count and fund_attempts(fair) == (1, 0, 0)
    assert len(list((fair.home / "orders").glob("0x*.json"))) == 1, "nothing was written about a second order"
    other = two.pay(two, draft, prompt="something else")["order"]  # a different question is nobody's business
    two.wait(other)
    assert payments(fair) == 2


def test_delivered_but_undecided_is_still_open(two, fair):
    order = two.pay(two, two.reserved(two, "alice"))["order"]
    two.wait(order)
    assert two.get(f"orders/{order}/switch")["code"] == "undecided"
    assert two.pay(two, two.reserved(two), status=409)["error"] == "same_question"
    assert two.act(order, "reject")["state"] == "Rejected"
    said = two.get(f"orders/{order}/switch")
    assert (said["allowed"], said["back"], said["question"]) == (True, "125001", SECRET)


def test_overdue_and_the_refund_takes_its_time(two, fair, monkeypatch):
    order = two.stuck()
    fair.advance(65)
    assert two.get(f"orders/{order}/switch")["code"] == "refund_due"
    assert two.quote_(two, instead_of=order, status=409)["error"] == "refund_due"
    # The refund is sent, but not mined yet.
    gate, close = threading.Event(), type(fair.chain).close
    monkeypatch.setattr(type(fair.chain), "close", lambda self, *a: (gate.wait(20), close(self, *a))[1])
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(two.act, order, "refund")
        time.sleep(0.2)
        assert two.quote_(two, instead_of=order, status=409)["error"] == "refund_due", "asked for is not received"
        gate.set()
        assert job.result()["state"] == "Refunded"
    assert two.get(f"orders/{order}/switch")["back"] == str(PRICE)


# -- after it has ended -----------------------------------------------------------------------------
def refunded(two, fair):
    order = two.stuck()
    fair.advance(65)
    assert two.act(order, "refund")["state"] == "Refunded"
    return order


def another(two, fair):
    carol = fair.seller("carol", 9003, price=PRICE)
    devchain.faucet(fair.rpc, fair.deployment, carol.address, 0)
    carol.publish()
    two.refs["carol"] = f"{carol.address}/chat"
    return carol


def test_switching_needs_a_new_yes_for_a_new_seller(two, fair):
    order = refunded(two, fair)
    found = two.post("pick", {"instead_of": order, "budget": str(PRICE), "fresh": True})
    assert [r["seller"] for r in found["rows"]] == [fair.bob.address]
    assert [e["because"] for e in found["excluded"]] == ["other_seller"]
    assert two.quote_(two, "alice", instead_of=order, status=409)["error"] == "same_seller"
    with pytest.raises(failover.Blocked, match="this very seller"):  # the last check before the payment knows it, too
        failover.guard(fair.chain, fair.home, "x", fair.alice.address, "0x" + "1" * 64, order)
    draft, count = two.reserved(two, instead_of=order), sent(fair)
    assert draft["instead_of"] == {"order": order, "seller": fair.alice.address, "amount": str(PRICE), "back": str(PRICE)}
    for wrong in ({"new_seller": None}, {"new_seller": fair.alice.address}):
        assert two.pay(two, draft, status=409, **wrong)["error"] == "new_seller"
    assert two.pay(two, draft, status=422, agreed=False)["error"] == "invalid"
    assert sent(fair) == count and fair.bob.backend.calls == 0, "nothing happens by itself"
    new = two.pay(two, draft)["order"]
    view = two.wait(new)
    assert view["instead_of"] == order and view["seller"] == fair.bob.address
    assert fund_attempts(fair) == (2, 0, 1) and fair.chain.balance(fair.address) == START - DEAR
    # Neither again nor with other words.
    assert two.pay(two, two.reserved(two, instead_of=order), prompt="other words", status=409)["error"] == "already_switched"


def test_many_clicks_on_two_pages_replace_once(two, fair):
    order, third = refunded(two, fair), another(two, fair)
    other = Page(fair)
    try:
        jobs = [(two, two.reserved(two, instead_of=order)), (other, two.reserved(other, "carol", instead_of=order))]
        start = threading.Barrier(8)

        def click(n):
            page, draft = jobs[n % 2]
            start.wait()
            response = page.http.post(f"/api/quotes/{draft['id']}/pay", json={
                "amount": draft["price"], "prompt": SECRET if n % 2 else "changed words", "max_tokens": 32,
                "agreed": True, "new_seller": draft["seller"]})
            return response.json()

        with ThreadPoolExecutor(8) as pool:
            said = list(pool.map(click, range(8)))
        until(lambda: all(p.hall._drafts[d["id"]].state in ("paid", "failed", "reserved") for p, d in jobs))
        assert payments(fair) == 2 and fair.bob.backend.calls + third.backend.calls <= 1, said
        losers = [s["error"] for s in said if "error" in s] + [
            d.trouble.code for p, _ in jobs for d in p.hall._drafts.values() if d.trouble]
        assert set(losers) <= {"already_switched"} and len(losers) >= 1
        paid = fair.chain.escrow.events.Funded.get_logs(from_block=0)[-1]["args"]["orderId"]
        until(lambda: fair.chain.order(paid).state == "Delivered")
    finally:
        other.hall.close()


def test_a_replacement_that_fails_can_be_replaced(two, fair):
    order = refunded(two, fair)
    draft = two.reserved(two, instead_of=order)
    fair.bob.service.pause()
    two.pay(two, draft)
    failed = until(lambda: two.get("quotes/" + draft["id"]) if two.get("quotes/" + draft["id"])["state"] == "failed" else None)
    assert failed["may_be_paid"] is False and payments(fair) == 1
    fair.bob.service.resume()
    new = two.pay(two, two.reserved(two, instead_of=order))["order"]
    assert two.wait(new)["state"] == "Delivered" and payments(fair) == 2


def test_a_refunded_replacement_can_be_replaced(two, fair):
    order, carol = refunded(two, fair), another(two, fair)
    fair.router.apps[BOB] = Cut(fair.router.apps[BOB], "/v0/result", "/v0/inference")
    second = two.pay(two, two.reserved(two, instead_of=order))["order"]
    until(lambda: fair.chain.order(second).state == "Funded")
    fair.advance(65)
    two.act(second, "refund", amount=str(DEAR))
    third = two.pay(two, two.reserved(two, "carol", instead_of=order))["order"]
    assert two.wait(third)["state"] == "Delivered" and payments(fair) == 3 and carol.backend.calls == 1


def test_new_price_is_a_new_decision(two, fair):
    order = refunded(two, fair)
    assert [r["price"] for r in two.post("pick", {"instead_of": order})["rows"]] == [str(DEAR)]
    dearer = ProviderConfig.model_validate({**fair.bob.config.model_dump(),
                                            "offer": {**fair.bob.config.offer.model_dump(), "price": PRICE + 5}})
    draft, count = two.reserved(two, instead_of=order), sent(fair)
    fair.bob.service.adopt(dearer)
    fair.bob.publish(price=PRICE + 5)
    two.pay(two, draft)  # agreed to a quote that no longer agrees with the listing
    now = until(lambda: (d := two.get("quotes/" + draft["id"]))["state"] == "failed" and d)
    assert now["trouble"]["error"] in ("listing_changed", "seller_changed") and (sent(fair), payments(fair)) == (count, 1)
    assert two.quote_(two, instead_of=order, status=409)["error"] == "listing_changed"
    assert two.quote_(two, instead_of=order, revision=2, status=409)["error"] == "over_budget"
    found = two.post("pick", {"instead_of": order, "budget": str(PRICE), "fresh": True})
    assert found["rows"] == [] and {e["because"] for e in found["excluded"]} == {"budget", "other_seller"}


# -- nobody knows whether the first one was paid ----------------------------------------------------
def test_a_payment_without_an_answer_blocks_every_other_one(two, fair, monkeypatch):
    """The payment was sent and nothing more was heard. It could still be mined."""
    draft, early = two.reserved(two, "alice"), two.reserved(two)
    fund = type(fair.chain).fund_offer
    monkeypatch.setattr(type(fair.chain), "fund_offer", lambda self, offer: (_ for _ in ()).throw(ChainError("timeout")))
    order = two.pay(two, draft)["order"]
    until(lambda: two.get("quotes/" + draft["id"])["state"] == "failed")
    assert two.get("quotes/" + draft["id"])["may_be_paid"] is True
    for page in (two, Page(fair)):  # and after a restart
        said = page.get(f"orders/{order}/switch")
        assert (said["allowed"], said["code"]) == (False, "maybe_paid") and 0 < said["wait"] <= 62
        said = two.quote_(page, status=409)  # before a place is taken, and also if one was taken before
        assert (said["error"], said["order"]) == ("maybe_paid", order)
    assert two.pay(two, early, prompt="a new question", status=409)["error"] == "maybe_paid"
    two.post(f"quotes/{early['id']}/cancel")
    # It arrives late. Only one was ever paid.
    fund(fair.chain, stored_purchase(fair.home, order).offer)
    assert two.get(f"orders/{order}/switch")["code"] == "not_delivered" and fund_attempts(fair) == (1, 0, 0)
    two.post(f"orders/{order}/fetch")
    assert two.wait(order)["state"] == "Delivered" and fund_attempts(fair) == (1, 1, 0)


def test_after_the_quote_has_ended_it_cannot_be_paid_any_more(two, fair, monkeypatch):
    draft = two.reserved(two, "alice")
    with monkeypatch.context() as broken:
        broken.setattr(type(fair.chain), "fund_offer", lambda self, offer: (_ for _ in ()).throw(ChainError("timeout")))
        order = two.pay(two, draft)["order"]
        until(lambda: two.get("quotes/" + draft["id"])["state"] == "failed")
    fair.advance(65)
    said = two.get(f"orders/{order}/switch")
    assert (said["allowed"], said["code"], said["back"], said["question"]) == (True, "never_paid", "0", SECRET)
    with pytest.raises(ChainError):
        fair.chain.fund_offer(stored_purchase(fair.home, order).offer)
    two.wait(two.pay(two, two.reserved(two, instead_of=order))["order"])
    assert fund_attempts(fair) == (1, 0, 1)


def test_seller_lost_before_the_payment(two, fair):
    """Not even the slot could be given back, but the payment was never sent. That is certain at once."""
    draft, away = two.reserved(two, "alice"), fair.router.apps.pop(ALICE)
    order = two.pay(two, draft)["order"]
    until(lambda: two.get("quotes/" + draft["id"])["state"] == "failed")
    assert stored_purchase(fair.home, order).payment_sent is False and sent(fair) == 0
    assert two.get(f"orders/{order}/switch")["code"] == "never_paid"
    two.wait(two.pay(two, two.reserved(two, instead_of=order))["order"])
    fair.router.apps[ALICE] = away
    assert fund_attempts(fair) == (1, 0, 1)


def test_authorisation_without_an_answer(two, fair, monkeypatch):
    rpc = fair.chain.w3.provider.make_request
    draft = two.reserved(two, "alice")
    rpc("anvil_setIntervalMining", [0])  # nothing is mined until told
    rpc("evm_setAutomine", [False])
    monkeypatch.setattr(type(fair.chain.w3.eth), "wait_for_transaction_receipt",
                        lambda self, tx, timeout=0: (_ for _ in ()).throw(TimeoutError("no answer")))
    order = two.pay(two, draft)["order"]
    until(lambda: two.get("quotes/" + draft["id"])["state"] == "failed")
    monkeypatch.undo()
    assert stored_purchase(fair.home, order) is not None, "the record of an unclear authorisation is kept"
    assert two.get(f"orders/{order}/switch")["code"] == "maybe_paid"
    assert two.quote_(two, status=409)["error"] == "maybe_paid"
    rpc("evm_mine", [])
    rpc("evm_setAutomine", [True])
    assert two.get(f"orders/{order}/switch")["code"] == "never_paid" and payments(fair) == 0


def test_chain_or_record_cannot_be_read(two, fair, monkeypatch):
    order = two.stuck()
    with monkeypatch.context() as away:
        away.setattr(type(fair.chain), "block_time", lambda self: (_ for _ in ()).throw(ConnectionError("gone")))
        assert two.get(f"orders/{order}/switch")["code"] == "unreachable"
        with pytest.raises(failover.Blocked, match="cannot be asked"):
            failover.guard(fair.chain, fair.home, "x", fair.bob.address, "0x" + "1" * 64)
    path = fair.home / "orders" / f"{order}.json"
    whole = path.read_text(encoding="utf-8")
    path.write_text("{", encoding="utf-8")
    assert two.get(f"orders/{order}/switch")["code"] == "not_delivered", "the chain still knows it"
    lost = fair.home / "orders" / f"0x{'2' * 64}.json"
    lost.write_text("{", encoding="utf-8")
    assert two.quote_(two, status=409)["error"] == "unreadable"
    lost.unlink()
    path.write_text(whole, encoding="utf-8")
    assert two.get(f"orders/0x{'3' * 64}/switch", 409)["error"] == "no_record"


# -- the same on the command line -------------------------------------------------------------------
def test_command_line(two, fair, monkeypatch):
    monkeypatch.setattr(cli.httpx, "Client", lambda **_: SharedRouter(fair.router))
    fair.deployment.save(fair.tmp / "deployment.json")
    where = ["--rpc", fair.rpc, "--deployment", str(fair.tmp / "deployment.json"), "--home", str(fair.home)]

    def run(*args, code=0):
        result = CliRunner().invoke(cli.app, ["market", *map(str, args), *where])
        assert result.exit_code == code, result.output
        return result

    picked = json.loads(run("pick", "--max-spend", PRICE).stdout)
    assert [c["price"] for c in picked["chosen"]] == [DEAR, PRICE] and picked["chosen"][0]["ahead_because"] == "price"
    assert "not a good record" in picked["chosen"][0]["history"] and picked["chosen"][0]["score"] is None
    none = json.loads(run("pick", "--max-spend", PRICE, "--max-seconds", 5, code=4).stdout)
    assert {(e["because"], e["unknown"]) for e in none["excluded"]} == {("time", True)}
    order = two.stuck()
    said = json.loads(run("switch", order, code=4).stdout)
    assert said["standing"] == "not_delivered" and SECRET not in json.dumps(said) and said["next"] == f"buyer status {order}"
    buy = ("buy", two.refs["bob"], "--revision", 1, "--max-spend", PRICE, "--yes", "--max-tokens", 32)
    for more in (("--prompt", SECRET), ("--instead-of", order, "--same-question")):
        result = CliRunner().invoke(cli.app, ["market", *map(str, (*buy, *more)), *where])
        assert isinstance(result.exception, failover.Blocked) and payments(fair) == 1
    fair.advance(65)
    two.act(order, "refund")
    said = json.loads(run("switch", order).stdout)
    assert said["came_back"] == PRICE and [c["node"] for c in said["chosen"]] == [two.refs["bob"]]
    assert said["chosen"][0]["buy_with"].endswith(f"--instead-of {order} --same-question --max-tokens 32")
    out = run(*buy, "--instead-of", order, "--same-question").stdout
    assert '"came_back": 250001' in out and fund_attempts(fair) == (2, 0, 1)


class SharedRouter:
    """The command closes its client; the test goes on."""

    def __init__(self, router):
        self.stream = router.stream

    def close(self):
        pass


def test_question_reaches_only_the_seller_who_was_paid(two, fair):
    order = refunded(two, fair)
    seen = {ALICE: [], BOB: []}
    for port in seen:
        app = fair.router.apps[port]
        fair.router.apps[port] = Watch(app, seen[port])
    two.wait(two.pay(two, two.reserved(two, instead_of=order))["order"])
    assert SECRET not in "".join(seen[ALICE]) and "".join(seen[BOB]).count(SECRET) == 1


class Watch:
    def __init__(self, app, seen):
        self.app, self.seen = app, seen

    def stream(self, method, path, **options):
        self.seen.append(json.dumps(options.get("json") or {}))
        return self.app.stream(method, path, **options)
