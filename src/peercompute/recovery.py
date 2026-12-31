"""After a crash or an older backup: the chain says what was paid, delivered and closed, the folder only what this program
remembers. Where the folder remembers less, nothing is paid, run or promised on its word.

Nothing here guesses. An order that the chain knows and the folder does not is named and waits for its owner. An answer
that may have been written already is not written again: its buyer gets everything back.

A seller can learn that its folder is older than the chain in four ways: an order is missing, an order is behind, the count
of runs next to the database is ahead of the one in it, or the owner says so. If the whole folder was put back and nothing
since has reached the chain, only the last one is left. See docs/recovery.zh-CN.md.
"""

import json
import logging
import re
import threading
from pathlib import Path

from web3.exceptions import BlockNotFound

from .chain import UNREACHABLE, Chain, ChainError, StagedChain
from .local import read_private, write_private

log = logging.getLogger("peercompute.recovery")
RECORD = re.compile(r"(0x[0-9a-f]{64})\.json")
FOLDERS = {"orders": "fixed", "streams": "metered", "staged": "staged"}  # of a buyer; a seller has tables of these names
ACCEPTED = "accepted-orders.json"  # orders without a record that the buyer has looked at
RESTORED = "orders.restored"  # the owner of a seller's folder says that it was put back
FRESH = ("quoted", "cancelled")  # nothing was run, as far as the records go


def places(chain: Chain) -> list[tuple[str, Chain]]:
    """Every contract that may hold orders of an account, with the kind of its orders."""
    return [("fixed", c) for c in chain.contracts()] + [
        ("staged" if isinstance(c, StagedChain) else "metered", c) for c in chain.by_use()]


def _ids(event, **who) -> set[str]:
    return {"0x" + bytes(e["args"]["orderId"]).hex() for e in event.get_logs(argument_filters=who or None, from_block=0)}


def paid(chain: Chain, **who) -> dict[str, tuple[str, Chain]]:
    """Every order that was ever paid by this buyer=, or to this seller=. One question for each contract."""
    return {i: (kind, contract) for kind, contract in places(chain) for i in _ids(contract.escrow.events.Funded, **who)}


def closed(contract: Chain, order_id: str) -> tuple[int, int]:
    """What the buyer and the seller got at the end; what is missing to the whole went to maintenance."""
    [found] = contract.escrow.events.Closed.get_logs(argument_filters={"orderId": order_id}, from_block=0)
    return found["args"]["toBuyer"], found["args"]["toSeller"]


# -- buyer ------------------------------------------------------------------------------------------
def on_record(home: Path) -> dict[str, set[str]]:
    """By file name only: a damaged record is not a missing one. An OSError if a folder is there and cannot be read, or is none."""
    def names(folder: Path) -> set[str]:
        try:
            return {found[1] for path in folder.iterdir() if (found := RECORD.fullmatch(path.name))}
        except FileNotFoundError:
            return set()

    return {kind: names(home / folder) for folder, kind in FOLDERS.items()}


def accepted(home: Path) -> set[str]:
    try:
        return {i for i in json.loads(read_private(home / ACCEPTED)) if isinstance(i, str)}
    except FileNotFoundError:
        return set()
    except (ValueError, TypeError):  # damaged: ask the owner again
        return set()


def lost(chain: Chain, home: Path, buyer: str) -> dict[str, tuple[str, Chain]]:
    """Orders this buyer has paid of which the folder knows nothing. A record is always written before the payment, so
    the folder is older than the chain, or somebody has removed files. The chain is asked first: whoever is paying right
    now has its record already."""
    if not (found := paid(chain, buyer=buyer)):
        return {}  # without a look at the folder
    known = accepted(home).union(*on_record(home).values())  # once: whatever is paid had its record before the chain was asked
    return {i: at for i, at in found.items() if i not in known}


# -- seller -----------------------------------------------------------------------------------------
class Check:
    """What a seller has to be sure of before it runs or promises anything. Made at the start, before the first request;
    repeated in every sweep as long as something is open, and again if the chain has gone back."""

    def __init__(self, service):
        self.service, self.store, self.done = service, service.store, False
        self.waiting: dict[str, tuple[str, Chain | None]] = {}  # orders that hold back new ones: why, and where they are
        self._claims: dict[str, Chain] = {}  # delivered by an earlier life of this folder, and not collected yet
        self._lock = threading.Lock()
        # Blocks since the last look that the records rest on. A start looks at everything anyway, so they are not stored.
        self._relied_on: dict[int, set[bytes]] = {}
        for _, chain in places(service.chain):
            chain.witness = lambda number, named: self._relied_on.setdefault(number, set()).add(named)
        self.tick()

    # -- what others ask ----------------------------------------------------------------------------
    @property
    def holds(self) -> bool:
        return not self.done or bool(self.waiting)

    def view(self) -> dict:
        return {"checked": self.done, "holds_new_orders": self.holds, "waiting": {i: why for i, (why, _) in self.waiting.items()}}

    # -- looking ------------------------------------------------------------------------------------
    def tick(self) -> None:
        with self._lock:
            try:
                if not self.done or self._went_back():
                    self.done = False
                    self._relied_on.clear()  # everything is compared anew
                    self._look()
                    self.done = True
                else:
                    self._look_again()
                self._remember_block()
            except (ChainError, *UNREACHABLE) as error:
                log.warning("cannot compare the records with the chain, will retry: %s", type(error).__name__)

    def _block(self, number: int) -> int:
        """The first digits of its hash, as a number that fits into the settings."""
        return int(bytes(self.service.chain.w3.eth.get_block(number)["hash"]).hex()[:15], 16)

    def _went_back(self) -> bool:
        """Behind the block of the last look, or behind a later one: a payment noted since, or an end sent since, is gone then."""
        seen = self.store.setting("seen_block")
        try:
            if seen is not None and (self.service.chain.height() < seen or self._block(seen) != self.store.setting("seen_hash")):
                return True
            for number in list(self._relied_on):
                there = bytes(self.service.chain.w3.eth.get_block(number)["hash"])  # first: if it fails, the number is kept
                if self._relied_on.pop(number) != {there}:
                    return True
        except BlockNotFound:  # gone, whatever the height is by now. As an error it would come back in every sweep
            return True
        return False

    def _remember_block(self) -> None:
        now = self.service.chain.height()
        if now != self.store.setting("seen_block"):
            self.store.put("seen_hash", self._block(now))
            self.store.put("seen_block", now)

    def _look(self) -> None:
        chain, store = self.service.chain, self.store
        known = paid(chain, seller=self.service.address)  # before the records: every quote is stored before it is handed out
        ended = {i for _, contract in places(chain) for i in _ids(contract.escrow.events.Closed)}
        rows = {row["id"]: (table, row) for table in ("orders", *(kind.table for kind in self.service.by_use))
                for row in store.states(table)}
        behind, self.waiting = [], {}
        for order_id, (table, row) in rows.items():
            if order_id not in known:
                self._not_on_the_chain(order_id, row, chain)
            elif row["state"] == "done" and row["answered"]:
                if known[order_id][1].order(order_id).state == "Funded":
                    store.reopen(table, order_id, "done", "done")  # so that a delivery the chain has lost is sent again
            elif row["state"] in (*store.FINISHED, "expired"):
                if order_id not in ended:
                    self._take_up_again(table, order_id, row, known[order_id][1].order(order_id).state)
            elif not row["answered"] and row["state"] != "running" and known[order_id][1].order(order_id).state in (
                    "Delivered", "Settled", "Rejected"):
                behind.append(order_id)  # only this seller can deliver, and never without writing it down first
        missing = [i for i in known if i not in rows]
        for order_id in missing:
            contract = known[order_id][1]
            state = contract.order(order_id).state
            if state == "Funded" and not store.setting(f"accepted:{order_id}"):
                self.waiting[order_id] = ("not_here", contract)
            elif state == "Delivered":
                self._claims[order_id] = contract
        new = [i for i in missing if not store.setting(f"noted:{i}")]
        restored = store.home / RESTORED
        if behind or new or store.runs_forgotten() or restored.exists():
            log.warning("these records are older than the chain or than the last run: %s orders are missing, %s are behind."
                        " Orders that were paid until now and not delivered are given back", len(missing), len(behind))
            for order_id, (table, row) in rows.items():
                if row["state"] in FRESH and order_id in known:
                    self._give_back(table, order_id, row["state"], known[order_id][1])
            for order_id in new:
                store.put(f"noted:{order_id}", 1)
            store.catch_up_runs()
            restored.unlink(missing_ok=True)

    def _give_back(self, table: str, order_id: str, state: str, contract: Chain) -> None:
        """It may have been run by the program that this folder does not remember."""
        if contract.order(order_id).state == "Funded":
            by_use = [kind for kind in self.service.by_use if kind.table == table]
            (by_use[0] if by_use else self.service)._give_back(order_id, state)

    def _not_on_the_chain(self, order_id: str, row, chain: Chain) -> None:
        """Paid as far as the records go. While its quote can still be paid, nobody knows what becomes of it."""
        if (row["was_paid"] and row["state"] not in self.store.FINISHED and chain.block_time() <= (row["pay_by"] or 0)
                and not self.store.setting(f"accepted:{order_id}")):
            self.waiting[order_id] = ("not_on_the_chain", None)

    def _take_up_again(self, table: str, order_id: str, row, state: str) -> None:
        """The chain has gone back behind the end of an order. Its end is made again, and nothing is run."""
        kept = row["answered"] and row["state"] == "closed"
        if state in ("Funded", "Delivered"):
            now = "done" if state == "Delivered" or kept else "failed"
            log.warning("the chain has gone back: order=%s is taken up again as %s", order_id, now)
            self.store.reopen(table, order_id, row["state"], now)

    def _look_again(self) -> None:
        for order_id, (why, contract) in list(self.waiting.items()):
            if contract is None:
                gone = self.service.chain.block_time() > (self.store.pay_by(order_id) or 0)
                back = any(c.order(order_id).state != "None" for _, c in places(self.service.chain))
            else:
                gone, back = contract.order(order_id).state != "Funded", False
            if gone or back:
                del self.waiting[order_id]
        for order_id, contract in list(self._claims.items()):
            order = contract.order(order_id)
            if order.state == "Delivered" and self.service.chain.block_time() <= order.review_by:
                continue
            if order.state == "Delivered":
                log.info("claimed order=%s, of which nothing is known here", order_id)
                contract.close("claim", order_id)
            del self._claims[order_id]

    # -- by the owner's word ------------------------------------------------------------------------
    def settle(self) -> list[str]:
        """Give back what was paid for orders of which nothing is known here. Never by itself: with a second folder of the
        same key, another program may be working on them."""
        with self._lock:
            given = []
            for order_id, (why, contract) in list(self.waiting.items()):
                if contract is not None and contract.order(order_id).state == "Funded":
                    contract.close("refund", order_id)
                    given.append(order_id)
                    log.info("refunded order=%s, of which nothing is known here", order_id)
        self.tick()
        return given

    def accept(self) -> list[str]:
        """Take new orders although these are not settled. They stay as they are; their buyers get everything back after
        the deadline."""
        with self._lock:
            found = list(self.waiting)
            for order_id in found:
                self.store.put(f"accepted:{order_id}", 1)
                del self.waiting[order_id]
        return found


def say_restored(home: Path) -> None:
    write_private(home / RESTORED, "")
