"""The local address for programs, and the pages: one key is one order, and no limit is ever passed."""

import json
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from conftest import START
from metered_world import METERED, Served, make_world
from test_streaming import COST, TEXT, state, until

from peercompute import devchain, webui
from peercompute import market as trading
from peercompute.api import Requests, affordable, api_app
from peercompute.chain import Chain
from peercompute.fees import FeeIndex
from peercompute.hall import Hall, hall_app
from peercompute.local import load_or_create_key
from peercompute.metered import Tariff

KEY, MOST = "the key", 1_000_000


class Desk:
    """A buyer's program that listens for others."""

    def __init__(self, w, budget=MOST, most=MOST):
        self.w, self.budget, self.most = w, budget, most
        account = load_or_create_key(w.tmp / "buyer")
        self.chain = Chain(w.rpc, w.deployment, account).market()
        if not self.chain.balance(account.address):
            devchain.faucet(w.rpc, w.deployment, account.address, START)
        self.open()

    def open(self):
        self.requests = Requests(self.chain, self.w.tmp / "buyer", budget=self.budget, client=httpx.Client(trust_env=False))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.served = Served(api_app(self.requests, KEY, port, self.most), port)
        self.http = httpx.Client(base_url=self.served.url, headers={"authorization": f"Bearer {KEY}"}, timeout=30, trust_env=False)

    def close(self):
        self.served.stop()
        self.requests.close()

    def body(self, text="hello", **more):
        ours = {"max_output_chars": 100, "earlier_rule": True, **more.pop("peercompute", {})}
        return {"model": "auto", "messages": [{"role": "user", "content": text}], "peercompute": {k: v for k, v in ours.items() if v is not None}, **more}

    def ask(self, key="k1", text="hello", **more):
        return self.http.post("/v1/chat/completions", json=self.body(text, **more), headers={"idempotency-key": key})

    def stream(self, key="k1", stop_after=None, **more):
        heard, last = "", None
        with self.http.stream("POST", "/v1/chat/completions", json=self.body(stream=True, **more), headers={"idempotency-key": key}) as said:
            assert said.status_code == 200, said.read()
            for line in said.iter_lines():
                if line == "data: [DONE]":
                    return heard, last
                if line.startswith("data: "):
                    last = json.loads(line[6:])
                    if "error" in last:
                        return heard, last
                    heard += last["choices"][0]["delta"].get("content") or ""
                    if stop_after is not None and len(heard) >= stop_after:
                        return heard, None
        return heard, last

    def spent(self):
        return START - self.chain.balance(self.chain.account.address)

    def funded(self):
        direct = self.chain.escrow.events.Funded.get_logs(from_block=0)
        by_use = (b.chain.escrow.events.Funded.get_logs(from_block=0) for b in self.requests.buyers.values())
        return len(direct) + sum(map(len, by_use))


def earlier(info):
    """What a seller of an earlier version says."""
    info["capabilities"].pop("staged", None)
    return {k: v for k, v in info.items() if k != "staged"}


def publish(w, name="chat"):
    chain = w.service.chain
    trading.publish(chain, trading.listing_from(w.config, name, chain).model_copy(update={"url": w.url}), 86400)


@pytest.fixture(params=["staged", "metered"])
def world(rpc, tmp_path, request):
    """With a seller whose newest rule for paying by use is this one."""
    made, staged = [], request.param == "staged"

    def new(**more):
        w = make_world(rpc, tmp_path, devchain.deploy(rpc), **{"staged": staged, "metered": {**METERED, "confirm_wait": 2}, **more})
        if not staged:
            w.service.info = (lambda info=w.service.info: earlier(info()))
        w.rule = request.param
        publish(w)
        made.append(w)
        return w

    yield new
    for w in made:
        w.close()


@pytest.fixture
def desk(world):
    made = []

    def new(w=None, **more):
        made.append(Desk(w or world(), **more))
        return made[-1]

    yield new
    for d in made:
        d.close()


# -- answers ----------------------------------------------------------------------------------------
def test_answer_in_one_piece_and_in_many(desk):
    d = desk()
    said = d.ask().json()
    ours = said["peercompute"]
    assert said["object"] == "chat.completion" and said["choices"] == [{"index": 0, "message": {"role": "assistant", "content": TEXT}, "finish_reason": "stop"}]
    assert (ours["billing"], ours["state"], ours["cost"], ours["cap"]) == ("metered", "Delivered", str(COST), "40500")
    assert "usage" not in said, "no tokens were counted, so none are made up"
    assert ours["first_ms"] >= 0 and ours["counted"] == ours["reported"] and not ours["count_differs"]
    heard, last = d.stream("k2")
    assert heard == TEXT and last["object"] == "chat.completion.chunk" and last["choices"][0]["finish_reason"] == "stop"
    assert last["peercompute"]["cost"] == str(COST) and d.funded() == 2
    assert d.http.get("/v1/models").json()["data"][0]["id"] == "auto"


def test_words_arrive_while_the_seller_writes(desk):
    d = desk()
    d.w.backend.gate_at = 1
    assert d.stream(stop_after=3) == ("你好，", None), "the caller went away in the middle"
    d.w.backend.go.set()
    heard, last = d.stream()
    assert heard == TEXT and last["peercompute"]["state"] == "Delivered"
    assert d.funded() == d.w.backend.calls == 1


def test_length_limit_is_named(desk):
    d = desk()
    assert d.ask(peercompute={"max_output_chars": 4}).json()["choices"][0]["finish_reason"] == "length"


# -- one key is one order ---------------------------------------------------------------------------
def test_the_same_key_at_the_same_time_and_again(desk):
    d = desk()
    with ThreadPoolExecutor(4) as pool:
        said = list(pool.map(lambda _: d.ask().json(), range(4)))
    assert len({s["peercompute"]["order"] for s in said}) == 1 and {s["choices"][0]["message"]["content"] for s in said} == {TEXT}
    assert d.funded() == d.w.backend.calls == 1
    other = d.ask(text="something else")
    assert (other.status_code, other.json()["error"]["code"]) == (422, "other_body")


def test_the_same_key_after_a_restart(desk):
    d = desk()
    d.w.backend.gate_at = 1
    assert d.stream(stop_after=3)[0] == "你好，"
    d.close()
    d.w.backend.go.set()
    d.open()
    assert d.ask().json()["choices"][0]["message"]["content"] == TEXT
    assert d.funded() == d.w.backend.calls == 1


def test_answer_that_was_cut_does_not_look_complete(rpc, tmp_path, monkeypatch):
    """The confirmations never arrive, so the seller stops after its patience. Whoever reads only the usual fields must
    see that something is missing, streamed or not."""
    from test_staged import PIECES, SIZE, STEP, Writer
    from test_staged import TEXT as WHOLE

    from peercompute.metered import StagedBuyer

    w = make_world(rpc, tmp_path, devchain.deploy(rpc), backend=Writer(*PIECES), staged=True, metered={**STEP, "confirm_wait": 1})
    publish(w)
    d = Desk(w)
    try:
        assert d.ask("whole").json()["choices"][0] == {"index": 0, "message": {"role": "assistant", "content": WHOLE}, "finish_reason": "stop"}
        monkeypatch.setattr(StagedBuyer, "_confirm", lambda *_, **__: None)
        said = d.ask("cut").json()
        assert said["choices"][0]["message"]["content"] == WHOLE[:SIZE] and said["peercompute"]["finish"] == "unconfirmed"
        assert said["choices"][0]["finish_reason"] == "length"
        text, last = d.stream("cut, too")
        assert (text, last["choices"][0]["finish_reason"]) == (WHOLE[:SIZE], "length")
    finally:
        d.close()
        w.close()


def test_payment_with_an_unknown_end_is_never_repeated(desk, monkeypatch):
    from peercompute.metered import MeteredBuyer

    d = desk()
    buy = MeteredBuyer.buy

    def dies(self, *args, **more):
        monkeypatch.setattr(self.chain, "fund_offer", lambda offer: (_ for _ in ()).throw(SystemExit()))
        return buy(self, *args, **more)

    monkeypatch.setattr(MeteredBuyer, "buy", dies)
    assert d.ask().status_code >= 500
    monkeypatch.undo()
    d.close()
    d.open()
    assert d.ask().json()["error"]["code"] == "maybe_paid" and d.requests.used()["held"] == "40500"
    d.w.advance(65)
    d.w.service.sweep()
    assert d.ask().json()["choices"][0]["message"]["content"] == TEXT and d.funded() == 1


def test_only_one_program_orders_from_a_folder(desk):
    d = desk()
    d.ask()
    second = Requests(d.chain, d.w.tmp / "buyer")
    from peercompute.api import Wish

    [order] = [row["order"] for row in second.streams()["orders"]]
    for ask, word in ((lambda: second.begin("k9", Wish("x", max_spend=5)), "没有付款"), (lambda: second.resume(order), "订单没有变化")):
        with pytest.raises(webui.Problem, match="先关闭它") as said:  # it keeps the folder until it ends: waiting does not help
            ask()
        assert (said.value.code, said.value.status) == ("folder_taken", 409) and word in said.value.message
    assert second.streams()["orders"][0]["state"] == "Delivered", "looking is always possible"
    second.close()


# -- limits -----------------------------------------------------------------------------------------
def test_budget_holds_for_everything_that_is_open(desk):
    d = desk(budget=100_000)
    ok = d.ask("a", peercompute={"max_spend": 60_000, "max_output_chars": 140})  # 56,500 at most
    assert ok.status_code == 200 and d.http.get("/v1/usage").json() == {
        "budget": "100000", "spent": "0", "held": str(COST), "left": str(100_000 - COST), "max_per_request": str(MOST)}
    d.w.backend.gate_at, d.w.backend.go = 0, threading.Event()
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(d.ask, "b", peercompute={"max_spend": 60_000, "max_output_chars": 140})
        until(lambda: d.w.backend.calls == 2)
        refused = d.ask("c", peercompute={"max_spend": 60_000, "max_output_chars": 140})
        assert (refused.status_code, refused.json()["error"]["code"]) == (402, "budget")
        d.w.backend.go.set()
        assert first.result(20).status_code == 200
    order = ok.json()["peercompute"]["order"]
    assert d.http.post(f"/v1/orders/{order}/confirm").json()["state"] == "Settled"
    assert d.requests.used()["spent"] == str(COST)


def test_unnamed_limit_is_never_more_than_what_is_left(desk):
    d = desk(budget=41_000)
    assert d.ask("a").status_code == 200  # 3300 of it
    said = d.ask("b", peercompute={"max_output_chars": None})
    assert int(said.json()["peercompute"]["cap"]) <= 41_000 - COST
    assert d.ask("c", peercompute={"max_spend": 41_000 - COST}).json()["error"]["code"] == "budget"


def test_refund_gives_the_budget_back(desk):
    d = desk()
    d.w.backend.fail_at = 1
    heard, last = d.stream()
    assert heard == "你好，" and last["error"]["code"] == "inference_failed"
    assert d.requests.used()["held"] == d.requests.used()["spent"] == "0" and d.spent() == 0


def test_caller_may_insist_on_confirmed_steps(desk):
    """Then a seller with the earlier rule gets no order, and a fixed price is not taken instead."""
    d = desk()
    said = d.ask(peercompute={"steps_only": True})
    if d.w.rule == "staged":
        assert said.status_code == 200 and said.json()["peercompute"]["rule"] == "staged" and d.funded() == 1
    else:
        assert (said.status_code, said.json()["error"]["code"]) == (409, "other_rule") and d.funded() == d.spent() == 0


def test_a_weaker_rule_is_never_taken_without_a_word(desk):
    """Neither the earlier rule nor a fixed price: nothing is paid until the caller accepts it by name."""
    d = desk()
    said = d.ask(peercompute={"earlier_rule": None})
    if d.w.rule == "staged":
        assert said.status_code == 200 and said.json()["peercompute"]["rule"] == "staged"
        return
    assert (said.status_code, said.json()["error"]["code"]) == (409, "other_rule") and d.funded() == d.spent() == 0
    assert "earlier_rule" in said.json()["error"]["message"]
    again = d.ask()  # the same request with that one word more
    assert again.status_code == 200 and again.json()["peercompute"]["rule"] == "metered" and d.funded() == 1


@pytest.mark.parametrize("more, status, code", [
    ({"peercompute": {"max_spend": 40_499}}, 402, "over_budget"),
    ({"peercompute": {"max_spend": MOST + 1}}, 402, "over_budget"),
    ({"peercompute": {"max_output_chars": 1001}}, 400, "too_long"),
    ({"text": "x" * 101}, 400, "too_long"),
    ({"max_tokens": 5}, 400, "unit"),
    ({"peercompute": {"listing": "nobody/chat"}}, 503, "no_offer"),
    ({"model": "another"}, 503, "no_offer"),
    ({"tools": []}, 400, "invalid"), ({"top_p": 0.5}, 400, "invalid"), ({"n": 2}, 400, "invalid")])
def test_refused_before_anything_is_paid(desk, more, status, code):
    d = desk()
    model = more.get("model")  # the parameters are shared by both rules: leave them as they are
    body = d.body(**{k: v for k, v in more.items() if k != "model"}) | ({"model": model} if model else {})
    said = d.http.post("/v1/chat/completions", json=body, headers={"idempotency-key": "k"})
    assert (said.status_code, said.json()["error"]["code"]) == (status, code), said.text
    assert d.funded() == d.spent() == 0 and d.requests.used()["held"] == "0"


def test_longest_answer_that_can_be_paid():
    tariff = Tariff("0x", 100_000, 400_000, 100, 1000, 60, 60)
    for spend in (0, 499, 500, 899, 900, 901, 3300, 40_500, 10**9):
        most = affordable(tariff, 5, spend)
        assert most == 1000 or tariff.cost(5, most + 1) > spend
        assert most == 0 or tariff.cost(5, most) <= spend


def test_without_a_length_the_limit_decides(desk):
    d = desk()
    said = d.ask(peercompute={"max_output_chars": None, "max_spend": 1701}).json()
    assert (said["choices"][0]["message"]["content"], said["peercompute"]["cost"]) == (TEXT[:3], "1700")


# -- who may ask ------------------------------------------------------------------------------------
def test_key_host_and_idempotency_key_are_required(desk):
    d = desk()
    ask = {"json": d.body(), "headers": {"idempotency-key": "k"}}
    assert d.http.post("/v1/chat/completions", json=d.body()).json()["error"]["code"] == "no_idempotency_key"
    for wrong in ({"authorization": "Bearer no"}, {"authorization": ""}, {"host": "evil.example"}):
        said = d.http.post("/v1/chat/completions", json=ask["json"], headers=ask["headers"] | wrong)
        assert said.status_code in (401, 403) and d.http.get("/v1/orders", headers=wrong).status_code in (401, 403)
    assert d.funded() == 0


# -- a fixed price ----------------------------------------------------------------------------------
def test_seller_with_only_a_fixed_price(desk, world):
    d = desk(world(metered=None))
    assert d.ask("a").json()["error"]["code"] == "fixed_only", "characters are no way to accept a price for tokens"
    assert d.ask("a", peercompute={"billing": "fixed"}).json()["error"]["code"] == "unit" and d.funded() == 0
    said = d.ask("b", peercompute={"max_output_chars": None}, max_tokens=8).json()
    ours = said["peercompute"]
    assert ours == {"order": ours["order"], "billing": "fixed", "usage_counted_by": "seller",
                    "fixed_because": "the seller does not sell by use"} and said["usage"]["total_tokens"] > 0
    again = d.ask("b", peercompute={"max_output_chars": None}, max_tokens=8).json()
    assert again["peercompute"]["order"] == ours["order"] and d.funded() == 1 and d.spent() == 250_001
    d.close()
    d.open()
    assert d.ask("b", peercompute={"max_output_chars": None}, max_tokens=8).json()["choices"] == said["choices"]
    assert d.requests.used()["held"] == "250001" and d.funded() == 1
    d.chain.close("confirm", ours["order"])
    assert d.requests.used()["spent"] == "250001"
    assert d.ask("c", peercompute={"billing": "metered"}).json()["error"]["code"] == "not_metered"


def test_fixed_price_may_be_chosen(desk):
    d = desk()
    said = d.ask(peercompute={"billing": "fixed", "max_output_chars": None}).json()
    assert said["peercompute"]["billing"] == "fixed" and d.w.backend.calls == 0, "this backend only counts streams"


# -- the books --------------------------------------------------------------------------------------
def test_fees_of_orders_paid_by_use_agree_with_the_balance(desk, monkeypatch):
    d, orders = desk(), []
    for n, action in enumerate(("confirm", "reject", "dispute", None)):
        if action == "dispute":
            # Only in the seller's report. More than 20 would be more than a step, which the staged contract refuses.
            monkeypatch.setattr("peercompute.streaming.units", lambda text: 27 if text == TEXT and sys._getframe(1).f_code.co_name == "_write"
                                else len(text))
        orders.append(d.ask(str(n)).json()["peercompute"]["order"])
        monkeypatch.undo()
        if action:
            assert d.requests.act(orders[-1], action)["state"] in ("Settled", "Rejected")
            assert d.requests.act(orders[-1], action)["already"]
    rejected = COST if d.w.rule == "staged" else COST // 2  # all of it was confirmed before
    fees = [COST // 100, rejected // 100, (COST + (11_300 - COST) // 2) // 100]
    view = FeeIndex(d.chain).view()
    assert view["books_agree"] and view["booked"] == str(sum(fees)) == view["balance"], view
    assert view["locked"] == "40500" and {r["way"] for r in view["rows"]} == {d.w.rule}


# -- the page of the buyer --------------------------------------------------------------------------
class Page:
    def __init__(self, w):
        account = load_or_create_key(w.tmp / "buyer")
        devchain.faucet(w.rpc, w.deployment, account.address, START)
        self.hall = Hall(Chain(w.rpc, w.deployment, account).market(), w.tmp / "buyer", client=httpx.Client(trust_env=False))
        from fastapi.testclient import TestClient

        base = "http://127.0.0.1:8811"
        self.http = TestClient(webui.protect(hall_app(self.hall), 8811, KEY)[0], base_url=base, headers={webui.KEY_HEADER: KEY})

    def said(self, method, path, body=None, status=200):
        response = self.http.request(method, "/api/" + path, json=body)
        assert response.status_code == status, response.text
        return response.json()


def test_page_of_the_buyer(world):
    w = world()
    w.backend.gate_at = 2
    page = Page(w)
    try:
        [row] = page.said("POST", "pick", {})["rows"]
        assert row["metered"] == {"input_price": "100000", "output_price": "400000", "max_input": 100, "max_output": 1000,
                                  "delivery_window": 60, "review_window": 60,
                                  **({"step": 200, "patience": 2} if w.rule == "staged" else {})}
        wanted = {"key": "0123456789abcdef", "listing": row["node"], "prompt": "hello", "max_chars": 100, "max_spend": "40500",
                  "step": row["metered"].get("step", 0), "agreed": True}
        page.said("POST", "streams", {**wanted, "agreed": False}, 422)
        page.said("POST", "streams", {k: v for k, v in wanted.items() if k != "step"}, 422)
        page.said("POST", "streams", {**wanted, "key": "f123456789abcdef", "step": 7})  # not what was shown
        refused = until(lambda: (p := page.said("GET", "streams/request/f123456789abcdef"))["over"] and p)
        assert "分段确认规则" in json.dumps(refused, ensure_ascii=False) and page.said("GET", "streams")["orders"] == []
        page.said("POST", "streams", wanted)
        page.said("POST", "streams", wanted)
        now = until(lambda: (p := page.said("GET", "streams/request/0123456789abcdef"))["text"] == TEXT[:5] and p)
        assert now["view"]["state"] == "Funded" and int(now["view"]["cost"]) < COST and not now["over"]
        assert now["view"]["count_differs"] is None and "stop" in now["view"]["actions"]
        w.backend.go.set()
        order = until(lambda: (p := page.said("GET", "streams/request/0123456789abcdef"))["over"] and p)["order"]
        [shown] = page.said("GET", "streams")["orders"]
        assert shown["order"] == order and shown["actions"] == ["confirm", "reject"] and shown["cost"] == str(COST)
        assert TEXT not in json.dumps(shown, ensure_ascii=False) and page.said("GET", f"streams/{order}/text")["text"] == TEXT
        page.said("POST", f"streams/{order}/confirm", {"agreed": True, "cost": "1"}, 409)
        assert page.said("POST", f"streams/{order}/confirm", {"agreed": True, "cost": str(COST)})["state"] == "Settled"
        assert page.said("POST", f"streams/{order}/confirm", {"agreed": True})["already"]
        assert page.said("POST", f"streams/{order}/reject", {"agreed": True}, 409)["error"] == "not_now"
    finally:
        page.hall.close()


def test_page_reads_on_after_a_restart(world):
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer._start(stream)
    until(lambda: state(w, stream.order_id) == "done" and not w.streams.live)
    until(lambda: buyer.chain.order(stream.order_id).state == "Delivered")
    page = Page(w)
    try:
        [shown] = page.said("GET", "streams")["orders"]
        assert shown["actions"] == ["fetch", "confirm", "reject"] and shown["count_differs"] is None
        page.said("POST", f"streams/{stream.order_id}/fetch", {"agreed": True})
        until(lambda: page.said("GET", "streams")["orders"][0]["answer"] == "ready")
        assert page.said("GET", "streams")["orders"][0]["actions"] == ["confirm", "reject"] and w.backend.calls == 1
    finally:
        page.hall.close()


def test_without_the_contract_only_a_fixed_price(world):
    from dataclasses import replace

    w = world(metered=None)
    chain = Chain(w.rpc, replace(w.deployment, metered=None, metered_market=None, staged=None, staged_market=None, staged_disputes=None), load_or_create_key(w.tmp / "buyer")).market()
    requests = Requests(chain, w.tmp / "buyer")
    assert requests.streams() == {"offered": False, "orders": [], "total": 0, "used": None, "gas": None, "allowances": []}
    assert FeeIndex(chain).view()["books_agree"]
    requests.close()


def test_nothing_private_in_logs(desk, caplog):
    import logging

    caplog.set_level(logging.DEBUG, "peercompute")
    d = desk()
    d.ask(text="my secret question")
    d.w.backend.fail_at = 0
    d.ask("k2", text="my secret question")
    assert "secret" not in caplog.text and TEXT not in caplog.text


def test_scripts_of_a_page_do_not_get_in_each_others_way(tmp_path):
    """They share one scope, where declaring a name twice stops the whole page."""
    import re
    import shutil
    import subprocess
    from importlib.resources import files

    folder = files("peercompute") / "web"
    for page in ("hall.html", "console.html"):
        names = re.findall(r'src="/static/(\w+\.js)"', (folder / page).read_text(encoding="utf-8"))
        assert len(names) >= 2
        whole = tmp_path / "whole.js"
        whole.write_text("\n".join((folder / n).read_text(encoding="utf-8") for n in names), encoding="utf-8")
        done = subprocess.run([shutil.which("node"), "--check", whole], capture_output=True, encoding="utf-8")
        assert done.returncode == 0, done.stderr[:300]
