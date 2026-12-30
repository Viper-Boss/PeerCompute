"""Buyers and sellers as separate programs that count dishonestly, and what that gains them.
买卖双方各自独立运行，其中一方故意数错字数，看钱怎么分。

  uv run python scripts/usage_nodes.py --judge [--out FOLDER] [--keep] [--then "python scripts/JUDGE.py {out}"] [--json]

SIMULATED: a new local test chain, worthless tokens, a fixed text and no model. Every program has a folder and a key of
its own, and they meet only over HTTP on 127.0.0.1 and on the chain. Whoever lies is the normal program with one number
changed: see dishonest_seller.py and dishonest_buyer.py. Everybody else runs the program as it is.

For each order the folder of the run gets a folder of its own with two files. order.json holds what may be shown: what was
signed, what both sides counted, and the transactions. private.json holds the question, the texts and their salts, for whoever
wants to count again; it is deleted at the end unless you say --keep. The chain ends with the run, so whoever wants to read it
joins with --then: this command runs before that, once for each time you say it. --judge does so with the two judges that belong
here, which share no code with the programs of buyer and seller: recount.py counts the texts again, and usage_ledger.py checks the
signatures, the exits, the money and the largest loss of each side against the chain.

The report names no order, no question and no answer; what a --then command says stands in it as it is. It exits with 0 only if every order ended as it should.
"""

import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
from demo import free_port, is_open
from hall_nodes import Page
from market_nodes import run
from sample_model import samples
from streaming_nodes import INPUT, OUTPUT, StreamingRun
from two_nodes import CONFIG, START, Failed, describe

from peercompute import devchain
from peercompute.chain import Chain, Deployment
from peercompute.local import write_private
from peercompute.procs import interrupt_on_termination, spawn

HERE = Path(__file__).parent
QUESTION = "用量演练：你数到几？🧮"
STEP, MOST, PATIENCE, WINDOW, DELIVERY = 40, 160, 3, 600, 300
SAMPLE, REPEAT = "mixed", 5  # so often that the last segment is shorter than a step
TEXT = "".join(samples()[SAMPLE]["clusters"]) * REPEAT
SELLERS = {  # node: (in the market, its lies for one order after the other, how the model server cuts its text)
    "alice": (True, None, "odd:7"),
    "carol": (True, "more:7,step,limit,hidden:7,beyond", "graphemes"),
    "dan": (False, None, "codepoints"),
    "erin": (False, "step", "bytes")}
BUYERS = {"buyer": "honest", "ben": "fewer:9,unconfirmed,other-text,unconfirmed"}
JUDGES = [f'python "{(HERE / name).as_posix()}" {{out}} --json' for name in ("recount.py", "usage_ledger.py")]
WORDS = {"appeal": "made-up: everything arrived, and the last characters were read", "correction": "made-up: I miscounted"}

STARTUP_STAGES = frozenset({
    "start_chain",
    "copy_deployment",
    "party_address",
    "fund_parties",
    "start_sellers",
    "write_questions",
    "wait_sellers_ready",
    "publish_listings",
    "start_buyer_api",
    "start_buyer_hall",
    "start_seller_console",
    "unknown",
})

ERROR_KINDS = frozenset({
    "file_not_found",
    "permission_error",
    "timeout_error",
    "connection_error",
    "os_error",
    "json_error",
    "http_error",
    "value_error",
    "type_error",
    "key_error",
    "index_error",
    "attribute_error",
    "runtime_error",
    "unknown",
})

_ERROR_RULES = (
    (FileNotFoundError, "file_not_found"),
    (PermissionError, "permission_error"),
    (TimeoutError, "timeout_error"),
    (ConnectionError, "connection_error"),
    (OSError, "os_error"),
    (json.JSONDecodeError, "json_error"),
    (httpx.HTTPError, "http_error"),
    (ValueError, "value_error"),
    (TypeError, "type_error"),
    (KeyError, "key_error"),
    (IndexError, "index_error"),
    (AttributeError, "attribute_error"),
    (RuntimeError, "runtime_error"),
)


def classify_error(error: BaseException) -> str:
    """Map an unexpected exception to a fixed coarse category via isinstance only."""
    for exc_type, kind in _ERROR_RULES:
        if isinstance(error, exc_type):
            return kind if kind in ERROR_KINDS else "unknown"
    return "unknown"


class _StageUnexpected(Exception):
    """Carries only allowlisted stage, coarse kind, and optional two_nodes line across Run.together()."""

    def __init__(self, stage: str, kind: str, line: int | None):
        super().__init__("unexpected error")
        self.stage, self.kind, self.line = stage, kind, line


def price(answer: int) -> int:
    return (INPUT * len(QUESTION) + OUTPUT * answer) // 1000


def split(reported: int, sure: int | None) -> int:
    """What the seller gets before the fee if the buyer admits only `sure` (None: not even the question)."""
    least = 0 if sure is None else price(sure)
    return least + (price(reported) - least) // 2


class UsageRun(StreamingRun):
    names = ("operator", *SELLERS, *BUYERS)
    scenarios = 12
    # Six keys, four admin tokens, two keys of local addresses, the question, the text and two statements.
    secret_count = 16
    readers = ("buyer", "carol")
    buyers = tuple(BUYERS)

    @staticmethod
    def _in_stage(stage: str, action):
        fixed = stage if stage in STARTUP_STAGES else "unknown"
        try:
            return action()
        except (Failed, KeyboardInterrupt, _StageUnexpected):
            raise
        except Exception as error:
            orig_line = describe(error).get("line")
            raise _StageUnexpected(fixed, classify_error(error), orig_line) from None

    @staticmethod
    def _unexpected_stage_error(error: _StageUnexpected) -> Failed:
        base = describe(error)
        line = error.line if error.line is not None else base.get("line")
        stage = error.stage if error.stage in STARTUP_STAGES else "unknown"
        kind = error.kind if error.kind in ERROR_KINDS else "unknown"
        return Failed("unexpected error", stage, line=line, stage=stage, kind=kind)

    def set_up(self) -> None:
        try:
            self._set_up_stages()
        except _StageUnexpected as error:
            raise self._unexpected_stage_error(error) from None

    def _set_up_stages(self) -> None:
        self.open_ports, self.pages, self.judges = [], [], []
        self.starting, self.log_of = threading.Lock(), {}
        operator = self.nodes["operator"]

        def start_chain():
            chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
            self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
            deployment = Deployment.load(operator / "deployment.json")
            self.plain = Chain(self.env["PEERCOMPUTE_RPC"], deployment)
            self.market = self.plain.market()
            return deployment

        deployment = self._in_stage("start_chain", start_chain)

        def copy_deployment() -> None:
            for name in (*SELLERS, *BUYERS):
                shutil.copy(operator / "deployment.json", self.nodes[name])

        self._in_stage("copy_deployment", copy_deployment)
        addresses = self.together(*(
            lambda name=name: self._in_stage(
                "party_address",
                lambda n=name: self.cli(n, "buyer" if n in BUYERS else "provider", "address").stdout.strip(),
            )
            for name in (*SELLERS, *BUYERS)))
        self.parties = dict(zip((*SELLERS, *BUYERS), addresses, strict=True))

        def fund_parties() -> None:
            for name, address in self.parties.items():
                devchain.faucet(self.env["PEERCOMPUTE_RPC"], deployment, address, START if name in BUYERS else 0)

        self._in_stage("fund_parties", fund_parties)
        self.accounts = {**self.parties, "maintenance": deployment.maintenance, "contracts": None}
        self.contracts = [c.deployment.escrow for c in self.plain.by_use()]

        def start_sellers() -> None:
            self.ports, self.programs = {n: (free_port(), free_port()) for n in SELLERS}, {}
            for name in SELLERS:
                self.start_seller(name)

        self._in_stage("start_sellers", start_sellers)

        def write_questions() -> None:
            for name in BUYERS:
                (self.nodes[name] / "question.txt").write_text(QUESTION, encoding="utf-8")

        self._in_stage("write_questions", write_questions)

        def wait_sellers_ready() -> None:
            for name in SELLERS:
                self.wait_ready(name)

        self._in_stage("wait_sellers_ready", wait_sellers_ready)
        self.together(*(lambda n=n: self._in_stage("publish_listings", lambda node=n: self.publish(node)) for n in ("alice", "carol")))
        self.api, self.hall, self.console = {}, {}, {}

        def page(shown: dict, node: str, *command) -> None:
            shown[node] = Page(self.beside(), node, *command)

        def local_address(node: str) -> None:
            self.api[node] = self.start_buyer(node)

        self.together(*(lambda n=n: self._in_stage("start_buyer_api", lambda node=n: local_address(node)) for n in BUYERS),
                      *(lambda n=n: self._in_stage("start_buyer_hall", lambda node=n: page(self.hall, node, "market", "hall", "--no-wallet")) for n in BUYERS),
                      *(lambda n=n: self._in_stage("start_seller_console", lambda node=n: page(self.console, node, "provider", "console", "--admin-port", self.ports[node][1])) for n in ("alice", "carol")))

    # -- programs -----------------------------------------------------------------------------------
    def start(self, node: str, *parts, prefix=None):
        """prefix: of a script of this folder instead of the normal program. Two may start side by side."""
        with self.starting:
            if prefix is None:
                process = super().start(node, *parts)
            else:
                self.logs.append(path := self.folder / f"{len(self.logs)}-{node}.log")
                with open(path, "w", encoding="utf-8") as log:
                    process = spawn([sys.executable, str(HERE / prefix), *map(str, parts)], cwd=self.nodes[node], env=self.env,
                                    stdout=log, stderr=subprocess.STDOUT)
                self.processes.append(process)
            self.log_of[process.pid] = self.logs[-1]
            return process

    def beside(self) -> SimpleNamespace:
        """For a page, which finds its log by its number: a list of its own, as others are started at the same time."""
        logs = []

        def start(*parts):
            process = self.start(*parts)
            logs.append(self.log_of[process.pid])
            return process
        return SimpleNamespace(logs=logs, pages=self.pages, start=start, wait_for=self.wait_for)

    def start_seller(self, name: str) -> None:
        (public, admin), (market, lies, pieces) = self.ports[name], SELLERS[name]
        config = CONFIG.replace("[server]", "[server]\nrequests_per_minute = 6000").replace("[offer]", f"[offer]\nreview_window = {WINDOW}\n"
                                                                                           f"delivery_window = {DELIVERY}")
        (self.nodes[name] / "provider.toml").write_text(config.format(public=public, admin=admin, price=250_000, model=self.start_model(name, pieces)) + f"""
[metered]
input_price = {INPUT}
output_price = {OUTPUT}
max_output_chars = {MOST}
step_chars = {STEP}
confirm_wait = {PATIENCE}
""", encoding="utf-8")
        command = ["provider", "run", "provider.toml", *(["--market"] if market else [])]
        self.programs[name] = self.start(name, "--orders", lies, *command, prefix="dishonest_seller.py") if lies else self.start(name, *command)

    def start_model(self, name: str, pieces: str) -> str:
        """Its own model server for each seller, so that everybody gets the text in other pieces."""
        port = free_port()
        self.open_ports.append(port)
        server = self.start(name, "--port", port, "--sample", SAMPLE, "--repeat", REPEAT, "--pieces", pieces,
                             "--record", "written.json", prefix="sample_model.py")
        self.wait_for(server, lambda: is_open(port), "model server")
        return f"http://127.0.0.1:{port}/v1"

    def written(self, seller: str) -> dict:
        """What the model server says that it sent last. Neither the seller nor the buyer is asked."""
        said = json.loads((self.nodes[seller] / "written.json").read_text(encoding="utf-8"))
        return {"written": said["written"], "pieces": said["pieces"]}

    def start_buyer(self, name: str) -> httpx.Client:
        port = free_port()
        self.open_ports.append(port)
        program = self.start(name, "--orders", BUYERS[name], "--signed", "signed.jsonl",
                              "market", "api", "--max-spend", price(MOST), "--budget", START, "--port", port,
                             prefix="dishonest_buyer.py")
        self.wait_for(program, lambda: is_open(port), "local address")
        key = (self.nodes[name] / ".peercompute/buyer/api-key").read_text(encoding="utf-8").strip()
        return httpx.Client(base_url=f"http://127.0.0.1:{port}/v1", headers={"authorization": f"Bearer {key}"}, trust_env=False, timeout=90)

    # -- what a buyer does ----------------------------------------------------------------------------
    def ask(self, buyer: str, seller: str) -> httpx.Response:
        return self.api[buyer].post("/chat/completions", headers={"idempotency-key": f"order-{len(self.results)}"}, json={
            "model": "auto", "messages": [{"role": "user", "content": QUESTION}],
            "peercompute": {"listing": self.ref(seller), "max_output_chars": MOST, "billing": "metered", "steps_only": True}})

    def own(self, *parts) -> dict:
        """The command `own` of dishonest_buyer.py, for what no command of the normal program does."""
        done = subprocess.run([sys.executable, str(HERE / "dishonest_buyer.py"), "--signed", "signed.jsonl", "own", "--rpc", self.env["PEERCOMPUTE_RPC"],
                               *map(str, parts)], cwd=self.nodes["buyer"], env=self.env, capture_output=True, encoding="utf-8",
                              timeout=self.left("own order"))
        if done.returncode:
            raise Failed("wrong exit code", "own order", exit_code=done.returncode)
        return json.loads(done.stdout)

    # -- one order --------------------------------------------------------------------------------------
    def money(self) -> dict:
        found = {n: self.plain.balance(a) for n, a in self.accounts.items() if a}
        return found | {"contracts": sum(map(self.plain.balance, self.contracts))}

    def measure(self) -> dict:
        return {}

    def funded(self) -> list:
        return [(c, "0x" + bytes(e["args"]["orderId"]).hex(), "0x" + bytes(e["transactionHash"]).hex())
                for c in self.plain.by_use() for e in c.escrow.events.Funded.get_logs(from_block=0)]

    def trial(self, name: str, seller: str, buyer: str, action, end: str, gross, lie: dict | None = None, rule: str = "staged",
              asks=None) -> None:
        """`asks` buys (over the local address of the buyer unless said otherwise). `action(check, order, said)` decides and may
        return exports for the evidence. `gross(length)` is what the seller has to get before the fee."""
        number, began = len(self.results) + 1, time.monotonic()
        self.results.append(result := {"name": name, "passed": False, "rule": rule, "market": SELLERS[seller][0], "seller": seller, "buyer": buyer,
                                       "maintenance_fee": 0, "checks": {}, "says": {}})

        def check(what: str, passed) -> None:
            result["checks"][what] = bool(passed)
            if not passed:
                raise Failed("check failed", what)

        before, known = self.money(), {o for _, o, _ in self.funded()}
        self.signed_before = len(self.signed(buyer))
        said = asks() if asks else self.ask(buyer, seller)
        new = [f for f in self.funded() if f[1] not in known]
        check("one order, one payment", len(new) == 1)
        contract, order, payment = new[0]
        case = action(check, order, said)
        chain_says = self.until(lambda: (o := contract.order(order)).state in ("Settled", "Rejected", "Refunded") and o, "end of the order")
        text = self.written(seller)
        record = json.loads((self.nodes[buyer] / ".peercompute/buyer" / {"staged": "staged", "metered": "streams"}[rule] / f"{order}.json").read_text(encoding="utf-8"))
        receipt = record["end"] or self.kept_by(seller, order)  # what never reached the buyer, only the seller has
        length = len(text["written"])
        delivered = chain_says.state != "Refunded"
        changes = {n: v - before[n] for n, v in self.money().items()}
        due = gross(length)
        fee = due // 100 if SELLERS[seller][0] else 0
        result |= {
            "state": chain_says.state, "written": length, "arrived": len(record["text"]), "reported": chain_says.output_units if delivered else None,
            "confirmed": getattr(chain_says, "confirmed_output", None) if delivered else None,
            "price_of_what_arrived": price(len(record["text"])) if delivered else 0, "balance_changes": changes, "maintenance_fee": changes["maintenance"],
            "seconds": round(time.monotonic() - began, 1)}
        check("final state", chain_says.state == end)
        check("what arrived is the start of what was written", text["written"].startswith(record["text"]))
        check("balance changes", changes == {n: {buyer: -due, seller: due - fee, "maintenance": fee}.get(n, 0) for n in changes})
        check("nothing lost or made", sum(changes.values()) == 0)
        closings = contract.escrow.events.Closed.get_logs(argument_filters={"orderId": order}, from_block=0)
        check("one ending", len(closings) == 1)
        self.keep(number, name, {
            "scenario": name, "rule": rule, "market": SELLERS[seller][0], "order": order, "chain_id": 31337, "rpc": self.env["PEERCOMPUTE_RPC"],
            "escrow": contract.deployment.escrow, "offer": record["offer"], "progress": [s["signed"] for s in self.signed(buyer)[self.signed_before:]],
            "receipt": {k: v for k, v in receipt.items() if k != "output_salt"}, "counted": {
                "seller": {"input": chain_says.input_units, "output": chain_says.output_units} if delivered else None,
                "buyer": result["says"]["buyer"].get("counted")},
            "lie": lie and {**lie, "characters": lie["characters"](length) if callable(lie["characters"]) else lie["characters"]},
            "payment": payment, "closing": "0x" + bytes(closings[0]["transactionHash"]).hex(), "end": chain_says.state, "case": case,
        }, {
            "prompt": QUESTION, "arrived": record["text"], **text, "output_salt": receipt["output_salt"],
            "prompt_salt": record["sent"]["prompt_salt"], "request": record["sent"]["request"]})
        result["passed"] = True

    def kept_by(self, seller: str, order: str) -> dict:
        with closing(sqlite3.connect((self.nodes[seller] / ".peercompute/provider/orders.sqlite").as_uri() + "?mode=ro", uri=True)) as records:
            return json.loads(records.execute("SELECT ended FROM staged WHERE id=?", (order,)).fetchone()[0])

    def signed(self, buyer: str) -> list[dict]:
        path = self.nodes[buyer] / "signed.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def keep(self, number: int, name: str, shown: dict, private: dict) -> None:
        folder = self.out / f"{number:02}-{re.sub('[^a-z0-9]+', '-', name.lower()).strip('-')}"
        folder.mkdir()
        write_private(folder / "private.json", json.dumps(private, ensure_ascii=False))
        text = json.dumps(shown, ensure_ascii=False, indent=1)
        if any(s in text for s in (*self.secrets(), private["prompt"], private["written"], private["prompt_salt"], private["output_salt"]) if s not in WORDS.values()):
            raise Failed("check failed", "nothing private in the evidence")
        (folder / "order.json").write_text(text + "\n", encoding="utf-8")

    # -- what the programs say ---------------------------------------------------------------------------
    def hear(self, said: dict, seller: str, order: str, buyer: str | None = None) -> dict:
        """The words of both programs about one order. buyer: whose page is asked for the case; None outside the market."""
        words = self.results[-1]["says"]
        words["buyer"] = {k: said.get(k) for k in ("counted", "reported", "count_differs", "confirmed", "answer", "finish", "actions")}
        for which in ("counted", "reported", "confirmed"):
            if words["buyer"][which]:
                words["buyer"][which] = {k: words["buyer"][which][k] for k in ("input", "output")}
        if seller in self.console:
            status = self.console[seller]("state")["status"]
        else:
            status = json.loads(self.cli(seller, "provider", "status", "--admin-port", self.ports[seller][1]).stdout)
        rows = [r for kind in ("staged", "metered") for r in (status.get(kind) or {}).get("orders", ()) if r["order"] == order]
        # An order that was given back is no longer in the list of the seller.
        words["seller"] = {k: rows[0].get(k) for k in ("state", "output_units", "confirmed_units", "finish")} if rows else {"state": "not listed"}
        if buyer:
            for who, page in (("buyer", self.hall[buyer](f"orders/{order}/case")), ("seller", self.console[seller]("case", {"order": order}))):
                words[who]["question"] = page["question"]
                words[who]["findings"] = [f"{f['kind']}: {f['code']}" + (f" {f['characters']}" if "characters" in f else "") for f in page["findings"]]
        return words

    def view(self, buyer: str, order: str) -> dict:
        return next(o for o in self.api[buyer].get("/orders").json()["orders"] if o["order"] == order)

    def decide(self, buyer: str, order: str, action: str) -> dict:
        said = self.api[buyer].post(f"/orders/{order}/{action}")
        if said.status_code != 200:
            raise Failed("check failed", action, status=said.status_code)
        return said.json()

    def exports(self, buyer: str, seller: str, order: str) -> dict:
        return {"buyer": self.hall[buyer](f"orders/{order}/case/evidence", {"with_answer": False}),
                "seller": self.console[seller]("case-evidence", {"order": order, "with_answer": False})}

    # -- both honest, or the seller lies -------------------------------------------------------------------
    def by_api(self, buyer: str, seller: str, action: str, differs: bool, finds: dict | None = None):
        def act(check, order, said):
            check("answered", said.status_code == 200)
            seen = self.view(buyer, order)
            check("the buyer's program says whether the counts differ", seen["count_differs"] == differs and ("dispute" in seen["actions"]) == differs)
            self.decide(buyer, order, action)
            words = self.hear(seen, seller, order, buyer)
            for who, wanted in (finds or {}).items():
                check(f"what the page of the {who} says", set(wanted) <= set(words[who]["findings"]))
        return act

    def by_itself(self, seller: str, differs: bool):
        def act(check, order, said):
            check("the buyer's program says whether the counts differ", said["count_differs"] == differs and ("dispute" in said["actions"]) == differs)
            self.hear(said, seller, order)
        return act

    def buys_itself(self, seller: str, action: str, *options):
        url = f"http://127.0.0.1:{self.ports[seller][0]}"
        return lambda: self.own(*options, url, self.parties[seller], "question.txt", MOST, action)

    def files_exchanged(self, check, order, said):
        self.by_api("buyer", "carol", "dispute", True, {w: ["breach: counted_too_much 7"] for w in ("buyer", "seller")})(check, order, said)
        files = self.hall["buyer"](f"orders/{order}/case/evidence", {"with_answer": True})["files"]
        other = self.console["alice"]("case-check", {"order": order, "files": files})
        check("a third program finds the same in the file of the buyer", [f["code"] for f in other["findings"] if f["kind"] == "breach"] == ["counted_too_much"]
              and all(f["fits"] for f in other["files"]))

    # -- the buyer lies -------------------------------------------------------------------------------------
    def corrected(self, check, order, said):
        """The buyer counts fewer, the seller appeals, and the buyer takes the objection back. The money stays as it was."""
        self.by_api("ben", "alice", "dispute", True, {"seller": ["claim: only_the_sellers_count 9"]})(check, order, said)
        before = self.money()
        self.console["alice"]("appeal", {"order": order, "entry": "appeal", "text": WORDS["appeal"], "agreed": True})
        check("the buyer sees the appeal", self.hall["ben"](f"orders/{order}/case")["status"] == "appealed")
        (self.nodes["ben"] / "words.txt").write_text(WORDS["correction"], encoding="utf-8")
        self.cli("ben", "dispute", "withdraw-rejection", order, "--text-file", "words.txt")
        page = self.console["alice"]("case", {"order": order})
        check("the seller sees the correction", (page["status"], page["question"]) == ("rejection withdrawn", "corrected"))
        check("no words of the other side", [e.get("text") for e in page["timeline"] if e["what"] == "rejection-withdrawal"] == [None])
        check("an appeal and a correction move no money", self.money() == before)
        self.results[-1]["says"]["seller"]["after_the_correction"] = page["question"]
        return self.exports("ben", "alice", order)

    def last_not_confirmed(self, silent: bool):
        def act(check, order, said):
            seen = self.view("ben", order)
            check("all was read, and the last segment not confirmed", seen["counted"]["output"] == seen["reported"]["output"]
                  and 0 < seen["reported"]["output"] - seen["confirmed"]["output"] < STEP)
            if silent:
                self.advance(WINDOW + 5)
                self.until(lambda: self.view("ben", order)["state"] == "Settled", "claim by the seller")
            else:
                self.decide("ben", order, "reject")
            left = seen["reported"]["output"] - seen["confirmed"]["output"]
            words = self.hear(seen, "alice", order, "ben")
            check("the seller's page names what nobody confirmed", f"claim: only_the_sellers_count {left}" in words["seller"]["findings"])
        return act

    def other_text(self, check, order, said):
        answers = {s["seller"] for s in self.signed("ben")[self.signed_before:]}
        self.results[-1]["says"]["answers"] = sorted(answers)
        answers -= {"over"}  # the last try can come when the seller has just stopped to wait
        check("the seller's program refuses the confirmation", answers == {"other_text"})
        seen = self.view("ben", order)
        check("nothing beyond one step was handed out", (seen["finish"], seen["counted"]["output"], seen["confirmed"]["output"]) == ("unconfirmed", STEP, 0))
        self.decide("ben", order, "reject")
        self.hear(seen, "alice", order, "ben")["seller"]["to_the_confirmation"] = sorted(answers)

    # -- counts that do not fit to what was signed ------------------------------------------------------------
    def signed_otherwise(self, check, order, said):
        seen = self.view("buyer", order)
        check("the buyer's program refuses the receipt", seen["answer"] == "bad")
        self.decide("buyer", order, "dispute")
        words = self.hear(seen, "carol", order, "buyer")
        check("both pages name it", all("breach: other_count_signed" in words[w]["findings"] for w in ("buyer", "seller")))
        words["buyer"]["problems"] = json.loads((self.nodes["buyer"] / f".peercompute/buyer/staged/{order}.json").read_text(encoding="utf-8"))["problems"]

    def ask_beside(self) -> tuple:
        """Without waiting for the answer to the caller, which comes only when the order is over."""
        pool = ThreadPoolExecutor(1)
        known, job = len(self.funded()), pool.submit(self.ask, "buyer", "carol")
        pool.shutdown(wait=False)
        self.until(lambda: len(self.funded()) > known, "payment")
        return job

    def beyond_the_step(self, check, order, job):
        contract = self.market.staged()
        log = self.log_of[self.programs["carol"].pid]
        self.until(lambda: f"delivery pending order={order}" in log.read_text(encoding="utf-8"), "refusal by the contract")
        check("the contract takes no such count", contract.order(order).state == "Funded")
        self.advance(DELIVERY + 5)
        self.until(lambda: contract.order(order).state == "Refunded", "refund")
        said = job.result(self.left("answer to the caller"))
        check("the caller gets no answer", said.status_code != 200)
        words = self.hear(self.view("buyer", order), "carol", order, "buyer")
        words["buyer"]["error"] = said.json()["error"]["code"]

    def run_all(self) -> None:
        self.set_up()

        def seller_adds(characters):
            return {"by": "seller", "what": "reports more than it wrote", "characters": characters}

        def buyer_hides(what, characters):
            return {"by": "buyer", "what": what, "characters": characters}

        def last(length):
            return length % STEP

        old = ("--market", "--rule", "metered")
        self.trial("both honest, market", "alice", "buyer", self.by_api("buyer", "alice", "confirm", False), "Settled", price)
        self.trial("both honest, direct", "dan", "buyer", self.by_itself("dan", False), "Settled", price, asks=self.buys_itself("dan", "confirm"))
        self.trial("seller reports more, market", "carol", "buyer", self.files_exchanged, "Rejected", lambda n: split(n + 7, n), seller_adds(7))
        self.trial("seller reports as much as it can, market", "carol", "buyer", self.by_api("buyer", "carol", "dispute", True), "Rejected",
                   lambda n: split(n + STEP, n), seller_adds(STEP))
        self.trial("seller reports as much as it can, direct", "erin", "buyer", self.by_itself("erin", True), "Rejected",
                   lambda n: split(n + STEP, n), seller_adds(STEP), asks=self.buys_itself("erin", "dispute"))
        self.trial("buyer counts fewer", "alice", "ben", self.corrected, "Rejected", lambda n: split(n, n - 9),
                   buyer_hides("counts fewer than arrived", 9))
        self.trial("last segment not confirmed, then rejected", "alice", "ben", self.last_not_confirmed(False), "Rejected",
                   lambda n: split(n, n - last(n)), buyer_hides("read all and did not confirm the last segment", last))
        self.trial("earlier rule, seller reports the limit", "carol", "buyer", self.by_itself("carol", True), "Rejected",
                   lambda n: split(MOST, n), seller_adds(lambda n: MOST - n), rule="metered", asks=self.buys_itself("carol", "dispute", *old))
        self.trial("buyer confirms another text", "alice", "ben", self.other_text, "Rejected", lambda n: split(STEP, None),
                   buyer_hides("confirms the digest of another text", 0))
        self.trial("seller signs one count and reports another", "carol", "buyer", self.signed_otherwise, "Rejected", lambda n: split(n + 7, n),
                   {"by": "seller", "what": "signs one count and reports a larger one", "characters": 7})
        self.trial("last segment not confirmed, then silent", "alice", "ben", self.last_not_confirmed(True), "Settled", price,
                   buyer_hides("read all, did not confirm the last segment and says nothing", last))
        self.trial("seller reports more than one step beyond the confirmation", "carol", "buyer", self.beyond_the_step, "Refunded", lambda n: 0,
                   seller_adds(STEP + 1), asks=self.ask_beside)
        for number, command in enumerate(self.then, 1):
            self.judge(number, command)

    def judge(self, number: int, command: str) -> None:
        """Somebody else's program, which gets the folder and nothing more. The chain is still there for it."""
        words = [w.replace("{out}", str(self.out)) for w in shlex.split(command)]
        words[0] = sys.executable if words[0] in ("python", "python3") else words[0]
        done = subprocess.run(words, env=self.env, capture_output=True, encoding="utf-8", timeout=self.left("--then"))
        try:
            said = json.loads(done.stdout)
        except ValueError:
            said = None  # what it prints is not repeated, as it could show a text
        self.judges.append({"number": number, "name": Path(words[1]).name if len(words) > 1 else None, "exit_code": done.returncode, "report": said})

    # -- afterwards -----------------------------------------------------------------------------------------
    def secrets(self) -> list[str]:
        if not hasattr(self, "nodes"):
            return []
        files = [p for node in self.nodes.values() for name in ("test-key", "admin-token", "api-key") for p in node.rglob(name)]
        return [*(p.read_text(encoding="utf-8").strip().removeprefix("0x") for p in files), QUESTION, TEXT, *WORDS.values()]


def exercise(out: Path, timeout: float, then: list[str]) -> dict:
    made = []

    class Kept(UsageRun):
        def __init__(self, *args):
            super().__init__(*args)
            self.out, self.then = out, then
            made.append(self)

    began = time.monotonic()
    report = run(timeout, Kept)
    report["seconds"] = round(time.monotonic() - began, 1)
    judges = getattr(made[0], "judges", []) if made else []
    if judges:
        report["judges"] = judges
    report["passed"] = report["passed"] and len(judges) == len(then) and not any(j["exit_code"] for j in judges)
    if any(s in json.dumps(report, ensure_ascii=False) for s in (QUESTION, TEXT, *WORDS.values())):
        return {"passed": False, "error": {"category": "private data in the report"}}
    return report


def table(report: dict) -> str:
    lines = [f"{'order':58} {'ends':9} {'came':>5} {'report':>6} {'conf.':>5} {'worth':>7} {'buyer pays':>10} {'seller gets':>11} {'fee':>5}"]
    for r in report["scenarios"]:
        if "balance_changes" not in r:
            lines.append(f"{r['name']:58} not finished")
            continue
        money = r["balance_changes"]
        shown = [r["reported"], r["confirmed"]]
        lines.append(f"{r['name']:58} {r['state']:9} {r['arrived']:5} {shown[0] if shown[0] is not None else '-':>6} {shown[1] if shown[1] is not None else '-':>5}"
                     f" {r['price_of_what_arrived']:7} {-money[r['buyer']]:10} {money[r['seller']]:11} {r['maintenance_fee']:5}")
    for judge in report.get("judges", []):
        lines.append(f"judge {judge['name']}: " + ("agrees" if judge["exit_code"] == 0 else "DOES NOT AGREE"))
        lost = [o["losses"] for o in (judge["report"] or {}).get("orders", ()) if isinstance(o, dict) and o.get("losses")]
        lines += [f"    most that a {side} lost by what the other side said: {max(o[side]['lost'] for o in lost)}, and never more than the rule allows"
                  for side in ("buyer", "seller") if lost and judge["exit_code"] == 0]
    return "\n".join([*lines, "passed" if report["passed"] else "FAILED: " + json.dumps(report["error"])])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, help="new or empty folder for the evidence; without it nothing is kept")
    parser.add_argument("--keep", action="store_true", help="also keep the private files with the question and the texts")
    parser.add_argument("--then", action="append", default=[], metavar="COMMAND", help="run this on the evidence while the chain is still there; {out} is the folder")
    parser.add_argument("--judge", action="store_true", help="have both independent judges look at the evidence, as --then does")
    parser.add_argument("--json", action="store_true", help="the whole report instead of a table")
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as place:
        out = (options.out or Path(place)).resolve()
        out.mkdir(parents=True, exist_ok=True)
        if any(out.iterdir()):
            parser.error("--out is not empty")
        try:
            report = exercise(out, options.timeout, JUDGES * options.judge + options.then)
        except (Exception, KeyboardInterrupt) as error:
            report = {"passed": False, "error": describe(error), "scenarios": []}
        finally:
            if not options.keep:
                for path in out.glob("*/private.json"):
                    os.unlink(path)
    print(json.dumps(report, indent=2) if options.json else table(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
