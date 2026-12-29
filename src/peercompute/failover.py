"""May this question go to another seller? Only after the first order has ended for certain.

An order that may have been paid, that is locked, or whose answer may be on its way is asked about, never replaced.
Nothing here switches by itself: a replacement is a new purchase, with a new quote that the buyer agrees to.

`guard` is the rule for every purchase through the market. `BuyerService.fund` calls it while it holds the lock of
the order folder, so two pages, two programs or two clicks cannot both pass it.
"""

import copy
import re
from dataclasses import dataclass
from pathlib import Path

from .advice import passed
from .buyer import BuyerError, Purchase, UnusableRecord, recorded_orders, stored_purchase
from .chain import UNREACHABLE, Chain, ChainError
from .local import LockedError, file_lock

LONGEST_QUOTE = 3600 + 60  # no quote that is valid for longer is ever accepted, see BuyerService.check_offer
ENDED = {"never_paid", "refunded", "rejected", "settled"}
UNCLEAR = {"unreachable", "maybe_paid", "unreadable", "in_progress"}
NOT_USED = {"never_paid", "refunded", "rejected"}  # after these a replacement may itself be replaced
WORDS = {
    "unreachable": "the test chain cannot be asked about order {}",
    "maybe_paid": "the payment of order {} may still go through",
    "unreadable": "the record of order {} is damaged and its quote may still be paid",
    "in_progress": "another program is working on the orders, order {} among them",
    "not_delivered": "order {} is paid and the seller can still deliver",
    "refund_due": "order {} is paid and overdue; get the refund first",
    "undecided": "order {} was delivered; accept or reject it first",
    "same_question": "the same question is still with the seller of order {}",
    "other_market": "the same question is still open in the other market, order {}",
    "already_switched": "order {} was already replaced by another purchase",
    "same_seller": "order {} was with this very seller",
    "no_record": "there is no record of order {} here",
}


class Blocked(BuyerError):
    """Nothing was paid and the question went nowhere. `order` is the one to ask about instead."""

    def __init__(self, code: str, order: str, wait: int | None = None):
        super().__init__(WORDS[code].format(order) + "; nothing was paid and your question was not sent."
                         f" See `buyer status {order}`")
        self.code, self.order, self.wait = code, order, wait


@dataclass(frozen=True)
class Standing:
    order: str
    code: str
    state: str
    seller: str | None = None
    amount: int | None = None
    wait: int | None = None  # seconds until a quote ends or a refund can be asked for

    @property
    def ended(self) -> bool:
        return self.code in ENDED

    @property
    def back(self) -> int | None:
        """What came back to the buyer. Zero if nothing was ever paid."""
        if self.amount is None or not self.ended:
            return None
        return {"refunded": self.amount, "rejected": self.amount - self.amount // 2}.get(self.code, 0)


def same_question(a: str, b: str) -> bool:
    return " ".join(a.split()) == " ".join(b.split())


def _of(chain: Chain, order_id: str, purchase: Purchase | None, path: Path, now: int) -> Standing | None:
    """None for an order of another test chain or deployment: nothing about it can be found out here."""
    if purchase is None:  # damaged: only its name is known
        for contract in chain.contracts():
            state = contract.order(order_id).state
            if state != "None":
                return _closed_or_open(order_id, contract.order(order_id), now)
        left = int(path.stat().st_mtime) + LONGEST_QUOTE - now
        return Standing(order_id, "never_paid", "None") if left < 0 else Standing(order_id, "unreadable", "None", wait=left)
    contract = chain.settling(purchase.offer.escrow)
    if contract is None:
        return None
    return _at(contract, order_id, purchase, now)


def _at(contract: Chain, order_id: str, purchase: Purchase, now: int) -> Standing:
    quote, order = purchase.offer.quote, contract.order(order_id)
    if order.state != "None":
        return _closed_or_open(order_id, order, now)
    about = (order_id, "None", quote.seller, quote.amount)
    # The contract takes no payment for an expired quote. And if the payment was never sent, none can arrive.
    over = purchase.payment_sent is False or passed(quote.expiresAt, now)
    if over and not contract.sending():  # an authorisation without an answer is unclear, too
        return Standing(about[0], "never_paid", *about[1:])
    return Standing(about[0], "maybe_paid", *about[1:], wait=max(0, quote.expiresAt - now) + 1)


def elsewhere_open(chain: Chain, purchase: Purchase | None, now: int) -> bool:
    """Whether an order of another market on this chain may still cost something or bring an answer. All contracts for a
    fixed price answer this in the same way. Nothing can be said about a contract that is not on this chain."""
    if purchase is None or not chain.w3.eth.get_code(purchase.offer.escrow):
        return False
    other = copy.copy(chain)
    other.escrow = chain.w3.eth.contract(address=purchase.offer.escrow, abi=chain.escrow.abi)
    return not _at(other, purchase.order_id, purchase, now).ended


def _closed_or_open(order_id: str, order, now: int) -> Standing:
    code, wait = {"Settled": "settled", "Rejected": "rejected", "Refunded": "refunded", "Delivered": "undecided"}.get(
        order.state), None
    if order.state == "Funded":
        code = "refund_due" if passed(order.deliver_by, now) else "not_delivered"
        wait = max(0, order.deliver_by + 1 - now)
    return Standing(order_id, code, order.state, order.seller, order.amount, wait)


def record(home: Path, order_id: str) -> Purchase | None:
    try:
        return stored_purchase(home, order_id)
    except UnusableRecord:
        return None


def standing(chain: Chain, home: Path, order_id: str) -> Standing:
    """How one order stands, for a buyer who thinks about another seller. Reads only."""
    path = home / "orders" / f"{order_id}.json"
    if not re.fullmatch(r"0x[0-9a-f]{64}", order_id) or not path.exists():
        raise Blocked("no_record", order_id if len(order_id) == 66 else "?")
    try:
        with file_lock(home / "orders" / ".lock", wait=1):  # somebody may be about to pay it
            found = _of(chain, order_id, record(home, order_id), path, chain.block_time())
    except LockedError:
        return Standing(order_id, "in_progress", "unknown")
    except (ChainError, *UNREACHABLE):
        return Standing(order_id, "unreachable", "unknown")
    if found is None:
        raise Blocked("no_record", order_id)
    return found


def guard(chain: Chain, home: Path, question: str, seller: str, new_order: str, instead_of: str | None = None, *,
          removed: bool = False) -> None:
    """Raises `Blocked` unless this question may go to this seller now. The caller holds the lock of the folder.

    removed: the order to be replaced has no record any more, because it was certain that it had not been paid."""
    found = recorded_orders(home)
    ids = found[0] if found else []
    if instead_of is not None and instead_of not in ids and not removed:
        raise Blocked("no_record", instead_of)
    try:
        now = chain.block_time()
        for order_id in ids:
            if order_id == new_order:
                continue
            purchase = record(home, order_id)
            old = _of(chain, order_id, purchase, home / "orders" / f"{order_id}.json", now)
            if old is None:
                if order_id == instead_of:
                    raise Blocked("no_record", order_id)
                if purchase and same_question(purchase.sent.prompt, question) and elsewhere_open(chain, purchase, now):
                    raise Blocked("other_market", order_id)
                continue
            if not old.ended:
                if old.code in UNCLEAR or order_id == instead_of:
                    raise Blocked(old.code, order_id, old.wait)
                if purchase and same_question(purchase.sent.prompt, question):
                    raise Blocked("same_question", order_id, old.wait)
            if order_id == instead_of and old.seller == seller:
                raise Blocked("same_seller", order_id)
            if instead_of and purchase and purchase.instead_of == instead_of and old.code not in NOT_USED:
                raise Blocked("already_switched", instead_of)
    except (ChainError, *UNREACHABLE):
        raise Blocked("unreachable", instead_of or new_order) from None
