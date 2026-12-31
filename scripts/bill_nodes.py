"""The buyer's whole bill, checked from outside: every order once, every sum added up again, every coin found.
买家完整账单的独立核对：独立进程的大厅，逐页读取，用自己的代码核对事件、余额和每一笔记录。

  uv run python scripts/bill_nodes.py [--json]

SIMULATED: a new local test chain, worthless tokens, invented orders and no model. bill_world.py pays the orders and notes what each has
cost by the rules of the contracts. The hall runs as a program of its own. What GET /api/bill says is read page by page and compared with
those notes, with the events of the chain, which are read and decoded here once more, and with the balances of the buyer, the sellers,
the contracts and maintenance. Neither history.py nor bill.py is used here.

It looks at 0 and 1 orders, at 50 and 51 paid by use, at 100 and 101 with a fixed price, at the last page when it is full and when one is
left over, at orders that arrive between two pages, and at a hall that was started again. Some records are written by an earlier version of
the program, some have the form of an even earlier one. The largest amounts here are above 2**53, so the contracts allow more than usual.

Prints a table, or with --json a report, without an address, a key, a number of an order or a question. Exits with 0 only if all is as it
should be and everything started here is gone again. About twenty seconds.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter
from pathlib import Path

import httpx
from bill_world import ANSWER, QUESTION, RECORDS, Note, World, wishes
from demo import is_open
from eth_utils import keccak, to_checksum_address
from hall_nodes import Page
from two_nodes import Failed, Run, describe
from upgrade_nodes import source

from peercompute import devchain
from peercompute.procs import interrupt_on_termination, kill_tree

EARLIER = "f3855dc"  # its records are read here as they are
OF_EARLIER = [("market", "confirmed", "kept"), ("direct", "rejected", "kept"), ("node", "given back", "kept"), ("staged-market", "rejected", "kept"),
              ("metered-market", "confirmed", "kept"), ("staged", "disputed", "kept"), ("market", "perhaps paid", "kept")]
ADDED = [("staged-market", "confirmed", "kept"), ("direct", "rejected", "kept"), ("market", "funded", "kept"), ("metered", "disputed", "missing")]
HOME = ".peercompute/buyer"
AMOUNTS = ("locked", "back", "kept", "cost", "seller_net", "fee")
SAID_OF_RECORDS = dict(zip(RECORDS, ("kept", "kept", "missing", "unreadable", "unreadable", "older", "differs"), strict=True))
STATES = ("None", "Funded", "Delivered", "Settled", "Refunded", "Rejected")


# -- the chain, read by this program's own code -------------------------------------------------------------------
class Node:
    """Nothing but JSON over HTTP. Words of 32 bytes are taken apart by hand."""

    events = {"0x" + keccak(text=text).hex(): (text.split("(")[0], names) for text, names in (
        ("Funded(bytes32,address,address,uint256,uint64)", ("order", "buyer", "seller", "amount", "deliver_by")),
        ("Delivered(bytes32,bytes32,uint64)", ("order", "digest", "review_by")),
        ("Closed(bytes32,uint8,uint256,uint256)", ("order", "state", "to_buyer", "to_seller")),
        ("FeePaid(bytes32,address,uint256,uint256)", ("order", "to", "gross", "fee")),
        ("Owed(bytes32,address,uint256)", ("order", "account", "amount")),
        ("Withdrawn(address,uint256)", ("account", "amount")))}

    def __init__(self, url: str):
        self.http = httpx.Client(base_url=url, trust_env=False, timeout=30)

    def __call__(self, method: str, *values):
        return self.http.post("", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": values}).json()["result"]

    def number(self, method: str, *values) -> int:
        return int(self(method, *values), 16)

    def call(self, contract: str, what: str, *addresses: str) -> int:
        data = "0x" + keccak(text=what)[:4].hex() + "".join(a[2:].lower().rjust(64, "0") for a in addresses)
        return self.number("eth_call", {"to": contract, "data": data}, "latest")

    def time(self, block: int) -> int:
        return int(self("eth_getBlockByNumber", hex(block), False)["timestamp"], 16)

    def read(self, contract: str, last: int) -> list[dict]:
        found = []
        for log in self("eth_getLogs", {"address": contract, "fromBlock": "0x0", "toBlock": hex(last)}):
            if (known := self.events.get(log["topics"][0])) is None:
                continue
            words = [t[2:] for t in log["topics"][1:]]
            words += [log["data"][2:][n:n + 64] for n in range(0, len(log["data"]) - 2, 64)]
            said = {name: "0x" + word if name in ("order", "digest") else to_checksum_address("0x" + word[24:])
                    if name in ("buyer", "seller", "account", "to") else int(word, 16) for name, word in zip(known[1], words, strict=True)}
            found.append({"event": known[0], "contract": contract, "place": (int(log["blockNumber"], 16), int(log["logIndex"], 16)), **said})
        return sorted(found, key=lambda e: e["place"])


# -- adding up, once more -----------------------------------------------------------------------------------------
def add_up(rows: list[dict]) -> dict:
    def total(name: str, chosen: list[dict]) -> str:
        return str(sum(int(r[name]) for r in chosen))

    over = [r for r in rows if r["state"] == "settled"]
    unknown = [r for r in rows if r["state"] == "unknown"]
    limited = [r for r in unknown if r["at_most"] is not None]
    ways = {way: [r for r in over if r["way"] == way] for way in ("market", "direct")}
    locked = [r for r in rows if r["state"] == "open"]
    return {"orders": len(rows), "settled": {"orders": len(over)} | {name: total(name, over) for name in AMOUNTS},
            **{way: {"orders": len(some), "cost": total("cost", some), "fee": total("fee", some)} for way, some in ways.items()},
            "open": {"orders": len(locked), "locked": total("locked", locked)}, "unpaid": {"orders": sum(r["state"] == "unpaid" for r in rows)},
            "unknown": {"orders": len(unknown), "at_most": total("at_most", limited) if limited else None, "without_amount": len(unknown) - len(limited)},
            "gaps": sum(r["record"] in ("missing", "unreadable", "differs") for r in rows)}


def expected(note) -> dict:
    """What the bill has to say about an order, by the notes of the one who made it."""
    name, case, record = note.wish
    paid = note.state in ("settled", "open")
    said = SAID_OF_RECORDS[record] if paid else {"damaged": "unreadable", "twice": "differs"}.get(case, "kept")
    nothing_read = not paid and case == "damaged"
    amounts = dict.fromkeys(AMOUNTS, "0" if note.state == "unpaid" else None)
    if note.state == "settled":
        amounts = {"locked": note.locked, "back": note.back, "kept": note.kept, "cost": note.locked - note.back - note.kept,
                   "seller_net": note.seller_net, "fee": note.fee}
        amounts = {k: str(v) for k, v in amounts.items()}
    elif note.state == "open":
        amounts["locked"] = str(note.locked)
    return {"order": note.order, "contract": None if nothing_read else note.contract, "kind": note.kind,
            "way": None if nothing_read or case == "another contract" else note.way, "seller": None if nothing_read else note.seller,
            "model": None if said in ("missing", "unreadable") else note.model, "at_is": "paid" if paid else None if nothing_read else "quote_until",
            "state": note.state, "chain": None if case == "another contract" else note.chain, **amounts,
            "at_most": None if note.at_most is None else str(note.at_most), "why": note.why, "record": said}


def fits(row: dict, state: str, way: str, by: str) -> bool:
    gap = row["record"] in ("missing", "unreadable", "differs")
    return ((gap if state == "gaps" else state in ("all", row["state"])) and way in ("all", row["way"])
            and (by == "all" or (by == "fixed") == (row["kind"] == "fixed")))


# -- the run ------------------------------------------------------------------------------------------------------
class BillRun(Run):
    names = ("operator", "buyer")

    def __init__(self, folder: Path, timeout: float):
        super().__init__(folder, timeout)
        self.pages, self.checks, self.anvil, self.table = [], {}, None, []
        self.home = self.nodes["buyer"] / HOME

    def check(self, what: str, passed: bool, **more) -> None:
        self.checks[what] = bool(passed) and self.checks.get(what, True)
        if not passed:
            raise Failed("check failed", what, **more)

    def set_up(self) -> None:
        os.environ["PEERCOMPUTE_WALLETS"] = self.env["PEERCOMPUTE_WALLETS"]
        rpc = self.env["PEERCOMPUTE_RPC"]
        self.anvil = devchain.start_anvil(self.chain_port)
        usual, devchain.MAX_ORDER = devchain.MAX_ORDER, 2**60
        try:
            deployment = devchain.deploy(rpc)
        finally:
            devchain.MAX_ORDER = usual
        for node in self.nodes.values():
            deployment.save(node / "deployment.json")
        self.world, self.node, self.notes, self.minted = World(rpc, deployment, self.home), Node(rpc), [], 0
        said = json.loads((self.nodes["buyer"] / "deployment.json").read_text(encoding="utf-8"))
        self.said = said
        self.escrows = {said[name]: market for name, market in (
            ("escrow", False), ("market", True), ("node_market", True), ("metered", False), ("metered_market", True), ("staged", False), ("staged_market", True))}
        self.buyer = self.world.buyer.address
        self.start_hall()

    def start_hall(self) -> None:
        self.hall = Page(self, "buyer", "market", "hall", "--no-wallet")

    def pay(self, *some, big: bool = False) -> list:
        self.left("invented orders")
        made = self.world.add(some, big)
        self.notes += made
        return made

    def pay_with_earlier_version(self) -> None:
        """A program of its own with the classes of that version, on the same folder."""
        env = self.env | {"PYTHONPATH": str(source(EARLIER, self.folder / "earlier"))}
        said = {"rpc": self.env["PEERCOMPUTE_RPC"], "deployment": str(self.nodes["buyer"] / "deployment.json"), "home": str(self.home), "wishes": OF_EARLIER}
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("bill_world.py"))], input=json.dumps(said), env=env, capture_output=True,
                              encoding="utf-8", timeout=self.left("earlier version"))
        if done.returncode:
            raise Failed("wrong exit code", "earlier version", exit_code=done.returncode, expected=0)
        made = json.loads(done.stdout)
        self.minted += made["minted"]
        self.notes += [Note(**{**n, "wish": tuple(n["wish"])}) for n in made["notes"]]

    # -- reading the bill -------------------------------------------------------------------------------------------
    def one(self, status: int = 200, **asked) -> dict:
        said = self.hall("bill?" + "&".join(f"{k}={v}" for k, v in asked.items()), status=status)
        if any(word in json.dumps(said, ensure_ascii=False) for word in (QUESTION, ANSWER)):
            raise Failed("check failed", "no question and no answer in the bill")
        return said

    def bill(self, size: int = 100, between=None, **chosen) -> tuple[list[dict], dict]:
        """All pages of one bill. between: what happens after the first one."""
        first, rows, number = None, [], 0
        while number == 0 or number < first["page"]["pages"]:
            number += 1
            self.left("reading the bill")
            said = self.one(size=size, page=number, **chosen, **({"snapshot": first["snapshot"]} if first else {}))
            shown = said["orders"]
            first = first or said
            self.check("each page belongs to the same bill", all(said[k] == first[k] for k in ("snapshot", "block", "as_of", "address", "filter", "other_wallets")))
            self.check("the sums of the filter and of everything are the same on each page",
                       all(said["sums"][k] == first["sums"][k] for k in ("filter", "all")))
            many = first["sums"]["filter"]["orders"]
            start = (number - 1) * size
            self.check("each page says rightly which orders it shows", said["page"] == {
                "number": number, "pages": max(1, -(-many // size)), "size": size, "from": start + 1 if many else 0, "to": min(start + size, many)}
                and len(shown) == min(size, many - start), orders=many, size=size, page=number)
            self.check("amounts are text of whole numbers", all(r[a] is None or isinstance(r[a], str) and r[a].isdigit() for r in shown for a in (*AMOUNTS, "at_most")))
            self.check("the sum of a page is that of its orders", said["sums"]["page"] == add_up(shown), size=size, page=number)
            rows += shown
            if number == 1 and between:
                between()
        self.check("no order is listed twice", max(Counter(r["order"] for r in rows).values(), default=1) == 1)
        self.check("the pages add up to the filter", first["sums"]["filter"] == add_up(rows))
        return rows, first

    def whole(self, what: str, size: int = 100, notes: list | None = None, between=None) -> list[dict]:
        """The whole bill, and nothing is missing, invented, or other than it was."""
        notes = list(self.notes) if notes is None else notes
        rows, said = self.bill(size, between)
        here, wanted = {r["order"]: r for r in rows}, {n.order: expected(n) for n in notes}
        self.check("every order is there", not wanted.keys() - here.keys(), where=what, missing=len(wanted.keys() - here.keys()))
        self.check("and no other one", not here.keys() - wanted.keys(), where=what, more=len(here.keys() - wanted.keys()))
        for note in notes:
            row = here[note.order]
            wrong = [k for k, v in wanted[note.order].items() if row[k] != v]
            if note.at is not None and row["at"] != note.at:
                wrong.append("at")
            self.check("every order is as it was noted when it was made", not wrong, where=what, order=", ".join(note.wish), other=", ".join(wrong))
        self.check("the sum of everything is that of the notes", said["sums"]["all"] == add_up(list(wanted.values())) == said["sums"]["filter"], where=what)
        times = [r["at"] for r in rows]
        known = [t for t in times if t is not None]
        self.check("newest first, those without a time last", known == sorted(known, reverse=True) and times[:len(known)] == known)
        self.said_last = said
        return rows

    def at_edge(self, by: str, many: int) -> None:
        """Every order of one way to pay, at sizes with which the last page is full, or holds a single one."""
        wanted = [n.order for n in self.notes if (n.kind == "fixed") == (by == "fixed")]
        self.check(f"{many} orders were made, {by}", len(wanted) == many)
        for size in (10, 25, 50, 100):
            rows, said = self.bill(size, by=by)
            self.check(f"{many} orders, {by}: each of them once", Counter(r["order"] for r in rows) == Counter(wanted), size=size)
            self.check(f"{many} orders, {by}: the sum of everything counts all", said["sums"]["all"]["orders"] == len(self.notes))
        over = self.one(size=10, page=many, by=by)
        self.check("a page beyond the end is the last one", over["page"]["number"] == over["page"]["pages"] == -(-many // 10))

    def filters(self, rows: list[dict]) -> None:
        for state in ("all", "settled", "open", "unpaid", "unknown", "gaps"):
            for way in ("all", "market", "direct"):
                for by in ("all", "fixed", "by_use"):
                    some, said = self.bill(100, state=state, way=way, by=by)
                    self.check("each filter shows its orders in the same order", some == [r for r in rows if fits(r, state, way, by)], state=state, way=way, by=by)
                    self.check("a filter does not change the sum of everything", said["sums"]["all"] == self.said_last["sums"]["all"])

    # -- the chain and the folder -----------------------------------------------------------------------------------
    def untouched(self) -> dict:
        """What reading must not change: transactions of the buyer, what contracts may take, coins, and every byte of the records."""
        token, records = self.said["token"], {}
        for folder in ("orders", "streams", "staged"):
            for path in sorted((self.home / folder).glob("*.json")):
                records[folder, path.name] = hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns
        return {"transactions": self.node.number("eth_getTransactionCount", self.buyer, "pending"), "balance": self.node.call(token, "balanceOf(address)", self.buyer),
                "allowances": [self.node.call(token, "allowance(address,address)", self.buyer, e) for e in self.escrows], "records": records}

    def events(self, rows: list[dict]) -> None:
        """Every order by the events alone, in the order in which they were paid."""
        last, paid, orders, owed = self.said_last["block"], [], {}, Counter()
        self.check("the bill says the time of its block", self.said_last["as_of"] == self.node.time(last))
        for contract in self.escrows:
            for e in self.node.read(contract, last):
                if e["event"] == "Funded" and e["buyer"] == self.buyer:
                    self.check("no order was paid twice", e["order"] not in orders)
                    orders[e["order"]] = {"Funded": e}
                    paid.append((self.node.time(e["place"][0]), e["place"], e["order"]))
                elif e["event"] == "Owed" and e["account"] == self.buyer:
                    owed[contract, e["order"]] += e["amount"]
                elif e["event"] == "Withdrawn" and e["account"] == self.buyer:
                    for key in [k for k in owed if k[0] == contract]:
                        del owed[key]
                elif e.get("order") in orders and e["event"] in ("Delivered", "Closed", "FeePaid"):
                    self.check("no order ended twice", e["event"] not in orders[e["order"]])
                    orders[e["order"]][e["event"]] = e
        listed = [r for r in rows if r["chain"] not in (None, "None")]
        self.check("the orders of the events are those of the bill, in their order", [r["order"] for r in listed] == [o for _, _, o in sorted(paid, reverse=True)])
        for row in listed:
            said = orders[row["order"]]
            begun, end, fee = said["Funded"], said.get("Closed"), said.get("FeePaid")
            state = STATES[end["state"]] if end else "Delivered" if "Delivered" in said else "Funded"
            self.check("state, contract and seller are those of the events", (row["chain"], row["contract"], row["seller"]) == (state, begun["contract"], begun["seller"]))
            if end is None:
                self.check("an open order says only what is locked", [row[a] for a in AMOUNTS] == [str(begun["amount"]), None, None, None, None, None])
                continue
            kept, taken = owed[begun["contract"], row["order"]], fee["fee"] if fee else 0
            gross = begun["amount"] - end["to_buyer"]
            self.check("the fee is 1% in the market and nothing for direct orders", taken == (gross // 100 if self.escrows[begun["contract"]] else 0))
            self.check("every amount is that of the events", [row[a] for a in AMOUNTS] == [
                str(n) for n in (begun["amount"], end["to_buyer"] - kept, kept, gross, end["to_seller"], taken)])
            self.check("what was paid went to the buyer, the seller and maintenance", begun["amount"] == end["to_buyer"] + end["to_seller"] + taken)

    def coins(self, rows: list[dict]) -> dict:
        """Where every coin is now. The buyer began with nothing but what was minted for these orders."""
        token, total = self.said["token"], {k: int(v) for k, v in self.said_last["sums"]["all"]["settled"].items()}
        locked = int(self.said_last["sums"]["all"]["open"]["locked"])

        def has(who: str) -> int:
            return self.node.call(token, "balanceOf(address)", who)

        self.check("the buyer has what the bill leaves", has(self.buyer) == self.minted + self.world.minted - total["cost"] - total["kept"] - locked)
        self.check("maintenance has the fees of the bill", has(self.said["maintenance"]) == total["fee"])
        withheld = {n.seller: sum(m.seller_net for m in self.notes if m.seller_kept and m.seller == n.seller) for n in self.notes}
        for seller in withheld:
            net = sum(int(r["seller_net"]) for r in rows if r["state"] == "settled" and r["seller"] == seller)
            self.check("each seller has its net, less what a contract still keeps for it", has(seller) == net - withheld[seller])
        self.check("the contracts hold what is open and what they keep", sum(map(has, self.escrows)) == locked + total["kept"] + sum(withheld.values()))
        self.check("nothing was taken from a direct order", self.said_last["sums"]["all"]["direct"]["fee"] == "0")
        return {name: str(total[name]) for name in AMOUNTS} | {"open": str(locked)}

    # -- one after the other ----------------------------------------------------------------------------------------
    def run_all(self) -> None:
        self.set_up()
        rows, said = self.bill()
        self.check("an empty bill has one empty page", rows == [] and said["page"]["pages"] == 1 and said["sums"]["all"] == add_up([]))
        fixed, by_use = 100 - sum(w[0] in ("market", "direct", "node") for w in OF_EARLIER), 50 - sum(w[0].startswith(("staged", "metered")) for w in OF_EARLIER)
        first, *others = wishes(fixed, by_use)
        self.pay(first)
        self.whole("one order")
        others.remove(("direct", "confirmed", "kept"))
        others.remove(("market", "rejected", "kept"))
        self.pay(*others[:75])
        self.pay_with_earlier_version()
        self.pay(*others[75:])
        self.pay(("direct", "confirmed", "kept"), ("market", "rejected", "kept"), big=True)
        self.check("some amounts are beyond what a browser can count", max(n.locked or 0 for n in self.notes) > 2**53)
        self.stranger = self.world.of_another_wallet()
        before = self.untouched()
        self.whole("50 and 100")
        self.check("the order of another wallet is counted by itself", self.said_last["other_wallets"] == 1)
        self.at_edge("by_use", 50)
        self.at_edge("fixed", 100)
        self.check("reading changed nothing", self.untouched() == before)

        self.pay(("staged-market", "disputed", "kept"))
        self.whole("51 and 100")
        self.at_edge("by_use", 51)
        self.pay(("node", "rejected", "kept"))
        rows = self.whole("51 and 101", 25)
        self.at_edge("fixed", 101)
        self.at_edge("by_use", 51)
        before = self.untouched()
        self.filters(rows)

        self.events(rows)
        self.coins(rows)
        self.check("reading changed nothing", self.untouched() == before)

        known, old = list(self.notes), rows
        rows = self.whole("while new orders arrive", 10, known, between=lambda: self.pay(*ADDED))
        self.check("new orders move nothing in a bill that is being read", rows == old)
        rows = self.whole("after they arrived", 10)
        new, paid = {n.order for n in self.notes[-len(ADDED):]}, [r["order"] for r in rows if r["at_is"] == "paid"]
        self.check("new orders stand before all that were paid earlier", set(paid[:len(ADDED)]) == new)
        self.check("and the others are as they were, in the same order", [r for r in rows if r["order"] not in new] == old)
        before, snapshot = self.untouched(), self.said_last["snapshot"]
        kill_tree(self.hall.process)
        self.hall.http.close()
        self.processes.remove(self.hall.process)
        self.start_hall()
        self.check("a bill of the hall before is over, and says so", self.one(410, size=10, page=2, snapshot=snapshot).get("error") == "snapshot_over")
        self.check("a hall that was started again says the same", self.whole("after a restart", 50) == rows)
        self.events(rows)
        self.sums = self.coins(rows)
        self.check("wrong questions are refused", all(self.one(422, **wrong).get("orders") is None for wrong in ({"size": 101}, {"state": "paid"}, {"page": 0})))
        self.check("reading changed nothing", self.untouched() == before)
        self.look_at(rows)

    def look_at(self, rows: list[dict]) -> None:
        """For the table: each way to pay with its ends. Unknown orders by why."""
        groups: dict[tuple, list] = {}
        for row in rows:
            groups.setdefault((row["way"] or "?", row["kind"], row["state"], row["why"] or row["chain"].replace("None", "never paid")), []).append(row)
        for (way, kind, state, why), some in sorted(groups.items()):
            amounts = {a: str(sum(int(r[a]) for r in some)) if all(r[a] is not None for r in some) else None for a in AMOUNTS}
            self.table.append({"way": way, "kind": kind, "state": state, "end": why, "orders": len(some), "gaps": add_up(some)["gaps"], **amounts,
                               "at_most": add_up(some)["unknown"]["at_most"]})

    # -- afterwards -------------------------------------------------------------------------------------------------
    def private(self) -> list[str]:
        """What must be neither in the report nor, except for the addresses, in what a program printed."""
        keys = [k.read_text(encoding="utf-8").strip().removeprefix("0x") for k in self.home.glob("test-key")]
        return [*keys, QUESTION, ANSWER]

    def stop_all(self) -> dict:
        for page in self.pages:
            if hasattr(page, "http"):  # not if this hall never came up: then the reason is to be told, and the chain still ended
                page.http.close()
        try:
            done = super().stop_all()
        finally:
            if self.anvil:
                devchain.stop_anvil(self.anvil)
        ports = [self.chain_port, *(p.port for p in self.pages)]
        return done | {"ports_still_open": sum(map(is_open, ports))}


def run(timeout: float) -> dict:
    began = time.monotonic()
    report = {"scope": "one computer, loopback only, test tokens, invented orders, no model", "earlier_version": EARLIER, "passed": False, "error": None}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        one = BillRun(Path(name), timeout)
        try:
            one.run_all()
        except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001 - in fixed words, see two_nodes.py
            here = [f.lineno for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).name == Path(__file__).name]
            report["error"] = describe(error) | ({} if isinstance(error, Failed) else {"line": here[-1] if here else None})
        finally:
            cleanup, private = one.stop_all(), one.private()
            logs = "".join(p.read_text(encoding="utf-8") for p in one.logs)
    report |= {"orders": len(getattr(one, "notes", ())), "checks": one.checks, "groups": one.table, "sums": getattr(one, "sums", None),
               "logs_are_clean": len(private) == 3 and not any(p in logs for p in private),
               "cleanup": {**cleanup, "temporary_folder_removed": not Path(name).exists()}, "seconds": round(time.monotonic() - began, 1)}
    report["passed"] = (report["error"] is None and all(one.checks.values()) and report["logs_are_clean"] and report["cleanup"] == {
        "programs_that_had_to_be_killed": 0, "ports_still_open": 0, "temporary_folder_removed": True})
    if any(p in json.dumps(report, ensure_ascii=False) for p in (*private, "0x")):  # no address, no number of an order, no key
        return {"passed": False, "error": {"category": "private data in the report"}}
    return report


def table(report: dict) -> str:
    names = ("locked", "back", "kept", "cost", "seller_net", "fee", "at_most")
    lines = [f"{'way':7}{'kind':9}{'state':9}{'end':17}{'orders':>6}{'gaps':>5}" + "".join(f"{n:>19}" for n in names)]
    lines += [f"{g['way']:7}{g['kind']:9}{g['state']:9}{g['end']:17}{g['orders']:6}{g['gaps']:5}" + "".join(f"{'unknown' if g[n] is None and n != 'at_most' else g[n] or '-':>19}" for n in names)
              for g in report.get("groups", ())]
    if report["passed"]:
        return "\n".join([*lines, f"{report['orders']} orders, {len(report['checks'])} kinds of checks, passed in {report['seconds']} s"])
    return "\n".join([*lines, "FAILED: " + json.dumps({k: report.get(k) for k in ("error", "logs_are_clean", "cleanup")})])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="the whole report instead of a table")
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    options = parser.parse_args()
    try:
        report = run(options.timeout)
    except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001
        report = {"passed": False, "error": describe(error)}
    print(json.dumps(report, indent=2) if options.json else table(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
