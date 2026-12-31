"""Acceptance run of the market: two sellers in it, one seller outside, a buyer and a maintenance address.

  uv run python scripts/market_nodes.py

Everything runs on this computer as separate programs, each node with its own folder and key, on 127.0.0.1 with
free ports and a new test chain. Prints a JSON report with the balance changes of every party for each scenario,
and exits with 0 only if every scenario passed and everything started here is gone again. Like `two_nodes.py`,
it never repeats what a program said.
One computer and no real model: this does not show that a trade between different networks works.
"""

import argparse
import json
import shutil
import tempfile
import time
from pathlib import Path

from demo import answers, free_port, is_open
from two_nodes import ANSWER, CONFIG, PROMPT, START, Failed, Run, describe

from peercompute.chain import Chain, Deployment
from peercompute.procs import interrupt_on_termination, kill_tree, stop

PRICE, FEE, NET = 250_001, 2_500, 247_501
SELLERS = ("alice", "bob", "direct")
SILENT = ("provider unreachable: ReadTimeout", "provider unreachable: ConnectTimeout")


class MarketRun(Run):
    names = ("operator", *SELLERS, "buyer")
    published = None
    scenarios = 9
    secret_count = 9  # four keys, three admin tokens, the prompt and the answer
    buyers = ("buyer",)
    readers = ("buyer", "bob")  # who read the books independently in the end
    price, fees_of_others = PRICE, 0
    more = {}  # further sections of the configuration of a seller

    def set_up(self) -> None:
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        deployment = Deployment.load(operator / "deployment.json")
        for name in (*SELLERS, "buyer"):
            shutil.copy(operator / "deployment.json", self.nodes[name])
        self.plain = Chain(self.env["PEERCOMPUTE_RPC"], deployment)
        self.market = self.plain.market()
        addresses = self.together(*(
            lambda name=name: self.cli(name, "buyer" if name == "buyer" else "provider", "address").stdout.strip()
            for name in (*SELLERS, "buyer")))
        self.parties = dict(zip((*SELLERS, "buyer"), addresses, strict=True))
        for name in self.parties:
            self.cli("operator", "dev", "faucet", self.parties[name], "--amount", START if name == "buyer" else 0)
        self.accounts = {**self.parties, "maintenance": deployment.maintenance, "market contract": deployment.market,
                         "contract without fee": deployment.escrow}
        (self.nodes["buyer"] / "prompt.txt").write_text(PROMPT, encoding="utf-8")
        self.ports, self.programs = {n: (free_port(), free_port()) for n in SELLERS}, {}
        for name in SELLERS:
            public, admin = self.ports[name]
            config = CONFIG.format(public=public, admin=admin, price=PRICE, model=self.model.url) + self.more.get(name, "")
            (self.nodes[name] / "provider.toml").write_text(config, encoding="utf-8")
            self.start_program(name)
        for name in SELLERS:
            self.wait_ready(name)
        self.together(*(lambda name=name: self.publish(name) for name in ("alice", "bob")))

    def start_program(self, name: str) -> None:
        self.programs[name] = self.start(name, "provider", "run", "provider.toml", *(["--market"] if name != "direct" else []))

    def wait_ready(self, name: str) -> None:
        public, admin = self.ports[name]
        url = f"http://127.0.0.1:{public}/v0/info"
        self.wait_for(self.programs[name], lambda: answers(url) and is_open(admin), "seller")

    def publish(self, name: str) -> None:
        self.cli(name, "market", "publish", "provider.toml", "chat")

    def ref(self, name: str) -> str:
        return f"{self.parties[name]}/chat"

    def offers(self, gone=()) -> tuple[dict[str, int], dict[str, str]]:
        """The revision of each listing that can be bought now, and why the others cannot."""
        found = self.ask_sellers("buyer", "list", "--available", gone=gone)
        return {e["listing"]: e["revision"] for e in found["listings"]}, {e["listing"]: e["now"] for e in found["not_taking_orders"]}

    def listed(self) -> dict[str, int]:
        return self.offers()[0]

    def order(self, seller: str, revision: int = 1, *options) -> list:
        return ["market", "buy", self.ref(seller), "--revision", revision, "--max-spend", PRICE,
                "--prompt-file", "prompt.txt", "--max-tokens", 32, "--yes", *options]

    def cli(self, node: str, *parts, code: int = 0):
        """As before. But a buyer refuses to pay a seller that is silent for three seconds right before the payment, which on a busy
        computer happens to one that is well. Then the order is made once more, as a person would, if it is certain that nothing was
        sent. Every other refusal is an error, and the numbers of payments and transactions are compared as strictly as ever."""
        if parts[:2] != ("market", "buy") or code:
            return super().cli(node, *parts, code=code)
        sent = lambda: self.plain.w3.eth.get_transaction_count(self.parties[node], "pending")  # noqa: E731
        before = sent()
        for again in range(3):
            try:
                return super().cli(node, *parts)
            except Failed as failed:
                if again == 2 or failed.details.get("reason") not in SILENT or sent() != before:
                    raise
                if self.results:
                    self.results[-1]["ordered_again"] = again + 1

    # -- measuring ----------------------------------------------------------------------------------
    def measure(self) -> dict:
        eth, last = self.plain.w3.eth, self.plain.height()
        return {
            "balances": {name: self.plain.balance(address) for name, address in self.accounts.items()},
            "inferences": self.model.calls,
            "payments": sum(len(c.escrow.events.Funded.get_logs(from_block=0, to_block=last)) for c in (self.market, self.plain)),
            "buyer_transactions": eth.get_transaction_count(self.parties["buyer"]),
        }

    def scenario(self, name: str, action, changes: dict, state=None, inferences=0, payments=0, buyer_transactions=0):
        result = {"name": name, "passed": False, "state": None, "maintenance_fee": None, "checks": {}}
        self.results.append(result)
        began, before, known = time.monotonic(), self.measure(), set(self.buyer_orders())

        def check(what: str, passed: bool) -> None:
            result["checks"][what] = bool(passed)
            if not passed:
                raise Failed("check failed", what)

        def new_order() -> str | None:
            return next(iter(set(self.buyer_orders()) - known), None)

        try:
            action(check, new_order)
            order_id = new_order()
            check("an order was made only if expected", (order_id is None) == (state is None))
            if state:
                result["state"] = self.until(lambda: self.buyer_orders()[order_id] in (
                    "Settled", "Rejected", "Refunded") and self.buyer_orders()[order_id], "end of the order")
                check("final state", result["state"] == state)
        finally:
            after = self.measure()
            result["balance_changes"] = {n: after["balances"][n] - before["balances"][n] for n in self.accounts}
            result["maintenance_fee"] = result["balance_changes"]["maintenance"]
            for what in ("inferences", "payments", "buyer_transactions"):
                result[what] = after[what] - before[what]
            result["seconds"] = round(time.monotonic() - began, 1)
        check("balance changes", result["balance_changes"] == {n: changes.get(n, 0) for n in self.accounts})
        check("nothing lost or made", sum(result["balance_changes"].values()) == 0)
        for what, number in (("inferences", inferences), ("payments", payments), ("buyer_transactions", buyer_transactions)):
            check(f"{what} = {number}", result[what] == number)
        result["passed"] = True

    # -- scenarios ----------------------------------------------------------------------------------
    def compare_and_buy(self, check, new_order) -> None:
        before = self.measure()
        check("both sellers are listed", self.listed() == {self.ref("alice"): 1, self.ref("bob"): 1})
        quote = json.loads(self.cli("buyer", "market", "quote", self.ref("alice")).stdout)["estimate"]
        check("the preview shows total, net and fee", (quote["buyer_pays_in_total"], quote["seller_net"],
              quote["maintenance_fee"], quote["maintenance_address"]) == (PRICE, NET, FEE, self.accounts["maintenance"]))
        open_orders = json.loads(self.cli("alice", "provider", "status", "--admin-port", self.ports["alice"][1]).stdout)
        check("looking took no place and no money", open_orders["orders"] == {} and self.measure() == before)
        done = self.cli("buyer", *self.order("alice"))
        check("the buyer received the checked answer", ANSWER in done.stdout and "consistency checks: passed" in done.stdout)

    def silent_buyer(self, check, new_order) -> None:
        order_id = self.delivered_without_decision(check, "bob", new_order)
        self.advance(605)
        self.until(lambda: self.buyer_orders()[order_id] == "Settled", "claim by the seller")

    def rejected(self, check, new_order) -> None:
        order_id = self.delivered_without_decision(check, "bob", new_order)
        self.cli("buyer", "buyer", "reject", order_id)
        self.cli("buyer", "buyer", "reject", order_id, code=1)

    def delivered_without_decision(self, check, seller: str, new_order) -> str:
        """The buyer's program is killed while the model is busy; the result arrives when nobody waits."""
        self.model.hold()
        buyer = self.start("buyer", *self.order(seller))
        self.wait_for(buyer, self.model.entered.is_set, "buyer")
        kill_tree(buyer)
        self.model.release()
        order_id = new_order()
        self.until(lambda: self.buyer_orders()[order_id] == "Delivered", "delivery")
        return order_id

    def advance(self, seconds: int) -> None:
        for method, values in (("evm_increaseTime", [seconds]), ("evm_mine", [])):
            self.plain.w3.provider.make_request(method, values)

    def failed(self, check, new_order) -> None:
        # The stand-in reports two tokens, more than this order allows, so the seller must not deliver it.
        self.cli("buyer", *self.order("alice", 1, "--max-tokens", 1), code=1)

    def not_for_sale(self, check, new_order) -> None:
        admin = ("--admin-port", self.ports["bob"][1])
        self.cli("bob", "provider", "pause", *admin)
        check("a paused seller is not offered", self.offers() == ({self.ref("alice"): 1}, {self.ref("bob"): "paused"}))
        self.cli("buyer", *self.order("bob"), code=1)
        self.cli("bob", "provider", "resume", *admin)
        self.cli("bob", "market", "withdraw", "chat")
        check("a withdrawn listing is not offered", self.offers() == ({self.ref("alice"): 1}, {}))
        check("buying it is refused", "withdrawn" in self.cli("buyer", *self.order("bob"), code=1).stderr)

    def outdated(self, check, new_order) -> None:
        self.publish("bob")
        done = self.cli("buyer", *self.order("bob", 1), code=1)
        check("refused because the listing changed", "the listing changed" in done.stderr)
        config = self.nodes["bob"] / "other.toml"
        text = (self.nodes["bob"] / "provider.toml").read_text(encoding="utf-8")
        config.write_text(text.replace(f"price = {PRICE}", f"price = {PRICE - 1}"), encoding="utf-8")
        self.cli("bob", "market", "publish", "other.toml", "chat")
        done = self.cli("buyer", *self.order("bob", 4), code=1)
        check("refused because the seller asks another price than listed", "nothing was paid" in done.stderr
              or "above the limit" in done.stderr)

    def restarted(self, check, new_order) -> None:
        order_id = self.delivered_without_decision(check, "alice", new_order)
        kill_tree(self.programs["alice"])
        self.start_program("alice")
        self.wait_ready("alice")
        done = self.cli("buyer", "buyer", "fetch", order_id, "--wait", 30)
        check("a restarted seller still has the answer", ANSWER in done.stdout)
        self.cli("buyer", "buyer", "confirm", order_id)

    def seller_killed(self, check, new_order) -> None:
        self.model.hold()
        buyer = self.start("buyer", *self.order("alice"))
        self.wait_for(buyer, self.model.entered.is_set, "buyer")
        kill_tree(self.programs["alice"])
        calls = self.model.calls
        self.start_program("alice")
        self.until(lambda: buyer.poll() is not None, "waiting buyer")
        self.model.release()
        self.wait_ready("alice")
        check("no second inference", self.model.calls == calls)

    def without_market(self, check, new_order) -> None:
        url = f"http://127.0.0.1:{self.ports['direct'][0]}"
        options = ("--max-spend", PRICE, "--prompt-file", "prompt.txt", "--max-tokens", 32, "--yes")
        market = f"http://127.0.0.1:{self.ports['alice'][0]}"
        done = self.cli("buyer", "buyer", "buy", market, *options, code=1)
        check("a seller in the market cannot be paid without the fee", "unknown escrow" in done.stderr)
        check("a direct purchase still works", ANSWER in self.cli("buyer", "buyer", "buy", url, *options).stdout)

    def run_all(self) -> None:
        self.set_up()
        paid = dict(payments=1, inferences=1)
        self.scenario("compare, buy and confirm", self.compare_and_buy, {"buyer": -PRICE, "alice": NET, "maintenance": FEE},
                      "Settled", buyer_transactions=3, **paid)
        self.scenario("silent buyer, seller collects", self.silent_buyer, {"buyer": -PRICE, "bob": NET, "maintenance": FEE},
                      "Settled", buyer_transactions=2, **paid)
        self.scenario("rejected", self.rejected, {"buyer": -125_000, "bob": 123_750, "maintenance": 1_250},
                      "Rejected", buyer_transactions=3, **paid)
        self.scenario("failed inference", self.failed, {}, "Refunded", buyer_transactions=2, **paid)
        self.scenario("paused or withdrawn", self.not_for_sale, {})
        self.scenario("outdated listing", self.outdated, {})
        self.scenario("both sides interrupted after payment", self.restarted,
                      {"buyer": -PRICE, "alice": NET, "maintenance": FEE}, "Settled", buyer_transactions=3, **paid)
        self.scenario("seller killed during inference", self.seller_killed, {}, "Refunded", buyer_transactions=2, **paid)
        self.scenario("direct purchase without fee", self.without_market, {"buyer": -PRICE, "direct": PRICE}, "Settled",
                      buyer_transactions=3, **paid)

    def books(self) -> dict:
        """Two new programs read the chain independently, and must agree with the balances."""
        first, second = self.together(*(lambda n=n: json.loads(self.cli(n, "market", "ledger").stdout) for n in self.readers))
        fees = self.fees_of_others + sum(r["maintenance_fee"] for r in self.results)
        whole = first["whole_market"]
        return {
            "same_for_everybody": first == second,
            "add_up": first["books_agree"],
            "orders": len(first["orders"]),
            "fees_booked": whole["maintenance_fees_booked"],
            "fees_match_the_balance": whole["maintenance_fees_booked"] == fees == whole["balance_of_maintenance_address"],
            "nothing_left_locked": whole["locked"] == whole["held_by_contract"] == 0,
        }

    def everything_published(self) -> bytes:
        """The input of every transaction: what the whole world could read."""
        eth = self.plain.w3.eth
        blocks = (eth.get_block(n, True) for n in range(eth.block_number + 1))
        return b"".join(bytes(tx["input"]) for block in blocks for tx in block["transactions"])

    # -- afterwards ---------------------------------------------------------------------------------
    def secrets(self) -> list[str]:
        files = [p for node in self.nodes.values() for name in ("test-key", "admin-token") for p in node.rglob(name)]
        return [*(p.read_text(encoding="utf-8").strip().removeprefix("0x") for p in files), PROMPT, ANSWER]

    def stop_all(self) -> dict:
        self.model.release()
        killed = sum(not stop(process) for process in reversed(self.processes))
        self.model.close()
        ports = [self.chain_port, self.model.port, *(p for pair in getattr(self, "ports", {}).values() for p in pair)]
        return {"programs_that_had_to_be_killed": killed, "ports_still_open": sum(map(is_open, ports))}


def run(timeout: float, kind: type[MarketRun] = MarketRun) -> dict:
    report = {"scope": "one computer, loopback only, test tokens, no real model; other networks were not tested",
              "price": kind.price, "fee_percent": 1, "passed": False, "error": None}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        nodes = kind(Path(name), timeout)
        try:
            nodes.run_all()
            report["books"] = nodes.books()
            nodes.published = nodes.everything_published()
        except (Exception, KeyboardInterrupt) as error:
            running = [r["name"] for r in nodes.results if not r["passed"]]
            report["error"] = {"scenario": running[-1] if running else None, **describe(error)}
        finally:
            cleanup = nodes.stop_all()
            secrets = nodes.secrets()
            leaked = False
            for path in nodes.logs:
                text, node = path.read_text(encoding="utf-8"), path.stem.split("-", 1)[1]
                # The only thing a buyer's own output may show is the answer that this buyer paid for.
                leaked |= any(s in text for s in secrets if not (s == ANSWER and node in nodes.buyers))
            public = nodes.published
    report["scenarios"] = nodes.results
    # All of them must be known to look for them.
    report["logs_are_clean"] = len(secrets) == nodes.secret_count and not leaked
    report["listings_are_clean"] = public is not None and not any(s.encode() in public for s in secrets)
    report["cleanup"] = {**cleanup, "temporary_folder_removed": not Path(name).exists()}
    books = report.get("books", {"missing": False})
    report["passed"] = (
        report["error"] is None and len(nodes.results) == nodes.scenarios and all(r["passed"] for r in nodes.results)
        and all(books.values()) and report["logs_are_clean"] and report["listings_are_clean"]
        and report["cleanup"] == {"programs_that_had_to_be_killed": 0, "ports_still_open": 0,
                                  "temporary_folder_removed": True}
    )
    if any(secret in json.dumps(report) for secret in secrets):
        return {"passed": False, "error": {"category": "private data in the report"}}
    return report


def main(kind: type[MarketRun] = MarketRun, about: str = __doc__) -> int:
    parser = argparse.ArgumentParser(description=about, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    timeout = parser.parse_args().timeout
    try:
        report = run(timeout, kind)
    except (Exception, KeyboardInterrupt) as error:
        report = {"passed": False, "error": describe(error)}
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
