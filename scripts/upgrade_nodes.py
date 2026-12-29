"""Acceptance run of an upgrade and of the way back, with the real programs of an earlier version.

  uv run python scripts/upgrade_nodes.py
  uv run python scripts/upgrade_nodes.py --old af4d387

The earlier version is taken from the history of this repository. Its programs and those of this version are separate
processes on one new test chain with worthless tokens. First all four pairs of buyer and seller trade. Then a seller and
a buyer of the earlier version, with orders in every state, are moved to this version, with the program killed after each
step, back to the earlier version, and forward again.
One computer, no real model, no foreign implementation.
"""

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import httpx
from demo import CLI, answers, free_port, is_open
from two_nodes import ANSWER, CONFIG, PRICE, PROMPT, START, Failed, Run, describe

from peercompute.chain import FORMATS, Chain, Deployment
from peercompute.devchain import find_anvil
from peercompute.local import load_or_create_key
from peercompute.metered import MeteredBuyer
from peercompute.procs import interrupt_on_termination, kill_tree, spawn, stop

OLD = "709e59c"  # the snapshot of the market that the upgrade manual names
ROOT = Path(__file__).resolve().parents[1]
FEE = PRICE // 100
HALF = PRICE - PRICE // 2
INPUT, OUTPUT, LONGEST = 100_000, 400_000, 100
BY_USE = (INPUT * len(PROMPT) + OUTPUT * len(ANSWER)) // 1000
METERED = f"\n[metered]\ninput_price = {INPUT}\noutput_price = {OUTPUT}\nmax_output_chars = 200\n"
STEPS = ("copied", "backed up", "rehearsed", "changed", "migrated")

# The buyer's side up to a chosen point, with the code of whichever version runs it.
TRADE = """
import sys
from pathlib import Path
from peercompute.buyer import BuyerService
from peercompute.chain import Chain, Deployment
from peercompute.devchain import find_anvil
from peercompute.local import load_or_create_key
rpc, url, price, question, until = sys.argv[1:]
home = Path(".peercompute/buyer")
chain = Chain(rpc, Deployment.load(Path("deployment.json")), load_or_create_key(home)).market()
buyer = BuyerService(chain, home)
offer = buyer.request_offer(url, int(price))
if until == "quoted":
    Path("quote.json").write_text(offer.model_dump_json())
    print("quoted")
    raise SystemExit
done = buyer.fund(url, offer, question, 32)
print(done.order_id, flush=True)
if until != "paid":
    buyer.collect(done, wait=60)
"""
PAY_QUOTE = """
import sys
from pathlib import Path
from peercompute.buyer import BuyerService
from peercompute.chain import Chain, Deployment
from peercompute.devchain import find_anvil
from peercompute.local import load_or_create_key
from peercompute.protocol import Offer
rpc, url, question = sys.argv[1:]
home = Path(".peercompute/buyer")
chain = Chain(rpc, Deployment.load(Path("deployment.json")), load_or_create_key(home)).market()
buyer = BuyerService(chain, home)
print(buyer.fund(url, Offer.model_validate_json(Path("quote.json").read_text()), question, 32).order_id)
"""
KILLED_AT = """
import os, sys
from pathlib import Path
from peercompute import upgrade
from peercompute.chain import Chain, Deployment
from peercompute.devchain import find_anvil
from peercompute.local import load_or_create_key
rpc, home, where = sys.argv[1:]
home, file = Path(home), Path("deployment.json")
upgrade.run(home, Chain(rpc, Deployment.load(file), load_or_create_key(home)), file, lambda name: name == where and os._exit(9))
"""
DIRECT = ("old-direct", "new-direct")  # without the market and its fee
SELLERS, BUYERS = ("old-seller", "new-seller", *DIRECT), ("old-buyer", "new-buyer")
HOMES = {**dict.fromkeys(SELLERS, ".peercompute/provider"), **dict.fromkeys(BUYERS, ".peercompute/buyer")}


def source(revision: str, folder: Path) -> Path:
    made = subprocess.run(["git", "archive", "--format=tar", revision, "src"], cwd=ROOT, capture_output=True)
    if made.returncode:
        raise Failed("the earlier version is not in this copy of the repository", "git archive")
    with tarfile.open(fileobj=io.BytesIO(made.stdout)) as tar:
        tar.extractall(folder, filter="data")
    return folder / "src"


class UpgradeRun(Run):
    names = ("operator", "new-operator", *SELLERS, *BUYERS)
    scenarios = 5

    def __init__(self, folder: Path, timeout: float, revision: str):
        super().__init__(folder, timeout)
        # The earlier programs find the test chain program by the search path, because it is not next to their source.
        self.old = {"PYTHONPATH": str(source(revision, folder / "earlier")),
                    "PATH": os.pathsep.join((str(Path(find_anvil()).parent), self.env.get("PATH", "")))}
        self.version = {n: self.old if n == "operator" or n.startswith("old-") else {} for n in self.names}
        self.ports = {n: (free_port(), free_port()) for n in SELLERS}
        self.programs, self.api = {}, None

    # -- running programs of either version ---------------------------------------------------------
    def _run(self, node: str, command: list, code: int, name: str) -> subprocess.CompletedProcess:
        try:
            done = subprocess.run([*map(str, command)], cwd=self.nodes[node], env=self.env | self.version[node],
                                  capture_output=True, encoding="utf-8", timeout=self.left(name))
        except subprocess.TimeoutExpired:
            raise Failed("timeout", name) from None
        if done.returncode != code:
            raise Failed("wrong exit code", name, exit_code=done.returncode, expected=code)
        return done

    def cli(self, node: str, *parts, code: int = 0) -> subprocess.CompletedProcess:
        return self._run(node, [*CLI, *parts], code, " ".join(map(str, parts[:2])))

    def python(self, node: str, script: str, *parts, code: int = 0) -> str:
        return self._run(node, [sys.executable, "-c", script, self.rpc, *parts], code, "script").stdout.strip()

    def start(self, node: str, *parts, command=CLI) -> subprocess.Popen:
        path = self.folder / f"{len(self.logs)}-{node}.log"
        self.logs.append(path)
        with open(path, "w", encoding="utf-8") as log:
            process = spawn([*command, *map(str, parts)], cwd=self.nodes[node], env=self.env | self.version[node],
                            stdout=log, stderr=subprocess.STDOUT)
        self.processes.append(process)
        return process

    def url_of(self, seller: str) -> str:
        return f"http://127.0.0.1:{self.ports[seller][0]}"

    def start_program(self, seller: str) -> None:
        self.programs[seller] = self.start(seller, "provider", "run", "provider.toml", *([] if seller in DIRECT else ["--market"]))
        self.wait_for(self.programs[seller], lambda: answers(self.url_of(seller) + "/v0/info"), "seller")

    def stop_program(self, seller: str) -> None:
        if not stop(self.programs[seller]):
            raise Failed("had to be killed", "seller")

    def trade(self, buyer: str, seller: str, question: str, until: str) -> str:
        return self.python(buyer, TRADE, self.url_of(seller), PRICE, question, until)

    def set_up(self) -> None:
        self.rpc = self.env["PEERCOMPUTE_RPC"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        first = self.nodes["operator"] / "deployment.json"
        self.wait_for(chain, first.exists, "test chain")
        names = set(json.loads(first.read_text(encoding="utf-8")))
        self.format = max(f for f, group in FORMATS.items() if set(group) <= names)
        # The chain and the first contracts are those of the earlier version. This one adds what is new.
        shutil.copy(first, self.nodes["new-operator"] / "earlier.json")
        self.cli("new-operator", "dev", "extend", "deployment.json", "--deployment", "earlier.json")
        for node in (*SELLERS, *BUYERS):
            shutil.copy((self.nodes["operator"] if self.version[node] else self.nodes["new-operator"]) / "deployment.json", self.nodes[node])
        self.deployment = Deployment.load(self.nodes["new-operator"] / "deployment.json")
        self.chain = Chain(self.rpc, self.deployment).market()
        found = self.together(*(lambda n=n: self.cli(n, "provider" if n in SELLERS else "buyer", "address").stdout.strip()
                                for n in (*SELLERS, *BUYERS)))
        self.parties = dict(zip((*SELLERS, *BUYERS), found, strict=True))
        for node, address in self.parties.items():
            self.cli("operator", "dev", "faucet", address, "--amount", START if node in BUYERS else 0)
        for node in SELLERS:
            public, admin = self.ports[node]
            config = CONFIG.format(public=public, admin=admin, price=PRICE, model=self.model.url).replace(
                "[offer]\n", "[offer]\nquote_ttl = 300\n") + (METERED if node == "new-seller" else "")
            (self.nodes[node] / "provider.toml").write_text(config, encoding="utf-8")
        self.together(*(lambda n=n: self.start_program(n) for n in SELLERS))
        self.together(*(lambda n=n: self.cli(n, "market", "publish", "provider.toml", "chat") for n in SELLERS if n not in DIRECT))
        info = httpx.get(self.url_of("old-seller") + "/v0/info", trust_env=False).json()
        self.reserves = "reservations" in info  # whether the earlier version can keep a slot before the payment

    # -- measuring ----------------------------------------------------------------------------------
    def money(self) -> dict[str, int]:
        held = {n: self.chain.balance(a) for n, a in self.parties.items()}
        contracts = (self.deployment.escrow, self.deployment.market, self.deployment.node_market,
                     *(c.deployment.escrow for c in self.chain.by_use()))
        return held | {"maintenance": self.chain.balance(self.deployment.maintenance), "contracts": sum(map(self.chain.balance, contracts))}

    def payments(self) -> list[str]:
        """The order of every payment that any contract ever took."""
        found = [*self.chain.contracts(), *self.chain.by_use()]
        return ["0x" + bytes(e["args"]["orderId"]).hex() for c in found for e in c.escrow.events.Funded.get_logs(from_block=0)]

    def scenario(self, name: str, action, changes: dict, payments: int, inferences: int) -> None:
        result = {"name": name, "passed": False, "checks": {}}
        self.results.append(result)
        began, before, paid, calls = time.monotonic(), self.money(), len(self.payments()), self.model.calls

        def check(what: str, passed: bool) -> None:
            result["checks"][what] = bool(passed)
            if not passed:
                raise Failed("check failed", what)

        try:
            action(check)
        finally:
            after, all_payments = self.money(), self.payments()
            result["balance_changes"] = {n: after[n] - before[n] for n in after if after[n] != before[n]}
            result["payments"], result["inferences"] = len(all_payments) - paid, self.model.calls - calls
            result["seconds"] = round(time.monotonic() - began, 1)
        check("no order was paid twice", len(set(all_payments)) == len(all_payments))
        check("payments", result["payments"] == payments)
        check("inferences", result["inferences"] == inferences)
        check("balance changes", result["balance_changes"] == {k: v for k, v in changes.items() if v})
        result["passed"] = True

    # -- scenarios ----------------------------------------------------------------------------------
    def four_pairs(self, check) -> None:
        """A fixed price, from the notice board to the settlement, with the command line of each version."""
        meet = threading.Barrier(len(BUYERS))

        def buy(buyer: str) -> None:
            for number in range(len(SELLERS)):
                # Both at the same time, but never at the same seller, which has one slot.
                meet.wait(self.left("the other buyer"))
                seller = SELLERS[(number + 2 * BUYERS.index(buyer)) % len(SELLERS)]
                refused = (buyer, seller) == ("new-buyer", "old-seller") and not self.reserves
                (self.nodes[buyer] / "prompt.txt").write_text(f"{PROMPT} {seller}", encoding="utf-8")
                where = ("buyer", "buy", self.url_of(seller), "--seller", self.parties[seller]) if seller in DIRECT else (
                    "market", "buy", f"{self.parties[seller]}/chat", "--revision", 1)
                done = self.cli(buyer, *where, "--max-spend", PRICE, "--prompt-file", "prompt.txt", "--max-tokens", 32, "--yes",
                                code=1 if refused else 0)
                if refused:  # the rule since slots exist: on the market nothing is paid without one
                    check("this buyer pays no market seller that cannot keep a slot", "cannot reserve a slot; nothing was paid" in done.stderr)
                    continue
                check(f"{buyer} got the answer of {seller}", ANSWER in done.stdout and "consistency checks: passed" in done.stdout)

        def attempt(buyer: str) -> None:
            try:
                buy(buyer)
            except BaseException:
                meet.abort()  # the other one must not wait for this one
                raise

        self.together(*(lambda b=b: attempt(b) for b in BUYERS))
        for buyer in BUYERS:
            check(f"settled in the records of {buyer}", {o["state"] for o in self.orders(buyer)} == {"Settled"})

    def orders(self, buyer: str) -> list[dict]:
        return json.loads(self.cli(buyer, "buyer", "orders").stdout)

    def versions(self, check) -> None:
        """Who understands what, and that an order by use never becomes one with a fixed price."""
        def speaks(seller: str) -> dict:
            return json.loads(self.cli("new-buyer", "buyer", "speaks", self.url_of(seller)).stdout)

        old, new = speaks("old-seller"), speaks("new-seller")
        check("the earlier seller announces no versions", not old["announced"] and old["capabilities"]["metered"]["agreed"] is None)
        check("this seller announces its versions", new["announced"] and new["capabilities"]["metered"]["agreed"] == 1)
        self.cli("old-buyer", "market", "api", "--help", code=2)
        check("the earlier version has no command to buy by use", True)
        shutil.copy(self.nodes["new-operator"] / "deployment.json", self.nodes["old-buyer"] / "too-new.json")
        self.cli("old-buyer", "buyer", "orders", "--deployment", "too-new.json", code=1)
        check("the earlier version stops at a deployment file of this one", True)

        port = free_port()
        self.api_port = port
        self.api = self.start("new-buyer", "market", "api", "--max-spend", PRICE, "--budget", 4 * PRICE, "--port", port)
        self.wait_for(self.api, lambda: is_open(port), "local address")
        key = (self.nodes["new-buyer"] / ".peercompute/buyer/api-key").read_text(encoding="utf-8").strip()
        http = httpx.Client(base_url=f"http://127.0.0.1:{port}/v1", headers={"authorization": f"Bearer {key}"}, trust_env=False, timeout=60)

        def ask(name: str, seller: str, billing: str) -> dict:
            ours = {"listing": f"{self.parties[seller]}/chat", "billing": billing, **({"max_output_chars": LONGEST} if billing == "metered" else {})}
            return http.post("/chat/completions", headers={"idempotency-key": name}, json={
                "model": "auto", "messages": [{"role": "user", "content": PROMPT}], "peercompute": ours,
                **({"max_tokens": 32} if billing == "auto" else {})}).json()

        before = len(self.payments())
        refused = ask("by use, earlier", "old-seller", "metered")
        check("by use from the earlier seller: refused", refused.get("error", {}).get("code") == "not_metered")
        check("and nothing was paid", len(self.payments()) == before)
        by_use = ask("by use, this", "new-seller", "metered")["peercompute"]
        check("by use from this seller", (by_use["billing"], by_use["cost"]) == ("metered", str(BY_USE)))
        check("confirmed in steps, as both of this version can", by_use.get("rule") == "staged")
        http.post(f"/orders/{by_use['order']}/confirm")
        either = ask("whatever fits", "old-seller", "auto")
        if self.reserves:
            fixed = either["peercompute"]
            check("a fixed price only if either is fine, and it says why",
                  (fixed["billing"], fixed.get("fixed_because")) == ("fixed", "the seller does not sell by use"))
            self.cli("new-buyer", "buyer", "confirm", fixed["order"])
        else:
            check("either is fine, but the seller cannot keep a slot", "error" in either)
        http.close()
        if not stop(self.api):
            raise Failed("had to be killed", "local address")

    def migrate(self, node: str) -> dict:
        """Killed after each step in turn, then once to the end. Returns what the last run said."""
        for step in STEPS:
            self.python(node, KILLED_AT, HOMES[node], step, code=9)
        return json.loads(self.cli(node, "upgrade", "run", HOMES[node]).stdout)

    def account(self, node: str) -> dict:
        return json.loads(self.cli(node, "upgrade", "check", HOMES[node]).stdout)

    def as_new(self, node: str) -> None:
        self.version[node] = {}
        shutil.copy(self.nodes["new-operator"] / "deployment.json", self.nodes[node])

    def upgrade(self, check) -> None:
        """A seller and a buyer with orders in every state."""
        self.open, self.sold = {}, 1 + 2 * self.reserves  # sold: finished orders of this seller from before
        self.trade("old-buyer", "old-seller", PROMPT + " quoted", "quoted")
        for name, end in (("rejected", "answered"), ("delivered", "answered"), ("paid", "paid")):
            self.open[name] = self.trade("old-buyer", "old-seller", f"{PROMPT} {name}", end)
        self.cli("old-buyer", "buyer", "reject", self.open["rejected"])
        self.model.hold()
        running = self.start("old-buyer", self.rpc, self.url_of("old-seller"), PRICE, PROMPT + " running", "answered",
                             command=[sys.executable, "-c", TRADE])
        self.wait_for(running, self.model.entered.is_set, "buyer")
        kill_tree(running)
        kill_tree(self.programs["old-seller"])
        self.model.release()
        self.open["running"] = self.logs[-1].read_text(encoding="utf-8").strip()

        self.as_new("old-seller")
        self.as_new("old-buyer")
        before = self.account("old-seller")
        check("four orders are under way, one of them a quote", before["unfinished"] >= 4)
        seller, buyer = self.together(lambda: self.migrate("old-seller"), lambda: self.migrate("old-buyer"))
        for name, said in (("seller", seller), ("buyer", buyer)):
            check(f"money of the {name} as before", said["before"] == said["now"] and said["now"]["locked"] == 3 * PRICE)
            check(f"rehearsal of the {name}", all(said["rehearsal"].values()))
        check("orders of the seller", (seller["orders"], seller["paid"]) == (before["orders"], self.sold + 4))
        check("orders of the buyer", (buyer["paid"], buyer["unfinished"]) == (8, 3))
        check("a second run changes nothing", json.loads(self.cli("old-seller", "upgrade", "run", HOMES["old-seller"]).stdout)["already"])

        self.start_program("old-seller")
        self.until(lambda: self.chain.order(self.open["running"]).state == "Refunded", "refund")
        check("work that was interrupted is not repeated but refunded", True)
        self.open["quoted"] = self.python("old-buyer", PAY_QUOTE, self.url_of("old-seller"), PROMPT + " quoted")
        for name in ("paid", "quoted"):
            check(f"answer for the order {name} before", ANSWER in self.cli("old-buyer", "buyer", "fetch", self.open[name], "--wait", 30).stdout)
        for name in ("paid", "quoted", "delivered"):
            self.cli("old-buyer", "buyer", "confirm", self.open[name])
        states = {name: self.chain.order(order).state for name, order in self.open.items()}
        check("every order ended as it should", states == {
            "rejected": "Rejected", "delivered": "Settled", "paid": "Settled", "quoted": "Settled", "running": "Refunded"})
        self.sums, theirs = self.together(lambda: self.account("old-seller"), lambda: self.account("old-buyer"))
        check("nothing is locked any more", self.sums["money"]["locked"] == theirs["money"]["locked"] == 0)

    def back(self, check) -> None:
        """An open order by use holds the seller in this version. Once it is finished the earlier program takes over."""
        self.stop_program("old-seller")
        path = self.nodes["old-seller"] / "provider.toml"
        path.write_text(path.read_text(encoding="utf-8") + METERED, encoding="utf-8")
        self.start_program("old-seller")
        home = self.nodes["new-buyer"] / HOMES["new-buyer"]
        chain = Chain(self.rpc, self.deployment, load_or_create_key(home)).market()
        buyer = MeteredBuyer(chain.metered(), home, httpx.Client(trust_env=False))
        url = self.url_of("old-seller")
        stream = buyer.buy(url, buyer.quote(url, self.parties["old-seller"], len(PROMPT), LONGEST, PRICE), PROMPT)
        self.stop_program("old-seller")
        back = ("upgrade", "rollback", HOMES["old-seller"], "earlier.json", "--format", self.format)
        refused = self.cli("old-seller", *back, code=1)
        check("no way back with an open order by use", "does not know" in refused.stderr)
        check("and no file for the earlier version", not (self.nodes["old-seller"] / "earlier.json").exists())
        self.start_program("old-seller")
        buyer.run(stream, wait=30)
        buyer.chain.close("confirm", stream.order_id)
        self.stop_program("old-seller")
        said = json.loads(self.cli("old-seller", *back).stdout)
        check("then it is possible, with all orders", said["now"]["locked"] == 0 and said["paid"] == self.sold + 6)
        written, first = (json.loads(p.read_text(encoding="utf-8")) for p in (
            self.nodes["old-seller"] / "earlier.json", self.nodes["operator"] / "deployment.json"))
        check("the file is the one that the earlier version had", written == first)

        path.write_text(path.read_text(encoding="utf-8").replace(METERED, ""), encoding="utf-8")
        self.version["old-seller"] = self.old
        shutil.copy(self.nodes["old-seller"] / "earlier.json", self.nodes["old-seller"] / "deployment.json")
        self.start_program("old-seller")

        def closed() -> int:
            said = self.cli("old-seller", "provider", "status", "--admin-port", self.ports["old-seller"][1]).stdout
            return int(json.loads(said)["orders"].get("closed", 0))

        # The program notices in its next round, not at its start, which orders have ended on the chain.
        self.until(lambda: closed() >= self.sold + 4, "closed orders")
        self.cli("old-buyer", "upgrade", "rollback", HOMES["old-buyer"], "earlier.json", "--format", self.format)
        known = {o["order"]: o["state"] for o in self.orders("old-buyer")}
        self.version["old-buyer"] = self.old
        shutil.copy(self.nodes["old-buyer"] / "earlier.json", self.nodes["old-buyer"] / "deployment.json")
        check("the buyer's earlier program reads what this one wrote", {o["order"]: o["state"] for o in self.orders("old-buyer")} == known
              and len(known) == 9)
        self.as_new("old-buyer")
        check("the earlier program knows the orders made meanwhile", closed() == self.sold + 4)
        self.late = self.trade("new-buyer", "old-seller", PROMPT + " late", "answered")
        self.cli("new-buyer", "buyer", "confirm", self.late)

    def forward(self, check) -> None:
        self.stop_program("old-seller")
        self.as_new("old-seller")
        # This time without a command of its own: the seller's program sees old records and takes them over.
        self.start_program("old-seller")
        check("done by the program itself", "backed up as" in self.logs[-1].read_text(encoding="utf-8"))
        now = self.account("old-seller")
        check("all orders are there", now["paid"] == self.sold + 7 and now["upgrade"] == "done" and now["money"]["locked"] == 0)
        paid = self.payments()
        check("each of them was paid once", all(paid.count(o) == 1 for o in (*self.open.values(), self.late)))
        net = self.chain.balance(self.parties["old-seller"])
        check("the seller's balance is what its orders brought", now["money"]["to_seller"] == net)
        check("the backups can be deleted", json.loads(self.cli("old-buyer", "upgrade", "forget", HOMES["old-buyer"]).stdout)["deleted"] >= 1)

    def run_all(self) -> None:
        self.set_up()
        net, half_net = PRICE - FEE, PRICE // 2 - PRICE // 2 // 100
        use_fee, extra = BY_USE // 100, PRICE * self.reserves
        self.scenario("four pairs, fixed price", self.four_pairs, {
            "old-buyer": -4 * PRICE, "new-buyer": -3 * PRICE - extra, "old-seller": net + extra - extra // 100, "new-seller": 2 * net,
            "old-direct": 2 * PRICE, "new-direct": 2 * PRICE, "maintenance": 3 * FEE + extra // 100}, 7 + self.reserves, 7 + self.reserves)
        self.scenario("versions and paying by use", self.versions, {
            "new-buyer": -extra - BY_USE, "old-seller": extra - extra // 100, "new-seller": BY_USE - use_fee,
            "maintenance": extra // 100 + use_fee}, 1 + self.reserves, 1 + self.reserves)
        self.scenario("upgrade with open orders", self.upgrade, {
            "old-buyer": -3 * PRICE - PRICE // 2, "old-seller": 3 * net + half_net, "maintenance": 3 * FEE + PRICE // 2 // 100}, 5, 5)
        self.scenario("back to the earlier version", self.back, {
            "new-buyer": -PRICE - BY_USE, "old-seller": net + BY_USE - use_fee, "maintenance": FEE + use_fee}, 2, 2)
        self.scenario("forward again", self.forward, {}, 0, 0)

    # -- afterwards ---------------------------------------------------------------------------------
    def secrets(self) -> list[str]:
        files = [p for node in self.nodes.values() for name in ("test-key", "admin-token", "api-key") for p in node.rglob(name)]
        return [*(p.read_text(encoding="utf-8").strip().removeprefix("0x") for p in files), PROMPT, ANSWER]

    def stop_all(self) -> dict:
        self.model.release()
        killed = sum(not stop(process) for process in reversed(self.processes))
        self.model.close()
        ports = [self.chain_port, self.model.port, getattr(self, "api_port", self.model.port), *(p for pair in self.ports.values() for p in pair)]
        return {"programs_that_had_to_be_killed": killed, "ports_still_open": sum(map(is_open, ports))}


def run(timeout: float, revision: str = OLD) -> dict:
    report = {"scope": "one computer, loopback only, test tokens, no real model; programs of both versions are from this repository",
              "earlier_version": revision, "price": PRICE, "fee_percent": 1, "passed": False, "error": None}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        nodes = UpgradeRun(Path(name), timeout, revision)
        try:
            nodes.run_all()
        except (Exception, KeyboardInterrupt) as error:
            running = [r["name"] for r in nodes.results if not r["passed"]]
            report["error"] = {"scenario": running[-1] if running else None, **describe(error)}
        finally:
            cleanup = nodes.stop_all()
            secrets = nodes.secrets()
            logs = "".join(p.read_text(encoding="utf-8") for p in nodes.logs)
    report["scenarios"] = nodes.results
    # Six keys, four admin tokens, the key of the local address, the prompt and the answer.
    report["logs_are_clean"] = len(secrets) == 13 and not any(s in logs for s in secrets)
    report["cleanup"] = {**cleanup, "temporary_folder_removed": not Path(name).exists()}
    report["passed"] = (report["error"] is None and len(nodes.results) == nodes.scenarios and all(r["passed"] for r in nodes.results)
                        and report["logs_are_clean"] and report["cleanup"] == {
                            "programs_that_had_to_be_killed": 0, "ports_still_open": 0, "temporary_folder_removed": True})
    if any(secret in json.dumps(report) for secret in secrets):
        return {"passed": False, "error": {"category": "private data in the report"}}
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    parser.add_argument("--old", default=OLD, help="revision of the earlier version")
    options = parser.parse_args()
    try:
        report = run(options.timeout, options.old)
    except (Exception, KeyboardInterrupt) as error:
        report = {"passed": False, "error": describe(error)}
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
