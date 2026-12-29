"""Everything the market did, rebuilt from nothing but the test chain and the deployment file: orders of all settlement
contracts, appeals and corrections, volume and fees. Whoever does it at the same block gets the same digest.

A node may leave out events, whether by mistake or not. Each block says itself how much belongs to it: its bloom filter
covers every event, and events are numbered without gaps. A block that does not fit is read again from its receipts, and
at the end the orders, cases and balances are compared with what the contracts say. If something still does not fit,
there is no result. (The node could make up whole blocks. Only a node of one's own helps against that.)

The weekly figures are the only part meant to be passed on. They hide nothing that is on the chain: see `VISIBLE`.
"""

import base64
import hashlib
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from eth_utils import keccak
from eth_utils.abi import event_abi_to_log_topic
from web3.exceptions import Web3Exception

from . import disputes
from .chain import ChainError, MarketChain, load_artifact
from .fees import CHARGED, FIXED, Event, FeeIndex, Incomplete
from .protocol import CHAIN_ID, STATES

SPAN = 1000  # blocks that are asked for at once
WEEK, MONDAY = 604_800, 345_600  # the first Monday after 1970-01-01
MIN_ORDERS, MIN_BUYERS, MIN_SELLERS = 20, 10, 5  # below that a week is withheld
MIN_COUNT, MIN_PARTIES = 5, 3  # below that a single number is. Counts are rounded down to a multiple of the first
DIGITS = 2  # amounts are rounded to so many leading digits
FEE_KINDS = ("Funded", "Delivered", "Closed", "FeePaid", "Owed", "Withdrawn", "Transfer")
KEPT = ("Owed", "Withdrawn")  # payments that failed and wait in the contract for their owner, see settlement.py
AFTER = {"Funded": (None,), "Delivered": ("Funded",), "Settled": ("Delivered",), "Rejected": ("Delivered",), "Refunded": ("Funded",)}
VISIBLE = {
    "addresses": "buyer and seller of every order; whoever knows whose address it is knows the orders",
    "amounts": "price, refund, proceeds and fee of every order, and all balances and transfers",
    "times": "of payment, delivery and end",
    "use": "characters of question and answer of orders paid by use, and how many were confirmed",
    "services": "listings with model, price and network address (here only 127.0.0.1); which terms and node an order was for",
    "nodes": "what a seller declares about its hardware, and that a node was certified, never by which person",
    "disputes": "that there was an appeal, answer, review or correction, by which address and when",
    "digests": "salted, so that a text cannot be guessed from them as long as the salt stays private",
}


@dataclass
class Order:
    way: str
    contract: str
    buyer: str
    seller: str
    amount: int
    paid_at: int
    state: str = "Funded"
    node: str | None = None
    used: list | None = None  # characters of question and answer
    confirmed: list | None = None
    counted_by_buyer: list | None = None
    gross: int = 0
    fee: int = 0
    back: int = 0
    seller_net: int = 0
    closed_at: int | None = None
    closed_in: tuple | None = None  # hash of the block and place in it


def bloom(logs) -> int:
    """The filter that a block with exactly these events has."""
    found = 0
    for log in logs:
        for part in (bytes.fromhex(log["address"][2:]), *map(bytes, log["topics"])):
            digest = keccak(part)
            for i in (0, 2, 4):
                found |= 1 << (int.from_bytes(digest[i:i + 2]) & 2047)
    return found


class Rebuild(FeeIndex):
    """Follows the chain like the account of the fees, but believes no list of events that does not fit its block."""

    def __init__(self, chain: MarketChain):
        super().__init__(chain)
        self.repaired = 0  # blocks of which something was missing at first
        self._from_receipts = False
        self._times: dict[str, int] = {}  # of the blocks with events, by their hash
        self._agreed: set[tuple] = set()  # what was compared with the contracts already and cannot change unnoticed
        names, w3 = chain.deployment, chain.w3
        self._chains = {c.deployment.escrow: c for c in (*chain.contracts(), *chain.by_use())}
        self._registers = {a: w3.eth.contract(a, abi=load_artifact("PeerComputeDisputes")["abi"])
                           for a in (names.disputes, names.staged_disputes) if a}
        self._ways = {a: way for a, _, way in self._contracts()}
        self._events_of = {}  # (address, topic) -> how to read it
        for address, contract in [*((a, c.escrow) for a, c in self._chains.items()), *self._registers.items(), (names.token, chain.token)]:
            for item in contract.abi:
                if item["type"] == "event" and (contract is not chain.token or item["name"] == "Transfer"):
                    self._events_of[address, bytes(event_abi_to_log_topic(item))] = contract.events[item["name"]]()

    # -- reading ------------------------------------------------------------------------------------
    def _read(self, first: int, last: int) -> list[Event]:
        found, before = [], self._marks[-1][1] if self._marks and self._marks[-1][0] == first - 1 else None
        for start in range(first, last + 1, SPAN):
            stop = min(last, start + SPAN - 1)
            blocks = headers(self.chain, start, stop)
            listed = defaultdict(list)
            if not self._from_receipts:
                for log in self.chain.w3.eth.get_logs({"fromBlock": start, "toBlock": stop}):
                    listed[log["blockNumber"]].append(log)
            for block in blocks:
                if before is not None and block["parentHash"] != before:
                    raise ChainError("the chain changed while it was read")
                before = block["hash"]
                logs = self._whole(block, listed[int(block["number"], 16)])
                if logs:
                    self._times[block["hash"]] = int(block["timestamp"], 16)
                found += filter(None, map(self._event, logs))
        return found

    def _whole(self, block: dict, logs: list) -> list:
        """The events of one block, each once, or none at all."""
        if (good := _fits(block, logs)) is not None:
            return good
        for _ in range(3):
            try:
                receipts = self.chain.w3.eth.get_block_receipts(int(block["number"], 16))
            except Web3Exception:
                continue
            if (good := _fits(block, [log for r in receipts for log in r["logs"]])) is not None:
                self.repaired += not self._from_receipts
                return good
        raise Incomplete(f"the node leaves out events of block {int(block['number'], 16)}")

    def _event(self, log) -> Event | None:
        known = self._events_of.get((log["address"], bytes(log["topics"][0]) if log["topics"] else b""))
        if known is None:
            return None
        said = known.process_log(log)
        return Event(log["blockNumber"], log["logIndex"], _hex(log["blockHash"]), _hex(log["transactionHash"]), log["address"],
                     said["event"], dict(said["args"]))

    def _contracts(self) -> list[tuple]:
        if not hasattr(self, "_known"):  # asked for often, and it never changes
            self._known = super()._contracts()
        return self._known

    # -- putting it together ------------------------------------------------------------------------
    def _account(self, events: list[Event], *more) -> dict:
        """Of the payments that failed only those of the fee belong here."""
        def of_the_fee(e: Event) -> bool:
            return e.kind not in KEPT or self._ways[e.contract] in CHARGED and e.args["account"] == self.chain.maintenance

        return super()._account([e for e in events if e.kind in FEE_KINDS and of_the_fee(e)], *more)

    def _replay(self) -> tuple[dict[str, Order], dict[str, disputes.Case]]:
        """An order number commits to its contract, so it is enough to tell orders apart."""
        orders, cases = {}, {}
        for e in self._in_order():
            if e.kind == "Transfer" or e.kind in KEPT:  # whether a payment arrived at once changes nothing about its order
                continue
            number, said, at = _hex(e.args["orderId"]), e.args, self._times[e.block_hash]
            if e.contract in self._registers:
                kind, role = disputes.EVENTS[e.kind]
                case = cases.setdefault(number, disputes.Case(number, 0))
                if kind == "appeal":
                    case.review_by = said["reviewBy"]
                case.entries.append(disputes.Entry(kind, said[role], _hex(said["digest"]), said.get("position", 0), e.block, e.index, at))
                continue
            order, new = orders.get(number), STATES[said["state"]] if e.kind == "Closed" else e.kind
            if new in AFTER and (order and order.state) not in AFTER[new] or order is None and new != "Funded":
                raise Incomplete(f"the events of order {number} do not follow each other")
            if new == "Funded":
                orders[number] = Order(self._ways[e.contract], e.contract, said["buyer"], said["seller"], said["amount"], at)
            elif new in AFTER:
                order.state = new
                if e.kind == "Closed":
                    order.back, order.seller_net, order.closed_at, order.closed_in = said["toBuyer"], said["toSeller"], at, e.key
                    order.gross = order.amount - order.back
            elif e.kind == "FeePaid":
                order.fee += said["fee"]
            elif e.kind in ("Bound", "Placed"):
                order.node = _hex(said["node"])
            else:
                field = {"Used": "used", "Confirmed": "confirmed", "Disputed": "counted_by_buyer"}[e.kind]
                setattr(order, field, [said["inputUnits"], said["outputUnits"]])
        for number, case in cases.items():
            if number not in orders or orders[number].state != "Rejected":
                raise Incomplete(f"there are entries about order {number}, which was not rejected")
        return orders, cases

    def _compare(self, orders: dict[str, Order], cases: dict[str, disputes.Case]) -> None:
        """With the contracts themselves, which know every order and case, but not when anything happened."""
        for number, order in orders.items():
            done = (number, order.closed_in)
            if done not in self._agreed:
                real = self._chains[order.contract].order(number)
                same = [(order.state, real.state), (order.amount, real.amount), (order.buyer, real.buyer), (order.seller, real.seller)]
                if order.way not in FIXED and order.state not in ("Funded", "Refunded"):
                    same.append((order.used, [real.input_units, real.output_units]))
                if any(a != b for a, b in same):
                    raise Incomplete(f"the contract knows more about order {number} than the events")
                if order.closed_in:
                    self._agreed.add(done)
            if order.state == "Rejected" and order.contract in self._judged:
                self._compare_case(number, self._judged[order.contract], cases.get(number))
        token, sums = self.chain.token, dict.fromkeys(self._chains, 0)
        paid = {(e.block_hash, e.tx, e.contract, e.args["amount"]) for e in self._events.values() if e.kind == "Funded"}
        for e in self._events.values():
            if e.kind == "Transfer":
                into = e.args["to"]
                if into in sums and (e.block_hash, e.tx, into, e.args["value"]) not in paid and e.key not in self._agreed:
                    if self.chain.w3.eth.get_transaction(e.tx)["to"] == into:  # otherwise somebody just sent tokens there
                        raise Incomplete(f"there is a payment to the contract {into} without an order")
                    self._agreed.add(e.key)
                for role, sign in (("to", 1), ("from", -1)):
                    if e.args[role] in sums:
                        sums[e.args[role]] += sign * e.args["value"]
        for address, expected in sums.items():
            if token.functions.balanceOf(address).call() != expected:
                raise Incomplete(f"transfers from or to the contract {address} are missing")

    def _compare_case(self, number: str, register, case: disputes.Case | None) -> None:
        entries = case.entries if case else []
        done = (number, case and case.review_by, tuple((e.block, e.at, e.index, e.digest) for e in entries))
        if done in self._agreed:
            return
        kinds, positions = {e.kind for e in entries}, {}
        for e in entries:
            if e.kind.startswith("review"):
                positions[e.by] = e.position
        real = tuple(register.functions.getCase(number).call())
        expected = (case and case.review_by or 0, "answer" in kinds, "appeal-withdrawal" in kinds, "rejection-withdrawal" in kinds)
        if real[1:] != expected or any(register.functions.positionOf(number, who).call() != p for who, p in positions.items()):
            raise Incomplete(f"the register knows more about order {number} than the events")
        self._agreed.add(done)

    @property
    def _judged(self) -> dict[str, object]:
        """The register that is responsible for each contract."""
        names = self.chain.deployment
        by_step = {names.staged, names.staged_market}
        return {a: self._registers[r] for a in self._chains if a not in (names.metered, names.metered_market)
                and (r := names.staged_disputes if a in by_step else names.disputes)}

    # -- results --------------------------------------------------------------------------------------
    def view(self, rows: int = 200) -> dict:
        """The account of the fees as before, and with it the figures for each week."""
        try:
            with self._lock:
                facts, books = self._facts(rows)
        except Incomplete:  # what does not add up is shown with a warning, and no figures are made from it
            return FeeIndex(self.chain).view(rows) | {"rebuild": {"complete": False}}
        return books | {"rebuild": {k: v for k, v in facts.items() if k not in ("orders", "entries")}}

    def result(self) -> dict:
        with self._lock:
            return self._facts(0)[0]

    def _facts(self, rows: int) -> tuple[dict, dict]:
        def look(head):
            orders, cases = self._replay()
            self._compare(orders, cases)
            books = self._books(head, rows)
            if not books["books_agree"]:
                raise Incomplete("the books do not agree with the balances")
            return orders, cases, books

        try:
            orders, cases, books = self._steady(look)
        except Incomplete:
            if self._from_receipts:
                raise
            # Two alike events in one block leave the same trace in its filter. The receipts are read one by one.
            self._from_receipts, self._marks, self._events, self._agreed = True, [], {}, set()
            try:
                orders, cases, books = self._steady(look)
                self.repaired += 1
            finally:
                self._from_receipts = False
        entries = [{"order": n, **asdict(e)} for n in sorted(cases) for e in cases[n].entries]
        listed = [{"order": n, **asdict(o)} for n, o in sorted(orders.items())]
        said = {"rule": 1, "chain": CHAIN_ID, "contracts": self._ways, "registers": sorted(self._registers), "block": books["block"],
                "block_hash": books["block_hash"], "orders": listed, "entries": entries}
        return {
            "complete": True, "block": said["block"], "block_hash": said["block_hash"], "timestamp": books["timestamp"],
            "digest": "0x" + hashlib.sha256(json.dumps(said, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "blocks_read_again": self.repaired, "rollbacks_seen": self.rollbacks,
            "weeks": weeks(orders, cases, books["timestamp"]),
            "orders": listed, "entries": entries}, books


def headers(chain: MarketChain, first: int, last: int) -> list[dict]:
    """In one request, as an idle test chain has a block for every second."""
    said = chain.w3.provider.make_batch_request([("eth_getBlockByNumber", [hex(n), False]) for n in range(first, last + 1)])
    blocks = [one.get("result") for one in said] if isinstance(said, list) else []
    if [b and int(b["number"], 16) for b in blocks] != [*range(first, last + 1)]:
        raise ChainError("the chain changed while it was read")
    return blocks


def _hex(value) -> str:
    return "0x" + bytes(value).hex()


def _fits(block: dict, logs: list) -> list | None:
    """These events, each once and in their order, if they are all that this block has."""
    one = {}
    for log in logs:
        if _hex(log["blockHash"]) != block["hash"] or one.setdefault(log["logIndex"], log) != log:
            return None
    logs = [one[i] for i in sorted(one)]
    return logs if sorted(one) == [*range(len(one))] and bloom(logs) == int(block["logsBloom"], 16) else None


# -- what may be passed on ------------------------------------------------------------------------------
def weeks(orders: dict[str, Order], cases: dict[str, disputes.Case], now: int) -> dict:
    """Complete weeks from Monday, UTC, that never change afterwards: an entry counts in the week in which it was made.

    The market and direct orders apart, no total over weeks, and a withheld week is named, so that nobody can work out
    a small group from the difference. Rounded, the counts as well: "8 rejected, 7 appeals" would tell of one that had
    none, and somebody may know all but one of the orders."""
    monday = lambda at: at - (at - MONDAY) % WEEK  # noqa: E731
    found = defaultdict(lambda: {"paid": [], "rejected": [], "refunded": [], "appeals": [], "corrected": []})
    side = lambda o: "direct" if "direct" in o.way else "market"  # noqa: E731
    for order in orders.values():
        if order.closed_at is not None:
            box = found[monday(order.closed_at), side(order)]
            if order.gross:
                box["paid"].append(order)
            if order.state != "Settled":
                box[order.state.lower()].append(order)
    for number, case in cases.items():
        for entry in case.entries:
            if kind := {"appeal": "appeals", "rejection-withdrawal": "corrected"}.get(entry.kind):
                found[monday(entry.at), side(orders[number])][kind].append(orders[number])
    out, first = [], min((week for week, _ in found), default=monday(now))
    for week in range(first, monday(now), WEEK):
        for name in ("market", "direct"):
            box = found.get((week, name))
            out.append({"week": week, "side": name, **(_figures(box) if box and _enough(box["paid"]) else {"withheld": True})})
    return {"from": "Monday 00:00 UTC", "rows": out, "needed": {"orders": MIN_ORDERS, "buyers": MIN_BUYERS, "sellers": MIN_SELLERS},
            "amounts": f"rounded to {DIGITS} digits, in base units", "counts": f"at least so many, in steps of {MIN_COUNT}"}


def _enough(paid: list[Order]) -> bool:
    """Also withheld if one side makes up more than half: the figure would mostly be about that one."""
    if len(paid) < MIN_ORDERS:
        return False
    total = sum(o.gross for o in paid)
    for role, least in (("buyer", MIN_BUYERS), ("seller", MIN_SELLERS)):
        shares = defaultdict(int)
        for order in paid:
            shares[getattr(order, role)] += order.gross
        if len(shares) < least or 2 * max(shares.values()) > total:
            return False
    return True


def _figures(box: dict[str, list[Order]]) -> dict:
    few = lambda n: min(len({getattr(o, r) for o in n}) for r in ("buyer", "seller")) < MIN_PARTIES or len(n) < MIN_COUNT  # noqa: E731
    least = lambda n: len(n) // MIN_COUNT * MIN_COUNT  # noqa: E731
    counts = {k: None if few(box[k]) else least(box[k]) for k in ("rejected", "refunded", "appeals", "corrected")}
    if few([o for o in box["paid"] if o.state != "Rejected"]):  # if nearly all were rejected, that says it of everybody
        counts["rejected"] = None
    return {"withheld": False, "orders": least(box["paid"]), "volume": str(rounded(sum(o.gross for o in box["paid"]))),
            "fees": str(rounded(sum(o.fee for o in box["paid"]))), **counts}


def rounded(amount: int) -> int:
    unit = 10 ** max(0, len(str(amount)) - DIGITS)
    return (amount + unit // 2) // unit * unit


# -- private texts ----------------------------------------------------------------------------------------
def private_texts(home: Path) -> list[str]:
    """Questions, answers and statements in the records of a buyer or a seller. The words stay in this program."""
    found, records = set(), 0

    def look(value, name=None):
        if isinstance(value, dict):
            for key, inner in value.items():
                look(inner, key)
        elif isinstance(value, list):
            for inner in value:
                look(inner, name)
        elif isinstance(value, str) and value and name in ("prompt", "output", "text"):
            found.add(value)

    for folder in ("orders", "streams", "staged", "disputes"):
        for path in (home / folder).glob("*.json"):
            try:
                look(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, OSError, RecursionError):
                raise ChainError(f"{folder}/{path.name} cannot be read, so it cannot be looked for") from None
            records += 1
    if (path := home / "orders.sqlite").exists():  # a seller keeps the answers here until they expire
        try:
            with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
                for (delivery,) in db.execute("SELECT delivery FROM orders"):
                    look(json.loads(delivery) if delivery else None)
                    records += 1
                tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in sorted(tables & {"streams", "staged"}):  # answers paid by use
                    for (output,) in db.execute(f"SELECT output FROM {table}"):
                        look(output, "output")
                        records += 1
        except (ValueError, sqlite3.Error, RecursionError):
            raise ChainError("orders.sqlite cannot be read, so it cannot be looked for") from None
    if not records:  # a wrong folder must not look like a clean result
        raise ChainError(f"{home} has no records of orders or disputes")
    return sorted(found)


def traces(text: str) -> list[bytes]:
    """What would give a text away: itself in usual spellings, or a digest without a salt, which anybody can try out."""
    raw = text.encode("utf-8", "surrogatepass")
    plain = [raw, raw.hex().encode(), base64.b64encode(raw).rstrip(b"="), json.dumps(text).encode()[1:-1]]
    return [t for t in plain if len(t) >= 6] + [keccak(raw), hashlib.sha256(raw).digest()]


def look_for(chain: MarketChain, texts: list[str]) -> dict:
    """Searches all transactions and events of the chain. Says how many were found and where, never which."""
    wanted, hits, last = [trace for text in texts for trace in traces(text)], [], chain.height()
    seen, busy = 0, [int(b["number"], 16) for start in range(0, last + 1, SPAN)
                     for b in headers(chain, start, min(last, start + SPAN - 1)) if b["transactions"]]
    for number in busy:
        block = chain.w3.eth.get_block(number, full_transactions=True)
        parts = [(tx["hash"], bytes(tx["input"])) for tx in block["transactions"]]
        parts += [(log["transactionHash"], b"".join(map(bytes, (*log["topics"], log["data"]))))
                  for receipt in chain.w3.eth.get_block_receipts(number) for log in receipt["logs"]]
        seen += len(block["transactions"])
        hits += {(number, _hex(tx)) for tx, data in parts if any(t in data for t in wanted)}
    return {"texts": len(texts), "too_short_to_find": sum(len(t.encode("utf-8", "surrogatepass")) < 6 for t in texts),
            "transactions_searched": seen, "up_to_block": last, "found": [{"block": b, "tx": tx} for b, tx in sorted(hits)]}
