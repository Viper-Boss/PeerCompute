"""Acceptance run of reservations: two buyers and two sellers' programs that share one card.

  uv run python scripts/reservation_nodes.py

Like `market_nodes.py`: separate programs on this computer, a new test chain, worthless tokens, no real model.
"""

import json
import shutil
import time

from demo import free_port
from market_nodes import FEE, NET, PRICE, MarketRun, main
from two_nodes import ANSWER, CONFIG, PROMPT, START, Failed

from peercompute.buyer import BuyerService
from peercompute.chain import Chain, Deployment
from peercompute.local import load_or_create_key
from peercompute.procs import interrupt_on_termination, kill_tree

SELLERS, BUYERS = ("alice", "bob"), ("buyer", "rival")
NODE = """
[node]
id = "node-1"
pool = "rig-1"
gpu = "declared only"
gpu_count = 1
vram_gb = 24
engine = "stand-in"
pool_concurrency = 1
pool_folder = '{folder}'
"""


class ReservationRun(MarketRun):
    names = ("operator", *SELLERS, *BUYERS)
    scenarios = 5
    secret_count = 8  # four keys, two admin tokens, the prompt and the answer
    buyers = BUYERS

    def set_up(self) -> None:
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        deployment = Deployment.load(operator / "deployment.json")
        parties = {**dict.fromkeys(SELLERS, "provider"), **dict.fromkeys(BUYERS, "buyer")}
        for name in parties:
            shutil.copy(operator / "deployment.json", self.nodes[name])
        self.plain = Chain(self.env["PEERCOMPUTE_RPC"], deployment)
        self.market = self.plain.node_market()
        self.parties = dict(zip(parties, self.together(*(
            lambda name=name, role=role: self.cli(name, role, "address").stdout.strip()
            for name, role in parties.items())), strict=True))
        for name in self.parties:
            self.cli("operator", "dev", "faucet", self.parties[name], "--amount", START if name in BUYERS else 0)
        self.accounts = {**self.parties, "maintenance": deployment.maintenance, "market contract": deployment.node_market}
        for name in BUYERS:
            (self.nodes[name] / "prompt.txt").write_text(PROMPT, encoding="utf-8")
        self.ports, self.programs = {n: (free_port(), free_port()) for n in SELLERS}, {}
        for name in SELLERS:
            public, admin = self.ports[name]
            config = CONFIG.format(public=public, admin=admin, price=PRICE, model=self.model.url).replace(
                "[offer]\n", "publish_load = true\n[offer]\nreservation_ttl = 20\n")
            (self.nodes[name] / "provider.toml").write_text(
                config + NODE.format(folder=self.folder / "card"), encoding="utf-8")
        self.together(*(lambda name=name: self.cli(name, "market", "register", "provider.toml") for name in SELLERS))
        for name in SELLERS:
            self.start_program(name)
        for name in SELLERS:
            self.wait_ready(name)
        self.together(*(lambda name=name: self.publish(name) for name in SELLERS))

    def look(self) -> dict:
        eth = self.plain.w3.eth
        return {
            "balances": {name: self.plain.balance(address) for name, address in self.accounts.items()},
            "transactions": {name: eth.get_transaction_count(self.parties[name]) for name in BUYERS},
            "inferences": self.model.calls,
        }

    def trial(self, name: str, action) -> None:
        """`action` returns the balance changes, transactions of the buyers and inferences that it should have caused."""
        result = {"name": name, "passed": False, "checks": {}}
        self.results.append(result)
        began, before = time.monotonic(), self.look()

        def check(what: str, passed: bool) -> None:
            result["checks"][what] = bool(passed)
            if not passed:
                raise Failed("check failed", what)

        try:
            changes, sent, inferences = action(check)
        finally:
            after = self.look()
            for what in ("balances", "transactions"):
                result[what] = {n: after[what][n] - before[what][n] for n in after[what]}
            result["maintenance_fee"] = result["balances"]["maintenance"]
            result["inferences"] = after["inferences"] - before["inferences"]
            result["seconds"] = round(time.monotonic() - began, 1)
        check("balances", result["balances"] == {n: changes.get(n, 0) for n in self.accounts})
        check("transactions", result["transactions"] == {n: sent.get(n, 0) for n in BUYERS})
        check("inferences", result["inferences"] == inferences)
        result["passed"] = True

    def refused(self, check, buyer: str, seller: str) -> None:
        done = self.cli(buyer, *self.order(seller), code=1)
        check("told when to try again", "busy: " in done.stderr and "try again in" in done.stderr)

    def python_buyer(self, name: str) -> BuyerService:
        """The same steps as the command, stopped before the payment."""
        home = self.nodes[name] / ".peercompute" / "buyer"
        chain = Chain(self.env["PEERCOMPUTE_RPC"], self.plain.deployment, load_or_create_key(home)).node_market()
        return BuyerService(chain, home)

    def hold(self, buyer: str, seller: str):
        service, url = self.python_buyer(buyer), f"http://127.0.0.1:{self.ports[seller][0]}"
        return service, url, service.reserve(url, service.request_offer(url, PRICE))

    def states(self) -> dict[str, dict]:
        found = json.loads(self.cli("buyer", "market", "compare", "--probe").stdout)["rows"]
        return {row["node"].split("/")[0]: row for row in found}

    # -- scenarios ----------------------------------------------------------------------------------
    def race(self, check):
        self.model.hold()
        racing = {b: (s, self.start(b, *self.order(s))) for b, s in zip(BUYERS, SELLERS, strict=True)}
        self.until(lambda: any(p.poll() is not None for _, p in racing.values()), "the refused buyer")
        self.until(self.model.entered.is_set, "the other buyer")
        [lost] = [b for b, (_, p) in racing.items() if p.poll() is not None]
        [won] = set(BUYERS) - {lost}
        check("the refused program failed", racing[lost][1].returncode == 1)
        said = next(p for p in self.logs if p.name.endswith(f"-{lost}.log")).read_text(encoding="utf-8")
        check("and says when to try again", "busy: " in said and "try again in" in said)
        check("nothing was authorised", self.plain.escrow.w3.eth.get_transaction_count(self.parties[lost]) == 0)
        check("its question is not kept", not list(self.nodes[lost].rglob("0x*.json")))
        self.model.release()
        self.until(lambda: racing[won][1].poll() is not None, "the other buyer's end")
        check("the other one was served", racing[won][1].returncode == 0)
        self.lost, seller = lost, racing[won][0]
        return {won: -PRICE, seller: NET, "maintenance": FEE}, {won: 3}, 1

    def later(self, check):
        done = self.cli(self.lost, *self.order("alice"))
        check("the refused buyer is served later", ANSWER in done.stdout)
        return {self.lost: -PRICE, "alice": NET, "maintenance": FEE}, {self.lost: 3}, 1

    def restarted(self, check):
        service, url, before = self.hold("rival", "alice")
        kill_tree(self.programs["alice"])
        self.start_program("alice")
        self.wait_ready("alice")
        rows = self.states()
        check("both listings show the reserved card", {r["state"] for r in rows.values()} == {"busy"}
              and {r["load"]["pool"]["reserved"] for r in rows.values()} == {1})
        for seller in ("alice", "bob", "alice", "alice"):  # as often as wanted: being refused is no abuse
            self.refused(check, "buyer", seller)
        service.release(url, before.orderId)
        check("given back", ANSWER in self.cli("buyer", *self.order("bob")).stdout)
        return {"buyer": -PRICE, "bob": NET, "maintenance": FEE}, {"buyer": 3}, 1

    def abandoned(self, check):
        """The buyer never comes back, and the program that made the promise is gone, too."""
        _, _, kept = self.hold("rival", "bob")
        kill_tree(self.programs["bob"])
        self.refused(check, "buyer", "alice")
        self.until(lambda: time.time() > kept.expiresAt, "end of the reservation")
        check("free after its time", ANSWER in self.cli("buyer", *self.order("alice")).stdout)
        self.start_program("bob")
        self.wait_ready("bob")
        return {"buyer": -PRICE, "alice": NET, "maintenance": FEE}, {"buyer": 3}, 1

    def failed(self, check):
        # The stand-in reports two tokens, more than this order allows, so the seller must not deliver it.
        self.cli("buyer", *self.order("alice", 1, "--max-tokens", 1), code=1)
        self.until(lambda: "Refunded" in self.buyer_orders().values(), "refund")
        check("the slot is free again", {r["state"] for r in self.states().values()} == {"available"})
        return {}, {"buyer": 2}, 1

    def run_all(self) -> None:
        self.set_up()
        self.trial("two buyers, one slot, two sellers' programs", self.race)
        self.trial("the refused buyer tries again", self.later)
        self.trial("seller restarted during a reservation", self.restarted)
        self.trial("buyer and seller both gone", self.abandoned)
        self.trial("failure after payment", self.failed)


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main(ReservationRun, __doc__))
