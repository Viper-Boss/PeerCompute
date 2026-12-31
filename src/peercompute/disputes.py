"""Appeals against rejected orders: an exercise, apart from settlement.

On the chain stands only which order, what kind of entry, by whom, and a salted digest. The texts stay in the private
folders of the two sides, who may show them to a reviewer. Nothing here moves money, changes an order or says whose
fault it was. For orders with a fixed price the market keeps ranking by the original record; what a correction would
change is shown next to it. For orders paid by use and confirmed in steps, a rejection that is over leaves the score
(see comparison.History); every entry stays on record. Orders of the earlier rule for paying by use have no register.
"""

import json
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, ValidationError
from web3.exceptions import ContractLogicError

from .chain import UNREACHABLE, Chain, ChainError, Refused, StagedChain, StagedOrder, load_artifact
from .local import file_lock, read_private, write_private
from .protocol import Address, Bytes32, Message, new_salt, salted_digest, units

EXERCISE = "exercise on the local test chain: no money moves, nobody is found at fault"
POSITIONS = ("taken back", "against the rejection", "for the rejection", "unclear")
Kind = Literal["appeal", "answer", "review", "review-correction", "appeal-withdrawal", "rejection-withdrawal"]
MAX_TEXT, MAX_FILE = 4000, 2_000_000


class DisputeError(ChainError):
    """`code` for programs, as the pages have their own words."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Statement(Message):
    """What one side says, with its salt. Whoever gets this file can check it against the digest on the chain."""

    version: Literal[1] = 1
    order: Bytes32
    escrow: Address
    by: Address
    kind: Kind
    position: Annotated[int, Field(ge=0, le=3, strict=True)] = 0
    text: Annotated[str, Field(min_length=1, max_length=MAX_TEXT)]
    # The answer in question, if the side adds it: the chain has its digest from the delivery.
    output: Annotated[str, Field(max_length=1_000_000)] | None = None
    output_salt: Bytes32 | None = None
    salt: Bytes32

    def digest(self) -> str:
        """Covers the order, the author and the position, so an entry cannot be passed off as one of another case."""
        said = self.model_dump(exclude={"salt"})
        return salted_digest(self.salt, json.dumps(said, sort_keys=True, separators=(",", ":"), ensure_ascii=True))

    @classmethod
    def load(cls, path: Path) -> "Statement":
        try:
            if path.stat().st_size > MAX_FILE:
                raise ValueError
            return cls.model_validate_json(read_private(path))
        except (ValidationError, ValueError):
            raise DisputeError("bad_file", f"{path.name} is not a readable statement") from None


@dataclass(frozen=True)
class Entry:
    kind: Kind
    by: str
    digest: str
    position: int
    block: int
    index: int
    at: int


@dataclass
class Case:
    """All entries about one order up to one block, oldest first."""

    order: str
    now: int
    entries: list[Entry] = field(default_factory=list)
    review_by: int | None = None

    def last(self, kind: str, by: str | None = None) -> Entry | None:
        return next((e for e in reversed(self.entries) if e.kind == kind and by in (None, e.by)), None)

    def positions(self, trusted) -> dict[str, int]:
        """What the reviewers this reader trusts say now. Reviews that were taken back are left out."""
        said = {}
        for e in self.entries:
            if e.kind in ("review", "review-correction") and e.by in trusted:
                said[e.by] = e.position
        return {who: position for who, position in said.items() if position}

    def status(self, trusted=()) -> str:
        if self.last("rejection-withdrawal"):
            return "rejection withdrawn"
        if not self.last("appeal"):
            return "no appeal"
        if self.last("appeal-withdrawal"):
            return "appeal withdrawn"
        clear = {p for p in self.positions(trusted).values() if p != 3}
        if len(clear) > 1:
            return "reviewers disagree"
        if self.positions(trusted):
            return POSITIONS[clear.pop()] if clear else "unclear"
        if self.now > self.review_by:
            return "no review in time"
        return "answered" if self.last("answer") else "appealed"

    def leaves_out(self, trusted=()) -> bool:
        """Whether a second count would leave this rejection out. An appeal alone, silence or a passed deadline never do."""
        return self.status(trusted) in ("rejection withdrawn", "against the rejection")


EVENTS = {"Appealed": ("appeal", "seller"), "Answered": ("answer", "buyer"), "Reviewed": ("review", "reviewer"),
          "ReviewCorrected": ("review-correction", "reviewer"), "AppealWithdrawn": ("appeal-withdrawal", "seller"),
          "RejectionWithdrawn": ("rejection-withdrawal", "buyer")}


class Register:
    """The contract with the index, for all contracts with a fixed price or for those confirmed in steps."""

    def __init__(self, chain: Chain, staged: bool = False):
        address = chain.deployment.staged_disputes if staged else chain.deployment.disputes
        if not address:
            raise DisputeError("no_register", "the deployment file names no register of appeals;"
                               " `dev chain` of this version creates one")
        self.chain = chain
        self.contract = chain.w3.eth.contract(address, abi=load_artifact("PeerComputeDisputes")["abi"])
        if not chain.w3.eth.get_code(address):
            raise DisputeError("no_register", "no register of appeals at the configured address")
        known = self.contract.functions.isEscrow
        if not all(known(c.deployment.escrow).call() for c in (chain.staged_contracts() if staged else chain.contracts())):
            raise DisputeError("no_register", "the register of appeals belongs to other contracts")

    def cases(self, block: int | None = None, order: str | None = None) -> dict[str, Case]:
        """Rebuilt from the entries alone, so the same block always gives the same result."""
        w3 = self.chain.w3
        block = w3.eth.block_number if block is None else block
        found, times = {}, {}
        now = w3.eth.get_block(block)["timestamp"]
        for name, (kind, role) in EVENTS.items():
            for log in self.contract.events[name].get_logs(
                    argument_filters={"orderId": order} if order else None, from_block=0, to_block=block):
                said, number = log["args"], log["blockNumber"]
                if number not in times:
                    times[number] = w3.eth.get_block(number)["timestamp"]
                about = "0x" + bytes(said["orderId"]).hex()
                case = found.setdefault(about, Case(about, now))
                if kind == "appeal":
                    case.review_by = said["reviewBy"]
                case.entries.append(Entry(kind, said[role], "0x" + bytes(said["digest"]).hex(), said.get("position", 0),
                                          number, log["logIndex"], times[number]))
        for case in found.values():
            case.entries.sort(key=lambda e: (e.block, e.index))
        return found

    def case(self, order: str, block: int | None = None) -> Case:
        block = self.chain.height() if block is None else block
        return self.cases(block, order).get(order) or Case(order, self.chain.w3.eth.get_block(block)["timestamp"])

    def send(self, said: Statement) -> str:
        call, digest = self.contract.functions, said.digest()
        return self.chain._send({
            "appeal": lambda: call.appeal(said.escrow, said.order, digest),
            "answer": lambda: call.answer(said.order, digest),
            "review": lambda: call.review(said.order, said.position, digest),
            "review-correction": lambda: call.correctReview(said.order, said.position, digest),
            "appeal-withdrawal": lambda: call.withdrawAppeal(said.order, digest),
            "rejection-withdrawal": lambda: call.withdrawRejection(said.escrow, said.order, digest),
        }[said.kind]())


def register_of(chain: Chain, contract: Chain) -> Register:
    return Register(chain, staged=isinstance(contract, StagedChain))


def all_cases(chain: Chain, block: int) -> dict[str, Case]:
    kinds = ((False, chain.deployment.disputes), (True, chain.deployment.staged_disputes))
    return {order: case for staged, there in kinds if there for order, case in Register(chain, staged).cases(block).items()}


def _contract_of(chain: Chain, order: str):
    """The contract that knows this order, and the order. An order id commits to one contract."""
    for contract in [*chain.contracts(), *chain.staged_contracts()]:
        found = contract.order(order)
        if found.state != "None":
            return contract, found
    if any(c.order(order).state != "None" for c in chain.by_use()):
        raise DisputeError("earlier_rule", "orders of the earlier rule for paying by use have no register")
    raise DisputeError("no_order", "no contract of this deployment knows this order")


def _file(home: Path, order: str, kind: str, number: int) -> Path:
    return home / "disputes" / f"{order}-{kind}{f'-{number}' if number else ''}.json"


_OMITTED = object()


def submit(chain: Chain, home: Path, kind: Kind, order: str, text: str, position: int = 0, *,
           output: tuple[str, str] | None | object = _OMITTED) -> dict:
    """Keep the text here first, then put its digest on the chain.

    Sending again after a crash or a lost answer finds the kept text, uses its salt and makes no second entry."""
    me = chain.account.address
    text = text.strip()
    if not 0 < len(text) <= MAX_TEXT:
        raise DisputeError("bad_text", f"a text of 1 to {MAX_TEXT} characters is needed")
    if (position not in (1, 2, 3)) if kind == "review" else (position not in (0, 1, 2, 3)) if kind == "review-correction" else position:
        raise DisputeError("bad_position", "no such position")
    with file_lock(home / "disputes.lock", wait=60):
        contract, found = _contract_of(chain, order)
        register = register_of(chain, contract)
        case = register.case(order)
        mine = [e for e in case.entries if e.kind == kind and e.by == me]
        number = len(mine) if kind == "review-correction" else 0
        if number and case.positions({me}).get(me, 0) == position:
            number -= 1  # nothing new to say: this is the last correction again
        path = _file(home, order, kind, number)
        kept = Statement.load(path) if path.exists() else None
        output_specified = output is not _OMITTED
        out_text, out_salt = (None, None) if not output_specified or output is None else output
        base_same = bool(
            kept
            and (kept.order, kept.kind, kept.text, kept.position, kept.by, kept.escrow)
            == (order, kind, text, position, me, contract.deployment.escrow)
        )
        output_same = bool(kept and (kept.output, kept.output_salt) == (out_text, out_salt))
        exact_same = base_same and output_same
        entered = mine[number] if number < len(mine) else None
        if entered:
            if base_same and (output_same or not output_specified) and kept.digest() == entered.digest:
                return _done(entered, path, already=True)
            raise DisputeError("already_entered", "there is an entry of yours for this order already; it stays as it is")
        if chain.sending():
            raise DisputeError("in_progress", "a transaction of this account is still under way; look again shortly")
        _check(kind, found, case, me)
        if kind == "review-correction" and case.positions({me}).get(me, 0) == position:
            raise DisputeError("no_change", "your review says this already")
        if kept and not exact_same:
            raise DisputeError(
                "in_progress",
                "an earlier statement for this order is still kept here and not visible on the chain yet;"
                " check again or retry with the same words",
            )
        created = not exact_same
        if created:
            kept = Statement(order=order, escrow=contract.deployment.escrow, by=me, kind=kind, position=position, text=text,
                             output=out_text, output_salt=out_salt, salt=new_salt())
            write_private(path, kept.model_dump_json())
        try:
            register.send(kept)
        except (ChainError, *UNREACHABLE) as error:
            # Unless the contract refused it, only the answer may be lost, and not the entry.
            checked: list[bool] = []
            refused = isinstance(error, Refused) or isinstance(error.__cause__, ContractLogicError)
            if not (entered := _find(register, order, kept, wait=0 if refused else 5, checked=checked)):
                if created and refused and checked:
                    with suppress(FileNotFoundError):
                        path.unlink()
                raise
        entered = entered or _find(register, order, kept, wait=5)
        if entered is None:
            raise DisputeError("in_progress", "the entry is not visible yet; look again shortly")
        return _done(entered, path, already=False)


def _find(register: Register, order: str, said: Statement, wait: float, *, checked: list[bool] | None = None) -> Entry | None:
    stop = time.monotonic() + wait
    while True:
        try:
            entries = register.case(order).entries
        except UNREACHABLE:
            return None
        if checked is not None:
            checked.append(True)
        for e in entries:
            if (e.kind, e.by, e.digest) == (said.kind, said.by, said.digest()):
                return e
        if time.monotonic() > stop:
            return None
        time.sleep(0.2)


def _check(kind: Kind, order, case: Case, me: str) -> None:
    """The contract decides; this only gives better words, and saves writing a file for nothing."""
    party = {"appeal": order.seller, "appeal-withdrawal": order.seller, "answer": order.buyer, "rejection-withdrawal": order.buyer}
    if order.state != "Rejected":
        raise DisputeError("not_rejected", "only a rejected order can be disputed")
    if kind in party and party[kind] != me or kind not in party and me in (order.buyer, order.seller):
        raise DisputeError("not_allowed", "this account may not make this entry")
    if kind != "appeal" and kind != "rejection-withdrawal" and not case.last("appeal"):
        raise DisputeError("no_appeal", "there is no appeal against this rejection")
    if kind == "review-correction" and not case.last("review", me):
        raise DisputeError("no_review", "there is no review of yours to correct")
    if kind in ("appeal", "answer", "review") and (case.last("rejection-withdrawal") or case.last("appeal-withdrawal")):
        raise DisputeError("case_closed", "this case is closed")
    if kind in ("answer", "review") and case.now > case.review_by:
        raise DisputeError("too_late", "the time for this has passed")


def _done(entry: Entry, path: Path, already: bool) -> dict:
    return {"entry": entry.kind, "position": POSITIONS[entry.position] if entry.kind.startswith("review") else None,
            "already": already, "event": {"block": entry.block, "index": entry.index}, "digest": entry.digest,
            "kept_in": path.name, "note": EXERCISE}


def public_view(chain: Chain, order: str, trust=None, block: int | None = None) -> dict:
    """What everybody can know about one order: original events, entries, state. No text and no reason."""
    block = chain.height() if block is None else block
    contract, found = _contract_of(chain, order)
    case, trusted = register_of(chain, contract).case(order, block), trust.reviewers if trust else []
    role = {found.buyer: "buyer", found.seller: "seller"}
    names = {"Funded": "paid", "Delivered": "delivered", "Closed": None}
    original = []
    for name, kind in names.items():
        for log in contract.escrow.events[name].get_logs(argument_filters={"orderId": order}, from_block=0, to_block=block):
            original.append({"event": kind or {3: "settled", 4: "refunded", 5: "rejected"}[log["args"]["state"]],
                             "block": log["blockNumber"], "index": log["logIndex"]})
    unknown = {e.by for e in case.entries if e.kind == "review"} - set(trusted)
    return {
        "order": order, "block": block, "as_of": case.now, "order_state": found.state.lower(), "original_events": original,
        "status": case.status(trusted) if found.state == "Rejected" else "not rejected",
        "entries": [{"entry": e.kind, "by": role.get(e.by, "trusted reviewer" if e.by in trusted else "unknown reviewer"),
                     "position": POSITIONS[e.position] if e.kind.startswith("review") else None,
                     "event": {"block": e.block, "index": e.index}, "at": e.at, "digest": e.digest} for e in case.entries],
        "review_by": case.review_by, "reviews_not_counted": len(unknown),
        "second_count_leaves_it_out": case.leaves_out(trusted),
        "money": "unchanged", "fault": "never decided here", "note": EXERCISE,
        **({"use": _use(contract, found, order, block)} if isinstance(found, StagedOrder) else {}),
    }


def _use(contract, found: StagedOrder, order: str, block: int) -> dict:
    """The three counts of characters as [question, answer]: of the seller, confirmed by the buyer, and of the objection."""
    logs = contract.escrow.events.Disputed.get_logs(argument_filters={"orderId": order}, from_block=0, to_block=block)
    return {"reported": [found.input_units, found.output_units], "confirmed": [found.confirmed_input, found.confirmed_output],
            "counted_by_buyer": [logs[0]["args"]["inputUnits"], logs[0]["args"]["outputUnits"]] if logs else None,
            "score": "a rejection leaves the score once it is over; the history stays"}


def examine(chain: Chain, order: str, files: list[Statement]) -> dict:
    """For somebody who was given texts: are they the ones on the chain, and which answer was delivered?

    It compares, and does not judge. Two answers that differ cannot both be the delivered one."""
    contract, found = _contract_of(chain, order)
    case = register_of(chain, contract).case(order)
    entered = {(e.kind, e.by, e.digest) for e in case.entries}
    findings, outputs, counts = [], set(), None
    for said in dict.fromkeys(files):
        fits = (said.order, said.escrow) == (order, contract.deployment.escrow) and (said.kind, said.by, said.digest()) in entered
        shown = None
        if said.output is not None and said.output_salt is not None:
            digest = salted_digest(said.output_salt, said.output)
            shown = "the delivered one" if digest == found.output_digest else "not the delivered one"
            outputs.add(digest)
            if isinstance(found, StagedOrder) and digest == found.output_digest:
                counts = "as reported" if units(said.output) == found.output_units else "not as reported"
        findings.append({"statement": said.kind, "by": {found.buyer: "buyer", found.seller: "seller"}.get(said.by, "reviewer"),
                         "text": "as entered on the chain" if fits else "not what was entered on the chain", "answer": shown})
    missing = len(entered - {(s.kind, s.by, s.digest()) for s in files})
    return {"order": order, "findings": findings, "entries_without_a_text": missing,
            **({"length_of_the_delivered_answer": counts or "unknown"} if isinstance(found, StagedOrder) else {}),
            "answers": "none shown" if not outputs else "contradictory" if len(outputs) > 1 else "the same",
            "enough": bool(findings) and not missing and all(f["text"].startswith("as") for f in findings) and len(outputs) < 2,
            "fault": "never decided here"}


def rejected(chain: Chain, seller: str, block: int) -> list[str]:
    """Rejected orders of one seller over all contracts, the latest first."""
    found = []
    for contract in [*chain.contracts(), *chain.staged_contracts()]:
        paid = contract.escrow.events.Funded.get_logs(argument_filters={"seller": seller}, from_block=0, to_block=block)
        own = {bytes(log["args"]["orderId"]) for log in paid}
        found += [(log["blockNumber"], "0x" + bytes(log["args"]["orderId"]).hex())
                  for log in contract.escrow.events.Closed.get_logs(from_block=0, to_block=block)
                  if log["args"]["state"] == 5 and bytes(log["args"]["orderId"]) in own]
    return [order for _, order in sorted(found, reverse=True)]


def recount(cases: dict[str, Case], orders, trusted) -> dict:
    """For the rejected `orders` of one seller: their states, and which ones a second count leaves out."""
    states, out = {}, set()
    for order in orders:
        case = cases.get(order)
        status = case.status(trusted) if case else "no appeal"
        states[status] = states.get(status, 0) + 1
        if case and case.leaves_out(trusted):
            out.add(order)
    return {"states": states, "left_out": out}
