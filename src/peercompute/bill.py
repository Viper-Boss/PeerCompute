"""What one order cost its buyer, and the sums of many. Only arithmetic: no chain, no files, nothing is paid.

Whole numbers of the smallest unit everywhere, and text in the rows, because a browser loses digits above 2**53. What is
not known is None. It is never a zero, and never a part of what was paid.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from .protocol import fee_on

FILTERS = {"state": ("all", "settled", "open", "unpaid", "unknown", "gaps"), "way": ("all", "market", "direct"),
           "by": ("all", "fixed", "by_use")}
BY_USE = ("metered", "staged")
GAPS = ("missing", "unreadable", "differs")  # an older copy of a record still says what the bill needs of it
WRONG = "does_not_add_up"
_PARTS = ("locked", "back", "kept", "cost", "seller_net", "fee")


@dataclass(frozen=True)
class Money:
    """Of an open order only `locked` is known; the rest is None until it ends."""

    locked: int
    back: int | None = None
    kept: int | None = None  # due to the buyer, but the payment failed and the contract still has it
    seller: int | None = None
    fee: int | None = None

    @property
    def cost(self) -> int | None:
        return None if self.back is None or self.kept is None else self.locked - self.back - self.kept


def judge(funded: int, closed: tuple[str, int, int] | None, fee_events: list[tuple[int, int]], bps: int, by_use: bool,
          delivered: bool, kept: int) -> tuple[str, Money | None, str | None]:
    """The events of one order against the rules of its contract: (state, money, problem).

    `kept` is what the contract still keeps for the buyer from this order; what was collected later came back."""
    wrong = "unknown", None, WRONG
    if funded <= 0 or kept < 0:
        return wrong
    if closed is None:
        return wrong if fee_events or kept else ("open", Money(funded), None)
    end, to_buyer, to_seller = closed
    if end not in ("Settled", "Rejected", "Refunded") or delivered != (end != "Refunded"):
        return wrong  # only a delivered order can be accepted or rejected, and only one that was not is refunded
    gross = funded - to_buyer  # paid by use, the counts decide how much of it goes back
    if not 0 <= gross <= funded or end == "Refunded" and gross:
        return wrong
    if not by_use and gross != {"Settled": funded, "Rejected": funded // 2, "Refunded": 0}[end]:
        return wrong
    fee = fee_on(gross, bps)
    if to_seller != gross - fee or [tuple(e) for e in fee_events] != ([(gross, fee)] if bps and gross else []) or kept > to_buyer:
        return wrong
    return "settled", Money(funded, to_buyer - kept, kept, to_seller, fee), None


def _amount(row: dict, name: str) -> int:
    text = row[name]
    if not isinstance(text, str) or not (text.isascii() and text.isdigit()):
        raise ValueError(f"{row['order']}: {name} is not a known amount")
    return int(text)


def _once(rows: list[dict]) -> None:
    """An order number commits to its contract. So a row that cannot name the contract is the same order as one that can."""
    seen: dict[str, set] = {}
    for row in rows:
        contract, others = (row["contract"] or "").lower(), seen.setdefault(row["order"].lower(), set())
        if contract in others or others and (not contract or "" in others):
            raise ValueError(f"{row['order']}: listed twice")
        others.add(contract)


def sums(rows: Iterable[dict]) -> dict:
    """Paid is only what is over and adds up. Open and unknown orders are named by themselves and never added to it."""
    rows = list(rows)
    _once(rows)
    settled = dict.fromkeys(("orders", *_PARTS), 0)
    ways = {way: dict.fromkeys(("orders", "cost", "fee"), 0) for way in ("market", "direct")}
    unpaid = opened = locked = 0
    unknown = []
    for row in rows:
        state = row["state"]
        if state == "settled":
            money = {name: _amount(row, name) for name in _PARTS}
            if (row["way"] not in ways or money["cost"] != money["seller_net"] + money["fee"]
                    or money["locked"] != money["back"] + money["kept"] + money["cost"]):
                raise ValueError(f"{row['order']}: counted as settled, but it does not add up")
            for total in (settled, ways[row["way"]]):
                total["orders"] += 1
                for name in total.keys() & money.keys():
                    total[name] += money[name]
        elif state == "open":
            opened += 1
            locked += _amount(row, "locked")
        elif state == "unpaid":
            unpaid += 1
        elif state == "unknown":
            unknown.append(None if row["at_most"] is None else _amount(row, "at_most"))
        else:
            raise ValueError(f"{row['order']}: no such state: {state}")
    known = [most for most in unknown if most is not None]

    def view(total: dict) -> dict:
        return {name: value if name == "orders" else str(value) for name, value in total.items()}

    return {"orders": len(rows), "settled": view(settled), "market": view(ways["market"]), "direct": view(ways["direct"]),
            "open": {"orders": opened, "locked": str(locked)}, "unpaid": {"orders": unpaid},
            "unknown": {"orders": len(unknown), "at_most": str(sum(known)) if known else None, "without_amount": len(unknown) - len(known)},
            "gaps": sum(row["record"] in GAPS for row in rows)}


def fits(row: dict, state: str = "all", way: str = "all", by: str = "all") -> bool:
    """`gaps` goes across the four states: such an order may well be settled."""
    for name, value in (("state", state), ("way", way), ("by", by)):
        if value not in FILTERS[name]:
            raise ValueError(f"no such filter: {name}={value}")
    return ((state == "all" or (row["record"] in GAPS if state == "gaps" else row["state"] == state))
            and way in ("all", row["way"])
            and (by == "all" or (row["kind"] in BY_USE if by == "by_use" else row["kind"] == "fixed")))
