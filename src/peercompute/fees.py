"""Where the 1% went: every order and every token that reached or left the maintenance address, read from the chain.

Three things are never added up: what is locked in open orders, what they would bring if they are settled, and what
was really paid. A fee counts as paid only if the event of the contract and the transfer of the token agree.

What the money is used for is not on the chain. Nothing here can prove a purpose, so every payment out of the address
is shown as "unverified"; none is guessed from its amount, its recipient or anything somebody says about it.
"""

import threading
from dataclasses import dataclass

from web3.exceptions import Web3Exception

from .chain import ChainError, MarketChain
from .protocol import STATES, fee_on

KEEP_MARKS = 500
CHARGED = ("market", "metered", "staged")
FIXED = ("market", "direct")


class Incomplete(ChainError):
    """Something is missing in what the node handed out, or it contradicts itself. Nothing is added up from that."""


@dataclass(frozen=True)
class Event:
    """Told apart by its block and its place in it, so reading it twice cannot count it twice."""

    block: int
    index: int
    block_hash: str
    tx: str
    contract: str
    kind: str
    args: dict

    @property
    def key(self) -> tuple[str, int]:
        return self.block_hash, self.index


class FeeIndex:
    """Follows the chain and remembers what it read. If blocks were replaced, it goes back to the last block that
    is still the same and forgets everything after it."""

    def __init__(self, chain: MarketChain):
        self.chain, self._lock = chain, threading.Lock()
        self._marks: list[tuple[int, str]] = []
        self._events: dict[tuple[str, int], Event] = {}
        self.rollbacks = 0

    # -- reading ------------------------------------------------------------------------------------
    def _hash(self, number: int) -> str:
        return "0x" + bytes(self.chain.w3.eth.get_block(number)["hash"]).hex()

    def _contracts(self) -> list[tuple[str, object, str]]:
        """All with the same events: address, contract, and how it is used. Without a fee: "direct" and "direct metered"."""
        abi, names = self.chain.escrow.abi, self.chain.deployment
        found = [(c.deployment.escrow, "market") for c in self.chain.markets()] + [(self.chain.base_escrow, "direct")]
        found += [(a, way) for a, way in ((names.metered_market, "metered"), (names.metered, "direct metered"),
                                         (names.staged_market, "staged"), (names.staged, "direct staged")) if a]
        return [(a, self.chain.w3.eth.contract(a, abi=abi), way) for a, way in found]

    def _read(self, first: int, last: int) -> list[Event]:
        found, span = [], {"from_block": first, "to_block": last}
        for address, contract, way in self._contracts():
            names = ("Funded", "Delivered", "Closed", *(("FeePaid",) if way in CHARGED else ()))
            for name in names:
                found += [(address, log) for log in contract.events[name].get_logs(**span)]
        token, box = self.chain.token.events.Transfer, self.chain.maintenance
        for address, contract, way in self._contracts():  # fees whose payment failed, and what was collected of them later
            for name in ("Owed", "Withdrawn") if way in CHARGED else ():
                found += [(address, log) for log in contract.events[name].get_logs(argument_filters={"account": box}, **span)]
        for way in ({"to": box}, {"from": box}):
            found += [(self.chain.deployment.token, log) for log in token.get_logs(argument_filters=way, **span)]
        return [Event(log["blockNumber"], log["logIndex"], "0x" + bytes(log["blockHash"]).hex(),
                      "0x" + bytes(log["transactionHash"]).hex(), address, log["event"], dict(log["args"]))
                for address, log in found]

    def _sync(self) -> int:
        """Up to the newest block; its number. Nothing is taken over unless it was read from one single chain."""
        head = self.chain.height()
        head_hash = self._hash(head)
        marks = list(self._marks)
        while marks and (marks[-1][0] > head or self._hash(marks[-1][0]) != marks[-1][1]):
            marks.pop()
        known = marks[-1][0] if marks else -1
        fresh = self._read(known + 1, head) if known < head else []
        if self._hash(head) != head_hash or marks and self._hash(known) != marks[-1][1]:
            raise ChainError("the chain changed while it was read")
        if len(marks) < len(self._marks):
            self.rollbacks += 1
        self._events = {key: e for key, e in self._events.items() if e.block <= known} | {e.key: e for e in fresh}
        if known < head:
            marks.append((head, head_hash))
        self._marks = marks[-KEEP_MARKS:]
        return head

    def view(self, rows: int = 200) -> dict:
        """The whole account at one block. Reading it again gives the same, whenever this program was started."""
        with self._lock:
            return self._view(rows)

    def _view(self, rows: int) -> dict:
        return self._steady(lambda head: self._books(head, rows))

    def _books(self, head: int, rows: int) -> dict:
        held = self.chain.balance(self.chain.maintenance)
        contracts = {a: self.chain.balance(a) for a, _, way in self._contracts() if way in CHARGED}
        return self._account(self._in_order(), held, contracts, rows) | {
            "block": head, "block_hash": self._marks[-1][1], "timestamp": self.chain.w3.eth.get_block(head)["timestamp"],
            "rollbacks_seen": self.rollbacks}

    def _in_order(self) -> list[Event]:
        return sorted(self._events.values(), key=lambda e: (e.block, e.index))

    def _steady(self, look):
        """What `look` finds at the newest block, with nothing happening in between."""
        incomplete = 0
        for _ in range(10):
            head = None
            try:
                head = self._sync()
                found = look(head)
                if self.chain.height() == head and self._hash(head) == self._marks[-1][1]:
                    return found
            except Incomplete:  # perhaps only because the chain moved on in between, which is then no fault of the node
                if head is not None and self.chain.height() != head:
                    continue
                if (incomplete := incomplete + 1) == 3:
                    raise
            except (ChainError, Web3Exception):
                continue
        raise ChainError("the market is too busy to compare its books with the balances; try again")

    # -- adding up ----------------------------------------------------------------------------------
    def _account(self, events: list[Event], held: int, contracts: dict[str, int], limit: int) -> dict:
        box, bps = self.chain.maintenance, self.chain.fee_bps
        orders: dict[tuple[str, str], dict] = {}
        moved = [e for e in events if e.kind == "Transfer" and e.args["from"] != e.args["to"]]
        income = [e for e in moved if e.args["to"] == box]
        used: set[tuple[str, int]] = set()
        by_tx: dict[tuple[str, str], list[Event]] = {}
        for e in income:
            by_tx.setdefault((e.block_hash, e.tx), []).append(e)
        kept = 0  # fees booked for the maintenance address that a contract still keeps
        for e in events:
            if e.kind == "Transfer":
                continue
            if e.kind == "Withdrawn":
                kept -= e.args["amount"]
                used |= {t.key for t in by_tx.get((e.block_hash, e.tx), ()) if (t.args["from"], t.args["value"]) == (e.contract, e.args["amount"])}
                continue
            key = (e.contract, "0x" + bytes(e.args["orderId"]).hex())
            if e.kind == "Funded":
                orders[key] = {"amount": e.args["amount"], "state": "Funded", "block": e.block, "tx": e.tx, "fee": 0,
                               "gross": 0, "fee_events": 0, "paid": 0, "back": 0, "net": 0}
                continue
            if (order := orders.get(key)) is None:  # the contract accepts nothing for an order that was not paid
                raise Incomplete(f"the payment of order {key[1]} is missing among the events")
            if e.kind == "Delivered":
                order["state"] = "Delivered"
            elif e.kind == "Owed":
                kept += e.args["amount"]
                order["paid"] += e.args["amount"]
            elif e.kind == "Closed":
                order |= {"state": STATES[e.args["state"]], "back": e.args["toBuyer"], "net": e.args["toSeller"],
                          "block": e.block, "tx": e.tx}
            else:
                order |= {"gross": e.args["gross"], "fee": e.args["fee"], "fee_events": order["fee_events"] + 1}
                transfer = next((t for t in by_tx.get((e.block_hash, e.tx), ()) if t.key not in used
                                 and t.index > e.index and (t.args["from"], t.args["value"]) == (e.contract, e.args["fee"])),
                                None)
                if transfer and e.args["fee"]:
                    used.add(transfer.key)
                    order["paid"] += e.args["fee"]
        ways = {a: way for a, _, way in self._contracts()}
        rows, wrong, count = [], [], {}
        locked = estimate = if_rejected = direct_volume = 0
        for (contract, order_id), order in orders.items():
            amount, way = order["amount"], ways[contract]
            charged, by_use = way in CHARGED, way not in FIXED
            count[order["state"]] = count.get(order["state"], 0) + 1
            rate = bps if charged else 0
            row = {"order": order_id, "way": way, "state": order["state"],
                   "amount": str(amount), "block": order["block"], "tx": order["tx"], "locked": None, "estimate": None,
                   "booked": None}
            if order["state"] in ("Funded", "Delivered"):
                good = order["fee_events"] == order["paid"] == 0
                row |= {"locked": str(amount), "estimate": str(fee_on(amount, rate))}
                if charged:
                    locked += amount
                    estimate += fee_on(amount, rate)
                    if_rejected += fee_on(amount // 2, rate)
            else:
                # Paid by use: whatever does not go back, which the contract works out from both counts.
                gross = 0 if order["state"] == "Refunded" else amount - order["back"] if by_use else {
                    "Settled": amount, "Rejected": amount // 2}[order["state"]]
                fee = fee_on(gross, rate)
                good = (order["paid"] == order["fee"] == fee and order["net"] == gross - fee
                        and order["back"] + gross == amount
                        and (order["fee_events"], order["gross"]) == ((1, gross) if charged and gross else (0, 0)))
                row |= {"booked": str(order["paid"]), "seller_net": str(order["net"]), "back_to_buyer": str(order["back"])}
            if not charged:
                direct_volume += amount
            if not good:
                wrong.append(order_id)
            rows.append(row | {"agrees": good})
        booked = sum(order["paid"] for order in orders.values())
        others = [e for e in income if e.key not in used]
        spent = [e for e in moved if e.args["from"] == box]
        inflow, outflow = sum(e.args["value"] for e in others), sum(e.args["value"] for e in spent)
        balanced = booked - kept + inflow - outflow == held
        rows.sort(key=lambda r: (-r["block"], r["order"]))
        return {
            "maintenance_address": box, "fee_percent": "1",
            "booked": str(booked), "estimate_if_settled": str(estimate), "estimate_if_rejected": str(if_rejected),
            "locked": str(locked), "orders": count, "rows": rows[:limit], "rows_total": len(rows),
            "direct": {"orders": sum(ways[c] not in CHARGED for c, _ in orders), "volume": str(direct_volume), "fee": "0"},
            "other_income": {"total": str(inflow), "entries": [_moved(e) for e in others[::-1][:limit]]},
            "spending": {"total": str(outflow), "entries": [
                {**_moved(e), "purpose": None, "purpose_status": "unverified"} for e in spent[::-1][:limit]]},
            "kept_after_failed_payments": str(kept), "balance": str(held), "balance_agrees": balanced,
            "orders_that_do_not_add_up": wrong,
            "books_agree": balanced and not wrong and sum(contracts.values()) >= locked + kept,
        }


def _moved(e: Event) -> dict:
    return {"amount": str(e.args["value"]), "from": e.args["from"], "to": e.args["to"], "block": e.block, "tx": e.tx}
