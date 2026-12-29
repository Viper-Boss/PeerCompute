"""Acceptance run of nodes and the optional World ID check: a certified dear seller and a cheap one without a check.

  uv run python scripts/certified_nodes.py

SIMULATED: the persons are made up and the verifier is the test verifier. No request goes to World, and nothing
here shows that the real check works. Otherwise like `market_nodes.py`: separate programs on this computer.
"""

import json
import shutil

from demo import free_port, is_open
from market_nodes import FEE, NET, PRICE, MarketRun, main
from two_nodes import ANSWER, CONFIG, PROMPT, START

from peercompute.chain import Chain, Deployment
from peercompute.procs import interrupt_on_termination, kill_tree

CHEAP = PRICE - 1
CHEAP_NET = CHEAP - FEE
SELLERS = {"alice": PRICE, "bob": CHEAP}
NODE = """
[node]
id = "node-1"
pool = "rig-1"
gpu = "declared only"
gpu_count = 1
vram_gb = 24
engine = "stand-in"
"""


class CertifiedRun(MarketRun):
    names = ("operator", *SELLERS, "verifier", "buyer")
    scenarios = 7
    # Four keys, two admin tokens, prompt, answer, three secrets of the verifier, one nullifier, five parts of a proof.
    secret_count = 17

    def set_up(self) -> None:
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        deployment = Deployment.load(operator / "deployment.json")
        parties = {"alice": "provider", "bob": "provider", "verifier": "verifier", "buyer": "buyer"}
        for name in parties:
            shutil.copy(operator / "deployment.json", self.nodes[name])
        self.plain = Chain(self.env["PEERCOMPUTE_RPC"], deployment)
        self.market = self.plain.node_market()
        self.parties = dict(zip(parties, self.together(*(
            lambda name=name, role=role: self.cli(name, role, "address").stdout.strip()
            for name, role in parties.items())), strict=True))
        for name in self.parties:
            self.cli("operator", "dev", "faucet", self.parties[name], "--amount", START if name == "buyer" else 0)
        self.accounts = {**self.parties, "maintenance": deployment.maintenance,
                         "market contract": deployment.node_market, "contract without fee": deployment.escrow}
        (self.nodes["buyer"] / "prompt.txt").write_text(PROMPT, encoding="utf-8")
        (self.nodes["buyer"] / "trust.toml").write_text(
            f'environment = "test"\nverifiers = ["{self.parties["verifier"]}"]\n', encoding="utf-8")
        self.ports, self.programs = {n: (free_port(), free_port()) for n in SELLERS}, {}
        for name, price in SELLERS.items():
            public, admin = self.ports[name]
            config = CONFIG.format(public=public, admin=admin, price=price, model=self.model.url) + NODE
            (self.nodes[name] / "provider.toml").write_text(config, encoding="utf-8")
        self.together(*(lambda name=name: self.cli(name, "market", "register", "provider.toml") for name in SELLERS))
        for name in SELLERS:
            self.start_program(name)
        port = free_port()
        self.ports["verifier"] = (port,)
        self.verifier_url = f"http://127.0.0.1:{port}"
        (self.nodes["verifier"] / "verifier.toml").write_text(f'environment = "test"\nport = {port}\n', encoding="utf-8")
        self.programs["verifier"] = self.start("verifier", "verifier", "run", "verifier.toml")
        for name in SELLERS:
            self.wait_ready(name)
        self.wait_for(self.programs["verifier"], lambda: is_open(port), "verifier")
        self.together(*(lambda name=name: self.publish(name) for name in SELLERS))

    def offered(self, *options) -> list[tuple[str, str]]:
        """Seller and state of the check, in the order in which the buyer sees them."""
        found = json.loads(self.cli("buyer", "market", "list", *options).stdout)["listings"]
        names = {self.ref(name): name for name in SELLERS}
        return [(names[e["listing"]], e["operator_check"]["status"].split(" (")[0]) for e in found]

    def trusted(self, *options) -> list[tuple[str, str]]:
        return self.offered("--verifiers", "trust.toml", *options)

    def request(self, name: str) -> None:
        self.cli(name, "market", "certify-request", "provider.toml", "--verifier", self.verifier_url, "--out", "request.json")

    def submit(self, name: str, code: int = 0):
        return self.cli(name, "market", "certify-submit", "request.json", "result.json", "--verifier", self.verifier_url,
                        code=code)

    # -- scenarios ----------------------------------------------------------------------------------
    def without_check(self, check, new_order) -> None:
        check("cheapest first", self.trusted() == [("bob", "not certified"), ("alice", "not certified")])
        check("a seller without a check sells normally", ANSWER in self.cli("buyer", *self.order("bob")).stdout)

    def certified_first(self, check, new_order) -> None:
        self.request("alice")
        shutil.copy(self.nodes["alice"] / "request.json", self.nodes["verifier"])
        done = self.cli("verifier", "verifier", "simulate", "request.json", "--person", "made up", "--out", "result.json")
        check("the stand-in says what it is", "SIMULATED" in done.stdout)
        shutil.copy(self.nodes["verifier"] / "result.json", self.nodes["alice"])
        self.submit("alice")
        check("certified first, although dearer", self.trusted() == [("alice", "certified"), ("bob", "not certified")])
        check("shown as simulated", "SIMULATED" in self.cli("buyer", "market", "list", "--verifiers", "trust.toml").stdout)
        rows = self.compared()
        check("the comparison agrees", [r["seller"] for r in rows] == ["alice", "bob"] and rows[0]["score"] > rows[1]["score"])
        check("and calls it a mock", [r["identity_mode"] for r in rows] == ["mock", None])
        check("no meter, no judgement", {(r["risk"]["status"], r["risk"]["factor"]) for r in rows} == {("unknown", 1.0)})
        check("not above the budget", self.trusted("--max-price", CHEAP) == [("bob", "not certified")])
        check("no trust, no preference", [name for name, _ in self.offered()] == ["bob", "alice"])
        check("the buyer received the checked answer", ANSWER in self.cli("buyer", *self.order("alice")).stdout)

    def copied(self, check, new_order) -> None:
        shutil.copy(self.nodes["alice"] / "result.json", self.nodes["bob"])
        self.request("bob")
        self.submit("bob", code=1)
        shutil.copy(self.nodes["alice"] / "request.json", self.nodes["bob"])
        self.submit("bob", code=1)
        self.submit("alice", code=1)  # even the owner cannot use it twice
        check("nothing changed", self.trusted() == [("alice", "certified"), ("bob", "not certified")])

    def revoked(self, check, new_order) -> None:
        kill_tree(self.programs["verifier"])
        check("a statement outlives the verifier's program", self.trusted()[0] == ("alice", "certified"))
        node = self.plain.node_market().nodes.functions.nodeId(self.parties["alice"], self.plain.w3.keccak(text="node-1"))
        self.cli("verifier", "verifier", "revoke", "verifier.toml", "0x" + bytes(node.call()).hex())
        check("cheapest first again", self.trusted() == [("bob", "not certified"), ("alice", "revoked")])

    def no_verifier(self, check, new_order) -> None:
        check("the revoked seller sells without any verifier", ANSWER in self.cli("buyer", *self.order("alice")).stdout)

    def compared(self) -> list[dict]:
        found = json.loads(self.cli("buyer", "market", "compare", "--probe", "--verifiers", "trust.toml").stdout)["rows"]
        names = {self.ref(name): name for name in SELLERS}
        return [{**row, "seller": names[row["node"]]} for row in found]

    def busy(self, check, new_order) -> None:
        self.model.hold()
        buyer = self.start("buyer", *self.order("bob"))
        self.wait_for(buyer, self.model.entered.is_set, "buyer")
        check("a working node is shown as busy", {r["seller"]: r["state"] for r in self.compared()} == {
            "alice": "available", "bob": "busy"})
        check("and not offered", [name for name, _ in self.trusted()] == ["alice"])
        self.model.release()
        self.until(lambda: buyer.poll() is not None, "waiting buyer")

    def disputed(self, check, new_order) -> None:
        order_id = self.delivered_without_decision(check, "bob", new_order)
        self.cli("buyer", "buyer", "reject", order_id)
        [row] = [r for r in self.compared() if r["seller"] == "bob"]
        history = json.loads(self.cli("alice", "buyer", "history", row["hardware"]["node"]).stdout)
        [event] = history["adverse_events"]
        check("anybody finds the dispute", event["state"] == "Rejected" and row["rejections"] == 1)
        logs = self.market.escrow.events.Closed.get_logs(from_block=event["block"], to_block=event["block"])
        [log] = [entry for entry in logs if entry["logIndex"] == event["log_index"]]
        check("on the chain", "0x" + bytes(log["args"]["orderId"]).hex() == order_id)
        check("without naming the customer", self.parties["buyer"] not in json.dumps([row, history]))
        check("a better record comes before a lower price", [name for name, _ in self.trusted()] == ["alice", "bob"])

    def run_all(self) -> None:
        self.set_up()
        paid = dict(payments=1, inferences=1, buyer_transactions=3)
        alice = {"buyer": -PRICE, "alice": NET, "maintenance": FEE}
        self.scenario("no check at all", self.without_check, {"buyer": -CHEAP, "bob": CHEAP_NET, "maintenance": FEE},
                      "Settled", **paid)
        self.scenario("certified seller first", self.certified_first, alice, "Settled", **paid)
        self.scenario("copied or repeated result", self.copied, {})
        self.scenario("revoked, verifier stopped", self.revoked, {})
        self.scenario("trade without a verifier", self.no_verifier, alice, "Settled", **paid)
        self.scenario("busy node", self.busy, {"buyer": -CHEAP, "bob": CHEAP_NET, "maintenance": FEE}, "Settled", **paid)
        self.scenario("rejected order stays visible", self.disputed, {"buyer": -125_000, "bob": 123_750, "maintenance": 1_250},
                      "Rejected", **paid)

    def secrets(self) -> list[str]:
        home = self.nodes["verifier"] / ".peercompute" / "verifier" / "test"
        kept = [home / name for name in ("person-key", "simulated-app-key", "simulator-key")]
        result = self.nodes["alice"] / "result.json"
        proof = json.loads(result.read_text(encoding="utf-8"))["responses"][0] if result.exists() else {}
        return [*super().secrets(), *(p.read_text(encoding="utf-8").strip() for p in kept if p.exists()),
                *(value.removeprefix("0x") for value in (*proof.get("proof", ()), *filter(None, [proof.get("nullifier")])))]

    def everything_published(self) -> bytes:
        """Also as text, because keys and proofs would be published as bytes."""
        raw = super().everything_published()
        return raw + raw.hex().encode()


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main(CertifiedRun, __doc__))
