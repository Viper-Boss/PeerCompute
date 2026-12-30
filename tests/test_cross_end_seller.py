"""An action took effect, but its answer was lost: it happens once, and the pages say what is not known instead of guessing.

A real line that breaks lies between a program and the test chain. What was sent before arrives, as it may in real life.
"""

import json
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import web3.providers.rpc.rpc
from conftest import PRICE
from metered_world import Writer
from test_api import Page as StreamPage
from test_api import world as by_use  # noqa: F401
from test_console import ALICE, Desk
from test_hall import Page
from test_market import FEE, NET, fair  # noqa: F401
from test_settlement import issuer
from test_streaming import until

from peercompute import market as trading
from peercompute.chain import UNREACHABLE, Chain, ChainError
from peercompute.config import ProviderConfig
from peercompute.hall import Hall
from peercompute.local import load_or_create_key
from peercompute.provider import ProviderService
from peercompute.store import Store

UNKNOWN = "待核实"


class Line:
    """Between one program and the test chain. `lose`: "once", the answer to the next transaction gets lost; "cut", the
    line stays dead from then on, until `mend`."""

    def __init__(self, rpc):
        line = self
        self.lose, self.dead, self.passed = None, False, 0

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                said = self.rfile.read(int(self.headers["content-length"]))
                if line.dead:
                    return  # the connection ends without an answer
                sends = json.loads(said).get("method") == "eth_sendRawTransaction"
                near = HTTPConnection(rpc.removeprefix("http://"), timeout=30)
                near.request("POST", "/", said, {"content-type": "application/json"})
                answer = near.getresponse().read()
                near.close()
                if sends:
                    line.passed += 1
                    lost, line.lose = line.lose, None
                    line.dead = lost == "cut"
                    if lost:
                        return
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def mend(self):
        self.dead, self.lose = False, None

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def line(rpc, monkeypatch):
    monkeypatch.setattr(web3.providers.rpc.rpc, "time", SimpleNamespace(sleep=lambda _: None))  # it tries again five times
    made = Line(rpc)
    yield made
    made.close()


@contextmanager
def no_blocks(chain):
    """What is sent meanwhile stays under way. Afterwards every transaction gets a block at once."""
    ask = chain.w3.provider.make_request
    ask("evm_setIntervalMining", [0])
    ask("evm_setAutomine", [False])
    try:
        yield
    finally:
        ask("evm_setAutomine", [True])
        ask("evm_mine", [])


def count(chain, who, block="latest"):
    """Every transaction of this account, also those that failed."""
    return chain.w3.eth.get_transaction_count(who, block)


def ends(chain, order):
    """How often this order was closed and paid a fee."""
    events = chain.escrow.events
    return tuple(len(e.get_logs(argument_filters={"orderId": order}, from_block=0)) for e in (events.Closed, events.FeePaid))


def at_once(*presses):
    start = threading.Barrier(len(presses))

    def press(work):
        start.wait()
        return work()

    with ThreadPoolExecutor(len(presses)) as pool:
        return list(pool.map(press, presses))


# -- the seller's page ------------------------------------------------------------------------------
class Shop(Desk):
    """The seller's program behind the line, and what two windows of its page do."""

    def __init__(self, fair, line):  # noqa: F811
        self.line, self.who = line, fair.alice.address
        fair.alice.chain = self._chain(fair)
        super().__init__(fair, "provider.simulated.toml")

    def _chain(self, fair):  # noqa: F811
        return Chain(self.line.url, fair.deployment, load_or_create_key(fair.alice.home)).market()

    def new_program(self):
        self.fair.alice.chain = self._chain(self.fair)
        self.restart()

    def press(self, path, body):
        said = self.http.post("/api/" + path, json=body)
        return said.status_code, said.json()

    def listing(self):
        found = [x for x in self.state()["owner"]["listings"] if x["name"] == "chat"]
        return found[0] if found else {"state": None, "revision": 0}

    def sold(self, end=None):
        self.post("publish", {"name": "chat"})
        entry, buyer = self.entry(), self.fair.buyer
        purchase = buyer.fund(entry.listing.url, buyer.request_offer(entry.listing.url, PRICE, entry.seller), "hello", 32)
        assert buyer.collect(purchase, wait=20).ok
        if end:
            buyer.close(end, purchase.order_id)
        return purchase.order_id

    def prepare(self, what):
        """Gets everything ready for one action. Returns what the page sends, and how one sees on the page that it happened."""
        owner = lambda: self.state()["owner"]  # noqa: E731
        if what == "price":
            self.post("publish", {"name": "chat"})
            new = str(int(owner()["price"]) - 1)
            return ("price", {"version": owner()["version"], "price": new}), lambda: owner()["price"] == new and self.listing()["up_to_date"]
        if what in ("publish", "renew"):
            if (self.listing()["state"] is None) != (what == "publish"):
                self.post(*(("withdraw", {"name": "chat"}) if what == "publish" else ("publish", {"name": "chat"})))
            seen = self.listing()["revision"]
            made = seen or count(self.fair.chain, self.who) and trading.read_board(self.fair.chain)[0][0].revision
            return ("publish", {"name": "chat", "revision": seen}), lambda: self.listing()["revision"] == made + 1
        if what == "withdraw":
            self.post("publish", {"name": "chat"})
            return ("withdraw", {"name": "chat"}), lambda: self.listing()["state"] is None
        if what == "collect":
            chain, order = self.fair.chain, self.sold()
            issuer(chain, "pause")
            self.fair.buyer.close("confirm", order)
            issuer(chain, "unpause")
            kept, had = int(owner()["income"]["earned"]["kept"]), chain.balance(self.who)
            assert kept > 0
            return ("collect", {}), lambda: owner()["income"]["earned"]["kept"] == "0" and chain.balance(self.who) == had + kept
        assert what == "appeal"
        order = self.sold("reject")
        return ("appeal", {"order": order, "entry": "appeal", "text": "a private reason", "agreed": True}), lambda: [
            e["entry"] for o in self.http.get("/api/cases").json()["orders"] for e in o["entries"] if o["order"] == order] == ["appeal"]


@pytest.fixture
def shop(fair, line):  # noqa: F811
    return Shop(fair, line)


ACTIONS = {"publish": "listing_moved", "renew": "listing_moved", "price": "settings_changed", "withdraw": "not_listed", "collect": None, "appeal": None}


def test_two_windows_press_at_the_same_moment(shop):
    """The second one is told so, or finds that it is done."""
    for what, second in ACTIONS.items():
        (path, body), done = shop.prepare(what)
        before = count(shop.fair.chain, shop.who)
        said = sorted(at_once(*[lambda: shop.press(path, body)] * 2), key=lambda s: s[0])  # noqa: B023 - runs at once
        assert count(shop.fair.chain, shop.who) == before + 1 and done(), (what, said)
        assert [s[0] for s in said] == [200, 409 if second else 200], (what, said)
        if second:
            assert said[1][1]["error"] == second
        else:
            assert sum(bool(s["collected"]) if what == "collect" else not s["already"] for _, s in said) == 1
        shop.press(path, body)  # and once more, from a window that was not looked at since
        assert count(shop.fair.chain, shop.who) == before + 1, what


def test_the_line_breaks_right_after_it_was_sent(shop):
    for what in ACTIONS:
        (path, body), done = shop.prepare(what)
        before = count(shop.fair.chain, shop.who)
        shop.line.lose = "cut"
        status, said = shop.press(path, body)
        if what == "price":  # the file is changed for certain, the listing perhaps
            assert status == 200 and said["listings"] == [{"name": "chat", "updated": None}]
        else:
            assert status == 503 and said.get("unsure") and UNKNOWN in said["message"], (what, said)
        shop.line.mend()
        shop.new_program()
        assert done(), (what, "found on the chain, by a program that remembers nothing of it")
        shop.press(path, body)
        assert count(shop.fair.chain, shop.who) == before + 1 and done(), what


def test_the_answer_is_lost_a_moment_before_the_block(shop):
    """The chain has the transaction and writes it a little later. That is waited for, and nothing is called unknown."""
    (path, body), done = shop.prepare("withdraw")
    before = count(shop.fair.chain, shop.who)
    shop.line.lose = "once"
    with no_blocks(shop.fair.chain), ThreadPoolExecutor(1) as pool:
        pressed = pool.submit(shop.press, path, body)
        until(lambda: count(shop.fair.chain, shop.who, "pending") == before + 1)
        time.sleep(0.5)
        assert not pressed.done(), pressed.result()
        shop.fair.chain.w3.provider.make_request("evm_mine", [])
        status, said = pressed.result(20)
    assert status == 200 and done(), said
    assert count(shop.fair.chain, shop.who) == before + 1


def test_only_the_answer_is_lost(shop):
    """The chain can be asked at once, so nothing stays unknown."""
    for what in ACTIONS:
        (path, body), done = shop.prepare(what)
        before = count(shop.fair.chain, shop.who)
        shop.line.lose = "once"
        status, said = shop.press(path, body)
        assert status == 200 and done(), (what, said)
        assert count(shop.fair.chain, shop.who) == before + 1, what


def test_nothing_is_sent_again_while_it_is_under_way(shop):
    chain = shop.fair.chain
    for what in ("renew", "price", "withdraw", "collect", "appeal"):
        (path, body), done = shop.prepare(what)
        before = count(chain, shop.who)
        with no_blocks(chain):
            shop.line.lose = "cut"
            shop.press(path, body)
            shop.line.mend()
            shop.new_program()
            assert not done() and shop.state()["owner"]["sending"] is True
            status, said = shop.press(path, body)
            if what == "price":  # the file has it already
                assert said["error"] == "settings_changed"
                status, said = shop.press("publish", {"name": "chat"})
            if what == "appeal":
                assert (status, said["error"]) == (409, "dispute_in_progress")
            else:
                assert status == 503 and said.get("unsure") and UNKNOWN in said["message"], (what, said)
            assert count(chain, shop.who, "pending") == before + 1, what
        assert done() and count(chain, shop.who) == before + 1, what


def test_owner_gives_back_unknown_orders_once(shop):
    """Two paid orders that the folder does not know. The line breaks after the first refund."""
    chain, buyer, orders = shop.fair.chain, shop.fair.buyer, []
    shop.post("publish", {"name": "chat"})
    entry = shop.entry()
    for text in ("one", "two"):
        orders.append(buyer.fund(entry.listing.url, buyer.request_offer(entry.listing.url, PRICE, entry.seller), text, 32).order_id)
    shop.service.store.close()
    for path in shop.home.glob("orders-*"):
        path.unlink()
    shop.start()
    assert set(shop.state()["status"]["recovery"]["waiting"].values()) == {"not_here"}
    before = count(chain, shop.who)
    shop.line.lose = "cut"
    status, said = shop.press("recover", {})
    assert (status, said["unsure"]) == (503, True) and UNKNOWN in said["message"]
    shop.line.mend()
    shop.new_program()
    assert len(shop.state()["status"]["recovery"]["waiting"]) == 1
    said = at_once(*[lambda: shop.press("recover", {})] * 2)
    assert sorted(len(s["orders"]) for _, s in said) == [0, 1]
    assert [chain.order(o).state for o in orders] == ["Refunded"] * 2 and [ends(chain, o) for o in orders] == [(1, 0)] * 2
    assert count(chain, shop.who) == before + 2


class Wire:
    """Between the page's program and the seller's. The work is done, and the answer is not heard."""

    def __init__(self, inner, how):
        self.inner, self.how = inner, how

    def request(self, method, *args, **more):
        if self.how == "refused":
            raise httpx.ConnectError("nobody listens")
        answer = self.inner.request(method, *args, **more)
        if self.how == "half an answer":
            return httpx.Response(200, text='{"paused": tr')
        raise {"cut": httpx.ReadError, "silent": httpx.ReadTimeout}[self.how]("lost")


def test_the_page_does_not_guess_what_the_sellers_program_did(shop):
    for how in ("cut", "silent", "half an answer", "refused"):
        shop.console._http = Wire(shop.admin, how)
        status, said = shop.press("pause", {})
        looked = shop.http.get("/api/state").json()
        shop.console._http = shop.admin
        assert status in (502, 503) and shop.state()["status"]["paused"] is (how != "refused"), how
        if how == "refused":
            assert said["error"] == "provider_down" and not said.get("unsure"), "certainly nothing was asked of it"
        else:
            assert said.get("unsure") and UNKNOWN in said["message"] and "没有接受" not in said["message"], (how, said)
            assert not looked.get("unsure"), "looking changes nothing"
        shop.post("resume")


def test_a_certain_no_is_told_as_one(shop):
    """The coin still refuses the payment. Nothing was sent, so there is nothing to check."""
    (path, body), done = shop.prepare("collect")
    before = count(shop.fair.chain, shop.who)
    issuer(shop.fair.chain, "pause")
    status, said = shop.press(path, body)
    assert (status, said["error"]) == (409, "still_blocked") and "没有生效" in said["message"] and not said.get("unsure")
    assert count(shop.fair.chain, shop.who) == before and not done()


# -- the money of the seller ------------------------------------------------------------------------
def seller(fair, line):  # noqa: F811
    """Alice's program, new, on the same folder and behind the line."""
    config = ProviderConfig.model_validate(fair.alice.config.model_dump())
    chain = Chain(line.url, fair.deployment, load_or_create_key(fair.alice.home)).market()
    fair.alice.service.store.close()
    fair.alice.service = ProviderService(config, chain, fair.alice.backend, Store(fair.alice.home / f"orders-{ALICE}.sqlite"))
    from fastapi.testclient import TestClient

    from peercompute.provider import public_app

    fair.router.apps[ALICE] = TestClient(public_app(fair.alice.service), base_url="http://127.0.0.1")
    return fair.alice.service


def test_claim_and_refund_happen_once(fair, line):  # noqa: F811
    """One order was delivered and never decided, the other one never asked for. The sweep of the seller ends both."""
    chain, who = fair.chain, fair.alice.address
    service = seller(fair, line)
    fair.alice.publish()
    [entry] = fair.board()[0]
    claimed, refunded = (fair.buy(entry) for _ in range(2))
    assert fair.buyer.collect(claimed, wait=20).ok
    fair.advance(125)  # past the delivery of one and the review of the other
    before, money = count(chain, who), fair.balances()

    def sweep(program):
        with suppress(ChainError, *UNREACHABLE):  # the program goes on after any error, too
            program.sweep()

    def lost():
        line.lose = "cut"
        sweep(service)
        assert line.dead
        line.mend()
        return seller(fair, line)

    service = lost()  # the first one is in a block, and the next program finds it there
    assert count(chain, who) == before + 1
    with no_blocks(chain):
        for _ in range(2):  # the second one stays under way, and the next program does not send it again
            line.lose = "cut"
            sweep(service)
            line.mend()
            service = seller(fair, line)
            assert count(chain, who, "pending") == before + 2
    for _ in range(3):
        sweep(service)
    after = fair.balances()
    assert (chain.order(claimed.order_id).state, ends(chain, claimed.order_id)) == ("Settled", (1, 1))
    assert (chain.order(refunded.order_id).state, ends(chain, refunded.order_id)) == ("Refunded", (1, 0))
    assert [after[i] - money[i] for i in (0, 1, 3)] == [PRICE, NET, FEE] and count(chain, who) == before + 2
    assert service.store.open_count() == 0


# -- the buyer's page -------------------------------------------------------------------------------
class Buyer(Page):
    """The hall behind the line. `again` is a new program with the same folder, and a window that was open before."""

    def __init__(self, fair, line):  # noqa: F811
        self.line, near = line, fair.chain
        fair.chain = Chain(line.url, fair.deployment, load_or_create_key(fair.home)).market()
        super().__init__(fair)
        fair.chain = near

    def again(self):
        self.hall.close()
        self.line.mend()
        return Buyer(self.fair, self.line)


@pytest.fixture
def buyer(fair, line):  # noqa: F811
    fair.alice.publish()
    made = Buyer(fair, line)
    yield made
    made.hall.close()


def test_the_buyers_decision_happens_once(buyer, fair):  # noqa: F811
    chain, page = fair.chain, buyer

    def never_answered(page):
        page.hall._collect = lambda *_: None  # nobody asks the seller for this answer
        draft = page.quote()
        order = page.post(f"quotes/{draft['id']}/pay", page.wanted())["order"]
        until(lambda: page.hall._drafts[draft["id"]].state == "paid")
        fair.advance(65)
        return page.again(), order

    def lost(order, action):
        page.line.lose = "cut"
        said = page.act(order, action, 503)
        assert said.get("unsure") and UNKNOWN in said["message"] and "没有接受" not in said["message"], said
        return page.again()

    try:
        for action, state, trouble in (("confirm", "Settled", "under way"), ("reject", "Rejected", "cut"), ("refund", "Refunded", "under way")):
            page, order = never_answered(page) if action == "refund" else (page, page.bought())
            before = count(chain, fair.address)
            if trouble == "cut":
                page = lost(order, action)
            else:
                with no_blocks(chain):
                    page = lost(order, action)
                    view = page.get("orders/" + order)
                    assert UNKNOWN in view["trouble"] and set(view["actions"]) <= {"fetch"} and view["state"] != state, view
                    for other in {action, "refund" if action == "refund" else "confirm"}:
                        assert page.act(order, other, 503).get("unsure")
                    assert count(chain, fair.address, "pending") == before + 1
            until(lambda: count(chain, fair.address) == count(chain, fair.address, "pending"))  # all of it is in a block
            view = page.get("orders/" + order)
            assert view["state"] == state and UNKNOWN not in (view["trouble"] or "")
            assert page.act(order, action)["already"]
            assert count(chain, fair.address) == before + 1 and ends(chain, order) == (1, int(action != "refund"))
    finally:
        page.hall.close()


@pytest.mark.parametrize("trouble", ["once", "cut", "under way"])
def test_a_payment_is_found_by_its_order(buyer, fair, trouble):  # noqa: F811
    chain, page = fair.chain, buyer
    chain.approve(PRICE)  # so that the payment is the only transaction
    before, draft = count(chain, fair.address), page.quote()
    wanted = page.wanted(order=draft["order"])

    def pay():
        page.line.lose = "once" if trouble == "once" else "cut"
        order = page.post(f"quotes/{draft['id']}/pay", wanted)["order"]
        until(lambda: page.hall._drafts[draft["id"]].state != "paying")
        return order

    if trouble == "once":
        order = pay()
        assert page.wait(order)["state"] == "Delivered"
    elif trouble == "cut":
        order = pay()
        said = page.hall._drafts[draft["id"]]
        assert said.paid_out and UNKNOWN in said.trouble.message, said.trouble.message
        page = page.again()
    else:
        with no_blocks(chain):
            order = pay()
            page = page.again()
            view = page.get("orders/" + order)
            assert (view["state"], view["actions"]) == ("None", []) and UNKNOWN in view["trouble"]
            assert page.post(f"quotes/{draft['id']}/pay", wanted) == {"order": order, "already": True}
            assert count(chain, fair.address, "pending") == before + 1
    try:
        assert page.post(f"quotes/{draft['id']}/pay", wanted) == {"order": order, "already": True}, "the window from before"
        if trouble != "once":
            assert page.get("orders/" + order)["state"] == "Funded"
            page.post(f"orders/{order}/fetch")
            assert page.wait(order)["state"] == "Delivered"
        assert len(chain.escrow.events.Funded.get_logs(from_block=0)) == 1 and count(chain, fair.address) == before + 1
        assert fair.alice.backend.calls == 1
    finally:
        page.hall.close()


@pytest.mark.parametrize("by_use", ["staged"], indirect=True)
def test_a_decision_about_an_answer_paid_by_use(by_use, rpc, line, monkeypatch):  # noqa: F811
    w = by_use(backend=Writer("你好，", "世界"))
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer.run(stream, wait=20)
    order, near, who = stream.order_id, buyer.chain, buyer.address
    until(lambda: near.order(order).state == "Delivered")
    before = count(near, who)
    monkeypatch.setattr("test_api.devchain.faucet", lambda *_: None)  # it has its test coins already

    def window():
        w.rpc = line.url
        page = StreamPage(w)
        w.rpc = rpc
        return page

    page = window()
    try:
        with no_blocks(near):
            line.lose = "cut"
            said = page.said("POST", f"streams/{order}/reject", {"agreed": True}, 503)
            assert said["unsure"] and UNKNOWN in said["message"]
            page.hall.close()
            line.mend()
            page = window()
            [view] = page.said("GET", "streams")["orders"]
            assert view["state"] == "Delivered" and view["actions"] == [] and UNKNOWN in view["trouble"]
            for other in ("reject", "confirm"):
                assert page.said("POST", f"streams/{order}/{other}", {"agreed": True}, 503)["unsure"]
            assert count(near, who, "pending") == before + 1
        [view] = page.said("GET", "streams")["orders"]
        assert view["state"] == "Rejected" and view["trouble"] is None
        assert page.said("POST", f"streams/{order}/reject", {"agreed": True})["already"]
        assert count(near, who) == before + 1 and ends(near, order) == (1, 1)
    finally:
        page.hall.close()


# -- in the browser ---------------------------------------------------------------------------------
def test_the_page_checks_before_it_repeats(tmp_path):
    """The part of the pages that waits for an answer, with a browser made of a few lines."""
    script = Path(__file__).with_name("test_unsure_ui.cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(files("peercompute") / "web" / "ui.js")], capture_output=True,
                          encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
