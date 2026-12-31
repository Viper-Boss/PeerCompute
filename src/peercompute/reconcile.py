"""One look at everything: each order in a folder next to what the chain says about it. Reading changes nothing.

Every order is one of these:

- settled: ended on the chain, and nothing here says otherwise;
- open: paid and not ended. `can` names what is possible now, and `until` when that changes;
- unpaid: certainly nothing was paid, and nothing can be paid any more or a payment was never sent;
- unknown: folder and chain do not fit together, or one of them cannot be read. `why` says how.

What is unknown is never taken for unpaid. `settle` and `accept` are words of the owner; see recovery.py for what a
program does without them.
"""

import json
import os
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .buyer import BuyerError, UnusableRecord, stored_purchase
from .chain import ENDED, UNREACHABLE, Chain, ChainError
from .local import LockedError, hold_lock, write_private
from .metered import OtherMarket, StagedBuyer, StagedStream, Stream
from .protocol import CHAIN_ID
from .recovery import ACCEPTED, FOLDERS, FRESH, _ids, accepted, on_record, paid, places
from .store import ANSWERS, FINISHED
from .upgrade import DATABASE, _reading, _tables

WHY = {
    "not_here": "the chain knows this paid order, the folder does not: it was put back from an older backup, or files are missing",
    "older": "the chain is further than this record, which is from an older backup",
    "not_on_the_chain": "paid as far as the record says, but this chain does not know it: another chain, or it has gone back",
    "chain_went_back": "finished here, but not on the chain, which has gone back",
    "contradiction": "folder and chain name different ends of this order",
    "differs": "buyer, seller or amount on the chain are not those of the signed quote",
    "maybe_paid": "a payment may be under way; this is certain once the quote has expired",
    "other_contract": "made with a contract that the deployment file does not name",
    "unreadable": "the record is damaged; it was left unchanged",
    "unreachable": "the test chain cannot be asked",
}


@dataclass
class Found:
    order: str
    kind: str
    here: str | None  # as the folder has it
    chain: str | None  # as the contract has it
    found: str = "open"
    why: str | None = None
    amount: int | None = None
    can: list[str] = field(default_factory=list)
    until: int | None = None

    def view(self) -> dict:
        return {k: str(v) if k == "amount" and v is not None else v for k, v in asdict(self).items()}


def _unknown(entry: Found, why: str) -> Found:
    entry.found, entry.why = "unknown", why
    return entry


# -- buyer ------------------------------------------------------------------------------------------
def _read(home: Path, kind: str, order_id: str):
    """offer, payment sent, payment seen, answer kept, highest signed count or None"""
    if kind == "fixed":
        p = stored_purchase(home, order_id)
        return p and (p.offer, p.payment_sent, p.fund_tx, p.delivery is not None, None)
    path = home / {v: k for k, v in FOLDERS.items()}[kind] / f"{order_id}.json"
    try:
        s = (StagedStream if kind == "staged" else Stream).from_json(path.read_text(encoding="utf-8"))
        if s.order_id != order_id:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OSError):
        raise UnusableRecord(order_id) from None
    return s.offer, s.payment_sent, s.fund_tx, s.end is not None, s.signed if kind == "staged" and not s.forgot else None


def _judge_buyer(entry: Found, order, record, now: int, sending: bool, looked_at: bool) -> Found:
    entry.chain = order.state
    if order.state == "None":
        offer, sent, seen, _, _ = record
        if seen:  # it was in a block once
            return _unknown(entry, "not_on_the_chain")
        if (sent is False or now > offer.quote.expiresAt) and not sending:
            entry.found = "unpaid"
            return entry
        entry.until = offer.quote.expiresAt
        return _unknown(entry, "maybe_paid")
    entry.amount = order.amount
    if order.state == "Funded":
        over = now > order.deliver_by
        entry.can, entry.until = (["refund"] if over else ["fetch"] if record else ["wait"]), None if over else order.deliver_by
    elif order.state == "Delivered":
        entry.until = order.review_by
        entry.can = [*(["fetch"] if record else []), "confirm", *(["reject"] if now <= order.review_by else [])]
    else:
        entry.found = "settled"
    if record is None:
        return entry if looked_at else _unknown(entry, "not_here")
    offer, sent, _, _, signed = record
    amount = offer.quote.amount if entry.kind == "fixed" else offer.cap
    if (order.buyer, order.seller, order.amount) != (offer.quote.buyer, offer.quote.seller, amount):
        return _unknown(entry, "differs")
    # A payment is noted before it is sent, and a confirmation before the seller can have it.
    if sent is False or signed is not None and order.confirmed_output > signed:
        entry.why = "older"
    return entry


def _recorded(home: Path) -> dict[str, set[str]]:
    """What every order is compared with. Without all of it, orders that are there would be called missing, and `--accept` would then be
    the wrong advice. The words of the system name the folder, so they are not passed on."""
    try:
        return on_record(home)
    except OSError:
        raise BuyerError("one of the folders with your orders (orders, streams or staged, in the folder of this buyer) cannot be read."
                         " This does not mean that there are no orders, or that nothing was paid. Nothing was changed, accepted, signed"
                         " or paid now. Put the folder back in order, then run `buyer reconcile` again. --accept is no way around this") from None


def buyer(home: Path, chain: Chain | None, address: str | None) -> dict:
    """chain: None if it cannot be asked."""
    here = {i: kind for kind, ids in _recorded(home).items() for i in ids}
    orders, known, looked_at, now, sending = [], {}, accepted(home), None, False
    if chain is not None:
        known = paid(chain, buyer=address) if address else {}
        now, sending = chain.block_time(), chain.sending()
    for order_id in sorted({*here, *known}):
        kind = here.get(order_id) or known[order_id][0]
        entry, record = Found(order_id, kind, "kept" if order_id in here else None, None), None
        orders.append(entry)
        contract = known[order_id][1] if order_id in known else None
        try:
            if order_id in here:
                record = _read(home, kind, order_id)
                if record is None:  # removed since the folder was listed
                    orders.pop()
                    continue
                entry.here = "answered" if record[3] else "waiting"
                contract = contract or chain and (
                    chain.settling(record[0].escrow) if kind == "fixed" else chain.metered_by(record[0].escrow))
            if chain is None:
                _unknown(entry, "unreachable")
            elif contract is None or contract.deployment.chain_id != CHAIN_ID:
                _unknown(entry, "other_contract")
            else:
                _judge_buyer(entry, contract.order(order_id), record, now, sending, order_id in looked_at)
        except UnusableRecord:
            if contract is not None:
                _judge_buyer(entry, contract.order(order_id), None, now, sending, True)
            _unknown(entry, "unreadable")
        except (ChainError, *UNREACHABLE):
            _unknown(entry, "unreachable")
    return _report("buyer", orders, now, holds=any(e.why == "not_here" for e in orders), keys=_keys(home, here, known))


def _keys(home: Path, here: dict, known: dict) -> dict | None:
    """Requests of other programs: those that never got as far as an order, and those whose order has lost its record."""
    if not (home / "requests.sqlite").exists():
        return None
    with _reading(home / "requests.sqlite") as db:
        rows = [r["order_id"] for r in db.execute("SELECT order_id FROM requests")] if "requests" in _tables(db) else []
    return {"requests": len(rows), "without_an_order": rows.count(None),
            "record_missing": sorted(i for i in rows if i and i not in here), "paid_without_a_record": sorted(
                i for i in rows if i and i not in here and i in known)}


def settle_buyer(chain: Chain, address: str) -> list[str]:
    """Take back what is overdue, also from orders of which nothing is known here. It is the buyer's own money, and nobody
    else can still deliver. Nothing is confirmed or rejected."""
    now, back = chain.block_time(), []
    for order_id, (_, contract) in paid(chain, buyer=address).items():
        order = contract.order(order_id)
        if order.state == "Funded" and now > order.deliver_by:
            contract.close("refund", order_id)
            back.append(order_id)
    return back


@contextmanager
def _nobody_else(home: Path):
    """Every lock of this buyer, or none of them. Only what goes wrong while they are taken is said in other words, since the usual ones
    name the folder. What happens inside keeps its own."""
    kept = " Nothing was accepted, signed or paid now, and no record was changed."
    with ExitStack() as held:
        try:
            for name in ("requests.lock", *(f"{folder}/.lock" for folder in FOLDERS)):
                held.callback(os.close, hold_lock(home / name, strict=True))
        except LockedError:
            raise BuyerError("another program is using the folder of this buyer, such as the hall or another `buyer` command." + kept +
                             " Close it, or wait until it is done, then run `buyer reconcile --accept` again. Do not delete lock files:"
                             " that would not stop the other program") from None
        except OSError:
            raise BuyerError("a lock file in the folder of this buyer cannot be opened or locked, so nobody can say whether another program"
                             " is using the folder." + kept + " Put the folder back in order, then run `buyer reconcile --accept` again"
                             ) from None
        yield


def _count(home: Path, missing: dict[str, tuple[str, Chain]]) -> None:
    """Each of them once, however often this is run. Every line is kept as soon as it is written."""
    db = sqlite3.connect(home / "requests.sqlite", isolation_level=None)
    try:
        known = {r[0] for r in db.execute("SELECT order_id FROM requests")}
        for order_id, (kind, contract) in missing.items():
            if order_id not in known:
                db.execute("INSERT OR IGNORE INTO requests (key, body, kind, order_id, cap, at) VALUES (?,?,?,?,?,?)",
                           (f"lost:{order_id}", "lost", kind, order_id, contract.order(order_id).amount, int(time.time())))
    finally:
        db.close()


def accept_buyer(home: Path, chain: Chain) -> dict:
    """The owner has read the report and says: this folder is what there is, go on with it.

    Paid orders without a record count against the budget of the local address from now on, with what they really cost.
    And no open order that is confirmed in steps believes any more that its record names the last confirmation. All of these are named each
    time, also those that an earlier run got to before it failed. Once an order is delivered, the chain has the count that is final."""
    address, doubted = chain.account.address, []
    _recorded(home)  # before the locks, which are files in these folders
    with _nobody_else(home):  # a program that is running would write its older copy again
        funded, here = paid(chain, buyer=address), _recorded(home)  # read once, before anything is written. The order as in `lost`
        looked_at = accepted(home).union(*here.values()) if funded else set()
        missing = {i: at for i, at in funded.items() if i not in looked_at}
        if (home / "requests.sqlite").exists():
            try:
                _count(home, missing)
            except sqlite3.Error:  # nobody else catches it, so all the calls would be shown, with the folders of the program
                raise BuyerError("the list of requests, which the budget is counted from, reported an error, so accepting is not complete. Some of"
                                 " the paid orders without a record may count against the budget already; running this again does not count them"
                                 " twice. This does not say whether new orders are held back or let through. Nothing was signed or paid now."
                                 " Close other programs that use the folder of this buyer, see that it can be written to and has space left,"
                                 " and leave its files where they are. Then run `buyer reconcile --accept` again") from None
        elif (home / "api-key").exists():  # `market api` writes it after the list, so there was one. Others may never have had any
            raise BuyerError("the list of requests (requests.sqlite) is missing from the folder of this buyer, although `market api` was used"
                             " with it, which always makes one. The budget is counted from it, so going on would leave costs out for good."
                             " Nothing was accepted, signed or paid now, and no record was changed. Keep this folder as it is and delete"
                             " nothing. Look for a copy of that file from the same time as the rest of the folder: an older one leaves out"
                             " what came after it. Put it back, then run `buyer reconcile --accept` again. Do not start the hall or"
                             " `market api` with it before that for a new order: they refuse those while the file is missing. Earlier"
                             " orders can still be looked at and decided there")
        for contract in chain.staged_contracts():
            mine = StagedBuyer(contract, home)
            for order_id in here["staged"]:
                try:
                    stream = mine.record(order_id)
                except (UnusableRecord, OtherMarket):
                    continue
                if stream and contract.order(order_id).state == "Funded":
                    if not stream.forgot:
                        stream.forgot = True
                        mine._save(stream)
                    doubted.append(order_id)
        text = json.dumps(sorted(accepted(home) | set(missing)), indent=2)
        try:
            write_private(home / ACCEPTED, text)
        except OSError:  # its words name the folder. It may come from a system that has written all of it
            raise BuyerError("the last step, writing down which orders are accepted, reported an error, so it is not certain whether that was"
                             " written. Do not count on it that new orders are held back now, nor that they are let through. What the paid"
                             " orders without a record cost may count against the budget already; running this again does not count it twice."
                             " Nothing was signed or paid now. See that the folder of this buyer can be written to and has space left, then"
                             " run `buyer reconcile --accept` again") from None
    return {"accepted": sorted(missing), "confirmations_unknown": sorted(doubted)}


# -- seller -----------------------------------------------------------------------------------------
def _judge_seller(entry: Found, order, row, now: int) -> Found:
    """order: None if no contract of this seller knows it."""
    entry.chain = order.state if order else "None"
    if row is None:
        entry.amount = order.amount
        if order.state in ENDED:
            entry.found, entry.why = "settled", "not_here"
            return entry
        entry.can = ["give back"] if order.state == "Funded" else ["claim"] if now > order.review_by else ["wait"]
        entry.until = order.deliver_by if order.state == "Funded" else order.review_by
        return _unknown(entry, "not_here")
    state = row["state"]
    if order is None:
        if row["paid"] or state not in (*FRESH, "expired"):
            return _unknown(entry, "not_on_the_chain")
        entry.found, entry.until = "unpaid", row["pay_by"] if now <= row["pay_by"] else None
        return entry
    entry.amount = order.amount
    if (order.buyer, order.amount) != (row["buyer"], row["amount"]):
        return _unknown(entry, "differs")
    if order.state in ENDED:
        entry.found = "settled"
        if state == "refunded" and order.state != "Refunded" or state == "closed" and order.state == "Refunded":
            return _unknown(entry, "contradiction")
    elif state in (*FINISHED, "expired"):
        return _unknown(entry, "chain_went_back")
    elif order.state == "Funded":
        entry.until = order.deliver_by
        late = now > order.deliver_by
        entry.can = {"done": ["give back"] if late else ["deliver"], "running": ["wait"], "failed": ["give back"]}.get(
            state, ["give back"] if late or state == "cancelled" else ["run", "give back"])
    else:
        entry.until, entry.can = order.review_by, ["claim"] if now > order.review_by else ["wait"]
    if not row["answered"] and state not in ("running", *FINISHED) and order.state not in ("Funded", "Refunded"):
        entry.why = "older"  # only this seller delivers, and never without an answer that is stored here until the end
    return entry


def _rows(home: Path) -> dict[str, tuple[str, dict]]:
    found = {}
    with _reading(home / DATABASE) as db:
        for table, kind in FOLDERS.items():
            if table not in _tables(db):
                continue
            for r in db.execute(f"SELECT id, state, offer, pay_by, deliver_by IS NOT NULL paid, {ANSWERS[table]} IS NOT NULL answered FROM {table}"):
                quote = json.loads(r["offer"])["quote"]
                amount = quote.get("amount")
                if amount is None:
                    amount = (quote["inputPrice"] * quote["maxInput"] + quote["outputPrice"] * quote["maxOutput"]) // 1000
                found[r["id"]] = kind, {**r, "buyer": quote["buyer"], "amount": amount, "pay_by": r["pay_by"] or quote["expiresAt"]}
    return found


def seller(home: Path, chain: Chain | None, address: str | None) -> dict:
    """Works while the seller's program is running, too: it only reads."""
    known = paid(chain, seller=address) if chain is not None and address else {}
    rows = _rows(home) if (home / DATABASE).exists() else {}
    now, orders = chain and chain.block_time(), []
    for order_id in sorted({*rows, *known}):
        kind, row = rows.get(order_id, (known.get(order_id, ("fixed",))[0], None))
        entry = Found(order_id, kind, row and row["state"], None)
        orders.append(entry)
        try:
            if chain is None:
                _unknown(entry, "unreachable")
            else:
                _judge_seller(entry, known[order_id][1].order(order_id) if order_id in known else None, row, now)
        except (ChainError, *UNREACHABLE):
            _unknown(entry, "unreachable")
    return _report("seller", orders, now, holds=any(e.why == "not_here" and e.chain == "Funded" for e in orders))


# -- both -------------------------------------------------------------------------------------------
def _report(side: str, orders: list[Found], now: int | None, holds: bool, **more) -> dict:
    counts = {name: sum(e.found == name for e in orders) for name in ("settled", "open", "unpaid", "unknown")}
    return {"side": side, "chain_time": now, "counts": counts,
            "older_than_the_chain": any(e.why in ("not_here", "older") for e in orders), "holds_new_orders": holds,
            "locked": str(sum(e.amount for e in orders if e.chain in ("Funded", "Delivered") and e.amount)),
            **{k: v for k, v in more.items() if v is not None},
            "words": {e.why: WHY[e.why] for e in orders if e.why}, "orders": [e.view() for e in orders]}


def books(chain: Chain, *people: str) -> dict:
    """Every coin of these people, the contracts and maintenance, and how often each order was paid and ended."""
    found = {"paid": 0, "ended": 0, "paid_twice": 0, "ended_twice": 0}
    held = 0
    for _, contract in places(chain):
        for name, event in (("paid", contract.escrow.events.Funded), ("ended", contract.escrow.events.Closed)):
            logs = event.get_logs(from_block=0)
            found[name] += len(logs)
            found[f"{name}_twice"] += len(logs) - len(_ids(event))
        held += contract.balance(contract.deployment.escrow)
    addresses = {*people, *([chain.deployment.maintenance] if chain.deployment.maintenance else [])}
    return found | {"held": held, "sum": held + sum(chain.balance(a) for a in addresses)}
