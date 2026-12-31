"""Several programs with one wallet: counted on the chain, between separate programs.
多个程序共用一个钱包：独立进程演练，只按链上数据核对。

  uv run python scripts/wallet_nodes.py [--all] [--json]

SIMULATED: new local test chains, worthless tokens, a fixed text and no model. A wallet is shared by two halls in one folder, or by
folders with a copy of the same test key. In front of each program is a line of its own to the chain. It writes down every
transaction that the program sends, whatever the chain says to it, and it can hold one back until another program has written its
own. So both have the same number for certain, not by luck, unless the programs take turns: then nobody comes, and it goes on.

What was paid, allowed, run and kept is counted at the chain, at the sellers and at their models, and compared with what each
program says about its own order. "apart" are programs that cannot take turns, because their folders for that are different.

Prints a table, or with --json a report, without a question, an answer, an address or a key. Exits with 0 only if all is as it
should be and everything started here is gone again. About a minute and a quarter, and with --all about three.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.client import HTTPException
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import retry_nodes
from chain_line import ChainLine
from demo import free_port
from eth_account.typed_transactions import TypedTransaction
from gated_model import GatedModel
from hall_nodes import Page
from hexbytes import HexBytes
from limit_nodes import HOME, MOST, PRICE, STEP, TEXT, Line, charge
from market_nodes import run
from retry_nodes import RetryRun
from two_nodes import START, Failed, describe
from upgrade_nodes import source
from web3 import Web3

from peercompute import devchain
from peercompute.chain import Chain, Deployment
from peercompute.local import load_or_create_key, read_private, write_private
from peercompute.procs import interrupt_on_termination, kill_tree, spawn

EARLIER = ("f3855dc", "9afab84")  # programs that know nothing of taking turns; the second one has no `payment` either
QUESTIONS = tuple(f"共用钱包演练，第{n}个问题{'？' * n}" for n in range(1, 10))  # each of another length, so each may cost another sum
PATIENCE = 2.5  # seconds that one program is held back until the other has written its transaction
CERTAIN = 8  # the same if the other one comes for certain. A program itself gives up after ten
APPROVE = "095ea7b3"
OVER = "confirmed", "authorised_unpaid", "not_authorised", "refused"  # what a page says when it is certain


# -- the line of one program --------------------------------------------------------------------------------------
class Way(ChainLine):
    """Between one program and the chain. It says what was sent, however often, and changes only the fee that is offered."""

    def __init__(self, target: str):
        self.log, self.plans, self.fee = [], [], 0  # fee: what this program is told that a unit of gas costs, or 0: as it is
        super().__init__(target)

    def at(self, what: str, before=None, after=None, cut: bool = False) -> None:
        """At the next transaction of this kind, approve or other, or before the program hears that one is in a block: mined.
        cut: it gets through, and nothing is heard of it or of anything later."""
        self.plans.append(SimpleNamespace(what=what, before=before, after=after, cut=cut))

    def mend(self) -> None:
        super().mend()
        self.plans.clear()
        self.fee = 0

    def _take(self, what: str):
        with self._lock:
            found = next((p for p in self.plans if p.what == what), None)
            if found:
                self.plans.remove(found)
            return found

    def _costs(self, answer: bytes) -> bytes:
        said = json.loads(answer)
        found = said.get("result")
        if isinstance(found, dict) and found.get("baseFeePerGas"):
            found["baseFeePerGas"] = hex(self.fee)
        elif isinstance(found, str):
            said["result"] = hex(self.fee)
        return json.dumps(said).encode()

    def _passes(self):
        way = self

        class Handler(super()._passes()):
            def do_POST(self):
                body = self.body()
                if way.dead:
                    return self.silent()
                asked, plan, entry = json.loads(body), None, None
                if sends := asked["method"] == "eth_sendRawTransaction":
                    raw = HexBytes(asked["params"][0])
                    tx = TypedTransaction.from_bytes(raw).as_dict()
                    data = bytes(tx["data"]).hex()
                    entry = {"hash": Web3.keccak(raw).hex(), "number": int(tx["nonce"]), "what": "approve" if data.startswith(APPROVE) else "other",
                             "amount": int(data[-64:], 16) if data.startswith(APPROVE) else None, "refused": None}
                    plan = way._take(entry["what"])
                    if plan and plan.before:
                        plan.before()
                    way.log.append(entry)
                try:
                    answer = self.on(body, sends)
                except (OSError, HTTPException):
                    return self.silent()
                if asked["method"] == "eth_getTransactionReceipt" and json.loads(answer).get("result") and (mined := way._take("mined")):
                    mined.before()
                if entry:
                    entry["refused"] = (json.loads(answer).get("error") or {}).get("message")
                if plan and plan.after:
                    plan.after()
                if plan and plan.cut:
                    way.dead = True
                    return self.silent()
                if way.fee and asked["method"] in ("eth_getBlockByNumber", "eth_maxPriorityFeePerGas", "eth_gasPrice"):
                    answer = way._costs(answer)
                self.answer(answer)

        return Handler


class Meeting:
    """Both transactions are written before either goes to the chain, `first` first. Whoever waits in vain goes on alone."""

    def __init__(self, first: tuple[Way, str], second: tuple[Way, str], when_first=None, patience: float = PATIENCE):
        self.first, self.second, self.done, self.met = threading.Event(), threading.Event(), threading.Event(), False

        def one():
            if when_first:
                when_first()
            self.first.set()
            self.met |= self.second.wait(patience)

        def two():
            self.second.set()
            if self.first.wait(patience):
                self.done.wait(9)
            else:
                self.second.clear()  # gone on without the first

        first[0].at(first[1], before=one, after=self.done.set)
        second[0].at(second[1], before=two)


# -- one hall and its orders ------------------------------------------------------------------------------------------
class Hall:
    """One program of the buyer. Several may have one folder, or one wallet."""

    def __init__(self, nodes: "WalletRun", name: str, seller: str):
        self.nodes, self.name, self.seller = nodes, name, seller
        self.way = nodes.lines["way of " + name] = Way(nodes.env["PEERCOMPUTE_RPC"])  # closed with the others
        self.version = {}
        self.start()

    def start(self) -> None:
        self.nodes.where[self.name] = {"PEERCOMPUTE_RPC": self.way.url, "PEERCOMPUTE_WALLETS": str(self.nodes.desk(self.name))} | self.version
        self.page = Page(self.nodes.beside(), self.name, "market", "hall", "--no-wallet")

    def kill(self) -> None:
        kill_tree(self.page.process)
        self.page.process.wait(10)

    def restart(self) -> None:
        self.kill()
        self.start()

    def order(self, kind: str, number: int) -> "Order":
        return Order(self, kind, number)

    def rows(self) -> list[dict]:
        return [*self.page("orders")["orders"], *self.page("streams")["orders"]]


class Order:
    """One question that somebody asks on the page of one hall, by use or for a fixed price."""

    def __init__(self, hall: Hall, kind: str, number: int):
        self.hall, self.kind, self.question, self.key, self.id = hall, kind, QUESTIONS[number], f"order-{os.urandom(8).hex()}", None
        self.locked, self.cost = (PRICE, PRICE) if kind == "fixed" else (charge(len(self.question), MOST), charge(len(self.question), len(TEXT)))
        self.draft = None
        self.refusal = self.press()

    def press(self) -> dict | None:
        """The button. What it says if it is refused at once."""
        page, seller = self.hall.page, self.hall.nodes.ref(self.hall.seller)
        if self.kind == "use":
            said = page("streams", {"key": self.key, "listing": seller, "prompt": self.question, "max_chars": MOST, "max_spend": str(START),
                                    "step": STEP, "agreed": True}, None)
            return said if "error" in said else None
        said = page("quotes", {"listing": seller, "revision": 1, "budget": str(PRICE)}, None)
        for step, body in (("reserve", {}), ("pay", {"amount": str(PRICE), "prompt": self.question, "max_tokens": 32, "agreed": True})):
            if "error" in said:
                return said
            self.draft, self.id = said["id"], said["order"]
            said = page(f"quotes/{self.draft}/{step}", body, None)
        return said if "error" in said else None

    def look(self) -> dict:
        """working, order, state, about, charged, allowance, code, next and the words."""
        if self.refusal:
            return {"working": False, "state": "refused", "charged": "0", "code": self.refusal["error"], "order": self.refusal.get("order"),
                    "words": self.refusal["message"], "allowance": None, "next": None}
        page = self.hall.page
        if self.kind == "use":
            said = page("streams/request/" + self.key, None, None)
            working, order, trouble, code = not said.get("over", True), said.get("order"), said.get("trouble"), said.get("code")
        else:
            draft = page(f"quotes/{self.draft}")
            said, trouble = page(f"orders/{self.id}", None, None), draft["trouble"]
            working, order, code = draft["state"] == "paying" and not trouble, self.id, trouble and trouble["error"]
            trouble = trouble and trouble["message"]
        payment = said.get("payment") or {}
        order = payment.get("order") or order
        self.id = self.id or order
        return {"working": working, "words": trouble, "order": order,
                **{k: payment.get(k) for k in ("state", "about", "charged", "allowance", "next")}, "code": code or payment.get("code")}

    def end(self) -> dict:
        return self.hall.nodes.until(lambda: not (now := self.look())["working"] and now, "end of the work on an order")

    def certain(self, seconds: float) -> dict:
        """What is said in the end, and `unknown_for`: how long after the work was over it was still uncertain."""
        said, began, waited = self.end(), time.monotonic(), 0
        while said["state"] not in OVER and waited < seconds:
            time.sleep(0.2)
            said, waited = self.look(), round(time.monotonic() - began, 1)
        return said | {"unknown_for": waited}

    def finish(self) -> None:
        """Read and accepted."""
        self.hall.nodes.answered(self.hall, self.kind, self.id)
        self.hall.nodes.accept(self.hall, self)


# -- one chain, some sellers, and programs of one buyer ----------------------------------------------------------------
class WalletRun(RetryRun):
    """The names of the programs come first. Those in `same` have the folder of another one, the others a copy of its key."""

    programs_of_buyer: ClassVar = {"ben": "sue", "bea": "ann"}  # each with a seller of its own: one keeps one unpaid place for a buyer
    same: ClassVar = {}
    apart = False  # whether each has a folder of its own for taking turns
    listed = True  # sold in the market, with its fee
    whole = False  # whether the parts are done, too, that are there with --all
    patience = 60  # a program is started anew within this time
    buyers = ("ben",)
    all_of_them: ClassVar = []

    def __init_subclass__(cls):
        cls.sellers = tuple(dict.fromkeys(cls.programs_of_buyer.values()))
        cls.people, cls.markets = dict.fromkeys(cls.sellers, "ben"), dict.fromkeys(cls.sellers, cls.listed)
        cls.names = ("operator", *cls.sellers, *(n for n in cls.programs_of_buyer if n not in cls.same))
        cls.secret_count = 1 + 2 * len(cls.sellers) + len(QUESTIONS) + 1  # one key for all of the buyer

    def desk(self, name: str) -> Path:
        return self.folder / ("turns of " + name if self.apart else "turns")

    def set_up(self) -> None:
        self.starting, self.log_of, self.pages, self.open_ports, self.judges = threading.Lock(), {}, [], [], []
        self.now, self.lines, self.models, self.where, self.halls = {}, {}, {}, {}, {}
        self.nodes |= {name: self.nodes[whose] for name, whose in self.same.items()}
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        rpc, deployment = self.env["PEERCOMPUTE_RPC"], Deployment.load(operator / "deployment.json")
        self.plain = Chain(rpc, deployment)
        self.market = self.plain.market()
        self.parties, self.ports, self.programs = {}, {n: (free_port(), free_port()) for n in self.sellers}, {}
        for name in self.names[1:]:
            shutil.copy(operator / "deployment.json", self.nodes[name])
        self.parties["ben"] = load_or_create_key(self.nodes["ben"] / HOME).address
        for name in self.names[1 + len(self.sellers):]:
            if name != "ben":
                write_private(self.nodes[name] / HOME / "test-key", read_private(self.nodes["ben"] / HOME / "test-key"))
        devchain.faucet(rpc, deployment, self.parties["ben"], START)
        for name in self.sellers:
            self.parties[name] = load_or_create_key(self.nodes[name] / ".peercompute/provider").address
            devchain.faucet(rpc, deployment, self.parties[name], 0)
            self.models[name], self.lines[name] = GatedModel(TEXT), Line(self.ports[name][0])
            self.configure(name)
            self.start_program(name)
        for name in self.sellers:
            self.wait_ready(name)
        if self.listed:
            self.together(*(lambda n=n: self.cli(n, "market", "publish", "listed.toml", "chat") for n in self.sellers))
        self.scanned, self.reverted = 0, 0

    def open_halls(self) -> None:
        self.halls = dict(zip(self.programs_of_buyer, self.together(
            *(lambda n=n, s=s: Hall(self, n, s) for n, s in self.programs_of_buyer.items())), strict=True))

    def part(self, name: str, action, more: bool = False) -> None:
        """A part that fails is written down with what was said and counted, and the next one is tried all the same."""
        if more and not self.whole:
            self.scenarios -= 1
            return
        if self.results and self.results[-1].get("failed"):
            self.recover()
        began = time.monotonic()
        try:
            super().part(name, self.sellers[0], action)
            self.results[-1]["seconds"] = round(time.monotonic() - began, 1)
        except Failed as error:
            if self.stop_at < time.monotonic():
                raise
            self.results[-1]["failed"] = describe(error)

    def recover(self) -> None:
        self.let_go()
        for hall in self.halls.values():
            hall.way.mend()
            hall.restart()
        with suppress(Failed):
            self.until(lambda: not any(self.places(s) for s in self.sellers), "end of the places")
        if self.halls:
            self.known_to_all()

    # -- counting ---------------------------------------------------------------------------------------------------------
    def seen(self) -> dict:
        """All of it at the chain, at the sellers and at the models. Nothing here is what a program of the buyer says."""
        me, eth = self.parties["ben"], self.plain.w3.eth
        height = eth.block_number
        for number in range(self.scanned, height + 1):
            for tx in eth.get_block(number, True)["transactions"]:
                if tx["from"] == me:
                    self.reverted += eth.get_transaction_receipt(tx["hash"])["status"] != 1
        self.scanned = height + 1
        contracts = [*self.plain.contracts(), *self.plain.by_use()]
        left = [(c.deployment.escrow, self.plain.token.functions.allowance(me, c.deployment.escrow).call()) for c in contracts]
        return {"balance": self.plain.balance(me), "transactions": eth.get_transaction_count(me), "allowances": {c: a for c, a in left if a},
                "payments": {o for _, o in self.paid("ben")}, "runs": {s: self.models[s].calls for s in self.sellers},
                "places": sum(self.places(s) for s in self.sellers), "reverted": self.reverted,
                "sellers": {s: self.plain.balance(self.parties[s]) for s in self.sellers}, "fees": self.plain.balance(self.plain.deployment.maintenance)}

    def tell(self, result: dict, orders: list["Order"], ends: list[dict], before: dict) -> None:
        """For the report: what each program says, and what is on the chain at the same moment."""
        now = self.seen()
        result["said"] = result.get("said", []) + [
            {"program": o.hall.name, "kind": o.kind, "state": e["state"], "charged": e["charged"], "code": e["code"], "words": e["words"],
             "unknown_for": e.get("unknown_for"), "paid": o.id in now["payments"]} for o, e in zip(orders, ends, strict=True)]
        result["counted"] = result.get("counted", []) + [
            {"payments": len(now["payments"] - before["payments"]), "transactions": now["transactions"] - before["transactions"],
             "reverted": now["reverted"] - before["reverted"], "sent": [f"{h.name} {t['what']}" for h in self.halls.values() for t in h.way.log], "allowed": sum(now["allowances"].values()), "places": now["places"],
             "missing": before["balance"] - now["balance"], "turned_away": [t["refused"][:60] for h in self.halls.values() for t in h.way.log if t["refused"]]}]

    def answered(self, hall: Hall, kind: str, order: str) -> None:
        if kind == "use":
            self.until(lambda: self.state(order) == "Delivered", "delivery")
            self.until(lambda: hall.page(f"streams/{order}/text", None, None).get("text") == TEXT, "answer")
            return

        def received():
            now = hall.page(f"orders/{order}")
            if now["phase"] not in ("paying", "working", "received"):
                hall.page(f"orders/{order}/fetch", {})
            return now["phase"] == "received"

        self.until(received, "answer")

    def accept(self, hall: Hall, order: "Order", status: int | None = 200) -> dict:
        path, sum_of_it = ("streams", "cost") if order.kind == "use" else ("orders", "amount")
        return hall.page(f"{path}/{order.id}/confirm", {"agreed": True, sum_of_it: str(order.cost)}, status)

    def contract_of(self, order: str):
        return next(c for c, o in self.paid("ben") if o == order)

    def state(self, order: str) -> str:
        return self.contract_of(order).order(order).state

    def ordered(self, result: dict, *wanted: tuple[Hall, str, int], seconds: float = 8) -> tuple[list[Order], list[dict], dict]:
        """All at the same moment."""
        for hall in self.halls.values():
            hall.way.log.clear()
        before = self.seen()
        orders = self.together(*(lambda w=w: w[0].order(*w[1:]) for w in wanted))
        ends = self.together(*(lambda o=o: o.certain(seconds) for o in orders))
        self.tell(result, orders, ends, before)
        return orders, ends, before

    def complete(self, check, result: dict, what: str, orders: list[Order], before: dict, transactions: int | None = None) -> None:
        """These orders and no other were paid since. They are read and accepted, and every unit is where it belongs."""
        transactions = 3 * len(orders) if transactions is None else transactions  # allowance, payment and decision
        check(f"{what}: paid, and no other payment", self.seen()["payments"] - before["payments"] == {o.id for o in orders})
        self.together(*(o.finish for o in orders))
        for order in orders:
            row = self.finished(check, result, "ben", order.hall.seller, f"{what}, {order.kind}", self.contract_of(order.id), order.id, order.cost, "Settled")
            check(f"{what}: locked what was agreed", row["locked"] == order.locked)
        self.until(lambda: not any(self.places(s) for s in self.sellers), "free places")
        after = self.seen()
        check(f"{what}: {transactions} transactions", after["transactions"] - before["transactions"] == transactions)
        check(f"{what}: none of them failed", after["reverted"] == before["reverted"])
        check(f"{what}: no allowance left", not after["allowances"])
        check(f"{what}: one run for each", all(after["runs"][s] - before["runs"][s] == sum(o.hall.seller == s for o in orders) for s in self.sellers))
        gross, fees = Counter(), Counter()
        for order in orders:
            gross[order.hall.seller] += order.cost
            fees[order.hall.seller] += order.cost // 100 if self.listed else 0
        check(f"{what}: the wallet lacks what they cost", before["balance"] - after["balance"] == sum(gross.values()))
        check(f"{what}: each seller has the rest", all(after["sellers"][s] - before["sellers"][s] == gross[s] - fees[s] for s in self.sellers))
        check(f"{what}: maintenance has its part", after["fees"] - before["fees"] == sum(fees.values()))
        result["orders"][-1]["transactions"] = transactions
        self.adds_up(check, what)

    def adds_up(self, check, what: str) -> None:
        """What the orders of all folders are said to have taken is what the one wallet lacks."""
        rows = [r for name, hall in self.halls.items() if name not in self.same for r in hall.rows()]
        charged = [r["payment"]["charged"] for r in rows]
        check(f"{what}: every order says what it took", None not in charged)
        check(f"{what}: together what the wallet lacks", sum(map(int, charged)) == START - self.plain.balance(self.parties["ben"]))

    def known_to_all(self, but: str = "") -> None:
        """A folder that does not know an order of its wallet makes no new one, until its owner has closed the program and looked at the list."""
        paid = {o for _, o in self.paid("ben")}

        def look(name: str) -> None:
            file = self.nodes[name] / HOME / "accepted-orders.json"
            halls = [self.halls[n] for n in (name, *(s for s, whose in self.same.items() if whose == name)) if n in self.halls]
            if name in self.same or name == but or paid <= self.written(name) | set(json.loads(read_private(file)) if file.exists() else ()):
                return
            for hall in halls:
                hall.kill()
            self.cli(name, "buyer", "reconcile", "--accept")
            for hall in halls:
                hall.start()

        self.together(*(lambda n=n: look(n) for n in self.programs_of_buyer))

    def written(self, name: str) -> set[str]:
        """Orders that this folder has a record of."""
        return {p.stem for p in (self.nodes[name] / HOME).rglob("0x*.json") if len(p.stem) == 66}

    def certainly_not(self, check, what: str, order: Order, said: dict, codes: tuple[str, ...], left: int = 0) -> None:
        """This order was not paid, and it says so, for this reason."""
        check(f"{what}: certain", said["state"] in OVER and said["unknown_for"] < 5)
        check(f"{what}: not paid, and nothing charged", (order.id not in self.seen()["payments"], said["state"] != "confirmed", said["charged"]) == (True, True, "0"))
        check(f"{what}: {' or '.join(codes)}", said["code"] in codes)
        check(f"{what}: its own number is named, and the next step", (said["order"], said["next"]) == (order.id, "order_again") and order.id)
        check(f"{what}: the words do not blame the price", said["words"] and not any(w in said["words"] for w in ("价格核对", "预算")))
        check(f"{what}: an allowance of {left}", said["allowance"] == str(left))

    # -- afterwards --------------------------------------------------------------------------------------------------------
    def secrets(self) -> list[str]:
        files = {p for node in self.nodes.values() for name in ("test-key", "admin-token") for p in node.rglob(name)}
        return sorted({*(p.read_text(encoding="utf-8").strip().removeprefix("0x") for p in files), *QUESTIONS, TEXT})


class InTurn(WalletRun):
    """Only one hall over a folder sells by use there. That is ben's."""

    title, scenarios = "three halls that take turns, two of them in one folder", 6
    programs_of_buyer: ClassVar = {"ben": "sue", "bea": "ann", "bob": "joe"}
    same: ClassVar = {"bob": "ben"}

    def run_all(self) -> None:
        self.set_up()
        self.open_halls()
        self.part("three programs at the same moment", self.three)
        self.part("different contracts at the same moment", self.contracts, more=True)
        self.part("the same contract at the same moment", self.contract, more=True)
        self.part("one folder, by use and a fixed price", lambda *a: self.in_one(*a, "use", 5))
        self.part("one folder, two fixed prices", lambda *a: self.in_one(*a, "fixed", 2), more=True)
        self.part("the payment of one is unknown, the other goes on", self.unknown)

    def go(self, check, result, *wanted) -> None:
        """A folder makes no order once it sees one on the chain that it does not know. So nobody pays before all have written theirs down."""
        ways, known = [w[0].way for w in wanted], {w[0].name: self.written(w[0].name) for w in wanted}

        def all_written():
            stop = time.monotonic() + CERTAIN
            while time.monotonic() < stop and any(self.written(name) == old for name, old in known.items()):
                time.sleep(0.05)

        for way in ways:
            way.at("other", before=all_written)
        meeting = Meeting((ways[0], "approve"), (ways[1], "approve"))
        orders, ends, before = self.ordered(result, *wanted)
        result["met"] = meeting.met
        check("all of them are paid", all(e["state"] == "confirmed" and not e["code"] for e in ends))
        self.complete(check, result, "both" if len(orders) == 2 else "all", orders, before)
        check("nothing was sent in vain", all(not t["refused"] for h in self.halls.values() for t in h.way.log))
        with self.nothing_moves(check, "a later order"):
            said = orders[1].hall.order("use", 8).end()
            check("a later order: refused until the owner of the folder has looked at the orders of the other", said["code"] == "older_records")
        self.known_to_all()

    def contracts(self, check, result):
        self.go(check, result, (self.halls["ben"], "use", 0), (self.halls["bea"], "fixed", 1))

    def contract(self, check, result):
        self.go(check, result, (self.halls["ben"], "use", 2), (self.halls["bea"], "use", 3))

    def three(self, check, result):
        self.go(check, result, (self.halls["ben"], "use", 4), (self.halls["bea"], "fixed", 5), (self.halls["bob"], "fixed", 6))

    def in_one(self, check, result, kind: str, number: int):
        ben, bob = self.halls["ben"], self.halls["bob"]
        meeting = Meeting((ben.way, "approve"), (bob.way, "approve"))
        orders, ends, before = self.ordered(result, (ben, kind, number), (bob, "fixed", number + 1))
        result["met"] = meeting.met
        check("both are paid", all(e["state"] == "confirmed" and not e["code"] for e in ends))
        self.complete(check, result, "both", orders, before)
        self.known_to_all()

    def unknown(self, check, result):
        ben, bea = self.halls["ben"], self.halls["bea"]
        ben.way.at("other", cut=True)
        [first], [said], before = self.ordered(result, (ben, "use", 7), seconds=1)
        check("unknown", (said["state"], said["charged"]) == ("unknown", None))
        self.known_to_all(but="ben")
        [second], [other], _ = self.ordered(result, (bea, "use", 8))
        check("the other one is paid", other["state"] == "confirmed")
        first.press()
        check("pressed again it is still unknown", first.end()["state"] == "unknown" and not ben.way.log)
        ben.way.mend()
        ben.page.connect()
        first.press()
        check("then its payment is found", (now := first.end())["state"] == "confirmed" and now["order"] == first.id)
        self.complete(check, result, "both", [first, second], before)


class Apart(WalletRun):
    title, scenarios, apart = "two folders that cannot take turns", 7, True

    def run_all(self) -> None:
        self.set_up()
        self.open_halls()
        self.part("the same number, the second one is turned away", self.turned_away, more=True)  # as next to an earlier version
        self.part("both send the very same allowance", self.identical, more=True)
        self.part("the payment is displaced by a dearer transaction", self.displaced)
        self.part("the allowance of one is enough for the other", lambda *a: self.allowance(*a, "fixed", (4, 5)), more=True)
        self.part("the allowance of one is replaced by the other", lambda *a: self.allowance(*a, "use", (4, 5)))
        self.part("accepted with the same number, one is turned away", lambda *a: self.accepted(*a, (0, 1), "number_taken"), more=True)
        self.part("accepted with the same number, one is displaced", lambda *a: self.accepted(*a, (2, 3), "displaced"), more=True)

    def once_more(self, check, result, order: Order, transactions: int = 3) -> None:
        """Somebody orders again by hand. That is a new order, and the only one that is paid."""
        self.known_to_all()
        [again], [said], before = self.ordered(result, (order.hall, order.kind, QUESTIONS.index(order.question)))
        check("ordered again: paid", said["state"] == "confirmed" and again.id != order.id)
        self.complete(check, result, "ordered again", [again], before, transactions)
        check("the first order was never paid", order.id not in self.seen()["payments"])
        self.known_to_all()

    def turned_away(self, check, result):
        ben, bea = self.halls["ben"], self.halls["bea"]
        meeting = Meeting((ben.way, "approve"), (bea.way, "approve"), patience=CERTAIN)
        (first, second), (one, two), before = self.ordered(result, (ben, "use", 0), (bea, "fixed", 1))
        result["met"] = meeting.met
        check("both had the same number", meeting.met)
        check("the first one is paid", one["state"] == "confirmed")
        self.certainly_not(check, "the second one", second, two, ("number_taken",))
        check("it was sent once and not again", len(bea.way.log) == 1)
        self.until(lambda: not self.places("ann"), "place given back")
        self.complete(check, result, "the first one", [first], before)
        self.once_more(check, result, second)

    def identical(self, check, result):
        """The same sum for the same contract with the same number: that is one transaction, whoever sends it. One allowance, for one payment.
        Nobody can know that before the second payment, which fails without taking anything."""
        ben, bea = self.halls["ben"], self.halls["bea"]
        ben.way.fee = bea.way.fee = 10**10
        meeting = Meeting((ben.way, "approve"), (bea.way, "approve"), patience=CERTAIN)
        orders, ends, before = self.ordered(result, (ben, "fixed", 6), (bea, "fixed", 7))
        result["met"] = meeting.met
        check("it was one transaction", meeting.met and len({t["hash"] for h in (ben, bea) for t in h.way.log if t["what"] == "approve"}) == 1)
        paid = [e["state"] == "confirmed" for e in ends]
        check("one of them is paid", sorted(paid) == [False, True])
        yes, no = paid.index(True), paid.index(False)
        self.certainly_not(check, "the other one", orders[no], ends[no], ("number_taken", "wallet_busy", "chain_refused"))
        self.until(lambda: not self.places(orders[no].hall.seller), "place given back")
        failed = self.seen()["reverted"] - before["reverted"]
        check("at most one payment that failed", failed <= 1)
        orders[yes].finish()
        self.finished(check, result, "ben", orders[yes].hall.seller, "the paid one", self.contract_of(orders[yes].id), orders[yes].id, PRICE, "Settled")
        check("one payment, and no allowance left", (len(self.seen()["payments"] - before["payments"]), self.seen()["allowances"]) == (1, {}))
        self.once_more(check, result, orders[no])

    def displaced(self, check, result):
        """The one that is waiting for its block is a payment. The other program offers more, so the chain takes that instead."""
        ben, bea = self.halls["ben"], self.halls["bea"]
        ben.way.log.clear()
        bea.way.log.clear()
        before, begun = self.seen(), threading.Event()
        meeting = Meeting((ben.way, "other"), (bea.way, "approve"), when_first=lambda: (self.hold_blocks(), begun.set()), patience=CERTAIN)
        first = ben.order("use", 2)
        begun.wait(20)
        bea.way.fee = 10**11
        second = bea.order("fixed", 3)
        self.until(lambda: len(bea.way.log) == 1 and len(ben.way.log) == 2, "both transactions")
        time.sleep(0.5)
        self.let_go()
        ends = self.together(lambda: first.certain(50), lambda: second.certain(8))
        result["met"] = meeting.met
        self.tell(result, [first, second], ends, before)
        check("both had the same number, and the chain took both", meeting.met and not any(t["refused"] for t in ben.way.log + bea.way.log))
        self.certainly_not(check, "the displaced one", first, ends[0], ("displaced",), first.locked)
        check("nothing was sent again", len(ben.way.log) == 2)
        check("the other one is paid", ends[1]["state"] == "confirmed")
        check("nobody touched the allowance of the first", list(self.seen()["allowances"].values()) == [first.locked])
        self.until(lambda: not self.places("sue"), "place given back")
        bea.way.mend()
        second.finish()
        self.finished(check, result, "ben", "ann", "the dearer one", self.contract_of(second.id), second.id, PRICE, "Settled")
        after = self.seen()
        check("one payment, four transactions", (len(after["payments"] - before["payments"]), after["transactions"] - before["transactions"]) == (1, 4))
        self.once_more(check, result, first, transactions=2)  # the allowance is still there

    def accepted(self, check, result, numbers: tuple[int, int], code: str):
        """Two orders that are paid, and both are accepted at the same moment. One stays as it is, and can be accepted again."""
        ben, bea = self.halls["ben"], self.halls["bea"]
        [second], [two], before = self.ordered(result, (bea, "fixed", numbers[1]))
        self.known_to_all()
        [first], [one], _ = self.ordered(result, (ben, "use", numbers[0]))
        check("both are paid", one["state"] == two["state"] == "confirmed")
        for hall, order in ((ben, first), (bea, second)):
            self.answered(hall, order.kind, order.id)
        ben.way.log.clear()
        bea.way.log.clear()
        begun, hold = threading.Event(), code == "displaced"
        meeting = Meeting((ben.way, "other"), (bea.way, "other"), when_first=lambda: (hold and self.hold_blocks(), begun.set()), patience=CERTAIN)
        with ThreadPoolExecutor(2) as pool:
            mine = pool.submit(self.accept, ben, first, None)
            begun.wait(20)
            bea.way.fee = 10**11 if hold else 0
            its = pool.submit(self.accept, bea, second, None)
            if hold:
                self.until(lambda: len(bea.way.log) == 1 and len(ben.way.log) == 1, "both transactions")
                time.sleep(0.5)
                self.let_go()
            said = {first: mine.result(), second: its.result()}
        bea.way.mend()
        result["met"] = meeting.met
        lost, done = (first, second) if hold else (second, first)
        check("both had the same number", meeting.met)
        check("one is accepted", (self.state(done.id), "error" in said[done]) == ("Settled", False))
        check(f"the other one: {code}", said[lost].get("error") == code)
        check("the other one stands as before, and it was sent once", (self.state(lost.id), len(lost.hall.way.log)) == ("Delivered", 1))
        self.accept(lost.hall, lost)
        for order in (first, second):
            self.finished(check, result, "ben", order.hall.seller, f"accepted, {order.kind}", self.contract_of(order.id), order.id, order.cost, "Settled")
        after = self.seen()
        check("two payments, six transactions, none failed", (len(after["payments"] - before["payments"]), after["transactions"] - before["transactions"],
                                                              after["reverted"] - before["reverted"]) == (2, 6, 0))
        check("the wallet lacks both, once", before["balance"] - after["balance"] == first.cost + second.cost)
        self.known_to_all()

    def allowance(self, check, result, kind: str, numbers: tuple[int, int]):
        """The first program has its allowance in a block and has not paid. Then comes the second one, up to its payment."""
        ben, bea = self.halls["ben"], self.halls["bea"]
        ben.way.log.clear()
        bea.way.log.clear()
        before, ready, go = self.seen(), threading.Event(), threading.Event()

        def meanwhile():
            go.set()
            stop = time.monotonic() + CERTAIN
            while time.monotonic() < stop and not bea.way.log:
                time.sleep(0.05)
            time.sleep(1.1)  # until it is in a block, too

        # The second one hears its seller for the last time before its allowance when the first one has its own.
        self.lines["ann"].at("/v0/reservations" if kind == "fixed" else "/v0/staged/quotes", lambda: (ready.set(), go.wait(20)), skip=kind == "fixed")
        second = bea.order(kind, numbers[1])
        ready.wait(20)
        ben.way.at("mined", before=meanwhile)
        first = ben.order(kind, numbers[0])
        orders, ends = [first, second], [first.certain(8), second.certain(8)]
        self.tell(result, orders, ends, before)
        paid = [e["state"] == "confirmed" for e in ends]
        check("one of them is paid", sorted(paid) == [False, True])
        yes, no = paid.index(True), paid.index(False)
        left = sum(self.seen()["allowances"].values())  # what was allowed beyond what the paid one took
        self.certainly_not(check, "the other one", orders[no], ends[no], ("number_taken", "wallet_busy", "chain_refused"), left)
        self.until(lambda: not self.places(orders[no].hall.seller), "place given back")
        orders[yes].finish()
        self.finished(check, result, "ben", orders[yes].hall.seller, "the paid one", self.contract_of(orders[yes].id), orders[yes].id, orders[yes].cost, "Settled")
        check("one payment", len(self.seen()["payments"] - before["payments"]) == 1)
        self.once_more(check, result, orders[no])


class OwnOf(retry_nodes.Own):
    """A buyer's own program without a page, in the folder of this name."""

    def __init__(self, nodes: WalletRun, name: str, seller: str, rule: str, market: bool):
        self.name, self.seller = name, seller
        self.way = nodes.lines["way of " + name] = Way(nodes.env["PEERCOMPUTE_RPC"])
        nodes.where[name] = {"PEERCOMPUTE_RPC": self.way.url, "PEERCOMPUTE_WALLETS": str(nodes.desk(name))}
        super().__init__(nodes, rule, market)

    def start(self) -> None:
        n = self.nodes
        with n.starting:
            self.process = spawn([sys.executable, str(Path(retry_nodes.__file__).resolve()), *self.words], cwd=n.nodes[self.name],
                                 env=n.env | n.where[self.name], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            n.processes.append(self.process)

    def say(self, do: str, **more) -> None:
        said = {"do": do, "seller": self.nodes.parties[self.seller], "url": self.nodes.lines[self.seller].url, **more}
        self.process.stdin.write((json.dumps(said) + "\n").encode())
        self.process.stdin.flush()


class Direct(WalletRun):
    title, scenarios, listed = "direct, two folders, no page", 2, False

    def run_all(self) -> None:
        self.set_up()
        for rules in (("staged", "metered"), ("staged", "staged")):
            self.part(" and ".join(rules), lambda check, result, rules=rules: self.go(check, result, rules), more=rules[1] == "staged")

    def go(self, check, result, rules):
        own = [OwnOf(self, name, seller, rule, False) for (name, seller), rule in zip(self.programs_of_buyer.items(), rules, strict=True)]
        cost, before = retry_nodes.COST, self.seen()
        meeting = Meeting((own[0].way, "approve"), (own[1].way, "approve"))
        offers = self.together(*(lambda o=o: o("quote")["offer"] for o in own))
        said = self.together(*(lambda o=o, offer=offer: o("buy", offer=offer) for o, offer in zip(own, offers, strict=True)))
        result["met"], now = meeting.met, self.seen()
        result["said"] = [{"program": o.name, "kind": "use", "state": s.get("refused", "confirmed"), "charged": None, "code": s.get("code"),
                           "words": s.get("words"), "unknown_for": None, "paid": s.get("order") in now["payments"]} for o, s in zip(own, said, strict=True)]
        check("both are paid", all("order" in s for s in said) and now["payments"] - before["payments"] == {s["order"] for s in said})
        for one, order in zip(own, said, strict=True):
            for do in ("read", "confirm"):
                check(f"{one.name}: {do}", one(do, order=order["order"]).get("order") == order["order"])
            self.finished(check, result, "ben", one.seller, f"{one.name}, {one.words[1]}", self.contract_of(order["order"]), order["order"], cost, "Settled")
        self.until(lambda: not any(self.places(s) for s in self.sellers), "free places")
        after = self.seen()
        check("six transactions, none failed", (after["transactions"] - before["transactions"], after["reverted"]) == (6, 0))
        check("no allowance left, one run for each", not after["allowances"] and all(after["runs"][s] - before["runs"][s] == 1 for s in self.sellers))
        check("the wallet lacks what the sellers have, and maintenance has nothing", (
            before["balance"] - after["balance"], after["fees"] - before["fees"], [after["sellers"][s] - before["sellers"][s] for s in self.sellers]) == (2 * cost, 0, [cost, cost]))
        for one in own:
            one.kill()
        self.known_to_all()


class Earlier(WalletRun):
    """A hall of an earlier version next to one of this version, with the same wallet. Then its folder is opened by this one."""

    scenarios, patience, revision = 2, 90, ""

    def run_all(self) -> None:
        self.set_up()
        self.open_halls()
        self.halls["ben"].version = {"PYTHONPATH": str(source(self.revision, self.folder / "earlier"))}
        self.halls["ben"].restart()
        self.part("next to this version at the same moment", self.beside_it)
        self.part("its orders are read and settled by this version", self.moved)

    def beside_it(self, check, result):
        ben, bea = self.halls["ben"], self.halls["bea"]
        meeting = Meeting((ben.way, "approve"), (bea.way, "approve"), patience=CERTAIN)
        (first, second), (_, two), self.at_first = self.ordered(result, (ben, "use", 0), (bea, "fixed", 1), seconds=1)
        result["met"], self.first = meeting.met, first
        check("both had the same number", meeting.met)
        check("the earlier one is paid", first.id in self.seen()["payments"])
        # The node says no at once, or takes it just as the block with the other one is made: then it is displaced. Both are certain.
        self.certainly_not(check, "the one of this version", second, two, ("number_taken", "displaced"))
        self.known_to_all()
        [again], [said], _ = self.ordered(result, (bea, "fixed", 1))
        check("ordered again: paid", said["state"] == "confirmed")
        again.finish()
        self.finished(check, result, "ben", "ann", "ordered again", self.contract_of(again.id), again.id, PRICE, "Settled")
        self.known_to_all()

    def moved(self, check, result):
        ben, first = self.halls["ben"], self.first
        before = self.seen()
        self.hold_blocks()
        second = ben.order("use", 2)
        self.under_way(1, before)
        self.one_block()
        self.under_way(2, before)
        ben.kill()
        files = {p: p.read_bytes() for p in (self.nodes["ben"] / HOME / "staged").glob("0x*.json")}
        [second.id] = {p.stem for p in files} - {first.id}
        ben.version = {}
        ben.start()
        rows = {r["order"]: r["payment"] for r in ben.rows()}
        check("both orders are there", set(rows) == {first.id, second.id})
        check("one is delivered, one unknown", (rows[first.id]["state"], rows[second.id]["state"]) == ("confirmed", "unknown"))
        check("looking changed no record and sent nothing", files == {p: p.read_bytes() for p in files} and self.sent() == before["transactions"] + 2)
        check("its answer can be read", ben.page(f"streams/{first.id}/text")["text"] == TEXT)
        self.let_go()
        second.press()
        check("the same press goes on with the same order", (said := second.end())["state"] == "confirmed" and said["order"] == second.id)
        first.finish()
        second.finish()
        for order, name in ((first, "delivered"), (second, "unknown")):
            self.finished(check, result, "ben", "sue", name, self.contract_of(order.id), order.id, order.cost, "Settled")
        self.until(lambda: not any(self.places(s) for s in self.sellers), "free places")
        after = self.seen()
        check("three payments and nine transactions in all", (len(after["payments"]), after["transactions"] - self.at_first["transactions"], after["reverted"]) == (3, 9, 0))
        check("no allowance left", not after["allowances"])
        self.adds_up(check, "all")


class EarlierA(Earlier):
    revision, title = EARLIER[0], f"next to {EARLIER[0]}"


class EarlierB(Earlier):
    revision, title = EARLIER[1], f"next to {EARLIER[1]}"


RUNS = (InTurn, Apart, Direct, EarlierA, EarlierB)
AT_ONCE = 3  # a chain, sellers and halls each: that is what a small computer has memory for


def exercise(timeout: float, only: str = "", whole: bool = False) -> dict:
    """Some of them side by side. Each has a time limit of its own, so that none is left behind."""
    WalletRun.whole = whole
    began, chosen = time.monotonic(), [r for r in RUNS if only in r.__name__ and (whole or r is not EarlierB)]
    with ThreadPoolExecutor(AT_ONCE) as pool:
        try:
            done = dict(zip((r.title for r in chosen), pool.map(lambda kind: run(timeout, kind), chosen), strict=True))
        except KeyboardInterrupt:
            for one in WalletRun.all_of_them:  # each cleans up after itself
                one.stop_at = 0
            raise
    ends = [r["cleanup"] for r in done.values() if "cleanup" in r]
    report = {"passed": all(r["passed"] for r in done.values()), "seconds": round(time.monotonic() - began, 1), "parts": done,
              "cleanup": {k: all(e[k] for e in ends) if k == "temporary_folder_removed" else sum(e[k] for e in ends) for k in ends[0]}}
    if any(s in json.dumps(report, ensure_ascii=False) for s in (*QUESTIONS, TEXT)):
        return {"passed": False, "error": {"category": "private data in the report"}, "parts": {}}
    return report


def table(report: dict) -> str:
    lines = [f"{'order':62} {'ends':8} {'locked':>7} {'back':>7} {'net':>7} {'fee':>5} {'sent':>4}"]
    for title, part in report["parts"].items():
        lines.append(title)
        for r in part.get("scenarios", ()):
            lines.append(f"  {'ok' if r['passed'] else 'NO'}  {r['name']}" + (", both with the same number" if r.get("met") else ""))
            if not r["passed"]:
                lines += [f"      {s['program']}, {s['kind']}: says {s['state']}, charged {s['charged']}, {s['code']}, uncertain for {s['unknown_for']} s;"
                          f" on the chain {'paid' if s['paid'] else 'not paid'}. {s['words'] or ''}" for s in r.get("said", ())]
                lines += [f"      counted: {c}" for c in r.get("counted", ())]
                lines.append(f"      {(r.get('failed') or part['error'] or {}).get('step')}")
            lines += [f"      {o['what']:56} {o['ends']:8} {o['locked']:7} {o['back']:7} {o['net']:7} {o['fee']:5} {o.get('transactions', ''):>4}"
                      for o in r["orders"]]
        if not part["passed"]:
            lines.append("  FAILED: " + json.dumps({k: part.get(k) for k in ("error", "books", "logs_are_clean", "listings_are_clean", "cleanup")}))
    return "\n".join([*lines, f"passed in {report['seconds']} s" if report["passed"] else "FAILED"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", default="", help="those with this in their name: " + ", ".join(r.__name__ for r in RUNS))
    parser.add_argument("--all", action="store_true", help="also the other earlier version and more ways to meet: about three times as long")
    parser.add_argument("--json", action="store_true", help="the whole report instead of a table")
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    options = parser.parse_args()
    try:
        report = exercise(options.timeout, options.only, options.all)
    except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001
        report = {"passed": False, "error": describe(error), "parts": {}}
    print(json.dumps(report, indent=2) if options.json else table(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
