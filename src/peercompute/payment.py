"""What became of the payment of one order, in one object for every page, and never more certain than the chain is.

Two transactions lie between a question and its answer: the allowance, which only permits a contract to take test coins,
and the payment itself. The answer to either can get lost. As long as nobody knows whether a payment went through, the
order it belongs to is asked about, and no other one is made: see `require_certain`.

The notes about allowances are only a hint for which order one was made. How much is left is always read from the chain.
"""

import hashlib
import json
import os
import re
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from . import desk
from .advice import passed
from .chain import UNREACHABLE, Chain, ChainError, Conflict, NodeSaid, Refused, StagedChain, Unsure, WalletBusy
from .local import LockedError, file_lock, hold_lock, read_private, write_private

NOTES, KEEP = "allowances", 8  # for each contract, the newest first
FOLDERS = {"staged": True, "streams": True, "orders": False}  # with the records of a buyer; whether they are paid by use
LONGEST_QUOTE = 3600 + 60  # no quote that is valid for longer is ever accepted, see BuyerService.check_offer
OVER = ("Settled", "Rejected", "Refunded")
NO_ANSWER = {None, "chain", "unreachable", "internal", "locked", "in_progress", "unsure", "not_confirmed"}  # nobody said no


# -- for which order an allowance was made ------------------------------------------------------------
def note(home: Path, chain: Chain, order_id: str, amount: int) -> None:
    """Before the allowance is asked for. Without it only the hint is missing, so that it fails stops nothing."""
    _write_notes(home, chain, [{"order": order_id, "amount": str(amount), "at": int(time.time())}, *(_notes(home, chain) or ())])


def _write_notes(home: Path, chain: Chain, notes: list[dict]) -> None:
    with suppress(OSError):
        write_private(home / NOTES / f"{chain.deployment.escrow}.json", json.dumps(notes[:KEEP]))


def _notes(home: Path, chain: Chain) -> list[dict] | None:
    """None: this folder has none for this contract. It may be one of an earlier version."""
    try:
        found = json.loads(read_private(home / NOTES / f"{chain.deployment.escrow}.json"))
        return [{"order": n["order"], "amount": str(int(n["amount"])), "at": int(n["at"])} for n in found
                if re.fullmatch(r"0x[0-9a-f]{64}", n["order"])]
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):  # none, or damaged
        return None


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

    def notes(self, contract: Chain) -> list[dict] | None:
        escrow = contract.deployment.escrow
        if escrow not in self._made:
            self._made[escrow] = _notes(self.home, contract)
        return self._made[escrow]

    def maker(self, contract: Chain) -> dict | None:
        """The note about the allowance that is there now. An allowance is used up by the order it was made for."""
        left = self.allowance(contract)
        return next((n for n in self.notes(contract) or () if left is None or n["amount"] == str(left)), None) if left != 0 else None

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


def made_here(home: Path, chain: Chain) -> bool:
    """Whether the allowance that is there now may be one of this folder. A folder without notes cannot know."""
    look = Look(home)
    return look.notes(chain) is None or look.maker(chain) is not None


# -- paying, next to other programs with the same wallet -----------------------------------------------
@contextmanager
def turn(chain: Chain, wait: float):
    """Alone with the allowance of this wallet for this contract, from looking at it until the payment that uses it has its receipt or
    is unknown. An approval replaces the one before, so two programs would otherwise take it from each other. Everything that was
    known before has to be looked at again inside. Taken after the locks of a folder and before the one for a number, see chain._send.

    The seller is asked once more meanwhile, and perhaps the owner of the wallet. If that takes long, the other program gives up after
    its own wait and has sent nothing."""
    try:
        held = desk.take("allowance", chain.account.address, chain.deployment.escrow, wait=min(max(0, wait), desk.ALLOWANCE))
    except LockedError:
        raise WalletBusy() from None
    try:
        yield
    finally:
        desk.leave(held)


def allowing(home: Path, chain: Chain, order_id: str, recorded: bool = False) -> bool:
    """Whether an allowance that this folder made for this order is still under way. Another program may be changing it, too.

    recorded: from before this attempt. Then a folder without notes may be one of an earlier version."""
    if chain.allowance("pending") == chain.allowance():
        return False
    made = _notes(home, chain)
    return recorded if made is None else bool(made) and made[0]["order"] == order_id


def allow(home: Path, chain: Chain, order_id: str, amount: int, recorded: bool = False) -> int:
    """At least this much may be taken afterwards; how much it is. Nothing is built on an allowance that is just being changed: one
    that is being taken back, for example, would let the payment fail in the next block."""
    left = chain.allowance()
    if left != chain.allowance("pending"):
        if allowing(home, chain, order_id, recorded):
            raise Unsure("a change of the allowance is under way")
        raise WalletBusy("it is just changing what the contract may take")  # nothing of this order was sent
    if left >= amount:
        return left
    before = _notes(home, chain)
    note(home, chain, order_id, amount)
    try:
        chain.approve(amount)
    except Refused:  # nothing was allowed for this order, and what another program does must not be taken for it
        _write_notes(home, chain, before or [])
        raise
    return amount


def pay(home: Path, chain: Chain, offer, order_id: str, amount: int, left: int) -> str:
    """The payment itself. left: what `allow` found."""
    try:
        done = chain.fund_offer(offer)
    except NodeSaid as error:
        if "InsufficientAllowance" in str(error):  # there was enough a moment ago
            raise WalletBusy("it changed what the contract may take") from error
        raise
    if left > amount:  # so that whoever takes the rest back knows it for its own
        note(home, chain, order_id, left - amount)
    return done


def unsettled(home: Path, contract: Chain, order_id: str, payment_sent: bool | None, expires_at: int, now: int,
             known: dict | None = None) -> str | None:
    """Of an order that stands in no block: which of its two transactions may still take effect. known: what one scan over many
    records has asked already."""
    if payment_sent is not False and not passed(expires_at, now):
        return "payment"
    if payment_sent is not False:
        return None
    known, escrow = {} if known is None else known, contract.deployment.escrow
    if escrow not in known:
        made = _notes(home, contract)
        known[escrow] = (made or [{"order": None}])[0] if made != [] and contract.allowance("pending") != contract.allowance() else None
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
    about = unsettled(look.home, contract, order_id, payment_sent, expires_at, now) if record else None
    left = look.allowance(contract)  # after that: what was under way there may be in a block by now
    if about:
        paid = 0 if about == "authorisation" else None  # an allowance takes nothing by itself
        return _said("unknown", order_id, asked, left or None, paid, about=about, code=code, next="wait" if working else "look",
                     until=None if passed(expires_at, now) else _until("quote", expires_at, now))
    over = now is not None and passed(expires_at, now)
    if record and payment_sent is not False:
        code = "expired"  # whatever was heard of it before: the contract takes no payment for this quote any more
    made = look.maker(contract)
    mine = made["order"] == order_id if made else record and look.notes(contract) is None and left == asked  # a home of an earlier version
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
    if code in {kind.code for kind in Conflict.__subclasses__()}:  # it stands there after all, in a block that replaced the other
        code = None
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
def damaged_for(path: Path) -> int:
    """How long the quote of a record that cannot be read may still be paid, in seconds; below zero: not any more. The file and
    this look at it are both timed by this computer, which the chain need not agree with. A file from the future is as old as its
    entry in the folder."""
    try:
        found = path.stat()
    except OSError:  # gone by now
        return -1
    return min(LONGEST_QUOTE, int(min(found.st_mtime, found.st_ctime) + LONGEST_QUOTE - time.time()))


def records(home: Path, folder: str) -> list[Path] | None:
    """The records of the orders in one folder, by number. None: it cannot be read to its end, so nobody knows which ones there are.
    `glob` would hide that, and a folder that is not there yet is something else."""
    try:
        return sorted(path for path in (home / folder).iterdir() if re.fullmatch(r"0x[0-9a-f]{64}\.json", path.name))
    except FileNotFoundError:
        return []
    except OSError:
        return None


def unclear(chain: Chain, home: Path, folders=tuple(FOLDERS)) -> tuple[str, str | None, int | None, str] | None:
    """The first order of which nobody knows whether it was paid: why, its number, how long that can last, and its folder. Without a
    number if a whole folder cannot be read."""
    now, contracts, known = None, {}, {}
    for folder in folders:
        if (found := records(home, folder)) is None:
            return "records_unread", None, None, folder
        for path in found:
            if now is None:
                now, contracts = chain.block_time(), {c.deployment.escrow: c for c in chain.settlement_contracts()}
            try:
                said = json.loads(read_private(path))
                sent, until, contract = said["payment_sent"], int(said["offer"]["quote"]["expiresAt"]), contracts.get(said["offer"]["escrow"])
            except FileNotFoundError:  # removed at this moment, because nothing was paid
                continue
            except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):  # damaged: only its name is known
                left = damaged_for(path)
                if left >= 0 and all(c.order(path.stem).state == "None" for c in contracts.values()):
                    return "unreadable", path.stem, left, folder
                continue
            if contract is None or sent is not False and passed(until, now):  # another chain, or certain
                continue
            if unsettled(home, contract, path.stem, sent, until, now, known) and contract.order(path.stem).state == "None":
                return "maybe_paid", path.stem, max(0, until - now) + 1, folder
    return None


def still_open(chain: Chain, home: Path, question: str, refuse) -> tuple[str, int] | None:
    """An order with this question, whichever way it is paid, that is locked and not delivered; and when it can be refunded."""
    for contract, order_id, _ in _with(chain, home, question, refuse):
        if (order := contract.order(order_id)).state == "Funded":
            return order_id, max(0, order.deliver_by + 1 - chain.block_time())
    return None


def _with(chain: Chain, home: Path, question: str, refuse):
    """Every record with this question: its contract, its order and until when its quote can be paid. Raises refuse(code, order, seconds)
    if a folder cannot be read: the question may be in it."""
    said, contracts = " ".join(question.split()), {c.deployment.escrow: c for c in chain.settlement_contracts()}
    for folder in FOLDERS:
        if (found := records(home, folder)) is None:
            raise refuse("records_unread", None, None)
        for path in found:
            try:
                kept = json.loads(read_private(path))
                same, contract = " ".join(kept["sent"]["prompt"].split()) == said, contracts.get(kept["offer"]["escrow"])
                until = int(kept["offer"]["quote"]["expiresAt"])
            except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):  # its question is not known
                continue
            if same and contract:
                yield contract, path.stem, until


def answered(chain: Chain, home: Path, question: str, refuse) -> set[str]:
    """The orders with this question that nobody waits for any more. Asked when the button is pressed, for `only_once`."""
    return {order_id for contract, order_id, _ in _with(chain, home, question, refuse) if contract.order(order_id).state not in ("None", "Funded")}


@contextmanager
def only_once(chain: Chain, home: Path, question: str, refuse, new_order: str, before: set[str] | None, wait: float = 60):
    """For orders from the page: no second one for a question that is still with a seller, not even from another program on this
    folder that pays the other way. Held from before the wallet is asked until the payment is made.

    before: those that were `answered` when the button was pressed. One that was paid since then counts, even if its answer is
    there by now: whoever pressed did not know of it. None: this order replaces another one, see failover.py.

    A lock for the question, and not those of the folders with the records, because each kind of payment has a folder of its own.
    It is taken before any of those and never by somebody who holds one, so that nobody waits in a circle. Its file says nothing
    about the question: many share one."""
    name = hashlib.sha256(" ".join(question.split()).encode(errors="replace")).hexdigest()[:2]
    try:
        handle = hold_lock(home / "asking" / f"{name}.lock", wait)
    except LockedError:  # that one may wait for a wallet for minutes
        now = chain.block_time()
        paying = next((i for c, i, until in _with(chain, home, question, refuse) if not passed(until, now) and c.order(i).state in ("None", "Funded")), None)
        raise (refuse("same_question", paying, None) if paying else refuse("in_progress", new_order, None)) from None
    try:
        for contract, order_id, _ in _with(chain, home, question, refuse) if before is not None else ():
            if order_id not in before and contract.order(order_id).state != "None":
                raise refuse("same_question", order_id, None)
        yield
    finally:
        os.close(handle)


def require_certain(chain: Chain, home: Path, refuse, holding: str | None = None, wait: float = 0.3, folders=tuple(FOLDERS)) -> None:
    """No new order while the payment of another one is unknown. Raises refuse(code, order, seconds).

    A payment that is just being made looks the same, but then somebody holds the lock of its folder. With a short `wait` that
    one is left to go on; who is about to pay waits for it. holding: the folder whose lock the caller has. An order that waits here
    has sent nothing itself, so nobody ever waits for it in turn."""
    while found := unclear(chain, home, folders):
        code, order_id, left, folder = found
        if order_id and folder != holding:
            try:
                with file_lock(home / folder / ".lock", wait=wait):
                    if unclear(chain, home, (folder,)) is None:
                        continue  # it became clear meanwhile
            except LockedError:
                if wait < 1:
                    return
                raise refuse("in_progress", order_id, None) from None
        raise refuse(code, order_id, left)
