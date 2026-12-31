"""The page of the buyer's orders asks for the orders and for the money apart. An order that ended just between the two answers was missing
in "已付出", or was shown as locked and as paid at the same time, until the page asked again. The wallet was right all the time.

Here a program orders at a fixed price by `market api`, and the order ends exactly there, on the simulated chain."""

import json
import shutil
import socket
import subprocess
import threading
from importlib.resources import files
from pathlib import Path

import httpx
import pytest
from metered_world import Served
from test_api import KEY, START, Desk
from test_paid_out_once import FIXED
from test_paid_out_ui import coins
from test_recovery import staged  # noqa: F401
from test_streaming import until

from peercompute import webui
from peercompute.hall import Hall, hall_app

COIN = " 模拟 USDC"
LATER = "有订单刚结束，正在重新读取，不是 0"
OLD = (("const [said, streams, apart] = await ordersAndMoney()",
        'const [said, streams] = await Promise.all([api("orders"), api("streams").catch(() => null)]), apart = false'),)
ONE_READ = (("let left = 2;", "let left = 0;"), ("if (!apart || !left) return [said, streams, apart];", "return [said, streams, false];"))


class Shop:
    """The buyer's program, the hall with its page, and orders that can be ended at any moment."""

    def __init__(self, w, tmp_path):
        self.w, self.tmp, self.desk, self.count = w, tmp_path, Desk(w, budget=5_000_000), 0
        self.chain, self.open, self.real, self.pages = self.desk.chain, [], w.backend.generate, []
        self.hall = Hall(self.chain, w.tmp / "buyer", client=httpx.Client(trust_env=False))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.served = Served(webui.protect(hall_app(self.hall), port, KEY)[0], port)

    def close(self):
        for go, _ in self.open:
            go()
        for page in self.pages:
            page.kill()
            page.communicate()
        self.served.stop()
        self.hall.close()
        self.desk.close()

    def order(self, how):
        """One that waits, and the way to end it."""
        self.count += 1
        key, before = f"k{self.count}", self.desk.funded()
        if how == "refund":  # the seller fails at last, and gives everything back by itself
            fail = threading.Event()

            def fails(*_, **__):
                fail.wait(60)
                raise RuntimeError("made up")

            self.w.backend.generate = fails
            asking = threading.Thread(target=lambda: self.desk.ask(key, "question " + key, **FIXED))
            asking.start()
            until(lambda: self.desk.funded() == before + 1)
        else:
            self.w.backend.generate = self.real
            assert self.desk.ask(key, "question " + key, **FIXED).status_code == 200
        [(order_id,)] = self.desk.requests._sql("SELECT order_id FROM requests ORDER BY rowid DESC LIMIT 1")

        def end():
            if how == "refund":
                fail.set()
                until(lambda: self.chain.order(order_id).state == "Refunded")
                asking.join(20)
            elif self.chain.order(order_id).state == "Delivered":
                self.chain.close(how, order_id)

        self.open.append((end, order_id))

    def wallet(self):
        """What is paid and what is locked, by the wallet and the contract."""
        locked = sum(o.amount for _, i in self.open if (o := self.chain.order(i)).state in ("Funded", "Delivered"))
        return START - self.chain.balance(self.chain.account.address) - locked, locked

    def page(self, faults=()):
        web = self.tmp / f"web{len(self.pages)}"
        shutil.copytree(files("peercompute") / "web", web)
        code = (web / "orders.js").read_text(encoding="utf-8")
        for good, bad in faults:
            assert code.count(good) == 1, good
            code = code.replace(good, bad)
        (web / "orders.js").write_text(code, encoding="utf-8")
        page = subprocess.Popen([shutil.which("node"), str(Path(__file__).with_suffix(".cjs")), str(web), self.served.url, KEY], encoding="utf-8",
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.pages.append(page)
        return page

    def look(self, page, first, *how):
        """What the page shows if these orders end one after the other, each between two answers."""
        for each in how:
            self.order(each)
        ends = iter([end for end, _ in self.open[len(self.open) - len(how):]])

        def tell(said):
            page.stdin.write(json.dumps(said) + "\n")
            page.stdin.flush()

        watch = threading.Timer(60, page.kill)  # a page that hangs must not hold up everything
        watch.start()
        try:
            tell({"first": first, "ends": len(how)})
            while (line := page.stdout.readline()) == "END\n":
                next(ends)()
                tell("ended")
            assert line, page.stderr.read()
            assert next(ends, None) is None, "an order did not end"
            return json.loads(line)
        finally:
            watch.cancel()


@pytest.fixture
def shop(staged, tmp_path):  # noqa: F811
    made = Shop(staged, tmp_path)
    yield made
    made.close()


def right(paid, locked=0):
    return {"paid": coins(paid), "locked": coins(locked), "hint": "模拟 USDC，已扣除退款", "spent": coins(paid) + COIN, "held": coins(locked) + COIN}


@pytest.mark.parametrize("how", ["confirm", "reject", "refund"])
def test_an_order_that_ends_between_the_two_answers(shop, how):
    page, count = shop.page(), shop.desk.funded()
    for first in ("orders", "streams", None):
        seen = shop.look(page, first, how)
        paid, locked = shop.wallet()
        assert locked == 0 and (paid > 0) == (how != "refund")
        assert seen == {"now": right(paid), "next": right(paid)}, first
    assert shop.desk.funded() == count + 3


def test_the_page_of_before(shop):
    """So these are the moments that matter: without the change the page was wrong at both of them, and right at the third."""
    page = shop.page(OLD)
    seen = shop.look(page, "orders", "confirm")
    price, _ = shop.wallet()
    assert seen == {"now": right(price) | {"locked": coins(price)}, "next": right(price)}  # one order, paid and locked
    seen = shop.look(page, "streams", "confirm")
    assert shop.wallet() == (2 * price, 0)
    assert seen == {"now": right(price) | {"held": coins(price) + COIN}, "next": right(2 * price)}  # one order is missing
    seen = shop.look(page, None, "confirm")
    assert seen == {"now": right(3 * price), "next": right(3 * price)}
    seen = shop.look(page, "orders", "refund")
    assert seen == {"now": right(3 * price) | {"locked": coins(price)}, "next": right(3 * price)}
    seen = shop.look(page, "streams", "refund")
    assert seen == {"now": right(3 * price) | {"held": coins(price) + COIN}, "next": right(3 * price)}
    assert shop.wallet() == (3 * price, 0)
    # In the right order nothing is missing any more, but one order can still be paid and locked. That is what reading again is for.
    seen = shop.look(shop.page(ONE_READ), "orders", "confirm")
    assert seen["now"] == right(4 * price) | {"locked": coins(price)}


def test_orders_that_end_all_the_time(shop):
    """Each time that the page reads again, the next one ends. Then it says that it does not know yet, and not a sum that is wrong."""
    page = shop.page()
    seen = shop.look(page, "orders", "confirm", "reject", "confirm")
    paid, locked = shop.wallet()
    assert locked == 0 < paid
    assert (seen["now"]["paid"], seen["now"]["locked"], seen["now"]["hint"]) == ("待更新", "待更新", LATER)
    assert seen["now"]["spent"] == coins(paid) + COIN and seen["next"] == right(paid)
    assert shop.look(page, "orders", "confirm", "confirm")["now"] == right(shop.wallet()[0])  # two are not too many


def test_what_is_open(shop):
    """An order that waits is locked and not paid, and the page does not take it for one that has just ended."""
    shop.order("confirm")
    paid, price = shop.wallet()
    seen = shop.look(shop.page(), None)
    assert paid == 0 < price and seen == {"now": right(0, price), "next": right(0, price)}
    [(_, order_id)] = shop.open
    used = shop.desk.requests.used(apart=True)
    assert used["open"] == [order_id] and "open" not in shop.desk.requests.used()
    shop.chain.close("confirm", order_id)
    assert shop.desk.requests.used(apart=True)["open"] == []
