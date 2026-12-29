"""Rehearsal with made-up measurements: normal output, too much of it, and none known, seen by a buyer.

  uv run python scripts/evidence_nodes.py

SIMULATED: no meter exists and nothing is measured. This shows only what a buyer's programs would make of signed
statements. Separate programs on this computer and a new test chain whose clock is moved forward by a day.
"""

import json
import shutil

from demo import free_port
from market_nodes import FEE, NET, PRICE, main
from reservation_nodes import ReservationRun
from two_nodes import ANSWER, CONFIG, PROMPT, START

from peercompute.chain import Chain, Deployment
from peercompute.procs import interrupt_on_termination, kill_tree

SELLERS, HOUR = ("alice", "bob"), 3600
NODE = """
[node]
id = "node-1"
pool = "{pool}"
gpu = "declared only"
gpu_count = {cards}
vram_gb = 24
engine = "stand-in"
"""


class EvidenceRun(ReservationRun):
    names = ("operator", *SELLERS, "meter", "stranger", "buyer", "rival")
    scenarios = 7
    secret_count = 10  # six keys, two admin tokens, the prompt and the answer

    def set_up(self) -> None:
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        deployment = Deployment.load(operator / "deployment.json")
        roles = {"alice": "provider", "bob": "provider", "meter": "meter", "stranger": "meter", "buyer": "buyer", "rival": "buyer"}
        for name in roles:
            shutil.copy(operator / "deployment.json", self.nodes[name])
        self.plain = Chain(self.env["PEERCOMPUTE_RPC"], deployment)
        self.market = self.plain.node_market()
        self.parties = dict(zip(roles, self.together(*(
            lambda name=name, role=role: self.cli(name, role, "address").stdout.strip() for name, role in roles.items())),
            strict=True))
        for name in (*SELLERS, "buyer"):
            self.cli("operator", "dev", "faucet", self.parties[name], "--amount", START if name == "buyer" else 0)
        self.accounts = {n: self.parties[n] for n in (*SELLERS, "buyer")} | {
            "maintenance": deployment.maintenance, "market contract": deployment.node_market}
        (self.nodes["buyer"] / "prompt.txt").write_text(PROMPT, encoding="utf-8")
        (self.nodes["buyer"] / "trust.toml").write_text(
            f'environment = "test"\nmeters = ["{self.parties["meter"]}"]\n', encoding="utf-8")
        self.ports, self.programs = {n: (free_port(), free_port()) for n in SELLERS}, {}
        for name in SELLERS:
            self.configure(name)
        self.together(*(lambda name=name: self.publish(name) for name in SELLERS))
        self.advance(26 * HOUR)

    def configure(self, name: str, pool: str = "rig-1", cards: int = 1) -> None:
        public, admin = self.ports[name]
        config = CONFIG.format(public=public, admin=admin, price=PRICE, model=self.model.url)
        (self.nodes[name] / "provider.toml").write_text(config + NODE.format(pool=pool, cards=cards), encoding="utf-8")
        self.cli(name, "market", "register", "provider.toml")

    def publish(self, name: str, listing: str = "chat") -> None:
        self.cli(name, "market", "publish", "provider.toml", listing, "--lifetime", 5 * 24 * HOUR)

    def measured(self, seller: str, times: float, hours: int, by: str = "meter") -> str:
        """Made up by the program of a meter and carried to the buyer, as by mail."""
        name = f"{by}-{seller}-{times}-{hours}.json"
        node = "0x" + bytes(self.market.nodes.functions.nodeId(
            self.parties[seller], self.plain.w3.keccak(text="node-1")).call()).hex()
        self.cli(by, "meter", "simulate", node, "--times", times, "--hours", hours, "--out", name)
        shutil.copy(self.nodes[by] / name, self.nodes["buyer"])
        return name

    def seen(self, *files) -> tuple[list[tuple[str, float]], dict[str, dict], dict]:
        """Listings with their factor, best first, and what the page is made of."""
        report = json.loads(self.cli("buyer", "market", "compare", "--verifiers", "trust.toml", *(
            part for file in files for part in ("--evidence", file))).stdout)
        names = {self.parties[s]: s for s in SELLERS}
        rows = {}
        for row in report["rows"]:
            seller, listing = row["node"].split("/")
            rows[f"{names[seller]}/{listing}"] = row
        return [(name, row["risk"]["factor"]) for name, row in rows.items()], rows, report["evidence"]

    # -- scenarios ----------------------------------------------------------------------------------
    def missing(self, check):
        _, rows, _ = self.seen()
        check("unknown, so no judgement", {(r["evidence"]["status"], r["risk"]["factor"]) for r in rows.values()} == {
            ("unknown", 1.0)})
        few = self.measured("alice", 2.3, 2)
        _, rows, _ = self.seen(few)
        check("two hours are not enough", rows["alice/chat"]["risk"]["factor"] == 1
              and len(rows["alice/chat"]["evidence"]["above_capacity"]) == 2)
        return {}, {}, 0

    def normal(self, check):
        self.usual = [self.measured(name, 0.8, 24) for name in SELLERS]
        _, rows, account = self.seen(*self.usual)
        check("a full day known", {r["evidence"]["complete_hours"] for r in rows.values()} == {24} and account["used"] == 48)
        check("no change of the score", all(r["score"] == r["raw"] for r in rows.values()))
        return {}, {}, 0

    def too_much(self, check):
        before, _, _ = self.seen(self.usual[1])
        self.burst = self.measured("alice", 2.3, 3)
        after, rows, account = self.seen(self.burst, self.usual[1])
        why = rows["alice/chat"]["evidence"]
        check("score lowered", why["factor"] == 0.35 and why["score_after"] < why["score_before"] == rows["alice/chat"]["raw"])
        check("with the hours that count", [h["ratio"] for h in why["above_capacity"]] == [2.3] * 3)
        check("and listed last", after[-1] == ("alice/chat", 0.35) and {n for n, _ in before} == {n for n, _ in after})
        check("marked as made up", account["simulated"] and why["simulated"])
        check("the other seller is not touched", rows["bob/chat"]["risk"]["factor"] == 1)
        self.cli("buyer", "market", "compare", "--verifiers", "trust.toml", "--evidence", self.burst, "--html", "page.html")
        page = (self.nodes["buyer"] / "page.html").read_text(encoding="utf-8")
        check("on the page, too", '"simulated":true' in page and self.parties["buyer"] not in page)
        return {}, {}, 0

    def stranger(self, check):
        file = self.measured("bob", 3, 5, by="stranger")
        _, rows, account = self.seen(file, self.burst, self.burst)
        check("a stranger's statement does not count", rows["bob/chat"]["risk"]["factor"] == 1
              and account["ignored"] == {"meter not trusted": 5, "repeated": 3})
        return {}, {}, 0

    def walk_away(self, check):
        self.configure("alice", cards=8)
        self.publish("alice")
        _, rows, _ = self.seen(self.burst)
        check("another configuration does not help", rows["alice/chat"]["risk"]["factor"] == 0.35)
        self.configure("alice", pool="another-rig", cards=8)
        self.publish("alice", "fresh")
        _, rows, _ = self.seen(self.burst)
        check("nor another pool and name", rows["alice/fresh"]["risk"]["factor"] == 0.35
              and rows["alice/fresh"]["evidence"]["earlier_pool"])
        return {}, {}, 0

    def put_right(self, check):
        """The seller objects, the meter finds its mistake and takes it back; what was said stays readable."""
        (self.nodes["alice"] / "words.txt").write_text(PROMPT, encoding="utf-8")
        shutil.copy(self.nodes["meter"] / self.burst, self.nodes["alice"])
        self.cli("alice", "market", "object", "--reason", 1, "--text-file", "words.txt", "--evidence", self.burst,
                 "--out", "objected.json")
        for name in ("meter", "buyer"):
            shutil.copy(self.nodes["alice"] / "objected.json", self.nodes[name])

        def review(file):
            return json.loads(self.cli("buyer", "market", "review", f"{self.parties['alice']}/fresh",
                                       "--verifiers", "trust.toml", "--evidence", file).stdout)

        before = review("objected.json")
        check("an objection alone changes nothing", before["capacity"]["factor"] == 0.35 and len(before["objections"]) == 3)
        self.cli("stranger", "meter", "address")
        shutil.copy(self.nodes["alice"] / "objected.json", self.nodes["stranger"])
        self.cli("stranger", "meter", "correct", "objected.json", "--reason", 1, "--out", "corrected.json", code=1)
        self.cli("meter", "meter", "correct", "objected.json", "--reason", 1, "--out", "corrected.json")
        shutil.copy(self.nodes["meter"] / "corrected.json", self.nodes["buyer"])
        after = review("corrected.json")
        check("the score is back", (after["capacity"]["factor_before_corrections"], after["capacity"]["factor"]) == (0.35, 1.0)
              and after["score"]["now"] == before["score"]["steps"][0]["score"])
        check("the record is kept", len(after["corrections"]) == 3 and "corrected" in after["findings"])
        both = json.dumps([before, after])
        text = (self.nodes["buyer"] / "corrected.json").read_text(encoding="utf-8")
        check("no words and no buyers", PROMPT not in both + text and self.parties["buyer"] not in both)
        return {}, {}, 0

    def still_sells(self, check):
        """A warning for the buyer, not a ban."""
        for name in SELLERS:
            self.start_program(name)
        for name in SELLERS:
            self.wait_ready(name)
        order = self.order("alice")
        order[2] = f"{self.parties['alice']}/fresh"
        check("bought all the same", ANSWER in self.cli("buyer", *order).stdout)
        for name in SELLERS:
            kill_tree(self.programs[name])
        return {"buyer": -PRICE, "alice": NET, "maintenance": FEE}, {"buyer": 3}, 1

    def run_all(self) -> None:
        self.set_up()
        self.trial("nothing or too little known", self.missing)
        self.trial("normal output all day", self.normal)
        self.trial("too much output", self.too_much)
        self.trial("stranger and repetition", self.stranger)
        self.trial("new configuration, pool and name", self.walk_away)
        self.trial("objection and correction", self.put_right)
        self.trial("a flagged node still sells", self.still_sells)


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main(EvidenceRun, __doc__))
