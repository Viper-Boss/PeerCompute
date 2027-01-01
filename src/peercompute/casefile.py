"""One order as both sides see it when they disagree: what happened, how long each step may still take, what can be
proven, and the most that either side can lose. Built from the chain at one block, and from what this computer holds.

Three kinds of findings, never mixed up:

- "breach": against the contract or the seller's own signature, and anybody with the chain and the file can check it.
- "fact": just as certain, but nobody broke a rule by it.
- "claim": only one side says so. Whether an answer is any good is always this, and nothing here decides it.

Nothing here moves money. Only the contracts do, by their own rules, and no address has a special right in them: not the
market, not the one that gets the fee, and no reviewer. Texts and answers stay in files on the computers of both sides.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from . import disputes
from .advice import passed, shares
from .chain import UNREACHABLE, Chain, ChainError, MeteredOrder, StagedOrder
from .protocol import (
    Address,
    Bytes32,
    Message,
    Progress,
    ProtocolError,
    Receipt,
    Signature,
    SignedProgress,
    StreamEnd,
    UsageReceipt,
    charge,
    fee_on,
    require_signer,
    salted_digest,
    split_use,
    units,
)

MAX_FILES = 10
LOOK_BACK = 200  # orders that are looked at for the seller's list
MONEY = ("Funded", "Used", "Delivered", "Confirmed", "Disputed", "Closed", "FeePaid", "Owed")
CLOSED = {3: "settled", 4: "refunded", 5: "rejected"}
AFTER_DELIVERY = ("Delivered", "Settled", "Rejected")


class Proof(Message):
    """Something the other side signed. Whoever gets this file can check it without trusting who sent it."""

    version: Literal[1] = 1
    order: Bytes32
    escrow: Address
    # One of these: what the seller signed about its answer, or how much the buyer signed for while reading.
    receipt: Receipt | None = None
    use: UsageReceipt | None = None
    progress: Progress | None = None
    signature: Signature
    output: Annotated[str, Field(max_length=1_000_000)] | None = None
    output_salt: Bytes32 | None = None

    @property
    def said(self) -> Message | None:
        found = [m for m in (self.receipt, self.use, self.progress) if m is not None]
        return found[0] if len(found) == 1 else None


@dataclass
class Held:
    """What this computer keeps about one order."""

    escrow: str
    proofs: list[Proof] = field(default_factory=list)
    signed: int | None = None  # characters that the buyer has signed for, at most
    answer: bool = False


# -- what each side holds -------------------------------------------------------------------------------
def of_purchase(purchase) -> Held:
    """The buyer's record of an order with a fixed price."""
    held, made = Held(purchase.offer.escrow), purchase.delivery
    if made is not None:
        held.proofs.append(Proof(order=purchase.order_id, escrow=held.escrow, receipt=made.receipt, signature=made.signature,
                                 output=made.output, output_salt=made.output_salt))
    held.answer = made is not None
    return held


def of_stream(stream) -> Held:
    """The buyer's record of an order paid by use."""
    held = Held(stream.offer.escrow, signed=getattr(stream, "may_be_signed", None), answer=stream.end is not None)
    if stream.end is not None:
        held.proofs.append(Proof(order=stream.order_id, escrow=held.escrow, use=stream.end.receipt, signature=stream.end.signature,
                                 output=stream.text, output_salt=stream.end.output_salt))
    return held


def of_seller(service, order: str) -> Held | None:
    """What the seller's program keeps about its order, whichever way it was sold."""
    from .protocol import Delivery, Offer

    if (row := service.store.get(order)) is not None:
        escrow = Offer.model_validate_json(row["offer"]).escrow
        held = Held(escrow, answer=row["delivery"] is not None)
        if held.answer:
            made = Delivery.model_validate_json(row["delivery"])
            held.proofs.append(Proof(order=order, escrow=escrow, receipt=made.receipt, signature=made.signature,
                                     output=made.output, output_salt=made.output_salt))
        return held
    for kind in service.by_use:
        if not (rows := kind._rows(f"SELECT * FROM {kind.table} WHERE id=?", order)):
            continue
        row, held = rows[0], Held(kind.escrow)
        if row["ended"]:
            end = StreamEnd.model_validate_json(row["ended"])
            text = row["output"]
            held.answer = text is not None
            held.proofs.append(Proof(order=order, escrow=kind.escrow, use=end.receipt, signature=end.signature,
                                     output=text, output_salt=None if text is None else end.output_salt))
        if "progress" in row.keys():
            held.signed = 0
            if row["progress"]:
                said = SignedProgress.model_validate_json(row["progress"])
                held.signed = said.progress.outputUnits
                held.proofs.append(Proof(order=order, escrow=kind.escrow, progress=said.progress, signature=said.signature))
        return held
    return None


# -- the chain --------------------------------------------------------------------------------------------
def _look(chain: Chain, order: str, block: int):
    """The contract that knows this order, the order and its prices, all as of one block."""
    for contract in [*chain.contracts(), *chain.by_use()]:
        found = contract.order(order, block)
        if found.state != "None":
            prices = None
            if isinstance(found, MeteredOrder):
                raw = tuple(contract.escrow.functions.getOrder(order).call(block_identifier=block))
                prices = SimpleNamespace(inputPrice=raw[8], outputPrice=raw[9], maxInput=raw[10], maxOutput=raw[11])
            return contract, found, prices
    return None


def _register(chain: Chain, contract, found) -> disputes.Register | None:
    if isinstance(found, MeteredOrder) and not isinstance(found, StagedOrder):
        return None
    try:
        return disputes.register_of(chain, contract)
    except disputes.DisputeError:
        return None


def _history(contract, found, order: str, block: int, role) -> list[dict]:
    """The events of the settlement contract about this order, with the one who sent the closing transaction."""
    w3, seen, names = contract.w3, [], {e["name"] for e in contract.escrow.abi if e["type"] == "event"}
    times = {}
    for name in MONEY:
        if name not in names:
            continue
        for log in contract.escrow.events[name].get_logs(argument_filters={"orderId": order}, from_block=0, to_block=block):
            args, number = log["args"], log["blockNumber"]
            if number not in times:
                times[number] = w3.eth.get_block(number)["timestamp"]
            what, by, more = {"Funded": "paid", "Used": "counted", "Delivered": "delivered", "Confirmed": "confirmed",
                              "Disputed": "objected", "FeePaid": "fee", "Owed": "kept"}.get(name), None, {}
            if name == "Funded":
                by, more = "buyer", {"amount": str(args["amount"])}
            elif name == "Delivered":
                by, more = "seller", {"digest": "0x" + bytes(args["outputDigest"]).hex()}
            elif name in ("Used", "Confirmed", "Disputed"):
                by = "seller" if name == "Used" else "buyer"
                more = {"characters": [args["inputUnits"], args["outputUnits"]]}
            elif name == "FeePaid":
                by, more = "contract", {"amount": str(args["fee"])}
            elif name == "Owed":  # the coin refused this payment when the order ended
                by, more = "contract", {"amount": str(args["amount"]), "for": role(args["account"])}
            else:
                what = CLOSED[args["state"]]
                by = role(w3.eth.get_transaction(log["transactionHash"])["from"])
                more = {"to_buyer": str(args["toBuyer"]), "to_seller": str(args["toSeller"])}
            seen.append({"what": what, "by": by, "at": times[number], "block": number, "index": log["logIndex"], "source": "chain", **more})
    return seen


# -- the numbers --------------------------------------------------------------------------------------------
def _stakes(found, prices, signed: int | None) -> dict | None:
    """Who gets what at worst, as the contract computes it. None once it is closed: then the shares are final.

    An order that is not delivered and confirmed in steps can still grow. Then this says how it stands if no more is
    confirmed. Without knowing what was signed, it is the limit of the whole order."""
    if found.state not in ("Funded", "Delivered"):
        return None
    grows = False
    if prices is None:
        whole, least = found.amount, shares(found)[1]
    else:
        if found.state == "Delivered":
            reported = found.input_units, found.output_units
            sure = (found.confirmed_input, found.confirmed_output) if isinstance(found, StagedOrder) else (0, 0)
        elif isinstance(found, StagedOrder) and signed is not None:
            reported = prices.maxInput, min(prices.maxOutput, signed + found.step)
            sure, grows = (prices.maxInput if signed else 0, signed), signed + found.step < prices.maxOutput
        else:
            reported, sure = (prices.maxInput, prices.maxOutput), (0, 0)
        whole, least = charge(prices, *reported), split_use(prices, reported, sure)[1]

    def split(gross: int) -> dict:
        fee = fee_on(gross, found.fee_bps)
        return {"back": str(found.amount - gross), "seller_net": str(gross - fee), "fee": str(fee)}

    ends = {"rejected": split(least), "buyer_silent": split(whole)}
    if found.state == "Funded":
        ends["not_delivered"] = split(0)
    missing = whole if found.state == "Funded" else whole - least
    return {"if": ends, "may_grow": grows,
            # What it can still cost although it is of no use, and what the seller can miss although it did its work.
            "buyer": {"objecting": str(least), "silent": str(whole)},
            "seller": {"rejected": str(whole - least), "buyer_silent": "0", "not_delivered_in_time": str(missing) if found.state == "Funded" else None}}


def _clock(step: str, until: int, now: int, then: str) -> dict:
    return {"step": step, "until": until, "left": max(0, until - now), "over": passed(until, now), "then": then}


def _clocks(found, case, now: int, window: int) -> list[dict]:
    if found.state == "Funded":
        return [_clock("delivery", found.deliver_by, now, "refund")]
    if found.state == "Delivered":
        return [_clock("review", found.review_by, now, "claim")]
    if found.state != "Rejected" or case is None or case.last("rejection-withdrawal") or case.last("appeal-withdrawal"):
        return []
    if case.last("appeal"):
        return [_clock("statements", case.review_by, now, "nothing")]
    return [_clock("appeal", found.review_by + window, now, "nothing")]


def _ways(found, case, now: int, window: int) -> list[dict]:
    """Every way on. `who` needs nobody else for it, and "anyone" can only set off what the contract owes already."""
    def way(who, do, is_open, start=None, until=None):
        return {"who": who, "do": do, "open": bool(is_open), "from": start, "until": until}

    if found.state == "Funded":
        late = passed(found.deliver_by, now)
        return [way("seller", "refund", True), way("anyone", "refund", late, start=found.deliver_by + 1)]
    if found.state == "Delivered":
        late = passed(found.review_by, now)
        return [way("buyer", "confirm", True), way("buyer", "reject", not late, until=found.review_by),
                way("anyone", "claim", late, start=found.review_by + 1)]
    if found.state != "Rejected" or case is None:
        return []
    appealed, over = case.last("appeal"), case.last("appeal-withdrawal") or case.last("rejection-withdrawal")
    in_time = appealed and not passed(case.review_by, now)
    entries = [
        way("seller", "appeal", not appealed and not over and not passed(found.review_by + window, now), until=found.review_by + window),
        way("buyer", "answer", appealed and not over and in_time and not case.last("answer"), until=case.review_by),
        way("seller", "appeal-withdrawal", appealed and not case.last("appeal-withdrawal")),
        way("buyer", "rejection-withdrawal", not case.last("rejection-withdrawal"))]
    return [w for w in entries if not case.last(w["do"])]


# -- what can be proven --------------------------------------------------------------------------------------
def _finding(code: str, kind: str, who: str | None, basis: str, **more) -> dict:
    return {"code": code, "kind": kind, "who": who, "basis": basis, **more}


def _of_the_chain(found, history: list[dict], now: int) -> list[dict]:
    seen, end = [], next((e for e in history if e["what"] in CLOSED.values()), None)
    if found.state == "Funded" and passed(found.deliver_by, now) or end and end["what"] == "refunded" and passed(found.deliver_by, end["at"]):
        seen.append(_finding("late", "breach", "seller", "chain"))
    elif end and end["what"] == "refunded":
        seen.append(_finding("gave_back", "fact", "seller", "chain"))
    if found.state == "Delivered" and passed(found.review_by, now) or end and end["what"] == "settled" and end["by"] != "buyer":
        seen.append(_finding("no_objection", "fact", "buyer", "chain"))
    if found.state in AFTER_DELIVERY and isinstance(found, MeteredOrder):
        sure = found.confirmed_output if isinstance(found, StagedOrder) else 0
        if sure:
            seen.append(_finding("received", "fact", "buyer", "chain", characters=sure))
        if left := found.output_units - sure:
            seen.append(_finding("only_the_sellers_count", "claim", "seller", "chain", characters=left))
    return seen


def _of_the_text(output: str, salt: str, found) -> list[dict] | None:
    """None if this is not the delivered answer."""
    if salted_digest(salt, output) != found.output_digest:
        return None
    seen = []
    if not output.strip():
        seen.append(_finding("empty", "fact", "seller", "text"))
    if isinstance(found, MeteredOrder) and found.output_units > units(output):
        seen.append(_finding("counted_too_much", "breach", "seller", "text", characters=found.output_units - units(output)))
    return seen


def examine_proof(proof: Proof, order: str, escrow: str, found) -> tuple[str | None, list[dict]]:
    """(why it says nothing about this order, or None; what it proves). Nothing is believed because of who shows it."""
    said = proof.said
    if said is None:
        return "unreadable", []
    if proof.escrow != escrow:
        return "other_contract", []
    if proof.order != order or said.orderId != order:
        return "other_order", []
    by_buyer = isinstance(said, Progress)
    try:
        require_signer(said, escrow, proof.signature, found.buyer if by_buyer else found.seller)
    except ProtocolError:
        return "bad_signature", []
    if by_buyer:
        return None, [_finding("received", "fact", "buyer", "signature", characters=said.outputUnits)]
    if proof.output is not None and (proof.output_salt is None or salted_digest(proof.output_salt, proof.output) != said.outputDigest):
        return "other_text", []
    if found.state not in AFTER_DELIVERY:
        return None, [_finding("not_on_the_chain_yet", "fact", "seller", "signature")]
    seen = []
    if said.outputDigest != found.output_digest:
        return None, [_finding("other_answer_signed", "breach", "seller", "signature")]
    seen.append(_finding("as_delivered", "fact", "seller", "signature"))
    if isinstance(said, UsageReceipt) and (said.inputUnits, said.outputUnits) != (found.input_units, found.output_units):
        seen.append(_finding("other_count_signed", "breach", "seller", "signature"))
    if proof.output is not None:
        seen += _of_the_text(proof.output, proof.output_salt, found) or []
    return None, seen


def _once(findings: list[dict]) -> list[dict]:
    """Each only once, however many files say it, and the largest number of characters."""
    kept: dict[tuple, dict] = {}
    for f in findings:
        name = f["code"], f["who"]
        if name not in kept or f.get("characters", 0) > kept[name].get("characters", 0):
            kept[name] = f
    order = {"breach": 0, "fact": 1, "claim": 2}
    return sorted(kept.values(), key=lambda f: order[f["kind"]])


def _question(found, case, findings: list[dict]) -> str:
    """What the disagreement is about, as far as a program can tell. It names no winner."""
    if any(f["kind"] == "breach" for f in findings):
        return "checkable breach"
    if found.state != "Rejected":
        return "none"
    return "corrected" if case and case.last("rejection-withdrawal") else "quality"


# -- the one view for both ------------------------------------------------------------------------------------
def view(chain: Chain, order: str, side: Literal["buyer", "seller"], me: str, held: Held | None = None, home: Path | None = None, trust=None) -> dict:
    """held: what this side keeps. home: where the texts of its own entries are."""
    block = chain.height()
    now = chain.w3.eth.get_block(block)["timestamp"]
    sending = chain.sending()  # an entry of this side may be on its way
    looked = _look(chain, order, block)
    base = {"order": order, "side": side, "block": block, "as_of": now, "simulated": True, "sending": sending,
            "fault": "never decided here"}
    if looked is None:
        if held is None:
            raise disputes.DisputeError("no_order", "no contract of this deployment knows this order")
        return base | {"state": "missing", "kind": None, "amount": None, "timeline": [], "clocks": [], "ways": [], "stakes": None, "final": None,
                       "status": None, "question": "none", "holds": _holds(held),
                       "findings": [_finding("payment_missing", "fact", None, "chain")]}
    contract, found, prices = looked
    if me != (found.buyer if side == "buyer" else found.seller):
        raise disputes.DisputeError("not_allowed", "this account is not this side of the order")

    trusted = trust.reviewers if trust else []

    def role(address: str) -> str:
        return {found.buyer: "buyer", found.seller: "seller"}.get(address, "somebody else")

    history = _history(contract, found, order, block, role)
    register = _register(chain, contract, found) if found.state == "Rejected" else None
    case = register and register.case(order, block)
    window = register.contract.functions.APPEAL_WINDOW().call() if register else 0
    own = _own_texts(home, order) if home else []
    for e in case.entries if case else ():
        text = next((s for s in own if (s.kind, s.by, s.digest()) == (e.kind, e.by, e.digest)), None)
        history.append({
            "what": e.kind, "by": "trusted reviewer" if e.by in trusted else role(e.by) if role(e.by) != "somebody else" else "unknown reviewer",
            "at": e.at, "block": e.block, "index": e.index, "source": "chain", "digest": e.digest,
            "position": disputes.POSITIONS[e.position] if e.kind.startswith("review") else None,
            # Only one's own words, from one's own files, and only if they are the ones that were entered.
            "text": text and text.text, "text_missing": e.by == me and text is None})
    history.sort(key=lambda e: (e["block"], e["index"]))

    findings = _of_the_chain(found, history, now)
    for proof in held.proofs if held else ():
        why, proven = examine_proof(proof, order, contract.deployment.escrow, found)
        findings += [_finding("own_record_" + why, "claim", side, "text")] if why else proven
    if side == "buyer" and found.state in AFTER_DELIVERY and not (held and held.answer):
        findings.append(_finding("nothing_arrived", "claim", "buyer", "text"))
    findings = _once(findings)
    end = next((e for e in history if e["what"] in CLOSED.values()), None)
    final = None
    if end:
        fee = sum(int(e["amount"]) for e in history if e["what"] == "fee")
        final = {"back": end["to_buyer"], "seller_net": end["to_seller"], "fee": str(fee), "by": end["by"],
                 # Not paid out when the order ended. The owner may have collected it since, in one sum with others.
                 "failed_then": {e["for"]: e["amount"] for e in history if e["what"] == "kept"},
                 "adds_up": int(end["to_buyer"]) + int(end["to_seller"]) + fee == found.amount}
    return base | {
        "state": found.state, "kind": "staged" if isinstance(found, StagedOrder) else "metered" if prices else "fixed",
        "amount": str(found.amount), "timeline": history, "clocks": _clocks(found, case, now, window), "ways": _ways(found, case, now, window),
        "stakes": _stakes(found, prices, held and held.signed), "final": final, "register": register is not None if found.state == "Rejected" else None,
        "status": case.status(trusted) if case else None, "findings": findings, "question": _question(found, case, findings), "holds": _holds(held)}


def _holds(held: Held | None) -> dict:
    return {"record": held is not None, "answer": bool(held and held.answer), "files": len(held.proofs) if held else 0}


def _own_texts(home: Path, order: str) -> list[disputes.Statement]:
    found = []
    for path in sorted((home / "disputes").glob(f"{order}-*.json")):
        try:
            found.append(disputes.Statement.load(path))
        except (disputes.DisputeError, OSError):
            continue  # reported as missing next to its entry
    return found


# -- files from one side to the other, or to a reviewer --------------------------------------------------------
def evidence(chain: Chain, order: str, held: Held | None, home: Path, with_answer: bool = False) -> dict:
    """What this side can show, as files. The answer only if asked for, and the question never."""
    files, left_out = [], 0
    for proof in held.proofs if held else ():
        # A file name or a database key can survive a restore with another order's contents.
        if proof.order != order or proof.escrow != held.escrow or proof.said is None or proof.said.orderId != order:
            left_out += 1
            continue
        files.append(proof if with_answer else proof.model_copy(update={"output": None, "output_salt": None}))
    for said in _own_texts(home, order):
        if said.order != order or said.by != chain.account.address or (held and said.escrow != held.escrow):
            left_out += 1
        elif said.output is not None and not with_answer:
            left_out += 1  # its digest covers the answer, so it cannot be shown without
        else:
            files.append(said)
    return {"order": order, "files": [json.loads(f.model_dump_json(exclude_none=True)) for f in files], "left_out": left_out}


def check(chain: Chain, order: str, files: list) -> dict:
    """What files of whoever it may be prove about this order. Each is judged by itself, and none is kept."""
    block = chain.height()
    if (looked := _look(chain, order, block)) is None:
        raise disputes.DisputeError("no_order", "no contract of this deployment knows this order")
    contract, found, _ = looked
    results, findings, seen = [], [], set()
    for raw in files[:MAX_FILES]:
        entry, name = _read(raw), json.dumps(raw, sort_keys=True)
        if entry is None:
            results.append({"file": "unknown", "by": None, "fits": False, "why": "unreadable", "text": None})
            continue
        if name in seen:
            results.append({"file": "unknown", "by": None, "fits": False, "why": "same_again", "text": None})
            continue
        seen.add(name)
        if isinstance(entry, Proof):
            why, proven = examine_proof(entry, order, contract.deployment.escrow, found)
            by, kind = "buyer" if entry.progress else "seller", "confirmation" if entry.progress else "receipt"
        else:
            (why, proven), kind = _examine_statement(chain, entry, order, contract, found), entry.kind
            by = {found.buyer: "buyer", found.seller: "seller"}.get(entry.by, "reviewer")
        # Who said it is only known if it fits.
        results.append({"file": kind, "by": None if why else by, "fits": why is None, "why": why,
                        "text": entry.text if why is None and isinstance(entry, disputes.Statement) else None})
        findings += proven
    return {"order": order, "files": results, "findings": _once(findings), "fault": "never decided here"}


def _read(raw) -> Proof | disputes.Statement | None:
    if not isinstance(raw, dict):
        return None
    try:
        return (disputes.Statement if "kind" in raw else Proof).model_validate(raw)
    except ValidationError:
        return None


def _examine_statement(chain: Chain, said: disputes.Statement, order: str, contract, found) -> tuple[str | None, list[dict]]:
    if said.escrow != contract.deployment.escrow:
        return "other_contract", []
    if said.order != order:
        return "other_order", []
    if (register := _register(chain, contract, found)) is None:
        return "not_entered", []
    entered = {(e.kind, e.by, e.digest) for e in register.case(order).entries}
    if (said.kind, said.by, said.digest()) not in entered:
        return "not_entered", []
    if said.output is None or said.output_salt is None:
        return None, []
    proven = _of_the_text(said.output, said.output_salt, found)
    # Its words were entered, but the answer that it shows is not the delivered one. Whose mistake that is, nobody can tell.
    return None, [_finding("shows_another_answer", "claim", None, "text")] if proven is None else proven


# -- for the seller's list -----------------------------------------------------------------------------------------
def running(chain: Chain, seller: str, missing=(), most: int = 50) -> list[dict]:
    """Orders of this seller that hold money now, the latest first, and those whose payment the chain does not show any more."""
    block, now, found = chain.height(), chain.block_time(), []
    for contract in [*chain.contracts(), *chain.by_use()]:
        for log in contract.escrow.events.Funded.get_logs(argument_filters={"seller": seller}, from_block=0, to_block=block):
            found.append((log["blockNumber"], log["logIndex"], "0x" + bytes(log["args"]["orderId"]).hex(), contract))
    rows = [{"order": order, "state": "missing", "amount": None, "until": None, "left": None} for order in sorted(missing)]
    for _, _, order, contract in sorted(found, key=lambda f: f[:2], reverse=True)[:LOOK_BACK]:
        if len(rows) >= most:
            break
        try:
            made = contract.order(order)
        except (ChainError, *UNREACHABLE):
            continue
        if made.state in ("Funded", "Delivered"):
            until = made.deliver_by if made.state == "Funded" else made.review_by
            rows.append({"order": order, "state": made.state, "amount": str(made.amount), "until": until, "left": max(0, until - now)})
    return rows
