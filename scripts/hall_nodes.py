"""Acceptance run of the two local pages: the real programs `market hall` and `provider console`, asked the way a
browser asks them.

  uv run python scripts/hall_nodes.py

Like `market_nodes.py`: separate programs on this computer, a new test chain, worthless tokens, no real model. What
the pages look like is checked elsewhere (tests/pages_browser.cjs).
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor

import httpx
from demo import free_port, is_open
from market_nodes import FEE, NET, PRICE, MarketRun, main
from two_nodes import ANSWER, PROMPT, Failed

from peercompute.procs import interrupt_on_termination, kill_tree


class Page:
    def __init__(self, run: MarketRun, node: str, *command):
        self.run, self.port, self.log = run, free_port(), len(run.logs)
        self.process = run.start(node, *command, "--port", self.port)
        run.pages.append(self)
        run.wait_for(self.process, lambda: is_open(self.port), "page")
        key = re.search(r"#key=(\S+)", run.logs[self.log].read_text(encoding="utf-8"))[1]
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}/api/", trust_env=False, timeout=60,
                                 headers={"x-peercompute-key": key})

    def __call__(self, path: str, body: dict | None = None, status: int = 200) -> dict:
        response = self.http.get(path) if body is None else self.http.post(path, json=body)
        if response.status_code != status:
            raise Failed("check failed", "answer of a page", status=response.status_code, expected=status)
        return response.json()


class HallRun(MarketRun):
    scenarios = 7

    def set_up(self) -> None:
        self.pages = []
        super().set_up()
        self.hall = Page(self, "buyer", "market", "hall")
        self.console = Page(self, "alice", "provider", "console", "--admin-port", self.ports["alice"][1])

    def quote(self, seller: str = "alice", budget: int = PRICE) -> dict:
        row = next(r for r in self.hall("market")["rows"] if r["node"] == self.ref(seller))
        draft = self.hall("quotes", {"listing": row["node"], "revision": row["revision"], "budget": str(budget)})
        return self.hall(f"quotes/{draft['id']}/reserve", {})

    def pay(self, draft: dict) -> dict:
        return self.hall(f"quotes/{draft['id']}/pay", {"amount": draft["price"], "prompt": PROMPT, "max_tokens": 32, "agreed": True})

    def wait(self, order: str, **wanted) -> dict:
        def ready():
            now = self.hall("orders/" + order)
            return now if all(now[k] == v for k, v in wanted.items()) else None

        return self.until(ready, "order on the page")

    def decide(self, order: str, action: str, status: int = 200) -> dict:
        return self.hall(f"orders/{order}/{action}", {"amount": str(PRICE), "agreed": True}, status)

    # -- scenarios ----------------------------------------------------------------------------------
    def cancelled(self, check, new_order) -> None:
        draft = self.quote()
        check("the fee is shown before", (draft["fee"], draft["seller_net"]) == (str(FEE), str(NET)))
        check("cancelled without a payment", self.hall(f"quotes/{draft['id']}/cancel", {}) == {"cancelled": True, "paid": False})

    def clicked_often(self, check, new_order) -> None:
        draft = self.quote()
        with ThreadPoolExecutor(6) as pool:
            said = list(pool.map(lambda _: self.pay(draft), range(6)))
        check("one of six clicks counts", sum(not s["already"] for s in said) == 1)
        order = draft["order"]
        view = self.wait(order, phase="received")
        check("nothing is accepted by itself", view["state"] == "Delivered")
        check("the answer is there", self.hall(f"orders/{order}/answer")["output"] == ANSWER)
        with ThreadPoolExecutor(4) as pool:
            said = list(pool.map(lambda _: self.decide(order, "confirm"), range(4)))
        check("accepted once", sum(not s["already"] for s in said) == 1)

    def rejected(self, check, new_order) -> None:
        order = self.pay(self.quote())["order"]
        self.wait(order, phase="received")
        check("half comes back", self.decide(order, "reject")["outcomes"]["reject"]["back"] == "125001")
        self.decide(order, "confirm", status=409)

    def killed(self, check, new_order) -> None:
        self.model.hold()
        order = self.pay(self.quote())["order"]
        self.until(self.model.entered.is_set, "inference")
        kill_tree(self.hall.process)
        self.model.release()
        self.hall = Page(self, "buyer", "market", "hall")
        view = self.hall("orders/" + order)
        check("the new program knows the order", view["state"] in ("Funded", "Delivered") and view["answer"] is None)
        self.hall(f"orders/{order}/fetch", {})
        self.wait(order, phase="received", state="Delivered")
        check("the answer was fetched", self.hall(f"orders/{order}/answer")["output"] == ANSWER)
        self.decide(order, "confirm")

    def not_delivered(self, check, new_order) -> None:
        self.model.hold()
        order = self.pay(self.quote())["order"]
        self.until(self.model.entered.is_set, "inference")
        kill_tree(self.programs["alice"])
        self.decide(order, "refund", status=409)
        self.advance(301)
        self.decide(order, "refund")
        self.model.release()
        self.start_program("alice")
        self.wait_ready("alice")

    def console_used(self, check, new_order) -> None:
        self.console("pause", {})
        self.until(lambda: self.console("state")["status"]["paused"], "pause")
        check("a paused seller is not offered", self.state_of("alice") == "paused")
        self.console("resume", {})
        for price in (PRICE + 1000, PRICE):
            version = self.console("state")["owner"]["version"]
            done = self.console("price", {"version": version, "price": str(price)})
            check("the listing follows the price", done["listings"] == [{"name": "chat", "updated": True}])
            row = next(r for r in self.hall("market")["rows"] if r["node"] == self.ref("alice"))
            check("buyers see it", (row["price"], row["state"]) == (str(price), "available"))
            self.console("price", {"version": version, "price": "1"}, status=409)
        text = (self.nodes["alice"] / "provider.toml").read_text(encoding="utf-8")
        check("the file says the same", f"price = {PRICE}\n" in text)

    def state_of(self, seller: str) -> str:
        return next(r["state"] for r in self.hall("market")["rows"] if r["node"] == self.ref(seller))

    def without_market(self, check, new_order) -> None:
        super().without_market(check, new_order)
        fees = self.hall("fees")
        booked = sum(r["maintenance_fee"] for r in self.results if r["maintenance_fee"])
        check("income agrees with the balance", fees["books_agree"] and int(fees["booked"]) == booked == int(fees["balance"]))
        check("direct trade is free", fees["direct"] == {"orders": 1, "volume": str(PRICE), "fee": "0"})
        check("the command says the same", json.loads(self.cli("bob", "market", "fees").stdout)["booked"] == fees["booked"])

    def run_all(self) -> None:
        self.set_up()
        paid, settled = dict(payments=1, inferences=1), {"buyer": -PRICE, "alice": NET, "maintenance": FEE}
        self.scenario("cancelled before the payment", self.cancelled, {})
        self.scenario("many clicks, one payment", self.clicked_often, settled, "Settled", buyer_transactions=3, **paid)
        self.scenario("rejected after delivery", self.rejected, {"buyer": -125_000, "alice": 123_750, "maintenance": 1_250},
                      "Rejected", buyer_transactions=3, **paid)
        self.scenario("page killed during inference", self.killed, settled, "Settled", buyer_transactions=3, **paid)
        self.scenario("seller gone, refund by the buyer", self.not_delivered, {}, "Refunded", buyer_transactions=3, **paid)
        self.scenario("console: pause, price, listing", self.console_used, {})
        self.scenario("direct purchase, and the fee account", self.without_market, {"buyer": -PRICE, "direct": PRICE}, "Settled",
                      buyer_transactions=3, **paid)

    def stop_all(self) -> dict:
        done = super().stop_all()
        done["ports_still_open"] += sum(is_open(page.port) for page in self.pages)
        return done


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main(HallRun, __doc__))
