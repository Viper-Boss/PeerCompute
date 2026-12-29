"""What one seller has earned and what is still to come, read from the events of the test chain.

Two things are never added up: what was paid out, and what open orders would bring if the buyers accept them.
A buyer may still reject, so nothing here promises an amount.
"""

from .chain import Chain
from .fees import Event, FeeIndex
from .protocol import fee_on

DAY = 86400
SETTLED, REFUNDED, REJECTED = 3, 4, 5


class Income(FeeIndex):
    """The same careful reading as for the fees: up to one block, and back again if blocks were replaced."""

    def __init__(self, chain: Chain, seller: str):
        super().__init__(chain)
        self.seller, self._last, self._found = seller, None, None

    def _read(self, first: int, last: int) -> list[Event]:
        found, span = [], {"from_block": first, "to_block": last}
        self._found = self._found or [*self.chain.contracts(), *self.chain.by_use()]
        for chain in self._found:
            events, address = chain.escrow.events, chain.deployment.escrow
            logs = events.Funded.get_logs(argument_filters={"seller": self.seller}, **span)
            own = {bytes(log["args"]["orderId"]) for log in logs}
            own |= {e.args["orderId"] for e in self._events.values() if e.contract == address and e.kind == "Funded"}
            if not own:
                continue
            names = ("Delivered", "Closed", *(("Used",) if hasattr(chain, "deliver_use") else ()), *(("FeePaid",) if chain.fee_bps else ()))
            logs += [log for name in names for log in events[name].get_logs(**span) if bytes(log["args"]["orderId"]) in own]
            found += [Event(log["blockNumber"], log["logIndex"], "0x" + bytes(log["blockHash"]).hex(), "", address, log["event"],
                            dict(log["args"]) | {"orderId": bytes(log["args"]["orderId"])}) for log in logs]
        return found

    def view(self) -> dict:
        with self._lock:
            return self._steady(self._look)

    def _look(self, head: int) -> dict:
        """The same block gives the same answer, so a page that asks again and again costs one question."""
        mark = self._marks[-1]
        if self._last is None or self._last[0] != mark:
            self._last = mark, self._sum(head)
        return self._last[1]

    def _time(self, block: int) -> int:
        return self.chain.w3.eth.get_block(block)["timestamp"]

    def _since(self, head: int, moment: int) -> int:
        """The first block that is not older than this."""
        low, high = 0, head + 1
        while low < high:
            middle = (low + high) // 2
            low, high = (middle + 1, high) if self._time(middle) < moment else (low, middle)
        return low

    def _sum(self, head: int) -> dict:
        now, orders, bps = self._time(head), {}, {c.deployment.escrow: c.fee_bps for c in self._found}
        for e in self._in_order():
            orders.setdefault((e.contract, e.args["orderId"]), {})[e.kind] = e
        closed = [o for o in orders.values() if "Closed" in o]
        paid = [o for o in closed if o["Closed"].args["state"] != REFUNDED]
        recent = self._since(head, now - DAY) if paid else 0
        waiting = [(key, o) for key, o in orders.items() if "Closed" not in o and "Delivered" in o]
        working = [(key, o) for key, o in orders.items() if "Closed" not in o and "Delivered" not in o]

        def net(key, order) -> int:
            gross = order["Used"].args["charge"] if "Used" in order else order["Funded"].args["amount"]
            return gross - fee_on(gross, bps[key[0]])

        def many(state: int) -> int:
            return sum(o["Closed"].args["state"] == state for o in closed)

        return {
            "block": head, "as_of": now,
            "earned": {"orders": many(SETTLED), "rejected": many(REJECTED), "refunded": many(REFUNDED),
                       "net": str(sum(o["Closed"].args["toSeller"] for o in paid)),
                       "fee": str(sum(o["FeePaid"].args["fee"] for o in paid if "FeePaid" in o)),
                       "last_day": str(sum(o["Closed"].args["toSeller"] for o in paid if o["Closed"].block >= recent))},
            "waiting": {"orders": len(waiting), "net": str(sum(net(*w) for w in waiting)),
                        "claim_from": min((o["Delivered"].args["reviewBy"] for _, o in waiting), default=None)},
            "working": {"orders": len(working), "at_most": str(sum(net(*w) for w in working))},
        }
