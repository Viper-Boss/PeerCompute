"""Every order this buyer ever paid, or may have paid, as one bill in pages. It only reads.

The contracts say what was paid and what came back: their events are read once, up to one single block, and followed from
there, see fees.py. The folder adds the model, and the orders of which no contract knows. Those are unpaid only if that is
certain, in the sense of reconcile.py. Everything else about them is unknown, and never a zero.

Whoever turns the pages keeps the bill of the first page: orders that arrive meanwhile move nothing.
"""

import secrets
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import bill
from .advice import passed
from .buyer import UnusableRecord, stored_purchase
from .chain import UNREACHABLE, Chain, ChainError
from .fees import Event, FeeIndex, Incomplete
from .local import read_private
from .metered import StagedStream, Stream
from .protocol import CHAIN_ID, STATES, digest
from .recovery import FOLDERS, on_record, places
from .webui import Problem, explain, label

SNAPSHOTS = 4
SIZES = 10, 100  # orders on one page
PATIENCE = 15  # seconds for which one request waits for another one that is reading
WHERE = {kind: folder for folder, kind in FOLDERS.items()}
AMOUNTS = ("locked", "back", "kept", "cost", "seller_net", "fee")
LATEST = 2**53  # no moment beyond it: a browser would round it
DAMAGED = "damaged"


@dataclass(frozen=True)
class Note:
    """What the bill needs of one record. Question and answer are forgotten at once."""

    escrow: str
    buyer: str
    seller: str
    amount: int
    model: str
    until: int  # its quote can be paid until then
    here: bool  # made for this kind of chain
    sent: bool | None
    seen: bool  # the payment stood in a block once
    signed: int | None  # highest count that the buyer has confirmed, if the record knows it


def _note(home: Path, kind: str, order_id: str) -> Note | None:
    """None: no such file any more. As careful as those who pay: the number has to follow from the signed quote."""
    if kind == "fixed":
        if (p := stored_purchase(home, order_id)) is None:
            return None
        offer, sent, seen, signed, amount = p.offer, p.payment_sent, p.fund_tx, None, p.offer.quote.amount
    else:
        try:
            s = (StagedStream if kind == "staged" else Stream).from_json(read_private(home / WHERE[kind] / f"{order_id}.json"))
            if {s.order_id, digest(s.offer.quote, s.offer.escrow)} != {order_id}:
                raise ValueError
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError, OSError):
            raise UnusableRecord(order_id) from None
        offer, sent, seen, amount = s.offer, s.payment_sent, s.fund_tx, s.offer.cap
        signed = s.signed if kind == "staged" and not s.forgot else None
    quote = offer.quote
    return Note(offer.escrow, quote.buyer, quote.seller, amount, label(offer.terms.model), quote.expiresAt, offer.chain_id == CHAIN_ID,
                sent, seen is not None, signed)


@dataclass(frozen=True)
class Bill:
    """At one block. `others`: orders in the same folder that another wallet has paid or would have to pay."""

    rows: list[dict]
    block: int
    as_of: int
    others: int
    all: dict


class Records:
    """What the bill needs of the records in the folder, read once as long as a file is the same."""

    def __init__(self, home: Path):
        self.home = Path(home)
        self._notes: dict[tuple[str, str], tuple[tuple, Note | str]] = {}
        self._unread: dict[tuple[str, str], tuple] = {}  # files that could not be read, for this one bill only

    def _look_up(self, kind: str, order_id: str) -> Note | str | None:
        try:
            now = (self.home / WHERE[kind] / f"{order_id}.json").stat()
        except FileNotFoundError:
            return None
        except OSError:
            return DAMAGED
        if not stat.S_ISREG(now.st_mode):
            return DAMAGED
        mark = now.st_ino, now.st_mtime_ns, now.st_size  # before it is read: what is written meanwhile is read next time
        # `read_private` waits for seconds for a file that Windows does not give out. Once is enough: else no look at the folder is
        # over before the next block comes, and one such file hides the whole bill.
        if self._unread.get((kind, order_id)) == mark:
            return DAMAGED
        if (known := self._notes.get((kind, order_id))) and known[0] == mark:
            return known[1]
        try:
            note = _note(self.home, kind, order_id)
        except UnusableRecord as error:
            if isinstance(error.__context__, OSError):  # perhaps only for a moment, so the next bill tries again
                self._unread[kind, order_id] = mark
                return DAMAGED
            note = DAMAGED
        if note is not None:
            self._notes[kind, order_id] = mark, note
        return note

    def _records(self) -> dict[str, dict[str, Note | str]]:
        """By number and kind. A file that is gone since the folder was listed counts as none."""
        try:
            names = {(kind, order_id) for kind, ids in on_record(self.home).items() for order_id in ids}
        except OSError:
            raise Problem("no_records", "本机的订单文件夹读不了，所以没有列出账单。订单和款项没有改动。请检查文件夹后重新载入。", 503) from None
        self._notes = {name: said for name, said in self._notes.items() if name in names}
        found = {}
        for kind, order_id in sorted(names):
            if (note := self._look_up(kind, order_id)) is not None:
                found.setdefault(order_id, {})[kind] = note
        return found


class Pages:
    """Hands a bill out in pages. `collect` makes it."""

    def __init__(self, buyer: str):
        self.buyer, self._shelf, self._snapshots = buyer, threading.Lock(), OrderedDict()

    def collect(self) -> Bill:
        raise NotImplementedError

    def _snapshot(self, name: str | None) -> tuple[str, Bill]:
        if not name:
            name, found = secrets.token_urlsafe(12), self.collect()
            with self._shelf:
                self._snapshots[name] = found
                while len(self._snapshots) > SNAPSHOTS:
                    self._snapshots.popitem(last=False)
            return name, found
        with self._shelf:
            if name not in self._snapshots:
                raise Problem("snapshot_over", "账单已经更新，请重新载入。", 410)
            self._snapshots.move_to_end(name)  # whoever still turns its pages keeps it
            return name, self._snapshots[name]

    def open(self, state: str = "all", way: str = "all", by: str = "all", size: int = 25, page: int = 1, snapshot: str | None = None) -> dict:
        if not SIZES[0] <= size <= SIZES[1] or page < 1:
            raise ValueError("no such page")
        name, whole = self._snapshot(snapshot)
        chosen = [row for row in whole.rows if bill.fits(row, state, way, by)]
        pages = max(1, -(-len(chosen) // size))
        page = min(page, pages)
        start = (page - 1) * size
        shown = chosen[start:start + size]
        return {"snapshot": name, "block": whole.block, "as_of": whole.as_of, "address": self.buyer, "other_wallets": whole.others,
                "filter": {"state": state, "way": way, "by": by},
                "page": {"number": page, "pages": pages, "size": size, "from": start + 1 if shown else 0, "to": start + len(shown)},
                "sums": {"page": bill.sums(shown), "filter": bill.sums(chosen), "all": whole.all}, "orders": shown}


class History(Records, Pages, FeeIndex):
    # Whoever keeps the newest bill for a time without the chain, see offline.py, sets this. It is called with every one.
    keep: Callable[["Bill"], None] | None = None

    def __init__(self, chain: Chain, buyer: str, home: Path):
        FeeIndex.__init__(self, chain)
        Records.__init__(self, home)
        Pages.__init__(self, buyer)
        self._found: list[tuple[str, Chain]] = []
        self._times: dict[str, int] = {}  # of a block, by its hash: that cannot change

    # -- the chain ----------------------------------------------------------------------------------
    def _read(self, first: int, last: int) -> list[Event]:
        found, span = [], {"from_block": first, "to_block": last}
        for _, chain in self._found:
            there, address = chain.escrow, chain.deployment.escrow
            logs = there.events.Funded.get_logs(argument_filters={"buyer": self.buyer}, **span)
            own = {"0x" + bytes(log["args"]["orderId"]).hex() for log in logs}
            own |= {e.args["orderId"] for e in self._events.values() if e.contract == address and e.kind == "Funded" and e.block < first}
            # Of all orders: what is collected is always everything, also what this address has earned as a seller.
            for name in ("Owed", "Withdrawn"):
                logs += there.events[name].get_logs(argument_filters={"account": self.buyer}, **span)
            if own:
                known = {part["name"] for part in there.abi if part["type"] == "event"}
                logs += [log for name in ("Delivered", "Confirmed", "Closed", "FeePaid") if name in known
                         for log in there.events[name].get_logs(**span) if "0x" + bytes(log["args"]["orderId"]).hex() in own]
            found += [Event(log["blockNumber"], log["logIndex"], "0x" + bytes(log["blockHash"]).hex(), "", address, log["event"],
                            dict(log["args"]) | {"orderId": "0x" + bytes(log["args"].get("orderId", b"")).hex()}) for log in logs]
        return found

    def _paid(self) -> tuple[dict[tuple[str, str], dict[str, list[Event]]], dict[tuple[str, str], int]]:
        """Every order with its events, and what a contract still keeps for the buyer because it could not be paid back."""
        orders, kept = {}, {}
        for e in self._in_order():
            if e.kind == "Withdrawn":  # always all that this contract kept
                gone = [key for key in kept if key[0] == e.contract]
                if sum(kept.pop(key) for key in gone) != e.args["amount"]:
                    raise Incomplete("what was collected is not what was kept")
                continue
            key = e.contract, e.args["orderId"]
            if e.kind == "Owed":
                kept[key] = kept.get(key, 0) + e.args["amount"]
            else:
                orders.setdefault(key, {}).setdefault(e.kind, []).append(e)
        if any("Funded" not in said for said in orders.values()):
            raise Incomplete("the payment of an order is missing among the events")
        return orders, kept

    def _time(self, e: Event) -> int:
        if e.block_hash not in self._times:
            block = self.chain.w3.eth.get_block(e.block)
            if "0x" + bytes(block["hash"]).hex() != e.block_hash:
                raise ChainError("the chain changed while it was read")
            self._times[e.block_hash] = block["timestamp"]
        return self._times[e.block_hash]

    def _of_others(self, ids: list[str], head: int) -> set[str]:
        """Those of these orders that another wallet has paid. Asked only for records that say nothing themselves."""
        found = set()
        for start in range(0, len(ids), 100):
            for _, chain in self._found:
                for log in chain.escrow.events.Funded.get_logs(argument_filters={"orderId": ids[start:start + 100]}, from_block=0, to_block=head):
                    if log["args"]["buyer"] == self.buyer:
                        raise Incomplete("a payment is missing among the events")
                    found.add("0x" + bytes(log["args"]["orderId"]).hex())
        return found

    # -- one order ----------------------------------------------------------------------------------
    def _of_chain(self, key: tuple[str, str], said: dict[str, list[Event]], kept: int, kind: str, contract: Chain, notes: dict) -> dict:
        paid, ends = said["Funded"], said.get("Closed", [])
        first, amount = paid[0], sum(e.args["amount"] for e in paid)
        closed = (STATES[ends[-1].args["state"]], ends[-1].args["toBuyer"], ends[-1].args["toSeller"]) if ends else None
        state, money, why = "unknown", None, bill.WRONG
        if len(paid) == 1 and len(ends) <= 1:
            state, money, why = bill.judge(amount, closed, [(e.args["gross"], e.args["fee"]) for e in said.get("FeePaid", ())],
                                           contract.fee_bps, kind != "fixed", "Delivered" in said, kept)
        same = notes.get(kind)
        if same is DAMAGED or same and (same.escrow, same.buyer, same.seller, same.amount) != (key[0], self.buyer, first.args["seller"], amount):
            same = None
        if not notes:
            record = "missing"
        elif len(notes) > 1:
            record = "differs"
        elif DAMAGED in notes.values():
            record = "unreadable"
        elif same is None:
            record = "differs"
        else:  # a payment is noted before it is sent, and a confirmation before the seller can have it
            confirmed = max((e.args["outputUnits"] for e in said.get("Confirmed", ())), default=0)
            record = "older" if same.sent is False or same.signed is not None and confirmed > same.signed else "kept"
        sums = (money.locked, money.back, money.kept, money.cost, money.seller, money.fee) if money else (None,) * len(AMOUNTS)
        return {"order": key[1], "contract": key[0], "kind": kind, "way": "market" if contract.fee_bps else "direct",
                "seller": first.args["seller"], "model": same and same.model, "at": self._time(first), "at_is": "paid",
                "state": state, "chain": closed[0] if closed else "Delivered" if "Delivered" in said else "Funded",
                **{name: None if value is None else str(value) for name, value in zip(AMOUNTS, sums, strict=True)},
                "at_most": None if money else str(amount), "why": why, "record": record}

    def _of_folder(self, order_id: str, notes: dict[str, Note | str], contracts: dict[str, Chain], now: int, sending) -> dict:
        """An order that this wallet has not paid in any contract, as far as the chain goes now."""
        read = {kind: n for kind, n in notes.items() if n is not DAMAGED}
        kind = next(iter(read or notes))
        note = read.get(kind)
        contract = contracts.get(note.escrow) if note and note.here else None
        state, why, chain = "unknown", None, "None"
        if len(notes) > 1:
            why = "listed_twice"
        elif note is None:
            why = "unreadable"
        elif contract is None:
            why, chain = "other_contract", None
        elif note.seen:
            why = "not_on_the_chain"
        elif passed(note.until, now) or note.sent is False and not sending():
            state = "unpaid"
        else:
            why = "maybe_paid"
        at = note.until if note and note.until < LATEST else None
        return {"order": order_id, "contract": note and note.escrow, "kind": kind,
                "way": None if contract is None else "market" if contract.fee_bps else "direct",
                "seller": note and note.seller, "model": note and note.model, "at": at, "at_is": None if at is None else "quote_until",
                "state": state, "chain": chain, **dict.fromkeys(AMOUNTS, "0" if state == "unpaid" else None),
                "at_most": str(max(n.amount for n in read.values())) if read and why else None, "why": why,
                "record": "differs" if len(notes) > 1 else "kept" if note else "unreadable"}

    # -- all of them --------------------------------------------------------------------------------
    def _look(self, head: int) -> Bill:
        """The events were read before the folder. A record is always written before its payment, so none is missing only because
        somebody is paying right now."""
        paid, kept = self._paid()
        here = self._records()
        block, asked = self.chain.w3.eth.get_block(head), []
        there = {c.deployment.escrow: (kind, c) for kind, c in self._found}

        def sending() -> bool:
            if not asked:
                asked.append(self.chain.sending())
            return asked[0]

        placed = []  # by what never changes for a paid order, and never by the time of a file
        for key, said in paid.items():
            row, first = self._of_chain(key, said, kept.get(key, 0), *there[key[0]], here.get(key[1], {})), said["Funded"][0]
            placed.append(((-row["at"], -first.block, -first.index, key[1]), row))
        known = {order_id for _, order_id in paid}
        rest = {i: notes for i, notes in here.items() if i not in known}
        others = self._of_others([i for i, notes in rest.items() if set(notes.values()) == {DAMAGED}], head)
        contracts = {address: c for address, (_, c) in there.items()}
        for order_id, notes in rest.items():
            buyers = {n.buyer for n in notes.values() if n is not DAMAGED}
            if order_id in others or buyers and self.buyer not in buyers:
                others.add(order_id)  # a contract takes the payment only from the buyer in the quote
                continue
            row = self._of_folder(order_id, notes, contracts, block["timestamp"], sending)
            placed.append(((1 if row["at"] is None else -row["at"], 1, 1, order_id), row))
        rows = [row for _, row in sorted(placed, key=lambda p: p[0])]
        return Bill(rows, head, block["timestamp"], len(others), bill.sums(rows))

    def collect(self) -> Bill:
        """The whole history at one block, or a Problem. Never a part of it."""
        if not self._lock.acquire(timeout=PATIENCE):
            raise Problem("busy", "另一个请求正在读取账单，测试链回应很慢。请稍后重新载入。", 503)
        try:
            self._unread.clear()
            self.chain.require_same_chain()
            self._found = self._found or places(self.chain)
            found = self._steady(self._look)
        except Incomplete:
            raise Problem("incomplete", "测试链节点给出的记录不完整或自相矛盾，所以没有列出账单，不会用一部分数据凑数。请稍后重新载入。", 503) from None
        except ChainError as error:
            if (said := explain(error)).code == "other_chain":
                raise Problem(said.code, said.message, 503) from None
            raise Problem("chain", "测试链正在变化，或暂时没有正常回应，所以没有列出账单，不会用一部分数据凑数。请稍后重新载入。", 503) from None
        except UNREACHABLE:
            raise Problem("unreachable", "连不上测试链，所以没有列出账单，不会用一部分数据凑数。请稍后重新载入。", 503) from None
        finally:
            self._lock.release()
        if self.keep:
            self.keep(found)
        return found
