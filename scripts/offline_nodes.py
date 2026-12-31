"""The buyer's hall without the test chain, and back again: killed, cut off, wrong chain, wrong wallet, lost receipts.
买家大厅断开测试链的独立进程演练：被杀后离线启动、错链、错钱包、回执丢失、反复重连，检查只读、不重复付款。

  uv run python scripts/offline_nodes.py [--json]

SIMULATED: new local test chains, worthless tokens, invented orders, a fixed text and no model. The hall runs as a program of its own.
Between it and the chain is a line that is cut and mended, see chain_line.py. What the hall says is compared with the notes of the one
who made the orders, with the events and the balances of the chain, which are read here once more, with what came to the seller, and
with every byte of the records. Neither offline.py nor history.py nor bill.py is used to judge.

Four parts side by side, each with a chain of its own:
  history    158 orders, some written by an earlier version: killed, started without the chain, checked, and a chain that went back
  strangers  no kept bill, and kept bills of another wallet, other contracts and another chain with the same number and addresses
  payments   a payment whose receipt is lost, every address that has an effect, and ten breaks of the line
  wallet     the same with the simulated wallet, which is a program of its own, too

Prints a table, or with --json a report, without an address, a key, a number of an order or a question. Exits with 0 only if all is as
it should be and everything started here is gone again. About a minute and a half.
"""

import argparse
import hashlib
import itertools
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar, Literal, get_args, get_origin

import market_nodes
from bill_nodes import AMOUNTS, EARLIER, HOME, OF_EARLIER, BillRun, Node, add_up, expected
from bill_world import Note, World, wishes
from chain_line import ChainLine
from fastapi.routing import APIRoute
from hall_nodes import Page
from limit_nodes import MOST, PRICE, QUESTION, STEP, TEXT, charge
from retry_nodes import CAP, COST, OTHER, MarketFixed
from two_nodes import START, Failed, describe
from upgrade_nodes import source

from peercompute import devchain
from peercompute.hall import hall_app
from peercompute.local import load_or_create_key
from peercompute.procs import interrupt_on_termination, kill_tree

# Paid while no hall was running, so the kept bill knows nothing of them: by this version, and by the earlier one.
MEANWHILE = [("market", "confirmed", "earlier form"), ("staged-market", "rejected", "kept"), ("direct", "funded", "kept"), ("metered", "confirmed", "missing")]
MEANWHILE_EARLIER = [("market", "confirmed", "kept"), ("direct", "rejected", "kept"), ("staged", "confirmed", "kept")]
FEW = [("market", "confirmed", "kept"), ("direct", "rejected", "kept"), ("staged-market", "funded", "kept"), ("metered", "confirmed", "kept")]
STEPS = ("chain", "contracts", "wallet", "orders")
TIMES = 10  # breaks of the line
SOON = 20  # seconds that a place is kept where one has to end by itself; a seller takes no less
QUIET = 2.5  # seconds that are waited to see that nothing is sent by itself: the hall reads the bill anew after one
_one_deploys = threading.Lock()  # bill_nodes.py allows larger orders for a moment, for the whole program


# -- what is looked at -------------------------------------------------------------------------------------------
class Said:
    """One answer of the hall: the status, what it says, and how the page is told about the line."""

    def __init__(self, response):
        self.status, self.link, self.body = response.status_code, response.headers.get("x-peercompute-link"), response.json()
        self.error = self.body.get("error") if isinstance(self.body, dict) else None


def ask(page: Page, method: str, path: str, body: dict | None = None) -> Said:
    return Said(page.http.request(method, path, json=body))


def family(pid: int) -> int | None:
    """How many programs there are of this one, itself and all below it. None where this system does not say."""
    if not sys.platform.startswith("linux"):
        return None
    parents = {}
    for entry in Path("/proc").iterdir():
        try:
            state, parent = (entry / "stat").read_text().rpartition(")")[2].split()[:2]
            if state != "Z":
                parents[int(entry.name)] = int(parent)
        except (ValueError, OSError):
            continue
    found = {pid} & parents.keys()
    while more := {child for child, parent in parents.items() if parent in found} - found:
        found |= more
    return len(found)


def at_work_in(folder: Path) -> int:
    """Programs whose working folder is below this one."""
    found = 0
    for entry in Path("/proc").iterdir() if sys.platform.startswith("linux") else ():
        try:
            found += entry.name.isdigit() and Path(os.readlink(entry / "cwd")).is_relative_to(folder)
        except OSError:
            continue
    return found


def files_of(home: Path) -> dict:
    return {(folder, p.name): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for folder in ("orders", "streams", "staged") for p in sorted((home / folder).glob("*.json"))}


def ways_in(fixed: str, by_use: str, draft: str, listing: str) -> list[tuple[str, str, dict]]:
    """Every address of the hall that is not only looking, with what a page would send there. The orders are open, the draft has a
    place, and the sums are right: behind an open door most of these would do something."""
    pay = {"amount": str(PRICE), "prompt": QUESTION, "max_tokens": 32, "agreed": True}
    bodies = {"quotes": {"listing": listing, "revision": 1, "budget": str(START)}, "quotes/{draft}/pay": pay, "limit": {"most": "1", "silent": True},
              "orders/{order}/{action}": {"amount": str(PRICE), "agreed": True, "without_answer": True}, "relay": {"cut": True}, "review": {"listing": listing},
              "orders/{order}/dispute": {"entry": "answer", "text": "made up", "agreed": True}, "wallet/{what}": {"account": 1},
              "streams/{order}/{action}": {"agreed": True, "cost": str(charge(len(OTHER), len(TEXT)))}, "streams/{order}/budget": {"stop_at": "1"},
              "streams": {"key": "while-it-is-closed", "listing": listing, "prompt": "一个新问题", "max_chars": MOST, "max_spend": str(START), "step": STEP, "agreed": True}}
    found = []
    for route in hall_app(type("Nobody", (), {})()).routes:
        if not isinstance(route, APIRoute) or route.methods <= {"GET", "HEAD"}:
            continue
        path = route.path.removeprefix("/api/")
        given = {"order": [by_use if path.startswith("streams/") else fixed], "draft": [draft]}
        given |= {name: get_args(kind) for name, kind in route.endpoint.__annotations__.items() if get_origin(kind) is Literal}
        names = re.findall(r"\{(\w+)\}", path)
        for method in sorted(route.methods - {"GET", "HEAD"}):
            for values in itertools.product(*(given[name] for name in names)):
                found.append((method, path.format(**dict(zip(names, values, strict=True))), bodies.get(path, {})))
    return found


class Looks:
    """What both kinds of runs ask of a hall. `check(what, passed)` is that of the run."""

    def closed(self, check, state: str, why: str, page: Page) -> dict:
        said = ask(page, "GET", "link")
        check("a closed door says why", (said.link, said.body["state"], said.body["why"]["code"]) == (state, state, why))
        return said.body

    def shut(self, check, page: Page, state: str, ways: list) -> int:
        """All of these, one after the other."""
        for method, path, body in ways:
            said = ask(page, method, path, body)
            check(f"{state}: whatever has an effect is refused", (said.status, said.error, said.link) == (503, "read_only", state))
        return len(ways)

    def pressed(self, check, page: Page, why: str | None, steps: int = 4, state: str = "online") -> dict:
        """The button, and what comes of it. why: None if the door has to open. steps: how many were passed."""
        said = ask(page, "POST", "link/check", {})
        checked = said.body.get("checked") or {}
        found = [s["ok"] for s in checked.get("steps", ())]
        wanted = [True] * 4 if why is None else [True] * steps + [False] + [None] * (3 - steps)
        name = "the check opens the door after all four steps" if why is None else f"the check finds: {why.replace('_', ' ')}"
        if said.status != 200 or (said.body["state"], (said.body["why"] or {}).get("code"), checked.get("passed"), found) != (state, why, why is None, wanted):
            raise Failed("check failed", name, status=said.status, code=(said.body.get("why") or {}).get("code") or said.error, passed=found.count(True))
        check(name, said.link == state and [s["step"] for s in checked["steps"]] == list(STEPS))
        return said.body


# -- invented orders of one buyer --------------------------------------------------------------------------------
class Behind(BillRun, Looks):
    """The hall is behind a line to the chain. The orders are made past that line, and nothing may ever be sent through it."""

    title, names, all_of_them = "", ("operator", "buyer"), []

    def __init__(self, folder: Path, timeout: float):
        super().__init__(folder, timeout)
        self.all_of_them.append(self)
        self.line, self.figures, self.others, self.hall = ChainLine(self.env["PEERCOMPUTE_RPC"]), {}, [], None

    def ok(self, what: str, passed) -> None:
        self.check(what, passed)

    def start(self, node: str, *parts):
        past, self.env = self.env, self.env | {"PEERCOMPUTE_RPC": self.line.url}
        try:
            return super().start(node, *parts)
        finally:
            self.env = past

    def start_hall(self, node: str = "buyer", *options) -> dict:
        self.hall = Page(self, node, "market", "hall", *(options or ("--no-wallet",)))
        return self.hall("link")

    def kill_hall(self) -> None:
        """Without a word, and every program below it."""
        kill_tree(self.hall.process)
        self.hall.http.close()
        self.processes.remove(self.hall.process)

    def kept_now(self) -> None:
        """Until the hall has kept a bill that is not older than this moment."""
        began = time.time_ns()
        self.hall("bill")
        self.until(lambda: any(p.stat().st_mtime_ns >= began for p in (self.home / "offline").glob("*.json")), "kept bill")

    def sent(self) -> int:
        return self.node.number("eth_getTransactionCount", self.buyer, "pending")

    def stop_all(self) -> dict:
        try:
            done = super().stop_all()
        finally:
            for one in self.others:
                devchain.stop_anvil(one)
            self.line.close()
        done["programs_that_had_to_be_killed"] += at_work_in(self.folder)  # also those that nobody could ask any more
        return done


def most_of(home: Path, note: Note) -> str:
    """What an order can cost at most, by the quote in its record."""
    [path] = [p for folder in ("orders", "streams", "staged") if (p := home / folder / f"{note.order}.json").exists()]
    quote = json.loads(path.read_text(encoding="utf-8"))["offer"]["quote"]
    if note.kind == "fixed":
        return str(quote["amount"])
    return str((quote["inputPrice"] * quote["maxInput"] + quote["outputPrice"] * quote["maxOutput"]) // 1000)


class History(Behind):
    title = "history"

    def set_up(self) -> None:
        with _one_deploys:
            super().set_up()

    def pay_as_earlier(self, wanted: list) -> None:
        """A program of its own with the classes of the earlier version, on the same folder."""
        env = self.env | {"PYTHONPATH": str(source(EARLIER, self.folder / "earlier"))}
        said = {"rpc": self.env["PEERCOMPUTE_RPC"], "deployment": str(self.nodes["buyer"] / "deployment.json"), "home": str(self.home), "wishes": wanted}
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("bill_world.py"))], input=json.dumps(said), env=env, capture_output=True,
                              encoding="utf-8", timeout=self.left("earlier version"))
        if done.returncode:
            raise Failed("wrong exit code", "earlier version", exit_code=done.returncode, expected=0)
        made = json.loads(done.stdout)
        self.minted += made["minted"]
        self.notes += [Note(**{**n, "wish": tuple(n["wish"])}) for n in made["notes"]]

    def unknown(self, note: Note) -> dict:
        """What can be said without the chain of an order that may have been paid since. A payment that is known is not hidden, see `offline`."""
        return {"order": note.order, "contract": note.contract, "kind": note.kind, "way": note.way, "seller": note.seller, "model": note.model,
                "at_is": "quote_until", "state": "unknown", "chain": None, **dict.fromkeys(AMOUNTS), "at_most": most_of(self.home, note),
                "why": "unreachable", "record": "kept"}

    def offline(self, what: str, before: list[dict], since: list[Note] = ()) -> list[dict]:
        """The whole bill without the chain. before: as it was read last, with it. since: orders made after that."""
        rows, said = self.bill(100)
        notes = {n.order: n for n in self.notes}
        still_payable = {n.order for n in self.notes if n.wish[1] == "not sent"}  # their quotes hold for weeks
        here = {r["order"]: r for r in rows}
        seen = [n for n in since if n.wish[2] != "missing"]  # nobody can know of the others
        self.check("offline: every order once", Counter(r["order"] for r in rows) == Counter([*(r["order"] for r in before), *(n.order for n in seen)]), where=what)
        for was in before:
            now, note = here[was["order"]], notes[was["order"]]
            if note.order in still_payable:
                self.check("offline: what may have been paid since is unknown", all(now[k] == v for k, v in self.unknown(note).items()), where=what)
                continue
            self.check("offline: every other order is as it was, to the last digit", now == was, where=what, order=", ".join(note.wish))
            if note.state in ("settled", "open"):
                wanted = expected(note)
                self.check("offline: the amounts are those of the notes", all(now[a] == wanted[a] for a in AMOUNTS), where=what)
        for note in seen:
            row = here[note.order]
            wrong = [k for k, v in self.unknown(note).items() if row[k] != v]
            self.check("offline: orders since then are unknown, with their most", not wrong and row["at_most"] == str(note.locked), where=what, other=", ".join(wrong))
        order = [r["order"] for r in rows if r["at_is"] == "paid"]
        self.check("offline: in the same order", order == [r["order"] for r in before if r["at_is"] == "paid"])
        self.check("offline: the sum of everything is that of its orders", said["sums"]["all"] == add_up(rows))
        self.check("offline: the order of another wallet is counted by itself", said["other_wallets"] == 1)
        settled = said["sums"]["all"]
        self.check("offline: nothing is taken from direct orders, 1% in the market", settled["direct"]["fee"] == "0" and all(
            int(r["fee"]) == (int(r["cost"]) // 100 if r["way"] == "market" else 0) for r in rows if r["state"] == "settled"))
        return rows

    def run_all(self) -> None:
        self.set_up()
        first, last = wishes(97, 50)[:70], wishes(97, 50)[70:]
        self.pay(*first)
        self.pay_as_earlier(OF_EARLIER)
        self.pay(*last)
        self.pay(("direct", "confirmed", "kept"), ("market", "rejected", "kept"), ("market", "confirmed", "earlier form"), ("node", "confirmed", "earlier form"), big=True)
        self.world.of_another_wallet()
        self.check("more than 101 orders", len(self.notes) == 158)
        online = self.whole("with the chain")
        self.events(online)
        self.coins(online)
        self.kept_now()
        before = self.untouched()

        # Killed while the line is cut, and started without the chain.
        self.line.cut()
        self.kill_hall()
        said = self.start_hall()
        self.check("it starts without the chain, with the kept bill", (said["state"], said["why"]["code"], said["cache"]["old"], said["other_caches"], said["damaged_caches"])
                   == ("offline", "unreachable", "fresh", 0, 0) and said["cache"]["as_of"] == self.one()["as_of"])
        self.offline("killed", online)
        self.check("offline: other pages do not say that there is nothing", all(
            (said := ask(self.hall, "GET", path)).status == 503 and said.error == "read_only" and said.link == "offline" for path in ("orders", "streams", "state", "fees", "owed", "wallet", "market")))
        some = next(n.order for n in self.notes if n.wish[:2] == ("direct", "delivered")), next(n.order for n in self.notes if n.wish[:2] == ("staged-market", "delivered"))
        ways = ways_in(*some, "a-draft", "nobody/chat")
        self.shut(self.ok, self.hall, "offline", ways)
        self.line.mend()  # the chain is there, but nobody has looked
        self.shut(self.ok, self.hall, "offline", ways)
        self.check("nothing was changed by all of it", self.untouched() == before)

        # Orders that are made while no hall runs.
        self.line.cut()
        self.kill_hall()
        known = len(self.notes)
        self.pay(*MEANWHILE)
        self.pay_as_earlier(MEANWHILE_EARLIER)
        before = self.untouched()
        self.start_hall()
        self.offline("paid meanwhile", online, self.notes[known:])
        self.pressed(self.ok, self.hall, "unreachable", 0, "offline")
        self.line.mend()
        found = self.pressed(self.ok, self.hall, None)["checked"]["orders"]
        rows = self.whole("after the check")
        self.check("the check counts right", found == {"all": len(self.notes), "open": sum(n.state == "open" for n in self.notes),
                   "unknown": sum(n.state == "unknown" for n in self.notes), "new": len(self.notes) - known})
        self.events(rows)
        self.sums = self.coins(rows)
        self.kept_now()
        self.line.cut()
        self.kill_hall()
        self.start_hall()
        self.offline("after the check", rows)
        self.line.mend()
        self.pressed(self.ok, self.hall, None)
        self.check("the hall has sent nothing and changed no record", self.untouched() == before and self.line.sent == 0)

        # A chain that went back behind a paid order.
        mark = self.node("evm_snapshot")
        self.pay(("market", "confirmed", "kept"))
        rows = self.whole("before the chain goes back")
        self.kept_now()
        self.line.cut()
        self.closed(self.ok, "lost", "unreachable", self.hall)
        self.check("the chain goes back", self.node("evm_revert", mark) is True)
        sent = self.sent()
        self.line.mend()
        for _ in range(2):
            self.pressed(self.ok, self.hall, "orders_differ", 3, "lost")
        self.shut(self.ok, self.hall, "lost", ways)
        self.line.cut()
        self.kill_hall()
        self.start_hall()
        self.offline("after the chain went back", rows)
        self.line.mend()
        self.pressed(self.ok, self.hall, "orders_differ", 3, "offline")
        self.shut(self.ok, self.hall, "offline", ways)
        self.check("the hall has sent nothing to a chain that went back", self.sent() == sent and self.line.sent == 0)
        self.figures = {"orders": len(self.notes) - 1, "addresses_refused": len(ways), "sent_by_the_hall": self.line.sent, **self.sums}


class Strangers(Behind):
    title, names = "strangers", ("operator", "buyer", "stranger", "elsewhere")

    def set_up(self) -> None:
        os.environ["PEERCOMPUTE_WALLETS"] = self.env["PEERCOMPUTE_WALLETS"]
        rpc, self.other_port = self.env["PEERCOMPUTE_RPC"], market_nodes.free_port()
        self.other_rpc = f"http://127.0.0.1:{self.other_port}"
        self.anvil = devchain.start_anvil(self.chain_port)
        time.sleep(2)  # two test chains of the same second have the same first block
        self.others.append(devchain.start_anvil(self.other_port))
        deployer = "0x" + secrets.token_hex(20)  # makes the same addresses on both
        with _one_deploys:
            deployment = devchain.deploy(rpc, deployer=deployer)
            self.check("two chains have the same number and the same addresses", devchain.deploy(self.other_rpc, deployer=deployer) == deployment)
            for name in ("buyer", "stranger"):
                deployment.save(self.nodes[name] / "deployment.json")
            devchain.deploy(rpc).save(self.nodes["elsewhere"] / "deployment.json")
        self.world, self.node, self.other, self.notes, self.minted = World(rpc, deployment, self.home), Node(rpc), Node(self.other_rpc), [], 0
        self.said = json.loads((self.nodes["buyer"] / "deployment.json").read_text(encoding="utf-8"))
        self.escrows = {self.said[name]: False for name in ("escrow", "market", "node_market", "metered", "metered_market", "staged", "staged_market")}
        self.buyer = self.world.buyer.address
        self.pay(*FEW)

    def to(self, node: Node) -> None:
        self.line.target = (self.env["PEERCOMPUTE_RPC"] if node is self.node else self.other_rpc).removeprefix("http://")

    def not_shown(self, what: str) -> None:
        """There is a kept bill, but it belongs elsewhere."""
        link, bill = ask(self.hall, "GET", "link"), ask(self.hall, "GET", "bill")
        self.check(f"{what}: not shown, and said so", (link.body["state"], link.body["cache"], link.body["other_caches"]) == ("offline", None, 1)
                   and (bill.status, bill.error) == (503, "no_cache") and not {"sums", "orders"} & bill.body.keys())
        text = json.dumps([link.body, bill.body])
        self.check(f"{what}: none of its orders is named", not any(n.order in text for n in self.notes))

    def run_all(self) -> None:
        self.set_up()
        before, ways = self.untouched(), ways_in(self.notes[0].order, self.notes[2].order, "a-draft", "nobody/chat")
        # Nothing kept.
        self.line.cut()
        said, bill = self.start_hall(), ask(self.hall, "GET", "bill")
        self.check("no kept bill: said plainly, with the number of records", (said["state"], said["cache"], said["other_caches"], said["records"], bill.status, bill.error)
                   == ("offline", None, 0, len(FEW), 503, "no_cache") and f"{len(FEW)} 单" in bill.body["message"] and not {"sums", "orders"} & bill.body.keys())
        self.shut(self.ok, self.hall, "offline", ways)
        self.line.mend()
        found = self.pressed(self.ok, self.hall, None)["checked"]["orders"]
        self.check("no kept bill: the check finds all orders", found == {"all": len(FEW), "open": 1, "unknown": 0, "new": None})
        rows = self.whole("no kept bill")
        self.kept_now()

        # Another wallet and other contracts get the folder of this one.
        self.line.cut()
        self.kill_hall()
        strange, elsewhere = (self.nodes[name] / HOME for name in ("stranger", "elsewhere"))
        address = load_or_create_key(strange).address
        shutil.copytree(self.home / "offline", strange / "offline")
        shutil.copytree(self.home, elsewhere)
        self.check("another wallet: it is another one", self.start_hall("stranger")["address"] == address != self.buyer)
        self.not_shown("another wallet")
        self.line.mend()
        self.pressed(self.ok, self.hall, None)
        self.check("another wallet: with the chain it has no order", self.one()["sums"]["all"] == add_up([]))
        self.line.cut()
        self.kill_hall()
        self.start_hall("elsewhere")
        self.not_shown("other contracts")
        self.line.mend()
        self.pressed(self.ok, self.hall, None)
        self.check("other contracts: no order has an amount there", all(r["state"] == "unknown" and not any(r[a] for a in AMOUNTS) for r in self.one()["orders"]))
        self.line.cut()
        self.kill_hall()

        # Contracts that were exchanged, and a key that was, while the hall was open without the chain.
        self.start_hall()
        self.line.mend()
        market = self.said["market"]
        code = self.node("eth_getCode", market, "latest")
        self.node("anvil_setCode", market, "0x6001")
        self.pressed(self.ok, self.hall, "other_contracts", 1, "offline")
        self.shut(self.ok, self.hall, "offline", ways)
        self.node("anvil_setCode", market, code)
        key, own = self.home / "test-key", (self.home / "test-key").read_bytes()
        key.write_bytes((strange / "test-key").read_bytes())
        self.pressed(self.ok, self.hall, "other_wallet", 2, "offline")
        self.shut(self.ok, self.hall, "offline", ways)
        key.write_bytes(own)

        # Another chain behind the same address.
        self.to(self.other)
        self.pressed(self.ok, self.hall, "other_chain", 0, "offline")
        self.shut(self.ok, self.hall, "offline", ways)
        self.check("another chain: the kept bill stays as it was", self.bill()[0] == rows)
        self.to(self.node)
        self.pressed(self.ok, self.hall, None)
        self.to(self.other)
        self.shut(self.ok, self.hall, "lost", ways)
        self.closed(self.ok, "lost", "other_chain", self.hall)
        self.pressed(self.ok, self.hall, "other_chain", 0, "lost")
        self.to(self.node)
        self.pressed(self.ok, self.hall, None)
        self.check("back on the first chain: the same bill", self.whole("back on the first chain") == rows)
        self.kill_hall()

        # Started on purpose with the other chain, and then without any.
        self.to(self.other)
        self.check("started with another chain: open", self.start_hall()["state"] == "online")
        there = self.bill()[0]
        self.check("started with another chain: no order has an amount there", {r["order"] for r in there} == {n.order for n in self.notes}
                   and all(r["state"] in ("unknown", "unpaid") and not any(int(r[a] or 0) for a in AMOUNTS) for r in there))
        self.until(lambda: len(list((self.home / "offline").glob("*.json"))) == 2, "a kept bill for each chain")
        self.line.cut()
        self.kill_hall()
        said = self.start_hall()
        self.check("the newer one of two kept bills is shown, and the other one counted", said["other_caches"] == 1
                   and said["cache"]["chain"] == self.other("eth_getBlockByNumber", "0x0", False)["hash"] != self.node("eth_getBlockByNumber", "0x0", False)["hash"])
        self.to(self.node)
        self.line.mend()
        self.pressed(self.ok, self.hall, "other_chain", 0, "offline")
        self.shut(self.ok, self.hall, "offline", ways)
        self.kill_hall()
        self.check("nothing was sent to either chain, and no record changed", self.untouched() == before and self.line.sent == 0
                   and self.other.number("eth_getTransactionCount", self.buyer, "pending") == 0)

        # A check that fails after the wallet was started ends it again.
        mark = self.node("evm_snapshot")
        self.pay(("market", "confirmed", "kept"))
        self.start_hall("buyer", "--wallet")
        self.check("with the simulated wallet: two programs", family(self.hall.process.pid) in (2, None))
        rows = self.whole("with the simulated wallet")
        self.kept_now()
        self.line.cut()
        self.kill_hall()
        self.node("evm_revert", mark)
        self.start_hall("buyer", "--wallet")
        self.check("without the chain no wallet is started", family(self.hall.process.pid) in (1, None))
        self.line.mend()
        for _ in range(3):
            self.pressed(self.ok, self.hall, "orders_differ", 3, "offline")
            self.check("a check that fails leaves no wallet behind", family(self.hall.process.pid) in (1, None))
        self.check("and the kept bill as it was", self.bill()[0] == rows)
        self.check("nothing was ever sent by the hall", self.line.sent == 0)
        self.figures = {"orders": len(self.notes), "addresses_refused": len(ways), "sent_by_the_hall": self.line.sent}


# -- real orders of a real seller ----------------------------------------------------------------------------------
class Payments(MarketFixed, Looks):
    title, scenarios, all_of_them = "payments", 7, []
    options: ClassVar = ("--no-wallet",)
    at_work = 1  # programs of the hall while the door is open

    def run_all(self) -> None:
        self.set_up()
        self.start_hall()
        for name, action in (("by use: the receipt is lost and the hall is killed", self.use_lost), ("fixed price: the same", self.fixed_lost),
                             ("every address that has an effect", self.all_closed), (f"{TIMES} breaks of the line", self.ten_times),
                             ("a break and a check while an order is on its way", self.on_its_way),
                             ("a break without a check while an order is on its way", self.not_yet_checked), ("at the end", self.at_the_end)):
            self.part(name, "sue", action)

    def start_hall(self) -> None:
        self.hall = Page(self.beside(), "ben", "market", "hall", *self.options)

    def kill_hall(self) -> None:
        super().kill_hall()
        self.hall.http.close()

    @property
    def home(self) -> Path:
        return self.nodes["ben"] / HOME

    def one_row(self, order: str) -> dict:
        rows = [r for r in self.hall("bill?size=100")["orders"] if r["order"] == order]
        if len(rows) != 1:
            raise Failed("check failed", "an order stands in the bill once", rows=len(rows))
        return rows[0]

    def kept_now(self) -> None:
        began = time.time_ns()
        self.hall("bill")
        self.until(lambda: any(p.stat().st_mtime_ns >= began for p in (self.home / "offline").glob("*.json")), "kept bill")

    @contextmanager
    def quiet(self, check, what: str):
        """Nothing sent, paid, allowed, run, kept, asked of the seller or written meanwhile, nor in the moments after it."""
        with self.nothing_moves(check, what):
            asked, files, sent = len(self.lines["sue"].seen), files_of(self.home), self.line.sent
            yield
            time.sleep(QUIET)
            check(f"{what}: the seller was asked nothing", len(self.lines["sue"].seen) == asked)
            check(f"{what}: no record changed, nothing came to the chain", files_of(self.home) == files and self.line.sent == sent)

    def as_unknown(self, check, order: str, most: int) -> None:
        row, sums = self.one_row(order), self.hall("bill")["sums"]["all"]
        # The kept bill may have been read in the moment between the record and the payment.
        check("without the chain the order is unknown, with its most", row["state"] == "unknown" and row["why"] in ("unreachable", "maybe_paid")
              and row["at_most"] == str(most))
        check("and no amount is said of it, not even 0", all(row[a] is None for a in AMOUNTS))
        check("nor in the sums", sums["unknown"] == {"orders": 1, "at_most": str(most), "without_amount": 0})

    # -- a payment whose receipt is lost --------------------------------------------------------------------------------
    def lost(self, check, known: set, most: int) -> str:
        """From the break of the line until the door is open again. The payment is on the chain, and the hall did not hear of it."""
        self.broken()
        self.kill_hall()
        [order] = self.records() - known
        self.start_hall()
        with self.quiet(check, "started without the chain, and checked"):
            self.closed(check, "offline", "unreachable", self.hall)
            check("without the chain there is one program", family(self.hall.process.pid) in (1, None))
            self.as_unknown(check, order, most)
            self.shut(check, self.hall, "offline", ways_in(order, order, "a-draft", self.ref("sue")))
            self.pressed(check, self.hall, "unreachable", 0, "offline")
            self.line.mend()
            found = self.pressed(check, self.hall, None)["checked"]["orders"]
            check("the check says how many are open and unknown", (found["open"], found["unknown"]) == (1, 0))
            row = self.one_row(order)
            check("then it is there once, open, with what is locked", (row["state"], row["locked"], row["cost"], row["at_most"]) == ("open", str(most), None, None))
            check("the hall has its programs again", family(self.hall.process.pid) in (self.at_work, None))
        return order

    def as_paid(self, check, order: str, gross: int, locked: int) -> None:
        row, fee = self.one_row(order), gross // 100
        check("in the end the bill has what it really cost", {a: row[a] for a in AMOUNTS} == {
            "locked": str(locked), "back": str(locked - gross), "kept": "0", "cost": str(gross), "seller_net": str(gross - fee), "fee": str(fee)})

    def use_lost(self, check, result):
        key = "offline-use-00001"
        self.kept_now()
        with self.one_order(check, result, "by use", COST) as told:
            known = self.records()
            self.line.lose(2, cut=True)
            self.press(key)
            told["order"] = order = self.lost(check, known, CAP)
            check("its press finds the same order", self.job(key)["payment"]["order"] == order)
            self.press(key)
            said = self.over(key)
            check("looked up by the user: the answer, of the same order", (said["order"], said["text"]) == (order, TEXT))
            self.ends(order)
        self.as_paid(check, order, COST, CAP)

    def fixed_lost(self, check, result):
        self.kept_now()
        with self.one_order(check, result, "fixed price", PRICE) as told:
            known = self.records()
            self.line.lose(2, cut=True)
            body, draft = self.pay()
            told["order"] = order = self.lost(check, known, PRICE)
            check("the order is the one of the page", order == body["order"])
            with self.quiet(check, "the same page pays again"):
                said = self.hall(draft + "/pay", body, None)
                check("it finds its order", said.get("order") == order and said.get("already") is True)
            self.settle(order)
        self.as_paid(check, order, PRICE, PRICE)

    # -- every address -----------------------------------------------------------------------------------------------------
    def all_closed(self, check, result):
        """With two open orders and a place at the seller, so that there is much that could be done."""
        start = self.seen()
        self.press("offline-open-0001", OTHER)
        stream = self.over("offline-open-0001")["order"]
        body, _ = self.pay()
        fixed = body["order"]
        self.until(lambda: self.hall(f"orders/{fixed}")["phase"] == "received", "answer")
        self.kept_now()
        ways = ways_in(fixed, stream, "a-draft", self.ref("sue"))
        result["addresses"] = len(ways)
        check("there are many of them", len(ways) > 30)
        with self.quiet(check, "offline"):
            self.line.cut()
            self.kill_hall()
            self.start_hall()
            self.shut(check, self.hall, "offline", ways)
            rows = {r["order"]: r for r in self.hall("bill")["orders"]}
            check("open orders are what they were", all((rows[o]["state"], rows[o]["chain"], rows[o]["locked"]) == ("open", "Delivered", str(most)) for o, most in (
                (fixed, PRICE), (stream, charge(len(OTHER), MOST)))))
            self.line.mend()
            self.shut(check, self.hall, "offline", ways)
            self.pressed(check, self.hall, None)
        draft = self.hall_quote("sue")
        check("a place is kept", self.hall(f"quotes/{draft['id']}/reserve", {})["state"] == "reserved")
        ways = ways_in(fixed, stream, draft["id"], self.ref("sue"))
        with self.quiet(check, "lost"):
            self.line.cut()
            self.shut(check, self.hall, "lost", ways)
            check("what cannot be read is no 0", ask(self.hall, "GET", "bill").status == 503)
            self.line.mend()
            self.shut(check, self.hall, "lost", ways)
            self.closed(check, "lost", "unreachable", self.hall)
            check("looking works, and the door stays closed", (said := ask(self.hall, "GET", "bill")).status == 200 and said.link == "lost")
            self.pressed(check, self.hall, None)
        check("the place was not given back meanwhile", self.hall(f"quotes/{draft['id']}")["state"] == "reserved" and self.places("sue") == 1)
        self.hall(f"quotes/{draft['id']}/cancel", {})
        used, half = charge(len(OTHER), len(TEXT)), PRICE // 2
        self.ends(stream, cost=used)
        self.hall(f"orders/{fixed}/reject", {"amount": str(PRICE), "agreed": True})
        self.finished(check, result, "ben", "sue", "by use, accepted after the check", self.market.staged(), stream, used, "Settled")
        self.finished(check, result, "ben", "sue", "fixed price, rejected after it", self.market, fixed, half, "Rejected")
        self.until(lambda: not self.places("sue"), "end of the place")
        end = self.seen()
        check("two payments, two runs, six transactions", tuple(end[k] - start[k] for k in ("payments", "runs", "transactions")) == (2, 2, 6))
        check("the wallet lacks what both cost", start["balance"] - end["balance"] == used + half and end["allowances"] == 0)

    # -- again and again ---------------------------------------------------------------------------------------------------
    def ten_times(self, check, result):
        first, busy, done = self.hall("bill?size=10"), 0, 0
        programs, records = family(self.hall.process.pid), len(first["orders"])
        with self.quiet(check, "ten breaks"):
            for _ in range(TIMES):
                self.line.cut()
                self.closed(check, "lost", "unreachable", self.hall)
                self.pressed(check, self.hall, "unreachable", 0, "lost")
                self.line.mend()
                check("mended, and still closed", ask(self.hall, "POST", "quotes", {"listing": self.ref("sue"), "revision": 1, "budget": str(START)}).link == "lost")
                with ThreadPoolExecutor(5) as pool:
                    said = list(pool.map(lambda _: ask(self.hall, "POST", "link/check", {}), range(5)))
                opened = [s for s in said if s.status == 200 and s.body["state"] == "online"]
                waits = [s for s in said if (s.status, s.error) == (409, "busy")]
                check("of five checks at once at least one opens, the others say so or wait", opened and len(opened) + len(waits) == 5)
                busy, done = busy + len(waits), done + len(opened)
                again = self.hall("bill?size=10&snapshot=" + first["snapshot"])
                check("it is the same hall: it still knows the bill of before", again["orders"] == first["orders"])
                check("no program more", family(self.hall.process.pid) == programs)
            now = self.hall("bill")
            check("every order as before", (now["orders"], now["sums"]["all"], len(now["orders"])) == (first["orders"], first["sums"]["all"], records))
        result["checks_at_once"] = {"opened": done, "busy": busy}

    def short_places(self) -> None:
        """What was begun and is over cannot give its place at the seller back, because that is signed, too. So here it has to end soon."""
        self.patience = SOON
        self.configure("sue")
        self.restart_seller("sue")

    def begun_before(self, check, what: str, begin, look) -> None:
        """An order that was begun before the break is over after it, for good. begin: up to that. look: what is said of it."""
        before, records, sent = self.seen(), files_of(self.home), self.line.sent
        begin()
        said = self.until(lambda: (now := look())[0] and now, "end of an order that was begun before the break")
        time.sleep(QUIET)
        check(f"{what}: it is over, and says why", said == look() and said[1:] == ("interrupted", "0"))
        now = self.seen()
        check(f"{what}: nothing signed, sent, paid, allowed or run", {**now, "places": 0} == {**before, "places": 0} and self.sent() == before["transactions"])
        check(f"{what}: nothing came to the chain, no record of a payment", self.line.sent == sent and files_of(self.home) == records)

    def stands(self, key: str) -> tuple:
        said = self.job(key)
        return said["over"], said.get("code"), said["payment"]["charged"]

    def on_its_way(self, check, result):
        """The line breaks and is mended, and somebody has it checked, while the seller is still asked for a quote."""
        first, again = "offline-on-way-01", "offline-on-way-02"
        self.short_places()

        def broken():
            self.line.cut()
            self.closed(check, "lost", "unreachable", self.hall)
            self.line.mend()
            self.pressed(check, self.hall, None)

        def begin():
            self.lines["sue"].at("/v0/staged/quotes", act=broken)
            self.press(first)

        self.begun_before(check, "checked meanwhile", begin, lambda: self.stands(first))
        self.until(lambda: not self.places("sue"), "end of the place")
        with self.one_order(check, result, "pressed again after the check", COST) as told:
            self.press(again)
            told["order"] = self.over(again)["order"]
            self.ends(told["order"])

    def not_yet_checked(self, check, result):
        """The same, but nobody has pressed the button yet when the order comes to be paid."""
        key = "offline-on-way-03"

        def broken():
            self.line.cut()
            self.closed(check, "lost", "unreachable", self.hall)
            self.line.mend()

        def begin():
            self.lines["sue"].at("/v0/staged/quotes", act=broken)
            self.press(key)

        self.begun_before(check, "not checked", begin, lambda: self.stands(key))
        self.begun_before(check, "and checked then", lambda: self.pressed(check, self.hall, None), lambda: self.stands(key))

    # -- the money ------------------------------------------------------------------------------------------------------------
    def at_the_end(self, check, result):
        orders = [o for r in self.results for o in r["orders"]]
        coins = {name: self.plain.balance(address) for name, address in (*self.parties.items(), ("maintenance", self.plain.deployment.maintenance))}
        gross = sum(o["locked"] - o["back"] for o in orders)
        check("buyer, seller and maintenance have what the orders say", coins == {
            "ben": START - gross, "sue": sum(o["net"] for o in orders), "maintenance": sum(o["fee"] for o in orders)})
        check("the contracts hold nothing", not any(self.plain.balance(c.deployment.escrow) for c in [*self.plain.contracts(), *self.plain.by_use()]))
        total = self.hall("bill")["sums"]["all"]
        check("the bill says the same", (total["settled"]["cost"], total["market"]["fee"], total["direct"]["orders"], total["unknown"]["orders"], total["open"]["orders"])
              == (str(gross), str(coins["maintenance"]), 0, 0, 0))
        check("each order was paid once, and nothing else was sent", self.line.sent == self.sent() == 3 * len(orders))
        result["coins"] = {"buyer_paid": gross, "seller_got": coins["sue"], "maintenance_got": coins["maintenance"], "sent": self.line.sent}

    def stop_all(self) -> dict:
        done = super().stop_all()
        done["programs_that_had_to_be_killed"] += at_work_in(self.folder)
        return done


class Wallet(Payments):
    """The hall has no key. What it wants signed is asked of a program below it, and somebody has to agree there."""

    title, scenarios, all_of_them = "wallet", 5, []
    options, at_work = ("--wallet",), 2

    def run_all(self) -> None:
        self.set_up()
        self.start_hall()
        for name, action in (("fixed price: the receipt is lost and only the hall is killed", self.fixed_lost), ("three breaks, and the wallet refuses meanwhile", self.breaks),
                             ("the question of the wallet is open during the break", self.asked), ("the wallet is switched to another account", self.switched), ("at the end", self.at_the_end)):
            self.part(name, "sue", action)

    def agree(self) -> dict:
        """What somebody does in front of the wallet."""
        p = self.until(lambda: self.hall("wallet")["wallet"]["pending"], "question of the wallet")
        self.hall("wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": True})
        return p

    def pay(self) -> tuple[dict, str]:
        done = super().pay()
        self.agree()
        return done

    def settle(self, order: str) -> None:
        with ThreadPoolExecutor(1) as pool:  # the page waits for its answer until somebody has agreed
            ends = pool.submit(super().settle, order)
            self.agree()
            ends.result()

    def kill_hall(self) -> None:
        """Only the hall. The wallet notices by itself that nobody is there any more."""
        self.hall.process.kill()
        self.hall.process.wait(10)
        self.hall.http.close()
        cwd = self.nodes["ben"]
        self.until(lambda: not at_work_in(cwd), "end of the wallet without its hall")

    def breaks(self, check, result):
        with self.one_order(check, result, "bought before the breaks, accepted after", PRICE) as told:
            body, _ = self.pay()
            told["order"] = order = body["order"]
            self.until(lambda: self.hall(f"orders/{order}")["phase"] == "received", "answer")
            with self.quiet(check, "three breaks"):
                for _ in range(3):
                    self.line.cut()
                    self.shut(check, self.hall, "lost", ways_in(order, order, "a-draft", self.ref("sue")))
                    self.line.mend()
                    self.pressed(check, self.hall, None)
                    check("one hall and one wallet", family(self.hall.process.pid) in (2, None))
                check("nothing waits in the wallet", self.hall("wallet")["wallet"]["pending"] is None)
            self.settle(order)

    def asked(self, check, result):
        """The wallet asks when the line breaks. After the check it asks no more, and what it asked cannot be agreed to."""
        self.short_places()
        begun = {}

        def begin():
            draft = begun["draft"] = self.hall_quote("sue")
            self.hall(f"quotes/{draft['id']}/reserve", {})
            self.hall(f"quotes/{draft['id']}/pay", {"amount": draft["price"], "prompt": QUESTION, "max_tokens": 32, "agreed": True})
            old = self.until(lambda: self.hall("wallet")["wallet"]["pending"], "question of the wallet")
            self.line.cut()
            self.closed(check, "lost", "unreachable", self.hall)
            self.line.mend()
            self.pressed(check, self.hall, None)
            check("the wallet asked for this order, and asks no more", old["order"] == draft["order"] and self.hall("wallet")["wallet"]["pending"] is None)
            check("the old question cannot be agreed to", "error" in self.hall("wallet/decide", {"id": old["id"], "mark": old["mark"], "agreed": True}, None))

        def look() -> tuple:
            now, said = self.hall(f"quotes/{begun['draft']['id']}"), self.hall(f"orders/{begun['draft']['order']}", None, None)
            return now["state"] == "failed", (now["trouble"] or {}).get("error"), said["payment"]["charged"]

        self.begun_before(check, "asked before the break", begin, look)
        self.until(lambda: not self.places("sue"), "end of the place")
        check("nothing waits in the wallet", self.hall("wallet")["wallet"]["pending"] is None)
        with self.one_order(check, result, "ordered again after the check", PRICE) as told:
            body, _ = self.pay()
            told["order"] = body["order"]
            self.settle(told["order"])

    def switched(self, check, result):
        with self.quiet(check, "switched"):
            self.hall("wallet/switch", {"account": 1})
            self.line.cut()
            self.closed(check, "lost", "unreachable", self.hall)
            self.line.mend()
            self.pressed(check, self.hall, "wallet_moved", 2, "lost")
            self.shut(check, self.hall, "lost", [("POST", "wallet/switch", {"account": 0}), ("POST", "owed/collect", {})])
            check("one hall and one wallet", family(self.hall.process.pid) in (2, None))
            self.kill_hall()
            self.start_hall()
            check("started again it is open, with the first account", (said := self.hall("link"))["state"] == "online" and said["address"] == self.parties["ben"])


# -- all of it -------------------------------------------------------------------------------------------------------
def run_invented(timeout: float, kind: type[Behind]) -> dict:
    """As bill_nodes.py does it: a part whose orders are made by bill_world.py."""
    began, report = time.monotonic(), {"passed": False, "error": None}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        one = kind(Path(name), timeout)
        try:
            one.run_all()
        except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001 - in fixed words, see two_nodes.py
            here = [f.lineno for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).name == Path(__file__).name]
            report["error"] = describe(error) | {"line": here[-1] if here else None}
        finally:
            cleanup, private = one.stop_all(), one.private()
            logs = "".join(p.read_text(encoding="utf-8") for p in one.logs)
    report |= {"checks": one.checks, "figures": one.figures, "logs_are_clean": len(private) == 3 and not any(p in logs for p in private),
               "cleanup": {**cleanup, "temporary_folder_removed": not Path(name).exists()}, "seconds": round(time.monotonic() - began, 1)}
    report["passed"] = report["error"] is None and all(one.checks.values()) and report["logs_are_clean"] and report["cleanup"] == {
        "programs_that_had_to_be_killed": 0, "ports_still_open": 0, "temporary_folder_removed": True}
    return {"passed": False, "error": {"category": "private data in the report"}} if any(p in json.dumps(report, ensure_ascii=False) for p in private) else report


RUNS = (History, Strangers, Payments, Wallet)


def exercise(timeout: float, only: str = "") -> dict:
    """All of them side by side."""
    began, chosen = time.monotonic(), [r for r in RUNS if only in r.title]
    with ThreadPoolExecutor(len(chosen)) as pool:
        try:
            done = dict(zip((r.title for r in chosen), pool.map(
                lambda kind: (run_invented if issubclass(kind, Behind) else market_nodes.run)(timeout, kind), chosen), strict=True))
        except KeyboardInterrupt:
            for one in (*Behind.all_of_them, *Payments.all_of_them, *Wallet.all_of_them):  # each cleans up after itself
                one.stop_at = 0
            raise
    ends = [r["cleanup"] for r in done.values() if "cleanup" in r]
    report = {"scope": "one computer, loopback only, test tokens, invented orders, no model", "passed": all(r["passed"] for r in done.values()),
              "seconds": round(time.monotonic() - began, 1), "parts": done,
              "cleanup": {k: all(e[k] for e in ends) if k == "temporary_folder_removed" else sum(e[k] for e in ends) for k in ends[0]} if ends else {}}
    if any(s in json.dumps(report, ensure_ascii=False) for s in (QUESTION, OTHER, TEXT, "0x")):
        return {"passed": False, "error": {"category": "private data in the report"}, "parts": {}}
    return report


def table(report: dict) -> str:
    lines = []
    for title, part in report["parts"].items():
        if "scenarios" not in part:
            some = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in part.get("figures", {}).items())
            lines += [f"{title}: {len(part.get('checks', ()))} kinds of checks{', ' + some if some else ''}"]
            lines += [f"  {'ok' if passed else 'NO'}  {what}" for what, passed in part.get("checks", {}).items()]
        else:
            lines.append(f"{title:52} {'ends':8} {'locked':>7} {'back':>7} {'net':>7} {'fee':>5}")
            for r in part["scenarios"]:
                more = {k: r[k] for k in ("addresses", "checks_at_once", "coins") if k in r}
                lines.append(f"  {'ok' if r['passed'] else 'NO'}  {r['name']}, {len(r['checks'])} kinds of checks" + "".join(f"; {k.replace('_', ' ')}: {v}" for k, v in more.items()))
                lines += [f"      {o['what']:46} {o['ends']:8} {o['locked']:7} {o['back']:7} {o['net']:7} {o['fee']:5}" for o in r["orders"]]
        if not part["passed"]:
            lines.append("  FAILED: " + json.dumps({k: part.get(k) for k in ("error", "books", "logs_are_clean", "listings_are_clean", "cleanup") if k in part}))
    return "\n".join([*lines, f"passed in {report['seconds']} s" if report["passed"] else "FAILED " + json.dumps(report.get("error"))])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", default="", help="one of these parts: " + ", ".join(r.title for r in RUNS))
    parser.add_argument("--json", action="store_true", help="the whole report instead of a table")
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    options = parser.parse_args()
    try:
        report = exercise(options.timeout, options.only)
    except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001
        report = {"passed": False, "error": describe(error), "parts": {}}
    print(json.dumps(report, indent=2) if options.json else table(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
