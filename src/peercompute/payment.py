"""What became of the payment of one order, in one object for every page, and never more certain than the chain is.

Two transactions lie between a question and its answer: the allowance, which only permits a contract to take test coins,
and the payment itself. The answer to either can get lost. As long as nobody knows whether a payment went through, the
order it belongs to is asked about, and no other one is made: see `require_certain`.

The notes about allowances are only a hint for which order one was made. How much is left is always read from the chain.
"""

import json
import re
import time
from contextlib import suppress
from pathlib import Path

from .advice import passed
from .chain import UNREACHABLE, Chain, ChainError, StagedChain
from .local import LockedError, file_lock, read_private, write_private

NOTES, KEEP = "allowances", 8  # for each contract, the newest first
FOLDERS = {"staged": True, "streams": True, "orders": False}  # with the records of a buyer; whether they are paid by use
LONGEST_QUOTE = 3600 + 60  # no quote that is valid for longer is ever accepted, see BuyerService.check_offer
OVER = ("Settled", "Rejected", "Refunded")
NO_ANSWER = {None, "chain", "unreachable", "internal", "locked", "in_progress", "unsure", "not_confirmed"}  # nobody said no


# -- for which order an allowance was made ------------------------------------------------------------
def note(home: Path, chain: Chain, order_id: str, amount: int) -> None:
    """Before the allowance is asked for. Without it only the hint is missing, so that it fails stops nothing."""
    found = [{"order": order_id, "amount": str(amount), "at": int(time.time())}, *_notes(home, chain)][:KEEP]
    with suppress(OSError):
        write_private(home / NOTES / f"{chain.deployment.escrow}.json", json.dumps(found))


def _notes(home: Path, chain: Chain) -> list[dict]:
    try:
        found = json.loads(read_private(home / NOTES / f"{chain.deployment.escrow}.json"))
        return [{"order": n["order"], "amount": str(int(n["amount"])), "at": int(n["at"])} for n in found
                if re.fullmatch(r"0x[0-9a-f]{64}", n["order"])]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):  # none, or damaged
        return []


def _named(contract: Chain) -> str:
    kind = "_staged" if isinstance(contract, StagedChain) else "_by_use" if contract in contract.by_use() else "_nodes" if contract.bound else ""
    return ("market" if contract.fee_bps else "direct") + kind


class Look:
    """What several orders of one answer have in common is read once: allowances, and for whom they were made."""

    def __init__(self, home: Path):
        self.home, self._left, self._made = home, {}, {}

    def allowance(self, contract: Chain) -> int | None:
        """What this contract may still take now. None: cannot be read."""
        escrow = contract.deployment.escrow
        if escrow not in self._left:
            try:
                self._left[escrow] = contract.allowance()
            except (ChainError, *UNREACHABLE):
                self._left[escrow] = None
        return self._left[escrow]

    def notes(self, contract: Chain) -> list[dict]:
        escrow = contract.deployment.escrow
        if escrow not in self._made:
            self._made[escrow] = _notes(self.home, contract)
        return self._made[escrow]

    def maker(self, contract: Chain) -> dict | None:
        """The note about the allowance that is there now. An allowance is used up by the order it was made for."""
        left = self.allowance(contract)
        return next((n for n in self.notes(contract) if left is None or n["amount"] == str(left)), None) if left != 0 else None

    def allowances(self, chain: Chain) -> list[dict] | None:
        """Every contract that may still take something. None: cannot be read."""
        found = []
        for contract in chain.settlement_contracts():
            if (left := self.allowance(contract)) is None:
                return None
            if left:
                try:
                    made = self.maker(contract)
                    if made and contract.order(made["order"]).state != "None":
                        made = None  # it was paid, so somebody has allowed this later
                except (ChainError, *UNREACHABLE):
                    made = None
                found.append({"contract": _named(contract), "amount": str(left), "order": made and made["order"], "at": made and made["at"]})
        return found


# -- the state of one payment -------------------------------------------------------------------------
def _said(state: str, order_id: str | None, asked: int | None, allowance: int | None, charged: int | None, **more) -> dict:
    return {"state": state, "about": None, "order": order_id, "asked": None if asked is None else str(asked),
            "allowance": None if allowance is None else str(allowance), "charged": None if charged is None else str(charged),
            "final": False, "code": None, "next": "none", "until": None, **more}


def _until(what: str, at: int, now: int) -> dict:
    return {"what": what, "at": at, "left_s": max(0, at - now)}


def _unclear(home: Path, contract: Chain, order_id: str, payment_sent: bool | None, expires_at: int, now: int,
             known: dict | None = None) -> str | None:
    """Of an order that stands in no block: which of its two transactions may still take effect. known: what one scan over many
    records has asked already."""
    if payment_sent is not False and not passed(expires_at, now):
        return "payment"
    if payment_sent is not False:
        return None
    known, escrow = {} if known is None else known, contract.deployment.escrow
    if escrow not in known:
        known[escrow] = contract.allowance("pending") != contract.allowance() and (_notes(home, contract) or [{"order": None}])[0]
    made = known[escrow]  # the newest one, if an allowance is under way
    return "authorisation" if made and made["order"] in (None, order_id) else None


def cannot_be_asked(order_id: str, asked: int | None = None, code: str | None = None) -> dict:
    """The chain does not answer, or the record is damaged."""
    return _said("unknown", order_id, asked, None, None, code=code, next="look")


def before(look: Look, order_id: str | None, asked: int, *, contract: Chain | None = None, payment_sent: bool | None = False,
           expires_at: int = 0, now: int | None = None, record: bool = False, working: bool = False, code: str | None = None) -> dict:
    """An order of which the chain knows nothing. contract: None, as long as no seller was chosen.

    record: whether there is one. Without it nothing was paid for certain. working: this program is about to pay it."""
    if contract is None:
        return _said("not_authorised" if working or code in NO_ANSWER else "refused", order_id, asked, 0, 0, final=not working, code=code,
                     next="wait" if working else "order_again")
    about = _unclear(look.home, contract, order_id, payment_sent, expires_at, now) if record else None
    left = look.allowance(contract)  # after that: what was under way there may be in a block by now
    if about:
        paid = 0 if about == "authorisation" else None  # an allowance takes nothing by itself
        return _said("unknown", order_id, asked, left or None, paid, about=about, code=code, next="wait" if working else "look",
                     until=None if passed(expires_at, now) else _until("quote", expires_at, now))
    over = now is not None and passed(expires_at, now)
    if record and payment_sent is not False:
        code = "expired"  # whatever was heard of it before: the contract takes no payment for this quote any more
    made = look.maker(contract)
    mine = made["order"] == order_id if made else record and not look.notes(contract) and left == asked  # a home of an earlier version
    state = "authorised_unpaid" if mine else "not_authorised" if working or code in NO_ANSWER else "refused"
    # With a record and a valid quote, another program could still go on with this very order.
    final = not working and (not record or over or code is not None)
    return _said(state, order_id, asked, left, 0, final=final, code=code, next="wait" if working else "order_again",
                 until=None if final or now is None or over else _until("quote", expires_at, now))


def after(look: Look, contract: Chain, order_id: str, order, now: int, *, charged: int, read: bool, working: bool = False,
          under_way: bool = False, code: str | None = None) -> dict:
    """An order that is on the chain. charged: what it has cost, if it is over. read: whether its whole answer is here."""
    over, late = order.state in OVER, order.state == "Funded" and passed(order.deliver_by, now)
    kept = _kept(contract, order_id, order.buyer) if over else 0
    return _said(
        "confirmed", order_id, order.amount, look.allowance(contract), charged + kept if over else order.amount,
        final=over and not kept, code=code,
        next="none" if over else "wait" if working or under_way else "refund" if late else "decide" if read and order.state == "Delivered" else "read",
        until=None if over or late or order.state == "Delivered" and passed(order.review_by, now)
        else _until("review", order.review_by, now) if order.state == "Delivered" else _until("delivery", order.deliver_by, now))


def _kept(contract: Chain, order_id: str, buyer: str) -> int:
    """What the contract could not give back, because the coin was paused or the buyer blocked, and still keeps."""
    if not contract.owed(buyer):
        return 0
    there = contract.escrow.events
    last = max((e["blockNumber"] for e in there.Withdrawn.get_logs(argument_filters={"account": buyer}, from_block=0)), default=-1)
    return sum(e["args"]["amount"] for e in there.Owed.get_logs(argument_filters={"orderId": order_id, "account": buyer}, from_block=0)
               if e["blockNumber"] > last)


# -- as long as one is unknown --------------------------------------------------------------------------
def unclear(chain: Chain, home: Path, folders=tuple(FOLDERS)) -> tuple[str, str, int, str] | None:
    """The first order of which nobody knows whether it was paid: why, its number, how long that can last, and its folder."""
    now, contracts, known = None, {}, {}
    for folder in folders:
        for path in sorted((home / folder).glob("0x*.json")):
            if not re.fullmatch(r"0x[0-9a-f]{64}", path.stem):
                continue
            if now is None:
                now, contracts = chain.block_time(), {c.deployment.escrow: c for c in chain.settlement_contracts()}
            try:
                said = json.loads(read_private(path))
                sent, until, escrow = said["payment_sent"], int(said["offer"]["quote"]["expiresAt"]), said["offer"]["escrow"]
            except FileNotFoundError:  # removed at this moment, because nothing was paid
                continue
            except (OSError, ValueError, KeyError, TypeError, RecursionError):  # damaged: only its name is known
                left = int(path.stat().st_mtime) + LONGEST_QUOTE - now
                if left >= 0 and all(c.order(path.stem).state == "None" for c in contracts.values()):
                    return "unreadable", path.stem, left, folder
                continue
            contract = contracts.get(escrow)
            if contract is None or sent is not False and passed(until, now):  # another chain, or certain
                continue
            if _unclear(home, contract, path.stem, sent, until, now, known) and contract.order(path.stem).state == "None":
                return "maybe_paid", path.stem, max(0, until - now) + 1, folder
    return None


def still_open(chain: Chain, home: Path, question: str) -> tuple[str, int] | None:
    """An order with this question, whichever way it is paid, that is locked and not delivered; and when it can be refunded."""
    said, contracts = " ".join(question.split()), {c.deployment.escrow: c for c in chain.settlement_contracts()}
    for folder in FOLDERS:
        for path in sorted((home / folder).glob("0x*.json")):
            try:
                kept = json.loads(read_private(path))
                same, contract = " ".join(kept["sent"]["prompt"].split()) == said, contracts.get(kept["offer"]["escrow"])
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):  # its question is not known
                continue
            if same and contract and (order := contract.order(path.stem)).state == "Funded":
                return path.stem, max(0, order.deliver_by + 1 - chain.block_time())
    return None


def require_certain(chain: Chain, home: Path, refuse, holding: str | None = None, wait: float = 0.3, folders=tuple(FOLDERS)) -> None:
    """No new order while the payment of another one is unknown. Raises refuse(code, order, seconds).

    A payment that is just being made looks the same, but then somebody holds the lock of its folder. With a short `wait` that
    one is left to go on; who is about to pay waits for it. holding: the folder whose lock the caller has. An order that waits here
    has sent nothing itself, so nobody ever waits for it in turn."""
    while found := unclear(chain, home, folders):
        code, order_id, left, folder = found
        if folder != holding:
            try:
                with file_lock(home / folder / ".lock", wait=wait):
                    if unclear(chain, home, (folder,)) is None:
                        continue  # it became clear meanwhile
            except LockedError:
                if wait < 1:
                    return
                raise refuse("in_progress", order_id, None) from None
        raise refuse(code, order_id, left)
