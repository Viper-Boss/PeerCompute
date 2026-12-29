"""One command for the simulated spot checks and the exercise of appeals, with a report free of private data.
一条命令演练模拟抽检和争议申诉。

  uv run python scripts/dispute_nodes.py

SIMULATED: no model runs, all identities, reviewers and tokens are made up. Separate programs on this computer and a
new test chain, which is removed at the end. The report names no person, no order and no wording.
"""

import json
import shutil

from demo import free_port
from market_nodes import PRICE, main
from reservation_nodes import ReservationRun
from two_nodes import CONFIG, PROMPT, START

from peercompute.chain import Chain, Deployment
from peercompute.disputes import Register
from peercompute.procs import interrupt_on_termination, kill_tree

WORDS = {"alice": "alices private words", "buyer": "the buyers private words", "reviewer": "one reviewers private words",
         "second": "another reviewers private words", "rival": "the strangers private words"}
BUYER, SELLER, FEE = -125_000, 123_750, 1_250


def summary(report: dict) -> dict:
    """The study without its samples' digests and times."""
    return {k: v for k, v in report.items() if k not in ("seconds", "blind")} | {
        "blind": {name: {k: v for k, v in found.items() if k != "seconds"} for name, found in report["blind"].items()}}


class DisputeRun(ReservationRun):
    names = ("operator", *WORDS)
    scenarios = 7
    # Seven keys, as two buyers also try to appeal and get one as a seller; an admin token, the prompt, the answer and
    # what everybody wrote.
    secret_count = 10 + len(WORDS)
    readers = ("buyer", "alice")

    def set_up(self) -> None:
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        deployment = Deployment.load(operator / "deployment.json")
        roles = {"alice": "provider", "buyer": "buyer", "rival": "buyer", "reviewer": "dispute", "second": "dispute"}
        for name in roles:
            shutil.copy(operator / "deployment.json", self.nodes[name])
            (self.nodes[name] / "words.txt").write_text(WORDS[name], encoding="utf-8")
        self.plain = Chain(self.env["PEERCOMPUTE_RPC"], deployment)
        self.market = self.plain.market()
        self.parties = dict(zip(roles, self.together(*(
            lambda name=name, role=role: self.cli(name, role, "address").stdout.strip() for name, role in roles.items())),
            strict=True))
        for name, address in self.parties.items():
            self.cli("operator", "dev", "faucet", address, "--amount", START if name == "buyer" else 0)
        self.accounts = {n: self.parties[n] for n in ("alice", "buyer")} | {
            "maintenance": deployment.maintenance, "market contract": deployment.market, "register": deployment.disputes}
        (self.nodes["buyer"] / "prompt.txt").write_text(PROMPT, encoding="utf-8")
        (self.nodes["buyer"] / "trust.toml").write_text(
            f'environment = "test"\nreviewers = ["{self.parties["reviewer"]}", "{self.parties["second"]}"]\n', encoding="utf-8")
        self.ports, self.programs = {"alice": (public := free_port(), admin := free_port())}, {}
        (self.nodes["alice"] / "provider.toml").write_text(
            CONFIG.format(public=public, admin=admin, price=PRICE, model=self.model.url), encoding="utf-8")
        self.start_program("alice")
        self.wait_ready("alice")
        self.cli("alice", "market", "publish", "provider.toml", "chat", "--lifetime", 20 * 86400)

    # -- what everybody does ------------------------------------------------------------------------
    def enter(self, node: str, command: str, order: str, *options, code: int = 0, words: str = "words.txt"):
        done = self.cli(node, "dispute", command, order, "--text-file", words, *options, code=code)
        return json.loads(done.stdout) if code == 0 else done.stderr

    def seen(self, order: str, node: str = "buyer") -> dict:
        return json.loads(self.cli(node, "dispute", "show", order, *(("--verifiers", "trust.toml") if node == "buyer" else ())).stdout)

    def why(self) -> dict:
        return json.loads(self.cli("buyer", "market", "review", self.ref("alice"), "--verifiers", "trust.toml").stdout)

    def rejected_order(self, check) -> str:
        known = set(self.buyer_orders())
        order = self.delivered_without_decision(check, "alice", lambda: next(iter(set(self.buyer_orders()) - known), None))
        self.cli("buyer", "buyer", "fetch", order, "--wait", 30)
        self.cli("buyer", "buyer", "reject", order)
        return order

    def rpc(self, method: str, *values):
        return self.plain.w3.provider.make_request(method, list(values))["result"]

    # -- scenarios ----------------------------------------------------------------------------------
    def spot_checks(self, check):
        self.together(*(lambda n=n: self.cli(n, "check", "simulate", "--out", "checks.json", "--out", "checks.md") for n in ("buyer", "rival")))
        first, second = (json.loads((self.nodes[n] / "checks.json").read_text(encoding="utf-8")) for n in ("buyer", "rival"))
        check("the same seed gives the same result", summary(first) == summary(second))
        check("no sample is in both sets", first["samples"]["in_both"] == 0)
        signed = {r["scenario"]: (r["signature"], r["behaviour"]) for r in first["one_check_with_signatures"]}
        check("signature and behaviour are told apart", signed["substitute"] == ("consistent", "different")
              and signed["missing"][1] == "not enough evidence" and signed["changed after signing"][0] == "inconsistent")
        check("nothing claims a proof", not any(r["proves_model"] for r in first["one_check_with_signatures"]))
        self.results[-1]["study"] = {**summary(first), "seconds": first["seconds"]}
        return {}, {}, 0

    def appealed(self, check):
        self.first = order = self.rejected_order(check)
        self.before = self.why()
        refused = self.together(*(lambda a=a: self.enter(*a[:2], order, *a[2:], code=1) for a in (
            ("rival", "appeal"), ("buyer", "appeal"), ("reviewer", "review", "--position", 1))))
        check("strangers, the buyer and an early review refused", all("error: " in said for said in refused))
        said = self.enter("alice", "appeal", order)
        check("entered once", not said["already"] and self.enter("alice", "appeal", order)["already"])
        (self.nodes["alice"] / "other.txt").write_text("other words", encoding="utf-8")
        check("no second wording", "stays as it is" in self.enter("alice", "appeal", order, code=1, words="other.txt"))
        view = self.seen(order)
        check("tied to the events of the order", [e["event"] for e in view["original_events"]] == ["paid", "delivered", "rejected"]
              and view["status"] == "appealed" and len(view["entries"]) == 1)
        check("an appeal alone changes no score", self.why()["score"] == self.before["score"])
        return {"buyer": BUYER, "alice": SELLER, "maintenance": FEE}, {"buyer": 3}, 1

    def killed(self, check):
        """The program of the buyer dies after sending, before it hears that the entry was mined."""
        self.rpc("anvil_setIntervalMining", 0)
        self.rpc("evm_setAutomine", False)
        eth, me = self.plain.w3.eth, self.parties["buyer"]
        start = eth.get_transaction_count(me)
        process = self.start("buyer", "dispute", "answer", self.first, "--text-file", "words.txt", "--with-answer")
        self.wait_for(process, lambda: eth.get_transaction_count(me, "pending") > start, "answer")
        kill_tree(process)
        check("nothing is sent twice meanwhile", "still under way" in self.enter("buyer", "answer", self.first, "--with-answer", code=1))
        self.rpc("evm_setAutomine", True)
        self.rpc("evm_mine")
        self.rpc("anvil_setIntervalMining", 1)
        check("found after the restart", self.enter("buyer", "answer", self.first, "--with-answer")["already"])
        check("one entry", [e["entry"] for e in self.seen(self.first)["entries"]] == ["appeal", "answer"])
        return {}, {"buyer": 1}, 0

    def contradiction(self, check):
        order = self.first
        self.enter("reviewer", "review", order, "--position", 1)
        check("one review is enough for the second count", self.why()["rejections"]["disputes"]["left_out"] == 1)
        self.enter("second", "review", order, "--position", 2)
        view = self.seen(order)
        check("reviewers disagree", view["status"] == "reviewers disagree" and not view["second_count_leaves_it_out"])
        check("who trusts nobody sees no review", self.seen(order, "rival")["reviews_not_counted"] == 2)
        kept = self.nodes["buyer"] / ".peercompute" / "buyer" / "disputes" / f"{order}-answer.json"
        check("the buyer may repeat it unchanged", self.enter("buyer", "answer", order)["already"])
        honest, forged = self.nodes["reviewer"] / "given.json", self.nodes["reviewer"] / "forged.json"
        shutil.copy(kept, honest)
        said = json.loads(kept.read_text(encoding="utf-8"))
        forged.write_text(json.dumps({**said, "output": "another answer"}), encoding="utf-8")
        found = json.loads(self.cli("reviewer", "dispute", "examine", order, honest.name, forged.name).stdout)
        check("contradictory texts are recognised", found["answers"] == "contradictory" and not found["enough"]
              and [f["answer"] for f in found["findings"]] == ["the delivered one", "not the delivered one"])
        return {}, {}, 0

    def put_right(self, check):
        self.enter("second", "correct", self.first, "--position", 1)
        view, after = self.seen(self.first), self.why()
        check("the first review stays visible", [e["position"] for e in view["entries"] if e["position"]] == [
            "against the rejection", "for the rejection", "against the rejection"])
        disputes = after["rejections"]["disputes"]
        check("counted again without the rejection", view["status"] == "against the rejection" and disputes["left_out"] == 1
              and disputes["score_of_second_count"] > after["score"]["now"])
        check("score and order of the market as before", after["score"] == self.before["score"])
        check("the rejection stays on record", after["rejections"]["count"] == 1 and view["order_state"] == "rejected")
        return {}, {}, 0

    def replayed(self, check):
        register = Register(self.plain).contract
        [entry] = register.events.Appealed.get_logs(from_block=0)
        raw = self.rpc("eth_getRawTransactionByHash", "0x" + bytes(entry["transactionHash"]).hex())
        self.plain.w3.provider.make_request("eth_sendRawTransaction", [raw])
        self.rpc("evm_mine")
        check("the same transaction does not count again", len(register.events.Appealed.get_logs(from_block=0)) == 1)
        a, b = self.together(lambda: self.seen(self.first, "rival"), lambda: self.seen(self.first, "second"))
        check("two programs without records agree", {**a, "block": 0, "as_of": 0} == {**b, "block": 0, "as_of": 0})
        return {}, {}, 0

    def too_late(self, check):
        order = self.rejected_order(check)
        self.enter("alice", "appeal", order)
        self.advance(7 * 86400 + 60)
        check("no review after the time", "passed" in self.enter("reviewer", "review", order, "--position", 1, code=1))
        view = self.seen(order)
        check("silence decides nothing", view["status"] == "no review in time" and not view["second_count_leaves_it_out"])
        self.enter("buyer", "withdraw-rejection", order)
        view = self.seen(order)
        check("the buyer can still put it right", view["status"] == "rejection withdrawn" and view["order_state"] == "rejected")
        return {"buyer": BUYER, "alice": SELLER, "maintenance": FEE}, {"buyer": 4}, 1

    def run_all(self) -> None:
        self.set_up()
        self.trial("simulated spot checks", self.spot_checks)
        self.trial("rejected, appealed, strangers refused", self.appealed)
        self.trial("killed while entering", self.killed)
        self.trial("contradictory reviews and texts", self.contradiction)
        self.trial("review corrected, counted again", self.put_right)
        self.trial("replay and independent readers", self.replayed)
        self.trial("too late, and a withdrawn rejection", self.too_late)

    def secrets(self) -> list[str]:
        return [*super().secrets(), *WORDS.values()]


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main(DisputeRun, __doc__))
