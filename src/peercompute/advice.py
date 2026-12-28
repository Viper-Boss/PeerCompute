"""Where an order stands and what its buyer can do next.

The only place that decides this, for `buyer status` and for every message about a troubled order. It follows
the contract: all deadlines are inclusive, and compared with block time, never with this computer's clock.
"""

from dataclasses import dataclass, field
from datetime import datetime

from .chain import Order
from .protocol import fee_on

TIMING = "a transaction counts at the time of the block it gets into, so one sent close to a deadline may come too late"


@dataclass
class Advice:
    meaning: str
    now: list[tuple[str, str]] = field(default_factory=list)  # command, effect
    later: list[tuple[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def passed(deadline: int, chain_time: int) -> bool:
    """At the deadline itself the contract still accepts what is due by then."""
    return chain_time > deadline


def shares(order: Order) -> tuple[int, int]:
    """Buyer's and seller's part after a rejection; an odd unit goes to the buyer."""
    return order.amount - order.amount // 2, order.amount // 2


def received(order: Order, gross: int) -> str:
    """Who gets the seller's part. Only orders of the market lose something of it to the maintenance fee."""
    if not order.fee_bps:
        return f"{gross} to the seller"
    fee = fee_on(gross, order.fee_bps)
    return f"{gross - fee} to the seller and {fee} as maintenance fee"


def deadlines(order: Order) -> dict[str, int]:
    found = {}
    if order.deliver_by:
        found["delivery"] = order.deliver_by
    if order.review_by:
        found["review"] = order.review_by
    return found


def advise(order: Order, chain_time: int, recorded: bool = True, yours: bool | None = True) -> Advice:
    """`recorded`: there is a usable record, without which no result can be asked for.
    `yours`: whether the key at hand is the buyer's; None if there is no key."""
    if yours is False:
        return Advice("this order belongs to another buyer", notes=["the key in this folder cannot act on it"])
    advice = _advise(order, chain_time, recorded)
    if yours is None:
        advice.now, advice.later = [], []
        advice.notes.append("no test key in this folder, so nothing can be done from here")
    if order.state in ("Funded", "Delivered"):
        advice.notes.append(TIMING)
    return advice


def _advise(order: Order, chain_time: int, recorded: bool) -> Advice:
    fetch = [("buyer fetch", "ask the seller for the result; never pays or runs it again")] if recorded else []
    if order.state == "Funded":
        if passed(order.deliver_by, chain_time):
            return Advice("paid, and the seller missed the delivery deadline",
                          now=[("buyer refund", f"all {order.amount} back to you")],
                          notes=["the seller may refund it first; then nothing is left to do"])
        return Advice("paid and locked; the seller has not delivered yet", now=fetch,
                      later=[("buyer refund", f"all {order.amount} back to you, after the delivery deadline")],
                      notes=["the seller may refund it at any time"])
    if order.state == "Delivered":
        confirm = ("buyer confirm", f"all {received(order, order.amount)}" if not order.fee_bps
                   else f"all {order.amount} spent: {received(order, order.amount)}")
        if passed(order.review_by, chain_time):
            return Advice("delivered, and the review deadline has passed: it can no longer be rejected",
                          now=[*fetch, confirm],
                          notes=[f"without a confirmation the seller can collect the {order.amount} at any time"])
        to_buyer, to_seller = shares(order)
        return Advice("delivered; waiting for you to confirm or reject",
                      now=[*fetch, confirm, ("buyer reject", f"{to_buyer} to you, {received(order, to_seller)}")],
                      notes=[f"if you do nothing, the seller can collect the {order.amount} after the review deadline"])
    if order.state == "Settled":
        return Advice(f"finished: the seller received {order.amount}" if not order.fee_bps
                      else f"finished: {received(order, order.amount)}", now=fetch,
                      notes=["the seller erases results some time after the order is finished"] if recorded else [])
    if order.state == "Rejected":
        to_buyer, to_seller = shares(order)
        return Advice(f"finished: rejected, {to_buyer} went back to you and {received(order, to_seller)}")
    if order.state == "Refunded":
        return Advice(f"finished: all {order.amount} went back to you")
    return Advice("the test chain does not know this order")


def moment(unix: int) -> str:
    return datetime.fromtimestamp(unix).astimezone().isoformat(sep=" ")


def deadline_view(deadline: int, chain_time: int) -> dict:
    return {"unix": deadline, "local": moment(deadline), "passed": passed(deadline, chain_time),
            "seconds_left": max(0, deadline - chain_time)}


def as_text(order_id: str, order: Order, chain_time: int, advice: Advice) -> str:
    lines = [f"order {order_id} is {order.state}: {advice.meaning}"]
    for name, deadline in deadlines(order).items():
        left = "passed" if passed(deadline, chain_time) else f"{deadline - chain_time} s left"
        if (name, order.state) in (("delivery", "Funded"), ("review", "Delivered")):
            lines.append(f"{name} deadline: {moment(deadline)} ({left})")
    lines += [f"  {command} {order_id}   {effect}" for command, effect in advice.now + advice.later]
    lines += [f"  {note}" for note in advice.notes]
    return "\n".join(lines)
