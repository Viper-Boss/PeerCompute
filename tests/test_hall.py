"""The buyer's page, seen from its requests: nothing is paid by looking, cancelling or clicking twice."""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from test_market import ALICE, FEE, NET, fair  # noqa: F401
from test_nodes import CARD

from peercompute import market as trading
from peercompute import webui
from peercompute.config import ProviderConfig
from peercompute.hall import Hall, hall_app
from peercompute.local import load_or_create_key
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

PORT, KEY = 8811, "the-key-of-this-start"
SECRET = "my very private question"
BASE = f"http://127.0.0.1:{PORT}"


class Page:
    """What the script in the browser can do."""

    def __init__(self, fair):
        self.fair, self.hall = fair, Hall(fair.chain, fair.home, client=fair.router)
        self.http = TestClient(webui.protect(hall_app(self.hall), PORT, KEY)[0], base_url=BASE, headers={webui.KEY_HEADER: KEY})

    def get(self, path, status=200):
        return self._said(self.http.get("/api/" + path), status)

    def post(self, path, body=None, status=200):
        return self._said(self.http.post("/api/" + path, json=body or {}), status)

    def _said(self, response, status):
        assert response.status_code == status, response.text
        return response.json()

    def quote(self, reserve=True, budget=PRICE):
        row = next(r for r in self.get("market")["rows"] if r["seller"] == self.fair.alice.address)
        draft = self.post("quotes", {"listing": row["node"], "revision": row["revision"], "budget": str(budget)})
        return self.post(f"quotes/{draft['id']}/reserve") if reserve else draft

    def wanted(self, **changes):
        return {"amount": str(PRICE), "prompt": SECRET, "max_tokens": 32, "agreed": True, **changes}

    def wait(self, order, phase="received"):
        stop = time.monotonic() + 20
        while (now := self.get("orders/" + order))["phase"] != phase:
            assert time.monotonic() < stop, now
            time.sleep(0.05)
        return now

    def bought(self):
        order = self.post(f"quotes/{self.quote()['id']}/pay", self.wanted())["order"]
        self.wait(order)
        return order

    def act(self, order, action, status=200, **changes):
        return self.post(f"orders/{order}/{action}", {"amount": str(PRICE), "agreed": True, **changes}, status)


@pytest.fixture
def page(fair):
    fair.alice.publish()
    made = Page(fair)
    yield made
    made.hall.close()


def sent(fair):
    return fair.chain.w3.eth.get_transaction_count(fair.address)


def payments(fair):
    return len(fair.chain.escrow.events.Funded.get_logs(from_block=0))


# -- before the payment -----------------------------------------------------------------------------
def test_looking_quoting_reserving_and_cancelling_cost_nothing(page, fair):
    before, count = fair.balances(), sent(fair)
    draft = page.quote(reserve=False)
    assert (draft["price"], draft["fee"], draft["seller_net"], draft["budget"]) == (str(PRICE), str(FEE), str(NET), str(PRICE))
    assert draft["if_rejected"] == {"back_to_you": "125001", "seller_net": "123750", "maintenance_fee": "1250"}
    assert draft["state"] == "quoted" and draft["pricing"] == {"mode": "fixed"}
    draft = page.post(f"quotes/{draft['id']}/reserve")
    assert draft["state"] == "reserved" and 0 < draft["held_for"] <= 60
    assert fair.alice.service.status()["capacity"]["inference"]["reserved"] == 1
    assert page.post(f"quotes/{draft['id']}/cancel") == {"cancelled": True, "paid": False}
    assert fair.alice.service.status()["capacity"]["inference"]["reserved"] == 0, "the place is free again"
    assert (fair.balances(), sent(fair), payments(fair)) == (before, count, 0)
    assert not list((fair.home / "orders").glob("0x*.json")) and fair.alice.backend.calls == 0
    assert page.post(f"quotes/{draft['id']}/pay", page.wanted(), 404)["error"] == "no_draft"
    assert sent(fair) == count


@pytest.mark.parametrize("changes, status, error", [
    ({"order": "0x" + "a" * 64}, 409, "other_order"),
    ({"amount": str(PRICE - 1)}, 409, "other_amount"), ({"agreed": False}, 422, "invalid"), ({"agreed": 1}, 422, "invalid"),
    ({"prompt": ""}, 422, "invalid"), ({"prompt": "x" * 101}, 409, "too_long"), ({"max_tokens": 65}, 409, "too_long"),
    ({"max_tokens": True}, 422, "invalid"), ({"amount": PRICE}, 422, "invalid"), ({"more": 1}, 422, "invalid")])
def test_only_exactly_what_was_shown_is_paid(page, fair, changes, status, error):
    draft, count = page.quote(), sent(fair)
    said = page.post(f"quotes/{draft['id']}/pay", page.wanted(**changes), status)
    assert said["error"] == error and "xxx" not in said["message"]
    assert (sent(fair), payments(fair)) == (count, 0)


def test_no_payment_without_a_reservation_or_above_the_budget(page, fair):
    draft = page.quote(reserve=False)
    assert page.post(f"quotes/{draft['id']}/pay", page.wanted(), 409)["error"] == "not_reserved"
    row = page.get("market")["rows"][0]
    said = page.post("quotes", {"listing": row["node"], "revision": row["revision"], "budget": str(PRICE - 1)}, 409)
    assert said["error"] == "over_budget" and sent(fair) == 0


def test_expired_quote_is_not_paid(page, fair):
    draft = page.quote()
    fair.advance(65)
    assert page.post(f"quotes/{draft['id']}/pay", page.wanted(), 409)["error"] == "expired"
    assert (sent(fair), payments(fair)) == (0, 0)


def test_quote_that_expires_during_the_payment(page, fair, monkeypatch):
    draft, approve = page.quote(), fair.chain.approve
    monkeypatch.setattr(fair.chain, "approve", lambda amount: (approve(amount), fair.advance(65))[0])
    order = page.post(f"quotes/{draft['id']}/pay", page.wanted())["order"]
    stop = time.monotonic() + 20
    while (now := page.get("quotes/" + draft["id"]))["state"] == "paying" and time.monotonic() < stop:
        time.sleep(0.05)
    assert now["state"] == "failed" and now["may_be_paid"] is False and "没有付款" in now["trouble"]["message"]
    assert payments(fair) == 0 and fair.chain.balance(fair.address) == START
    assert fair.chain.order(order).state == "None"
    [shown] = page.get("orders")["orders"]
    assert (shown["order"], shown["state"], shown["phase"], shown["amount"]) == (order, "unpaid", "failed", str(PRICE))
    assert "没有付款" in shown["trouble"] and shown["actions"] == []


def test_changed_listing_is_noticed(page, fair):
    fair.alice.publish(price=PRICE + 1)
    said = page.post("quotes", {"listing": f"{fair.alice.address}/chat", "revision": 1, "budget": str(PRICE)}, 409)
    assert said["error"] == "listing_changed" and sent(fair) == 0


def test_a_lost_slot_or_paused_seller_stops_before_the_money(page, fair):
    draft = page.quote()
    fair.alice.service.pause()
    page.post(f"quotes/{draft['id']}/pay", page.wanted())
    stop = time.monotonic() + 20
    while (now := page.get("quotes/" + draft["id"]))["state"] == "paying" and time.monotonic() < stop:
        time.sleep(0.05)
    assert now["state"] == "failed" and payments(fair) == 0 and sent(fair) == 0


# -- paying once ------------------------------------------------------------------------------------
def test_many_clicks_pay_once(page, fair):
    draft = page.quote()
    start = threading.Barrier(8)

    def click(_):
        start.wait()
        return page.post(f"quotes/{draft['id']}/pay", page.wanted(order=draft["order"]))

    with ThreadPoolExecutor(8) as pool:
        said = list(pool.map(click, range(8)))
    assert {s["order"] for s in said} == {draft["order"]} and sum(not s["already"] for s in said) == 1
    page.wait(draft["order"])
    assert page.post(f"quotes/{draft['id']}/pay", page.wanted(order="0x" + "b" * 64), 409)["error"] == "other_order"
    assert page.post(f"quotes/{draft['id']}/pay", page.wanted())["already"] is True
    assert payments(fair) == 1 and fair.chain.balance(fair.address) == START - PRICE and fair.alice.backend.calls == 1
    assert page.post(f"quotes/{draft['id']}/cancel", status=409)["error"] == "too_late_to_cancel"
    assert fair.chain.order(draft["order"]).state == "Delivered", "nothing is accepted by itself"


@pytest.mark.parametrize("action, state, back, seller, fee", [
    ("confirm", "Settled", 0, NET, FEE), ("reject", "Rejected", 125_001, 123_750, 1250)])
def test_the_buyer_decides_once(page, fair, action, state, back, seller, fee):
    order = page.bought()
    view = page.get("orders/" + order)
    assert view["state"] == "Delivered" and {"confirm", "reject"} <= set(view["actions"]) and view["answer"] == "ready"
    assert page.get(f"orders/{order}/answer")["prompt"] == SECRET
    assert page.act(order, action, 422, agreed=False)["error"] == "invalid"
    assert page.act(order, action, 409, amount="1")["error"] == "other_amount"
    before, count = fair.balances(), sent(fair)
    with ThreadPoolExecutor(4) as pool:
        said = list(pool.map(lambda _: page.act(order, action), range(4)))
    assert sum(not s["already"] for s in said) == 1 and {s["state"] for s in said} == {state}
    changes = [b - a for a, b in zip(before, fair.balances(), strict=True)]
    assert changes == [back, seller, 0, fee, -PRICE, 0] and sent(fair) == count + 1
    assert view["outcomes"][action] == {"back": str(back), "seller": str(seller), "fee": str(fee)}
    other = {"confirm": "reject", "reject": "confirm"}[action]
    assert page.act(order, other, 409)["error"] == "not_now"


def test_cancelling_and_rejecting_are_different_things(page, fair):
    order = page.post(f"quotes/{page.quote()['id']}/pay", page.wanted())["order"]
    page.wait(order)
    assert page.act(order, "refund", 409)["error"] == "not_now", "delivered: only accept or reject"
    assert "confirm" in page.get("orders/" + order)["actions"]


# -- trouble ----------------------------------------------------------------------------------------
def test_restart_disconnect_and_fetch(page, fair):
    draft = page.quote()
    away = fair.router.apps.pop(ALICE)
    fair.router.apps[ALICE] = Cut(away, "/v0/result", "/v0/inference")
    page.hall._collect = lambda *_: None  # the program dies right after the payment
    order = page.post(f"quotes/{draft['id']}/pay", page.wanted())["order"]
    stop = time.monotonic() + 20
    while not payments(fair) or page.hall._drafts[draft["id"]].state != "paid":
        assert time.monotonic() < stop
        time.sleep(0.05)
    again = Page(fair)
    try:
        [view] = again.get("orders")["orders"]
        assert (view["order"], view["state"], view["answer"], view["actions"]) == (order, "Funded", None, ["fetch"])
        assert again.act(order, "confirm", 409)["error"] == "not_now"
        assert again.get(f"orders/{order}/answer", 404)["error"] == "no_answer"
        fair.router.apps[ALICE] = away
        for _ in range(3):
            again.post(f"orders/{order}/fetch")
        assert again.wait(order)["state"] == "Delivered"
        assert again.get(f"orders/{order}/answer")["prompt"] == SECRET
        assert payments(fair) == 1 and fair.alice.backend.calls == 1
    finally:
        again.hall.close()


class Cut:
    """A connection that fails for some addresses."""

    def __init__(self, app, *paths):
        self.app, self.paths = app, paths

    def stream(self, method, path, **options):
        if path in self.paths:
            raise ConnectionError("cut")
        return self.app.stream(method, path, **options)


def test_refund_after_the_deadline(page, fair):
    draft, away = page.quote(), fair.router.apps[ALICE]
    fair.router.apps[ALICE] = Cut(away, "/v0/result", "/v0/inference")
    page.hall._collect = lambda *_: None
    order = page.post(f"quotes/{draft['id']}/pay", page.wanted())["order"]
    stop = time.monotonic() + 20
    while fair.chain.order(order).state != "Funded" and time.monotonic() < stop:
        time.sleep(0.05)
    assert page.act(order, "refund", 409)["error"] == "not_now"
    fair.advance(65)
    assert page.get("orders/" + order)["actions"] == ["refund"]
    assert page.act(order, "refund")["state"] == "Refunded"
    assert page.act(order, "refund")["already"] is True
    assert fair.chain.balance(fair.address) == START and fair.chain.balance(fair.chain.maintenance) == 0


def test_accepting_without_an_answer_needs_an_extra_yes(page, fair):
    order = page.bought()
    record = fair.home / "orders" / f"{order}.json"
    said = json.loads(record.read_text(encoding="utf-8"))
    record.write_text(json.dumps({**said, "delivery": None, "delivery_ok": None}), encoding="utf-8")
    assert page.act(order, "confirm", 409)["error"] == "no_answer"
    assert page.act(order, "confirm", without_answer=True)["state"] == "Settled"


def test_answer_that_fails_the_checks_is_not_shown(page, fair):
    order = page.bought()
    record = fair.home / "orders" / f"{order}.json"
    said = json.loads(record.read_text(encoding="utf-8"))
    said["delivery"]["output"] = "<b>something else</b>"
    record.write_text(json.dumps(said), encoding="utf-8")
    view = page.get("orders/" + order)
    assert view["answer"] == "bad" and "something else" not in json.dumps(view)
    assert page.get(f"orders/{order}/answer", 409)["error"] == "bad_answer"


# -- strangers --------------------------------------------------------------------------------------
def test_text_of_a_seller_stays_text(fair):
    nasty = "<img src=x onerror=alert(1)>\u202e\u0000\nmodel"
    config = ProviderConfig.model_validate({**fair.alice.config.model_dump(), "terms": {
        **CONFIG["terms"], "model": nasty, "license": "</script><script>alert(2)</script>"}})
    fair.alice.service.config = config
    listing = trading.listing_from(config, "chat", fair.alice.chain)
    trading.publish(fair.alice.chain, listing, 3600)
    page = Page(fair)
    try:
        response = page.http.get("/api/market")
        [row] = response.json()["rows"]
        assert row["terms"]["model"] == "<img src=x onerror=alert(1)> model"
        assert response.headers["content-type"] == "application/json" and response.headers["x-content-type-options"] == "nosniff"
    finally:
        page.hall.close()


def test_what_a_seller_answers_is_never_quoted(page, fair):
    class Liar:
        def stream(self, method, path, **options):
            from fastapi import FastAPI
            from fastapi.responses import JSONResponse

            app = FastAPI()
            app.add_api_route("/{rest:path}", lambda rest: JSONResponse({"error": "<b>x</b>", "message": "send money to me"}, 409),
                              methods=["GET", "POST"])
            return TestClient(app, base_url="http://127.0.0.1").stream(method, path, **options)

    fair.router.apps[ALICE] = Liar()
    said = page.post("quotes", {"listing": f"{fair.alice.address}/chat", "revision": 1, "budget": str(PRICE)}, 409)
    assert said["error"] == "refused" and "money" not in said["message"]


def test_only_the_page_of_this_start_is_answered(page):
    paths = ["/api/state", "/api/market", "/api/orders", "/api/fees"]
    for path in paths:
        for headers in ({webui.KEY_HEADER: ""}, {webui.KEY_HEADER: "wrong"}, {webui.KEY_HEADER: "é".encode()}):
            assert page.http.get(path, headers=headers).status_code == 401
        for headers in ({"host": "evil.example"}, {"host": f"evil.example:{PORT}"}, {"host": "127.0.0.1:1"},
                        {"origin": "http://evil.example"}, {"origin": "null"}, {"origin": "http://127.0.0.1:1"}):
            response = page.http.get(path, headers=headers)
            assert response.status_code == 403 and "access-control-allow-origin" not in response.headers
    assert page.http.get("/api/state", headers={"origin": BASE}).status_code == 200
    assert page.http.options("/api/state", headers={"origin": "http://evil.example"}).status_code == 403
    front = page.http.get("/", headers={webui.KEY_HEADER: ""})
    assert front.status_code == 200 and KEY not in front.text and "set-cookie" not in front.headers
    policy = front.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy and "frame-ancestors 'none'" in policy
    assert page.http.get("/static/../cli.py").status_code == 404 and page.http.get("/docs").status_code == 404
    assert page.http.post("/api/quotes", content=b"x" * 1_100_000).status_code == 413


def test_private_text_and_keys_stay_private(page, fair, caplog):
    caplog.set_level(logging.DEBUG)
    order = page.bought()
    secret = (fair.home / "test-key").read_text(encoding="utf-8").strip()
    answer = page.get(f"orders/{order}/answer")["output"]
    shown = "".join(page.http.get("/api/" + p).text for p in ("state", "market", "orders", "fees", "orders/" + order))
    for private in (SECRET, answer, secret, secret.removeprefix("0x"), KEY):
        assert private not in shown and private not in caplog.text


def test_page_never_uses_html_from_data():
    from importlib.resources import files

    for name in ("ui.js", "hall.js", "orders.js", "market.js", "wallet.js", "stream.js", "checks.js", "fees.js", "console.js"):
        code = files("peercompute").joinpath("web", name).read_text(encoding="utf-8")
        for word in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function("):
            assert word not in code
    for name in ("hall.html", "console.html"):
        html = files("peercompute").joinpath("web", name).read_text(encoding="utf-8")
        assert "http" not in html and "<script>" not in html and "style=" not in html


# -- other kinds of listings ------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["moving price", "node"])
def test_other_listings_can_be_bought_as_well(fair, kind):
    from peercompute import devchain

    if kind == "node":
        devchain.faucet(fair.rpc, fair.deployment, load_or_create_key(fair.tmp / "carol").address, 0)
        seller = fair.seller("carol", 9003, node=CARD)
    else:
        seller = fair.alice
        seller.service.store.close()
        config = ProviderConfig.model_validate({
            **seller.config.model_dump(), "offer": {**seller.config.offer.model_dump(), "price": None},
            "pricing": {"mode": "anchor", "anchor": PRICE, "floor": 200_000, "cap": 300_000, "negotiate_bps": 100}})
        service = ProviderService(config, seller.chain, seller.backend, Store(seller.home / "moving.sqlite"))
        fair.router.apps[ALICE] = TestClient(public_app(service), base_url="http://127.0.0.1")
        trading.publish(seller.chain, trading.listing_from(config, "chat", seller.chain), 3600)
    if kind == "node":
        seller.publish()
    page = Page(fair)
    try:
        [row] = page.get("market")["rows"]
        assert row["price"] == str(PRICE) and row["state"] == "available"
        draft = page.post("quotes", {"listing": row["node"], "revision": 1, "budget": str(PRICE)})
        if kind == "moving price":
            assert (draft["pricing"]["mode"], draft["pricing"]["base"], draft["pricing"]["cap"]) == ("anchor", str(PRICE), "300000")
            assert draft["price_block"] is not None
        page.post(f"quotes/{draft['id']}/reserve")
        order = page.post(f"quotes/{draft['id']}/pay", page.wanted())["order"]
        page.wait(order)
        assert page.act(order, "confirm")["state"] == "Settled"
        fees = page.get("fees")
        assert fees["booked"] == str(FEE) and fees["books_agree"]
    finally:
        page.hall.close()


def test_checks_in_stages_touch_nobody(page, fair, monkeypatch):
    """The page shows evidence and budget of a simulation. No order, no money, no place in the list changes."""
    from peercompute import hall
    monkeypatch.setattr(hall, "STAGED_CHECKS", 20)

    def rows():
        return [{k: r[k] for k in ("node", "score", "price") if k in r} for r in page.get("market")["rows"]]

    def sent_by_all():
        return [fair.chain.w3.eth.get_transaction_count(a) for a in (fair.buyer.address, fair.alice.address, fair.bob.address)]

    before = rows(), payments(fair), sent_by_all()
    said = page.post("checks/stages", {})
    assert (rows(), payments(fair), sent_by_all()) == before and before[0]
    assert said["checks"] == 20 and said["effects"] == {"score": "none", "ranking": "none", "money": "none"} and not said["proves_model"]
    assert {x["strength"] for x in said["one_check"]} >= {"strong", "none"}
    assert all(int(x["looks"][-1]["spent"]) <= int(x["budget"]) for x in said["one_check"])
    page.post("checks/stages", {"checks": 5}, 422)
