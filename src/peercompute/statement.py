"""One order against the coins that really moved, for the buyer who paid it. It only reads: nothing is paid, allowed or collected.

Two sources are compared, both up to one single block. The contract says what was locked and how it was divided. The coin says
what moved. Amounts are shown only if the two agree, the division follows the rules of the contract, and nothing is missing:

    locked = back to the buyer + received by the seller + maintenance + still in the contract

Whole numbers of the smallest unit everywhere, as text on the way out. What is not known is None. It is never a zero, and it is
never a reason to pay again. settlement.py does the same for all orders of all people at once, and history.py adds up the bill.
"""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import payment
from .chain import UNREACHABLE, Chain, ChainError
from .fees import Event
from .history import DAMAGED, WHERE, History
from .protocol import STATES, fee_on
from .webui import Problem

AMOUNTS = ("authorised", "allowance_left", "locked", "back", "seller_net", "fee", "in_escrow")
# What is compared, in the order in which it is shown.
CHECKS = ("permitted", "paid_in", "rules", "paid_out", "whole", "contract", "bill")
ENDLESS = 2**256 - 1
TRIES = 3  # blocks may be replaced while they are read; a contradiction that stays is one
NAMES = ("Funded", "Delivered", "Used", "Disputed", "Closed", "FeePaid", "Owed")
PARTS = {"Approval": (("allowed", "value"),), "Funded": (("locked", "amount"),), "Used": (("charge", "charge"),),
         "Disputed": (("undisputed", "undisputed"),), "Closed": (("to_buyer", "toBuyer"), ("to_seller", "toSeller")),
         "FeePaid": (("gross", "gross"), ("fee", "fee")), "Owed": (("kept", "amount"),), "Withdrawn": (("collected", "amount"),),
         "Transfer": (("moved", "value"),)}


@dataclass
class Facts:
    """Everything the chain says about one order, and nothing about another one."""

    events: list[Event]  # of the contract, with this order number, in their order
    moves: list[Event]  # of the coin, into and out of this contract, in the transactions of this order
    approval: Event | None  # the last one before the payment
    spent: int  # what the buyer paid to this contract from then until the end of the block of the payment
    rest: int | None  # what was still allowed then. None: it was changed again in that same block
    kept_all: list[Event]  # of every order: what was ever kept for those for whom something of this one was kept
    collected: list[Event]  # and what they have collected
    escrow: str
    maintenance: str
    bps: int
    by_use: bool
    stored: object  # the order as the contract stores it
    owed: dict[str, int]  # what the contract keeps now for those same accounts, of all their orders
    held: int  # all coins that the contract has now


@dataclass
class Found:
    checks: dict[str, bool | None] = field(default_factory=lambda: dict.fromkeys(CHECKS))
    amounts: dict[str, int | None] = field(default_factory=lambda: dict.fromkeys(AMOUNTS))
    waiting: dict[str, int] | None = None  # still in the contract, by whom it belongs to
    gross: int | None = None  # what was really sold, of which the fee is taken
    used: list[Event] = field(default_factory=list)  # the movements that belong to this order


def earned(state: str, amount: int, by_use: bool, charge: int | None, undisputed: int | None) -> int | None:
    """What the seller has earned before the fee, by the written rules. None: the events do not say it."""
    if state == "Refunded":
        return 0
    whole = charge if by_use else amount
    if state == "Settled" or whole is None:
        return whole
    agreed = undisputed if by_use else 0
    return None if agreed is None else agreed + (whole - agreed) // 2


def judge(facts: Facts) -> Found:
    """Only arithmetic. A check is None if what it needs is missing, and False if two sources contradict each other."""
    said, found, moves = {name: [e for e in facts.events if e.kind == name] for name in NAMES}, Found(), list(facts.moves)
    checks, amounts = found.checks, found.amounts
    if len(said["Funded"]) != 1 or len(said["Closed"]) > 1 or len(said["Delivered"]) > 1:
        checks["paid_in"] = False if said["Funded"] else None
        return found
    first = said["Funded"][0]
    buyer, seller, locked = first.args["buyer"], first.args["seller"], first.args["amount"]

    def took(tx: str, sender: str, to: str, value: int) -> bool:
        """One movement explains one payment, never two."""
        move = next((m for m in moves if (m.tx, m.args["from"], m.args["to"], m.args["value"]) == (tx, sender, to, value)), None)
        if move:
            moves.remove(move)
            found.used.append(move)
        return move is not None

    amounts["locked"] = locked
    amounts["authorised"] = facts.approval and facts.approval.args["value"]
    if facts.approval is not None:
        value = facts.approval.args["value"]
        # An endless allowance does not get smaller. Every other one is used up by exactly what was paid since.
        checks["permitted"] = value >= locked and (facts.rest is None or facts.rest == (value if value == ENDLESS else value - facts.spent))
    checks["paid_in"] = locked > 0 and took(first.tx, buyer, facts.escrow, locked)
    state = STATES[said["Closed"][0].args["state"]] if said["Closed"] else "Delivered" if said["Delivered"] else "Funded"
    stored = facts.stored
    checks["contract"] = (stored.state, stored.amount, stored.buyer, stored.seller) == (state, locked, buyer, seller)
    if not said["Closed"]:
        checks["rules"] = not said["FeePaid"] and not said["Owed"]  # nothing leaves before the end
        amounts["in_escrow"], found.waiting = locked, None
        checks["contract"] = checks["contract"] and facts.held >= locked
        checks["paid_out"] = checks["rules"] and not moves  # nothing else moved with the payment
        checks["whole"] = checks["paid_in"] and checks["contract"]
        return found

    end = said["Closed"][0]
    to_buyer, to_seller, fee = end.args["toBuyer"], end.args["toSeller"], sum(e.args["fee"] for e in said["FeePaid"])
    counted = said["Used"][-1].args["charge"] if said["Used"] else None
    gross = earned(state, locked, facts.by_use, counted, said["Disputed"][-1].args["undisputed"] if said["Disputed"] else None)
    if gross is not None:
        taken = [(e.args["maintenance"], e.args["gross"], e.args["fee"]) for e in said["FeePaid"]]
        due = fee_on(gross, facts.bps)
        checks["rules"] = (0 <= gross <= locked and (to_buyer, to_seller) == (locked - gross, gross - due)
                           and taken == ([(facts.maintenance, gross, due)] if facts.bps and gross else [])
                           and bool(said["Delivered"]) == (state != "Refunded"))
        found.gross = gross
    kept, moved, waiting, fine = list(said["Owed"]), Counter(), Counter(), True
    for name, who, value in (("back", buyer, to_buyer), ("seller_net", seller, to_seller), ("fee", facts.maintenance, fee)):
        if not value or took(end.tx, facts.escrow, who, value):
            moved[name] += value
            continue
        owed = next((e for e in kept if (e.tx, e.args["account"], e.args["amount"]) == (end.tx, who, value)), None)
        if owed is None:
            fine = False
            continue
        kept.remove(owed)
        later = _after(owed, facts.collected)
        if later is None:
            waiting[name] += value
        elif later.args["amount"] >= value and (any((m.tx, m.args["to"]) == (later.tx, who) for m in found.used)
                                                or took(later.tx, facts.escrow, who, later.args["amount"])):
            moved[name] += value
        else:
            fine = False
    checks["paid_out"] = fine and not kept and not moves  # a movement that nothing explains is as wrong as one that is missing
    books = Counter()  # by the events of all orders, so that one that is missing cannot hide behind another order
    for sign, events in ((1, facts.kept_all), (-1, facts.collected)):
        for e in events:
            books[e.args["account"]] += sign * e.args["amount"]
    checks["contract"] = checks["contract"] and facts.held >= sum(waiting.values()) and dict(books) == facts.owed
    for name in ("back", "seller_net", "fee"):
        amounts[name] = moved[name]
    amounts["in_escrow"] = sum(waiting.values())
    found.waiting = {"buyer": waiting["back"], "seller": waiting["seller_net"], "maintenance": waiting["fee"]}
    checks["whole"] = locked == to_buyer + to_seller + fee == sum(moved.values()) + amounts["in_escrow"]
    return found


def same_as_bill(row: dict, found: Found) -> bool:
    """The page Bill counts what a payment that failed was meant for, so what still waits here is added to it."""
    a, w = found.amounts, found.waiting
    if row["state"] == "open":
        return w is None and row["locked"] == str(a["locked"]) and a["back"] is None
    if row["state"] != "settled" or w is None:
        return False
    mine = {"locked": a["locked"], "back": a["back"], "kept": w["buyer"], "seller_net": a["seller_net"] + w["seller"], "fee": a["fee"] + w["maintenance"]}
    return all(row[name] == str(value) for name, value in mine.items())


# -- reading --------------------------------------------------------------------------------------------------------
def _event(log) -> Event:
    return Event(log["blockNumber"], log["logIndex"], "0x" + bytes(log["blockHash"]).hex(), "0x" + bytes(log["transactionHash"]).hex(),
                 log["address"], log["event"], dict(log["args"]))


def _place(e: Event) -> tuple[int, int]:
    return e.block, e.index


def _after(owed: Event, collected: list[Event]) -> Event | None:
    """What this account collected first after that. It is always everything that the contract keeps for it, so also this."""
    return next((w for w in collected if w.args["account"] == owed.args["account"] and _place(w) > _place(owed)), None)


def read(contract: Chain, kind: str, order_id: str, head: int) -> Facts:
    """Of one order in one contract, up to the block `head`."""
    there, coin, escrow = contract.escrow, contract.token.events, contract.deployment.escrow
    known = {part["name"] for part in there.abi if part["type"] == "event"}  # an earlier contract keeps no failed payments, for example
    events = sorted((_event(log) for name in NAMES if name in known
                     for log in there.events[name].get_logs(argument_filters={"orderId": order_id}, from_block=0, to_block=head)), key=_place)
    paid = next((e for e in events if e.kind == "Funded"), None)
    allowed = sorted((_event(log) for log in coin.Approval.get_logs(argument_filters={"owner": paid.args["buyer"], "spender": escrow},
                                                                    from_block=0, to_block=paid.block)), key=_place) if paid else []
    before, rest, spent = [e for e in allowed if _place(e) < _place(paid)], None, 0
    if before:
        spent = sum(log["args"]["amount"] for log in there.events.Funded.get_logs(
            argument_filters={"buyer": paid.args["buyer"]}, from_block=before[-1].block, to_block=paid.block) if _place(_event(log)) > _place(before[-1]))
        rest = contract.allowance(paid.block) if len(before) == len(allowed) else None
    who = {e.args["account"] for e in events if e.kind == "Owed"}
    kept, collected = (sorted((_event(log) for account in who for log in there.events[name].get_logs(
        argument_filters={"account": account}, from_block=0, to_block=head)), key=_place) for name in ("Owed", "Withdrawn"))
    of = [e for e in events if e.kind in ("Funded", "Closed")] + [e for e in (_after(k, collected) for k in events if k.kind == "Owed") if e]
    txs, moves = {e.tx for e in of}, {}
    for number in {e.block for e in of}:
        for way in ("from", "to"):
            for log in coin.Transfer.get_logs(argument_filters={way: escrow}, from_block=number, to_block=number):
                if (move := _event(log)).tx in txs:
                    moves[move.key] = move
    return Facts(
        events, sorted(moves.values(), key=_place), before[-1] if before else None, spent, rest, kept, collected, escrow,
        contract.deployment.maintenance, contract.fee_bps, kind != "fixed", contract.order(order_id, head),
        {account: contract.owed(account, head) for account in who},
        contract.token.functions.balanceOf(escrow).call(block_identifier=head))


def _text(value: int | None) -> str | None:
    return None if value is None else str(value)


def blank(order_id: str, verdict: str, why: str | None = None, **more) -> dict:
    """Of an order about which nothing can be said, or not yet. No amount in it is a zero."""
    return {"order": order_id, "verdict": verdict, "why": why, "live": True, "state": "unknown", "chain": None, "kind": None, "way": None,
            "model": None, "seller": None, "contract": None, "block": None, "as_of": None, "fee_bps": None, "at_most": None, "gross": None,
            "amounts": dict.fromkeys(AMOUNTS), "waiting": None, "checks": [], "events": [], "record": None} | more


def _of_row(row: dict, **more) -> dict:
    return {name: row[name] for name in ("state", "chain", "kind", "way", "model", "seller", "contract", "record", "at_most")} | more


class Statements:
    """For the orders in the bill of one buyer. `chain`: with every contract of the deployment."""

    def __init__(self, chain: Chain, history: History, home: Path):
        self.chain, self.history, self.home = chain, history, home
        self._times: dict[str, int] = {}  # of a block, by its hash

    def of(self, order_id: str, about: Callable[[], tuple[str, dict] | None] = lambda: None) -> dict | None:
        """None: nobody here knows this order. about: of an order without a record, the phase it is in and what is known of it."""
        found = None
        for _ in range(TRIES):
            try:
                found = self._look(order_id, about)
            except Problem as problem:
                return self._unread(order_id, problem.code, about)
            except (ChainError, *UNREACHABLE):
                return self._unread(order_id, "chain", about)
            if found is None or found["verdict"] not in ("differs", "unknown") or found["why"] not in ("contradiction", "incomplete"):
                break
        return found

    def _unread(self, order_id: str, why: str, about) -> dict:
        """The chain says nothing. How much it can be at most is in the record, if there is one."""
        notes = {kind: note for kind in WHERE if (note := self.history._look_up(kind, order_id)) not in (None, DAMAGED)
                 and note.buyer == self.history.buyer}
        note = next(iter(notes.values()), None)
        known = about()
        most = note.amount if note else int(known[1]["amount"]) if known else None
        return blank(order_id, "unknown", "unreachable" if why == "unreachable" else "not_read", at_most=_text(most),
                     kind=next(iter(notes), None), model=note.model if note else known and known[1].get("model"),
                     seller=note.seller if note else known and known[1].get("seller"))

    def _look(self, order_id: str, about) -> dict | None:
        known = about()  # before the folder: its record may be removed meanwhile, but nothing is paid without one
        whole = self.history.collect()
        row = next((r for r in whole.rows if r["order"] == order_id), None)
        when = {"block": whole.block, "as_of": whole.as_of}
        if row is None or row["at_is"] != "paid":
            # No event of a payment is not enough to say that nothing was paid: somebody would order again. A node may have left it out.
            there = next((o for _, c in self.history._found if (o := c.order(order_id, whole.block)).state != "None" and o.buyer == self.history.buyer), None)
            if there is not None:
                return blank(order_id, "differs", "contradiction", **when, **(_of_row(row) if row else {})) | {
                    "at_most": str(there.amount), "state": "unknown", "checks": [{"name": "contract", "ok": False}]}
        if row is None:
            if known is None:
                return None
            phase, what = known
            return blank(order_id, "unknown" if phase == "paying" else "unpaid", "under_way" if phase == "paying" else None, **when,
                         state="unknown" if phase == "paying" else "unpaid", at_most=str(what["amount"]) if phase == "paying" else None,
                         model=what.get("model"), seller=what.get("seller"),
                         amounts=dict.fromkeys(AMOUNTS) | ({} if phase == "paying" else dict.fromkeys(AMOUNTS[2:], "0") | self._allowed(
                             order_id, next((c for _, c in self.history._found if c.deployment.escrow == what.get("contract")), None))))
        contract = next((c for _, c in self.history._found if c.deployment.escrow == row["contract"]), None)
        if row["at_is"] != "paid":
            return self._not_paid(row, contract, when)
        mark = self._hash(whole.block)
        facts = read(contract, row["kind"], order_id, whole.block)
        left = contract.allowance(whole.block)
        found = judge(facts)
        found.checks["bill"] = same_as_bill(row, found) if found.checks["paid_in"] is not None and found.amounts["in_escrow"] is not None else None
        found.amounts["allowance_left"] = left
        events = self._events(facts, found)
        if self._hash(whole.block) != mark:
            raise ChainError("the chain changed while it was read")
        verdict, why = ("differs", "contradiction") if False in found.checks.values() else ("unknown", "incomplete") if None in found.checks.values() \
            else ("agrees" if row["state"] == "settled" else "open", None)
        sure = why is None
        return blank(order_id, verdict, why, **when, **_of_row(row), fee_bps=contract.fee_bps, events=events) | {
            "amounts": {name: _text(value) if sure or name == "allowance_left" else None for name, value in found.amounts.items()},
            "waiting": {who: str(value) for who, value in found.waiting.items()} if sure and found.waiting else None,
            "gross": _text(found.gross) if sure else None, "checks": [{"name": name, "ok": ok} for name, ok in found.checks.items()],
            "at_most": None if sure else _text(found.amounts["locked"])}

    def _not_paid(self, row: dict, contract: Chain | None, when: dict) -> dict:
        """The bill knows whether that is certain. An allowance is no payment, but it is still there."""
        amounts = dict.fromkeys(AMOUNTS) | (dict.fromkeys(AMOUNTS[2:], "0") if row["state"] == "unpaid" else {}) | self._allowed(row["order"], contract)
        return blank(row["order"], row["state"], row["why"], **when, **_of_row(row), fee_bps=contract and contract.fee_bps, amounts=amounts)

    def _allowed(self, order_id: str, contract: Chain | None) -> dict:
        if contract is None:
            return {}
        look = payment.Look(self.home)
        made = look.maker(contract)
        return {"allowance_left": _text(look.allowance(contract))} | ({"authorised": made["amount"]} if made and made["order"] == order_id else {})

    def _hash(self, number: int) -> bytes:
        return bytes(self.chain.w3.eth.get_block(number)["hash"])

    def _time(self, e: Event) -> int:
        if e.block_hash not in self._times:
            self._times[e.block_hash] = self.chain.w3.eth.get_block(e.block)["timestamp"]
        return self._times[e.block_hash]

    def _events(self, facts: Facts, found: Found) -> list[dict]:
        """For people who want to look it up on the chain themselves. Only what belongs to this order."""
        paid = next((e for e in facts.events if e.kind == "Funded"), None)
        roles = {facts.escrow: "escrow", facts.maintenance: "maintenance"} | ({paid.args["seller"]: "seller", paid.args["buyer"]: "buyer"} if paid else {})
        later = [e for e in (_after(k, facts.collected) for k in facts.events if k.kind == "Owed") if e]
        chosen = [*facts.events, *later, *found.used, *([facts.approval] if facts.approval else [])]
        return [{"event": e.kind, "block": e.block, "at": self._time(e), "tx": e.tx,
                 "parts": [[name, str(e.args[key])] for name, key in PARTS.get(e.kind, ())],
                 "from": roles.get(e.args.get("from")), "to": roles.get(e.args.get("to") or e.args.get("account"))}
                for e in sorted({e.key: e for e in chosen}.values(), key=_place)]


def kept(last, order_id: str) -> dict | None:
    """Without a chain: what the last bill said, and that nobody has checked it since. last: see LastBill in offline.py."""
    whole = last.collect()
    row = next((r for r in whole.rows if r["order"] == order_id), None)
    if row is None:
        return None
    amounts = dict.fromkeys(AMOUNTS)
    if row["state"] in ("settled", "open"):
        amounts |= {name: row[name] for name in ("locked", "back", "seller_net", "fee")}
        # The bill does not say whether what the seller has earned could be paid out. So what is left in the contract is not known.
        amounts["in_escrow"] = row["locked"] if row["state"] == "open" else None
    return blank(order_id, "unverified", row["why"] or "offline", live=False, block=whole.block, as_of=whole.as_of, amounts=amounts, **_of_row(row))
