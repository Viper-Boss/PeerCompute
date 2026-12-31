"""Acceptance run: a buyer node and a seller node on this computer, including interruptions of either side.

  uv run python scripts/two_nodes.py

Starts a test chain, a seller, separate buyer programs and a counting stand-in for a model server, all on
127.0.0.1 with free ports. Each node has its own working folder, key, order records and copy of the contract
addresses; they share nothing but loopback HTTP and the test chain.

Prints a JSON report of fixed words, numbers and true or false: never what a program or an exception said,
because that could contain private data. Exits with 0 only if every scenario passed and everything started
here is gone again.
One computer, no real model: this does not show that two computers on different networks can trade.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from demo import CLI, answers, free_port, is_open
from gated_model import GatedModel

import peercompute
from peercompute.chain import Chain, Deployment
from peercompute.procs import interrupt_on_termination, kill_tree, spawn, stop

START, PRICE = 5_000_000, 250_000
PROMPT, ANSWER = "acceptance-prompt-7f3a", "acceptance-answer-c41d"
NOTHING = {"buyer": 0, "seller": 0, "escrow": 0}
PAID = {"buyer": -PRICE, "seller": PRICE, "escrow": 0}
CONFIG = """
[server]
public_port = {public}
admin_port = {admin}
[offer]
price = {price}
[terms]
model = "stand-in, no real model"
revision = "none"
weights_sha256 = "none"
quantization = "none"
license = "none"
backend = "openai"
max_prompt_chars = 200
max_output_tokens = 64
[backend]
url = "{model}"
model = "stand-in"
"""


ORDER_STATES = ("Funded", "Delivered", "Settled", "Rejected", "Refunded")
JOURNAL_STATES = ("quoted", "running", "done", "closed", "failed", "refunded")


class Failed(Exception):
    """Carries only words written in these scripts or in the program, so that it can be reported as it is.

    Categories: check failed, timeout, program ended early, wrong exit code, seller unreachable. Besides these the report knows
    "interrupted" and "unexpected error"."""

    def __init__(self, category: str, step: str, **more: int | str | None):
        super().__init__(category)
        self.details = {"category": category, "step": step, **more}


def reason(stderr: str | None) -> str:
    """Why a command line program refused, as far as these words stand in the program itself: a seller or a system may have added more."""
    said = next((line[7:] for line in reversed((stderr or "").splitlines()) if line.startswith("error: ")), "")
    program = "".join(path.read_text(encoding="utf-8") for path in Path(peercompute.__file__).parent.glob("*.py"))
    words = said[:200].split(" ")
    while words and " ".join(words) not in program:
        words.pop()
    if len(words) < 2:
        return "not known"
    kind = re.search(r": ([A-Z][A-Za-z]*(?:Timeout|Error))$", said)
    return " ".join(words) + (f" {kind[1]}" if kind and words[-1].endswith(":") else "")


# A seller that says nothing for three seconds right before the payment is not paid. On a busy computer that happens to one that is well.
SILENT = ("provider unreachable: ReadTimeout", "provider unreachable: ConnectTimeout")


def describe(error: BaseException) -> dict:
    if isinstance(error, Failed):
        return error.details
    if isinstance(error, KeyboardInterrupt):
        return {"category": "interrupted"}
    here = [f.lineno for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).name == Path(__file__).name]
    return {"category": "unexpected error", "line": here[-1] if here else None}


class Run:
    names = ("operator", "seller", "buyer")

    def __init__(self, folder: Path, timeout: float):
        self.folder, self.stop_at, self.timeout = folder, time.monotonic() + timeout, timeout
        self.processes, self.logs, self.results = [], [], []
        self.model = GatedModel(ANSWER)
        self.chain_port, self.public, self.admin = free_port(), free_port(), free_port()
        self.url = f"http://127.0.0.1:{self.public}"
        self.nodes = {name: folder / name for name in self.names}
        for node in self.nodes.values():
            node.mkdir()
        # Nothing from the caller's environment may redirect a node, or its traffic, elsewhere.
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PEERCOMPUTE_")}
        self.env |= {"PYTHONUTF8": "1", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
                     "PEERCOMPUTE_RPC": f"http://127.0.0.1:{self.chain_port}", "PEERCOMPUTE_WALLETS": str(folder / "wallets")}

    # -- running things -----------------------------------------------------------------------------
    def left(self, what: str) -> float:
        left = self.stop_at - time.monotonic()
        if left <= 0:
            raise Failed("timeout", what)
        return left

    @staticmethod
    def together(*readings) -> list:
        """Independent programs side by side: each needs about a second just to start."""
        with ThreadPoolExecutor() as pool:
            return [job.result() for job in [pool.submit(reading) for reading in readings]]

    def until(self, ready, what: str):
        while not (result := ready()):
            self.left(what)
            time.sleep(0.1)
        return result

    def cli(self, node: str, *parts, code: int = 0) -> subprocess.CompletedProcess:
        """One command line program, run to its end in the folder of its node."""
        name = " ".join(map(str, parts[:2]))
        try:
            done = subprocess.run([*CLI, *map(str, parts)], cwd=self.nodes[node], env=self.env,
                                  capture_output=True, encoding="utf-8", timeout=self.left(name))
        except subprocess.TimeoutExpired:
            raise Failed("timeout", name) from None
        if done.returncode != code:
            raise Failed("wrong exit code", name, exit_code=done.returncode, expected=code, reason=reason(done.stderr))
        return done

    def ask_sellers(self, node: str, *parts, gone=(), tries: int = 4) -> dict:
        """The answer of `market list` or `market compare --probe`, once every seller except `gone` has said something.

        One that is silent for three seconds is shown as unreachable, which on a busy computer happens to one that is well. So it is
        asked again, a few times. If it stays silent, that is an error of its own: it must not pass for a seller that is paused,
        withdrawn or no longer certified. All of that stands in the first answer, and nothing is asked again because of it."""
        for _ in range(tries):
            found = json.loads(self.cli(node, "market", *parts).stdout)
            silent = {e["listing"] for e in found.get("not_taking_orders", ()) if e["now"] == "unreachable"}
            silent |= {r["node"] for r in found.get("rows", ()) if r["state"] == "unreachable"}
            if silent <= set(gone):
                return found
        raise Failed("seller unreachable", f"market {parts[0]}", asked=tries)

    def start(self, node: str, *parts) -> subprocess.Popen:
        path = self.folder / f"{len(self.logs)}-{node}.log"
        self.logs.append(path)
        with open(path, "w", encoding="utf-8") as log:
            process = spawn([*CLI, *map(str, parts)], cwd=self.nodes[node], env=self.env,
                            stdout=log, stderr=subprocess.STDOUT)
        self.processes.append(process)
        return process

    def wait_for(self, process: subprocess.Popen, ready, what: str) -> None:
        def check():
            if process.poll() is not None:
                raise Failed("program ended early", what, exit_code=process.returncode)
            return ready()

        self.until(check, what)

    def start_buying(self, node: str, *order) -> subprocess.Popen:
        """A buyer's program in the background, once the model has its question. If it refused to pay a seller that was silent, the
        order is made once more, as a person would. Its record says that this is safe: it is written before a payment, and removed
        only if it is certain that nothing was paid. An allowance that is there already is used and not made again."""
        records = lambda: {path.name for path in (self.nodes[node] / ".peercompute" / "buyer" / "orders").glob("0x*.json")}  # noqa: E731
        before = records()
        for again in range(3):
            buying = self.start(node, *order)
            try:
                self.wait_for(buying, self.model.entered.is_set, "buyer")
                return buying
            except Failed as failed:
                if failed.details["category"] != "program ended early":
                    raise
                failed.details["reason"] = reason(self.logs[-1].read_text(encoding="utf-8", errors="replace"))
                if again == 2 or failed.details["reason"] not in SILENT or records() != before:
                    raise
                if self.results:
                    self.results[-1]["ordered_again"] = again + 1

    # -- the two nodes ------------------------------------------------------------------------------
    def set_up(self) -> None:
        operator, seller, buyer = self.nodes.values()
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        for node in (seller, buyer):
            shutil.copy(operator / "deployment.json", node)
        self.chain = Chain(self.env["PEERCOMPUTE_RPC"], Deployment.load(operator / "deployment.json"))
        self.seller, self.buyer = self.together(
            lambda: self.cli("seller", "provider", "address").stdout.strip(),
            lambda: self.cli("buyer", "buyer", "address").stdout.strip())
        self.cli("operator", "dev", "faucet", self.seller, "--amount", 0)
        self.cli("operator", "dev", "faucet", self.buyer, "--amount", START)
        config = CONFIG.format(public=self.public, admin=self.admin, price=PRICE, model=self.model.url)
        (seller / "provider.toml").write_text(config, encoding="utf-8")
        (buyer / "prompt.txt").write_text(PROMPT, encoding="utf-8")
        self.start_seller()

    def start_seller(self) -> None:
        self.provider = self.start("seller", "provider", "run", "provider.toml")
        # The owner's port opens in a thread of its own, sometimes after the public one.
        self.wait_for(self.provider, lambda: answers(self.url + "/v0/info") and is_open(self.admin), "seller")

    def buy(self, *options) -> list:
        return ["buyer", "buy", self.url, "--prompt-file", "prompt.txt", "--max-tokens", 32, "--yes",
                *(options or ("--max-spend", PRICE, "--seller", self.seller))]

    def buyer_orders(self) -> dict:
        """What the buyer's own records and the chain say, as a new buyer program reports it."""
        return {o["order"]: o["state"] for o in json.loads(self.cli("buyer", "buyer", "orders").stdout)}

    def buyer_status(self, order_id: str) -> tuple[str, list[str]]:
        """State and possible next steps, as `buyer status` in a new program reports them."""
        view = json.loads(self.cli("buyer", "buyer", "status", order_id).stdout)
        return view["state"], [step["command"].split()[1] for step in view["next_steps"]]

    def seller_status(self) -> dict:
        status = json.loads(self.cli("seller", "provider", "status", "--admin-port", self.admin).stdout)
        orders = {state: int(status["orders"][state]) for state in JOURNAL_STATES if state in status["orders"]}
        return {"balance": int(status["balance"]), "orders": orders, "paused": bool(status["paused"])}

    # -- measuring ----------------------------------------------------------------------------------
    def measure(self) -> dict:
        events = self.chain.escrow.events
        eth = self.chain.w3.eth
        return {
            "balances": {"buyer": self.chain.balance(self.buyer), "seller": self.chain.balance(self.seller),
                         "escrow": self.chain.balance(self.chain.deployment.escrow)},
            "inferences": self.model.calls,
            "payments": len(events.Funded.get_logs(from_block=0)),
            "closings": len(events.Closed.get_logs(from_block=0)),
            "buyer_transactions": eth.get_transaction_count(self.buyer),
        }

    def scenario(self, name: str, action, state, changes: dict, inferences, payments, closings, buyer_transactions):
        """`closings` counts every way an order can end: settled, rejected or refunded."""
        result = {"name": name, "passed": False, "state": None, "checks": {}}
        self.results.append(result)
        began, before = time.monotonic(), self.measure()
        orders, status = self.together(self.buyer_orders, self.seller_status)
        known = set(orders)
        journal = status["orders"]
        checks = result["checks"]

        def check(what: str, passed: bool) -> None:
            checks[what] = bool(passed)
            if not passed:
                raise Failed("check failed", what)

        try:
            action(check, lambda: next(iter(set(self.buyer_orders()) - known), None))
            new = {i: s for i, s in self.buyer_orders().items() if i not in known}
            check("number of new orders in the buyer's records", len(new) == (state is not None))
            if state:
                order_id, seen = next(iter(new.items()))
                result["state"] = seen if seen in ORDER_STATES else "unknown"
                check("state seen by the buyer", result["state"] == state)
                check("state on chain", self.chain.order(order_id).state == state)
                final = "closed" if state == "Settled" else "refunded"
                # The seller's journal follows the chain with its next sweep.
                self.until(lambda: self.seller_status()["orders"].get(final, 0) == journal.get(final, 0) + 1,
                           "seller's journal")
                checks["seller's journal shows the order as " + final] = True
        finally:
            after = self.measure()
            result["balance_changes"] = {who: after["balances"][who] - before["balances"][who] for who in NOTHING}
            for what in ("inferences", "payments", "closings", "buyer_transactions"):
                result[what] = after[what] - before[what]
            result["seconds"] = round(time.monotonic() - began, 1)
        check("balance changes", result["balance_changes"] == changes)
        result["seller_view"] = self.seller_status()
        check("balance seen by the seller", result["seller_view"]["balance"] == after["balances"]["seller"])
        expected = {"inferences": inferences, "payments": payments, "closings": closings,
                    "buyer_transactions": buyer_transactions}
        for what, number in expected.items():
            check(f"{what} = {number}", result[what] == number)
        result["passed"] = True

    # -- scenarios ----------------------------------------------------------------------------------
    def purchase(self, check, new_order) -> None:
        done = self.cli("buyer", *self.buy())
        check("the buyer received the answer", ANSWER in done.stdout)
        check("consistency checks", "consistency checks: passed" in done.stdout)

    def refused(self, *options, reason: str):
        def action(check, new_order) -> None:
            done = self.cli("buyer", *self.buy(*options), code=1)
            check("refused for the expected reason", reason in done.stderr)
            allowance = self.chain.token.functions.allowance(self.buyer, self.chain.deployment.escrow).call()
            check("nothing authorised", allowance == 0)

        return action

    def interrupted_buyer(self, check, new_order) -> None:
        self.model.hold()
        buyer = self.start_buying("buyer", *self.buy())
        kill_tree(buyer)
        order_id = new_order()
        check("a new buyer program finds the order in its records", order_id is not None)
        check("still running when the buyer was killed", self.buyer_status(order_id) == ("Funded", ["fetch"]))
        self.model.release()
        self.until(lambda: self.buyer_orders()[order_id] == "Delivered", "delivery")
        sent = self.measure()["buyer_transactions"]
        check("status shows the choices after delivery",
              self.buyer_status(order_id) == ("Delivered", ["fetch", "confirm", "reject"]))
        for number in ("first", "second"):
            fetched = self.cli("buyer", "buyer", "fetch", order_id, "--wait", 30).stdout
            check(f"{number} fetch returned the checked answer",
                  ANSWER in fetched and "consistency checks: passed" in fetched)
        check("fetching sent no transaction", self.measure()["buyer_transactions"] == sent)
        self.cli("buyer", "buyer", "confirm", order_id)
        self.cli("buyer", "buyer", "confirm", order_id, code=1)
        checked = self.measure()["buyer_transactions"] - sent
        check("a second confirm is refused without a transaction", checked == 1)

    def interrupted_seller(self, check, new_order) -> None:
        self.model.hold()
        buyer = self.start_buying("buyer", *self.buy())
        kill_tree(self.provider)
        order_id = new_order()
        check("paid and still unanswered when the seller was killed", self.buyer_orders()[order_id] == "Funded")
        calls = self.model.calls
        self.start_seller()
        self.until(lambda: self.model.calls > calls or self.buyer_orders()[order_id] != "Funded", "refund")
        check("no second inference after the restart", self.model.calls == calls)
        self.until(lambda: buyer.poll() is not None, "waiting buyer")
        check("the waiting buyer was told and gave up", buyer.returncode == 1)
        check("status shows that nothing is left to do", self.buyer_status(order_id) == ("Refunded", []))
        self.model.release()

    def run_all(self) -> None:
        self.set_up()
        settled = dict(state="Settled", changes=PAID, inferences=1, payments=1, closings=1, buyer_transactions=3)
        nothing = dict(state=None, changes=NOTHING, inferences=0, payments=0, closings=0, buyer_transactions=0)
        self.scenario("purchase", self.purchase, **settled)
        self.scenario("wrong seller", self.refused("--max-spend", PRICE, "--seller", self.buyer,
                                                   reason="unexpected seller"), **nothing)
        self.scenario("limit below the price", self.refused("--max-spend", PRICE - 1, "--seller", self.seller,
                                                            reason="above the limit"), **nothing)
        self.scenario("buyer killed during inference", self.interrupted_buyer, **settled)
        self.scenario("seller killed during inference", self.interrupted_seller, state="Refunded", changes=NOTHING,
                      inferences=1, payments=1, closings=1, buyer_transactions=2)
        self.scenario("purchase after the seller's restart", self.purchase, **settled)

    # -- afterwards ---------------------------------------------------------------------------------
    def secrets(self) -> list[str]:
        private = [self.nodes["seller"] / ".peercompute/provider/test-key",
                   self.nodes["seller"] / ".peercompute/provider/admin-token",
                   self.nodes["buyer"] / ".peercompute/buyer/test-key"]
        found = [p.read_text(encoding="utf-8").strip().removeprefix("0x") for p in private if p.exists()]
        return [*found, PROMPT, ANSWER]

    def separate(self) -> bool:
        """Each node holds only its own kind of records, and its own key."""
        seller, buyer = ({p.name for p in self.nodes[n].rglob("*")} for n in ("seller", "buyer"))
        return ("orders.sqlite" in seller and "orders.sqlite" not in buyer and "orders" in buyer
                and "orders" not in seller and self.seller != self.buyer)

    def stop_all(self) -> dict:
        self.model.release()  # a seller waiting for an answer could not stop politely
        killed = sum(not stop(process) for process in reversed(self.processes))
        self.model.close()
        ports = (self.chain_port, self.public, self.admin, self.model.port)
        return {"programs_that_had_to_be_killed": killed, "ports_still_open": sum(map(is_open, ports))}


SCENARIOS = 6


def run(timeout: float) -> dict:
    report = {
        "scope": "one computer, loopback only, test tokens, no real model; two computers were not tested",
        "price": PRICE,
        "passed": False,
        "error": None,
    }
    secrets, text = [], ""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        node_run = Run(Path(name), timeout)
        try:
            node_run.run_all()
            report["nodes_are_separate"] = node_run.separate()
        except (Exception, KeyboardInterrupt) as error:
            running = [r["name"] for r in node_run.results if not r["passed"]]
            report["error"] = {"scenario": running[-1] if running else None, **describe(error)}
        finally:
            cleanup = node_run.stop_all()
            secrets = node_run.secrets()
            # The buyer's own output is the answer, so only what the seller and the chain wrote is searched.
            text = "".join(p.read_text(encoding="utf-8") for p in node_run.logs if "buyer" not in p.name)
    report["scenarios"] = node_run.results
    # Clean of both keys, the admin token, the prompt and the answer. All five must be known to check this.
    report["seller_log_is_clean"] = len(secrets) == 5 and not any(secret in text for secret in secrets)
    report["cleanup"] = {**cleanup, "temporary_folder_removed": not Path(name).exists()}
    report["passed"] = (
        report["error"] is None
        and len(node_run.results) == SCENARIOS and all(r["passed"] for r in node_run.results)
        and report.get("nodes_are_separate", False) and report["seller_log_is_clean"]
        and report["cleanup"] == {"programs_that_had_to_be_killed": 0, "ports_still_open": 0,
                                  "temporary_folder_removed": True}
    )
    if any(secret in json.dumps(report, ensure_ascii=False) for secret in secrets):
        return {"passed": False, "error": {"category": "private data in the report"}}
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    timeout = parser.parse_args().timeout
    try:
        report = run(timeout)
    except (Exception, KeyboardInterrupt) as error:  # while preparing or cleaning up; no traceback either
        report = {"passed": False, "error": describe(error)}
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
