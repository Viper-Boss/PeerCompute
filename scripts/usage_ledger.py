"""A second judge for orders paid by use: who signed what, which exit was taken in time, where the money of each order went, and
the most that either side can lose by what the other one says. It shares no code with the programs of buyer and seller.

  uv run python scripts/usage_ledger.py DIR [--json] [--copy]

DIR holds a folder for each order with its order.json, and private.json if the texts may be looked at here. The chain is asked for
raw transactions and events only. They are decoded here, and every rule is worked out here from the text of the contracts, see
SOURCES. --copy keeps what the chain said in DIR/chain.json, without any text, for judging again when that chain is gone. A drill that ends its
chain has to run this before: scripts/usage_nodes.py does it with --then "python scripts/usage_ledger.py {out} --copy".

Exits with 0 only if every folder fits the chain, nobody broke a rule except whoever is named in it as the one who lies, all money adds up
and nobody lost more than the rule allows. Local test chain, worthless tokens and invented text only. It says nothing about which model wrote
an answer, nor whether it is any good.
"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from eth_keys import keys
from eth_utils import keccak

STATES = ("None", "Funded", "Delivered", "Settled", "Refunded", "Rejected")
NOWHERE = "0x" + 40 * "0"
DAY = 86400
# What is signed, as the contracts and interop/format.json have it.
QUOTES = {
    "staged": "StagedQuote(address buyer,address seller,address token,bytes32 unit,uint64 inputPrice,uint64 outputPrice,uint64 maxInput,"
              "uint64 maxOutput,uint64 step,uint64 patience,bytes32 node,bytes32 termsHash,uint64 expiresAt,uint64 deliveryWindow,"
              "uint64 reviewWindow,bytes32 nonce)",
    "metered": "MeteredQuote(address buyer,address seller,address token,bytes32 unit,uint64 inputPrice,uint64 outputPrice,uint64 maxInput,"
               "uint64 maxOutput,bytes32 termsHash,uint64 expiresAt,uint64 deliveryWindow,uint64 reviewWindow,bytes32 nonce)"}
PROGRESS = "Progress(bytes32 orderId,uint64 inputUnits,uint64 outputUnits,bytes32 textDigest)"
RECEIPT = ("UsageReceipt(bytes32 orderId,bytes32 requestDigest,bytes32 termsHash,bytes32 outputDigest,uint64 inputUnits,uint64 outputUnits,"
           "uint64 finish,uint64 completedAt)")
DOMAIN = "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
UNIT = "PeerCompute unit 1: Unicode code points of the prompt and of the answer"
EVENTS = {"0x" + keccak(text=text).hex(): text.split("(")[0] for text in (
    "Transfer(address,address,uint256)", "Funded(bytes32,address,address,uint256,uint64)", "Delivered(bytes32,bytes32,uint64)",
    "Used(bytes32,uint64,uint64,uint256)", "Confirmed(bytes32,uint64,uint64)", "Disputed(bytes32,uint64,uint64,uint256)",
    "Closed(bytes32,uint8,uint256,uint256)", "FeePaid(bytes32,address,uint256,uint256)", "Owed(bytes32,address,uint256)",
    "Appealed(bytes32,address,address,bytes32,uint64)", "Answered(bytes32,address,bytes32)", "Reviewed(bytes32,address,uint8,bytes32)",
    "ReviewCorrected(bytes32,address,uint8,bytes32)", "AppealWithdrawn(bytes32,address,bytes32)",
    "RejectionWithdrawn(bytes32,address,address,bytes32)")}
CALLS = {keccak(text=text)[:4].hex(): text.split("(")[0] for text in (
    "confirm(bytes32)", "claim(bytes32)", "reject(bytes32)", "dispute(bytes32,uint64,uint64)", "refund(bytes32)")}
# event of the register: (kind of the entry, who makes it, where its digest is)
ENTRIES = {"Appealed": ("appeal", "seller", 3), "Answered": ("answer", "buyer", 2), "Reviewed": ("review", None, 3),
           "ReviewCorrected": ("review-correction", None, 3), "AppealWithdrawn": ("appeal-withdrawal", "seller", 2),
           "RejectionWithdrawn": ("rejection-withdrawal", "buyer", 3)}
STATEMENT = {"version": 1, "order": None, "escrow": None, "by": None, "kind": None, "position": 0, "text": None, "output": None, "output_salt": None}

# Where each rule used below is written, and what else in the repository shows it. A test looks that the quoted lines still stand there.
SOURCES = {
    "price": ("contracts/src/PeerComputeStaged.sol", "return (uint256(inputPrice) * inputUnits + uint256(outputPrice) * outputUnits) / PRICED_UNITS;",
              "tests/test_streaming.py::test_split_matches_the_contract"),
    "limit": ("contracts/src/PeerComputeStaged.sol", "if (inputUnits > o.maxInput || outputUnits > o.maxOutput) revert OverLimit();",
              "tests/test_streaming.py::test_contract_refuses_a_count_above_the_limit"),
    "one step": ("contracts/src/PeerComputeStaged.sol", "if (outputUnits - confirmed > o.step) revert BeyondStep();",
                 "tests/test_staged.py::test_seller_who_counts_more"),
    "confirmed is owed": ("contracts/src/PeerComputeStaged.sol",
                          "if (inputUnits < o.confirmedInput || outputUnits < o.confirmedOutput) revert BelowConfirmed();",
                          "tests/test_seller_shield.py::test_word_of_the_buyer_alone_takes_nothing_confirmed_back"),
    "half split": ("contracts/src/PeerComputeStaged.sol", "_close(orderId, o, State.Rejected, undisputed + (_charge(o) - undisputed) / 2);",
                   "tests/test_staged.py::test_exposure_is_the_split_of_the_contract"),
    "half split, earlier rule": ("contracts/src/PeerComputeMetered.sol", "_close(orderId, o, State.Rejected, undisputed + (_charge(o) - undisputed) / 2);",
                                 "tests/test_streaming.py::test_seller_who_counts_more_gets_only_half_of_the_difference"),
    "silence pays the count": ("contracts/src/PeerComputeStaged.sol", "if (block.timestamp <= o.reviewBy) revert TooEarly(o.reviewBy);",
                               "tests/test_seller_shield.py::test_buyer_who_is_gone_after_reading"),
    "fee": ("contracts/src/PeerComputeStaged.sol", "return gross * FEE_BPS / 10_000;", "tests/test_cross_end_money.py"),
    "entries move nothing": ("contracts/src/PeerComputeDisputes.sol", "It holds no token, moves none and cannot change an order",
                             "tests/test_metered_disputes.py::test_an_appeal_alone_changes_nothing_and_a_correction_counts_at_once"),
    "table of the seller's losses": ("docs/seller-shield.zh-CN.md", "| 一次都没确认就拒收 | （问题 + 第一段）的一半 | （问题 + 第一段）的一半 |",
                                     "tests/test_seller_shield.py::test_count_of_the_seller_alone_is_worth_one_step"),
    "table of both sides' losses": ("docs/metered-disputes.zh-CN.md", "- 买家在验收期内不操作：最多多付上述价格的全部", "tests/test_metered_losses.py"),
}
SALT = {
    "hides": "Texts stand on the chain and in the files only as keccak(32 random bytes + text). Without those bytes not even a right guess of a"
             " one-word answer can be confirmed. So the salts of question and answer must not stand in order.json; that of an appeal may, next to"
             " the words that it opens.",
    "does not hide": "Addresses, terms, prices, times, the number of characters of question and answer, how far the buyer confirmed, that somebody"
                     " objected or appealed, and how it ended.",
    "whoever has it": "Both sides have both salts, so either of them can prove a text to others. One salt serves for all confirmations of an"
                      " answer: together with them it lets somebody guess the answer step by step, so it is as private as the answer itself."}


class Unreadable(Exception):
    pass


# -- what is signed -------------------------------------------------------------------------------------
def number(text: str) -> int:
    return int(text, 16)


def word(kind: str, value) -> bytes:
    raw = value.to_bytes(32, "big") if kind.startswith("uint") else bytes.fromhex(value[2:])
    if len(raw) != (20 if kind == "address" else 32):
        raise Unreadable(f"not a {kind}")
    return raw.rjust(32, b"\0")


def hash_of(form: str, message: dict, chain_id: int, escrow: str) -> bytes:
    """EIP-712, written out: all values here are single words."""
    fields = [f.split(" ") for f in form[form.index("(") + 1:-1].split(",")]
    if set(message) != {name for _, name in fields}:
        raise Unreadable("other fields than " + form.split("(")[0] + " has")
    domain = keccak(keccak(text=DOMAIN) + keccak(text="PeerCompute") + keccak(text="0.1") + word("uint256", chain_id) + word("address", escrow))
    return keccak(b"\x19\x01" + domain + keccak(keccak(text=form) + b"".join(word(kind, message[name]) for kind, name in fields)))


def signer(signed: bytes, signature: str) -> str | None:
    raw = bytes.fromhex(signature[2:])
    try:
        return keys.Signature(raw[:64] + bytes([raw[64] - 27])).recover_public_key_from_msg_hash(signed).to_address()
    except Exception:  # noqa: BLE001 - whatever is wrong with it: nobody signed this
        return None


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def terms_hash(offer: dict) -> str:
    plain = keccak(canonical(offer["terms"]))
    if not (node := offer.get("binding")):
        return "0x" + plain.hex()
    return "0x" + keccak(keccak(text="BoundTerms(bytes32 terms,bytes32 node,uint64 version)") + plain + word("bytes32", node["node"])
                         + word("uint64", node["version"])).hex()


# -- the chain itself -------------------------------------------------------------------------------------
class Node:
    """A test chain on this computer. Nothing is sent to it, and no other address is ever asked."""

    def __init__(self, url: str):
        if urlsplit(url).scheme != "http" or urlsplit(url).hostname not in ("127.0.0.1", "localhost", "::1"):
            raise Unreadable("the chain is not on this computer")
        self.url, self.open, self.blocks = url, build_opener(ProxyHandler({})).open, {}

    def ask(self, method: str, *args):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": args}).encode()
        with self.open(Request(self.url, body, {"Content-Type": "application/json"}), timeout=20) as answer:
            said = json.load(answer)
        if "result" not in said:
            raise Unreadable(f"the chain refused {method}")
        return said["result"]

    def time(self, block: str) -> int:
        if block not in self.blocks:
            self.blocks[block] = number(self.ask("eth_getBlockByNumber", block, False)["timestamp"])
        return self.blocks[block]

    def about(self, order: str) -> dict:
        """Every transaction with an event about this order, whichever contract tells it, with all its events."""
        seen, txs = self.ask("eth_getLogs", {"fromBlock": "0x0", "toBlock": "latest", "topics": [None, order]}), []
        for tx in dict.fromkeys(log["transactionHash"] for log in seen):
            sent, done = self.ask("eth_getTransactionByHash", tx), self.ask("eth_getTransactionReceipt", tx)
            txs.append({"tx": tx, "block": number(done["blockNumber"]), "at": self.time(done["blockNumber"]), "from": sent["from"], "to": sent["to"],
                        "input": sent["input"], "logs": [{k: log[k] for k in ("address", "topics", "data")} for log in done["logs"]]})
        return {"chain_id": number(self.ask("eth_chainId")), "txs": txs}

    def everything(self) -> bytes:
        """All that anybody can read: what was sent in every transaction, and every event."""
        parts = [log["data"] + "".join(t[2:] for t in log["topics"]) for log in self.ask("eth_getLogs", {"fromBlock": "0x0", "toBlock": "latest"})]
        for n in range(number(self.ask("eth_blockNumber")) + 1):
            parts += [tx["input"] for tx in self.ask("eth_getBlockByNumber", hex(n), True)["transactions"]]
        return b"\0".join(bytes.fromhex(p[2:]) for p in parts)


def events(raw: dict) -> list[dict]:
    """In their order. Words are numbers, as addresses and ids of orders are here, too."""
    found = []
    for tx in sorted(raw["txs"], key=lambda t: t["block"]):
        for log in tx["logs"]:
            if log["topics"] and (name := EVENTS.get(log["topics"][0])):
                data = log["data"][2:]
                words = [*log["topics"][1:], *(data[i:i + 64] for i in range(0, len(data), 64))]
                found.append({"name": name, "at": number(log["address"]), "words": [number(w) for w in words], "tx": tx})
    return found


def bytes32(value: int) -> str:
    return f"0x{value:064x}"


# -- the rules, worked out here ------------------------------------------------------------------------------
def price(quote: dict, used) -> int:
    return (quote["inputPrice"] * used[0] + quote["outputPrice"] * used[1]) // 1000


def earned(quote: dict, how: str, used, agreed=(0, 0)) -> int:
    """What the order costs the buyer, before the fee is taken from it."""
    if how == "refund":
        return 0
    whole = price(quote, used)
    if how in ("confirm", "claim"):
        return whole
    return price(quote, agreed) + (whole - price(quote, agreed)) // 2


def at_stake(rule: str, quote: dict) -> dict[str, int]:
    """The most that hangs on the word of one side alone. Rounding down can make a part of a price one unit larger than it is by itself."""
    locked = price(quote, (quote["maxInput"], quote["maxOutput"]))
    if rule == "metered":
        return {"whole order": locked}
    step = min(quote["step"], quote["maxOutput"])
    return {"before the first confirmation": price(quote, (quote["maxInput"], step)),
            "after a confirmation": min(locked, -(-quote["outputPrice"] * step // 1000))}


def worst(rule: str, quote: dict) -> list[dict]:
    """The most that each side can lose. An odd unit goes to the buyer, so the half that the seller loses is the larger one."""
    rows = []
    for when, most in at_stake(rule, quote).items():
        less, more = most // 2, most - most // 2
        rows += [
            {"case": "a", "what": "seller counts too much, buyer objects in time", "when": when, "buyer": less, "seller": 0},
            {"case": "a", "what": "seller counts too much, buyer does not object", "when": when, "buyer": most, "seller": 0},
            {"case": "b", "what": "buyer denies what it has not confirmed", "when": when, "buyer": 0, "seller": more},
            {"case": "c", "what": "buyer rejects everything", "when": when, "buyer": 0, "seller": more},
            {"case": "d", "what": "buyer is silent, seller counted right", "when": when, "buyer": 0, "seller": 0}]
    return rows


# -- one folder ------------------------------------------------------------------------------------------------
class Judge:
    """`found`: "false" does not fit the chain or the rules, whoever wrote it; "breach": one side broke a rule and everybody can check it;
    "note": worth knowing."""

    def __init__(self, folder: dict, raw: dict, private: dict | None = None, public: bytes = b""):
        self.folder, self.raw, self.private, self.public = folder, raw, private, public
        self.found, self.evidence = [], []
        self.offer, self.rule, self.market = folder["offer"], folder["rule"], folder["market"]
        self.quote, self.order, self.escrow = self.offer["quote"], folder["order"].lower(), folder["escrow"].lower()
        self.buyer, self.seller = self.quote["buyer"].lower(), self.quote["seller"].lower()
        self.events = events(raw)

    def say(self, kind: str, code: str, by: str | None = None, **more) -> None:
        self.found.append({"kind": kind, "code": code, **({"by": by} if by else {}), **more})

    def must(self, good, code: str, by: str | None = None, kind: str = "false", **more) -> bool:
        if not good:
            self.say(kind, code, by, **more)
        return bool(good)

    def of(self, name: str) -> list[dict]:
        return [e for e in self.events if e["name"] == name and e["at"] == number(self.escrow) and e["words"][0] == number(self.order)]

    def one(self, name: str) -> dict | None:
        return found[0] if len(found := self.of(name)) == 1 else None

    def holds(self, what: str, by: str, checked_by: str, good: bool, count: int = 1) -> None:
        self.evidence.append({"what": what, "word of": by, "can be checked by": checked_by, "holds": bool(good), **({"number": count} if count != 1 else {})})

    # -- who signed what
    def signatures(self) -> None:
        q, chain_id = self.quote, self.folder["chain_id"]
        signed = hash_of(QUOTES[self.rule], q, chain_id, self.escrow)
        good = [self.must(chain_id == self.raw["chain_id"] == self.offer["chain_id"] == 31337, "other_chain"),
                self.must(self.offer["escrow"].lower() == self.escrow, "other_contract"),
                self.must("0x" + signed.hex() == self.order, "offer_of_another_order"),
                self.must(signer(signed, self.offer["signature"]) == self.seller, "offer_not_signed_by_the_seller"),
                self.must(terms_hash(self.offer) == q["termsHash"], "other_terms"),
                self.must(q["unit"] == "0x" + keccak(text=UNIT).hex(), "other_unit")]
        self.holds("offer: prices, limits, step, times", "seller", "everybody", all(good))

        last, fine = (0, 0), True
        for n, said in enumerate(self.folder["progress"], 1):
            p, good = said["progress"], []
            good.append(self.must(p["orderId"] == self.order, "confirmation_of_another_order", number=n))
            good.append(self.must(signer(hash_of(PROGRESS, p, chain_id, self.escrow), said["signature"]) == self.buyer,
                                  "confirmation_not_signed_by_the_buyer", number=n))
            now = p["inputUnits"], p["outputUnits"]
            if not (now[0] <= q["maxInput"] and now[1] <= q["maxOutput"]):
                good.append(self.must(False, "confirmation_beyond_the_limit", number=n))
            if now[1] < last[1] or n > 1 and now[0] != last[0]:  # an honest program only ever confirms more of the same
                good.append(self.must(False, "confirmations_out_of_order", "buyer", "breach" if self.lies("buyer") else "false", number=n))
            last, fine = now, fine and all(good)
        self.last = last if self.folder["progress"] else None
        if self.folder["progress"]:
            self.holds("confirmations: how many characters arrived", "buyer", "everybody; that they are of this text: whoever has text and salt",
                       fine, len(self.folder["progress"]))
        self.must(self.rule == "staged" or not self.folder["progress"], "confirmations_under_the_earlier_rule")

    def lies(self, who: str) -> bool:
        return bool(self.folder["lie"]) and self.folder["lie"]["by"] == who

    # -- what happened
    def delivery(self) -> None:
        """The count of the seller on the chain, and with which confirmation it was sent."""
        self.used, self.sure, self.digest = None, (0, 0), None
        used, made, sure = self.one("Used"), self.one("Delivered"), self.one("Confirmed")
        if not self.must(len(self.of("Used")) == len(self.of("Delivered")) <= 1 and len(self.of("Confirmed")) <= 1, "delivered_twice") or not made:
            return
        q, tx = self.quote, made["tx"]
        self.used, self.digest = tuple(used["words"][1:3]), bytes32(made["words"][1])
        self.review_by, args = made["words"][2], self.arguments(tx)
        self.must(tx["from"].lower() == self.seller, "delivered_by_somebody_else")
        self.must(tx["at"] <= self.deliver_by and self.review_by == tx["at"] + q["reviewWindow"], "delivered_out_of_time")
        self.must(self.used[0] <= q["maxInput"] and self.used[1] <= q["maxOutput"], "count_beyond_the_limit")
        self.must(used["words"][3] == price(q, self.used), "other_price_of_the_count")
        if self.rule == "staged":
            if sure:
                self.sure = tuple(sure["words"][1:3])
            self.must(self.sure[1] <= self.used[1] <= self.sure[1] + q["step"] and (not sure or self.sure[0] == self.used[0]), "count_beyond_the_step")
            if sure and tx["to"].lower() == self.escrow:  # the confirmation itself is in the transaction, for everybody
                shown = {"orderId": self.order, "inputUnits": args[4], "outputUnits": args[5], "textDigest": bytes32(args[6])}
                sent = bytes.fromhex(tx["input"][10:])
                signature = "0x" + sent[args[7] + 32:args[7] + 97].hex()
                good = signer(hash_of(PROGRESS, shown, self.folder["chain_id"], self.escrow), signature) == self.buyer and (args[4], args[5]) == self.sure
                self.must(good, "confirmation_on_the_chain_is_not_the_buyers")
                self.must(any(p["progress"] == shown for p in self.folder["progress"]), "confirmation_on_the_chain_is_missing_here")
                self.holds("confirmation shown with the delivery", "buyer", "everybody", good)
            if self.last and self.last[1] > self.sure[1]:
                self.say("note", "a_later_confirmation_was_not_used", characters=self.last[1] - self.sure[1])
        self.holds("count of the seller on the chain" + (", beyond the last confirmation" if self.used[1] > self.sure[1] else ""), "seller",
                   "whoever has the answer" if self.used[1] > self.sure[1] or self.rule == "metered" else "everybody: the buyer signed for all of it", True)

    def arguments(self, tx: dict) -> list[int]:
        data = tx["input"][10:]
        return [number(data[i:i + 64]) for i in range(0, len(data) - 63, 64)]

    def receipt(self, said: dict | None, here: str = "receipt") -> None:
        if said is None:
            if self.used and here == "receipt":
                self.say("note", "no_receipt", what="the chain alone shows the digest of the answer, sent by the seller")
            return
        inner = said.get("receipt") or said.get("use")
        good = [self.must(inner["orderId"] == self.order, here + "_of_another_order"),
                self.must(signer(hash_of(RECEIPT, inner, self.folder["chain_id"], self.escrow), said["signature"]) == self.seller,
                          here + "_not_signed_by_the_seller"),
                self.must(inner["termsHash"] == self.quote["termsHash"], here + "_for_other_terms")]
        if self.used is None:
            self.say("note", here + "_without_delivery")
        elif all(good):  # really signed for this order: then it is the seller who contradicts itself
            self.must(inner["outputDigest"] == self.digest, here + "_for_another_answer", "seller", "breach")
            self.must((inner["inputUnits"], inner["outputUnits"]) == self.used, here + "_with_another_count", "seller", "breach")
        if here == "receipt":
            self.holds("receipt: digest of the answer, count, how it ended", "seller", "everybody; that it is this text: whoever has text and salt", all(good))

    # -- the money
    def money(self) -> dict | None:
        q, paid, end = self.quote, self.one("Funded"), self.one("Closed")
        if not self.must(paid and len(self.of("Closed")) <= 1, "not_paid_once"):
            return None
        locked = price(q, (q["maxInput"], q["maxOutput"]))
        self.deliver_by = paid["words"][4]
        self.must([*paid["words"][1:4]] == [number(self.buyer), number(self.seller), locked] and self.moved(paid["tx"]) == {(number(self.buyer), number(self.escrow), locked): 1},
                  "locked_something_else")
        self.must(self.deliver_by == paid["tx"]["at"] + q["deliveryWindow"] and paid["tx"]["at"] <= q["expiresAt"], "paid_out_of_time")
        self.must(paid["tx"]["tx"] == self.folder["payment"], "other_payment")
        self.delivery()
        self.receipt(self.folder["receipt"])
        if not self.must(end, "still_open"):
            return None
        self.must(end["tx"]["tx"] == self.folder["closing"], "other_closing")
        self.must(STATES[end["words"][1]] == self.folder["end"], "ended_otherwise")
        how, agreed = self.exit(end)
        gross = earned(q, how, self.used or (0, 0), agreed)
        fees = self.of("FeePaid")
        to = fees[0]["words"][1] if fees else 0
        fee = gross // 100 if self.market else 0
        back, net = locked - gross, gross - fee
        self.must([e["words"][2:] for e in fees] == ([[gross, fee]] if self.market and gross else []), "another_fee")
        self.must(end["words"][2:] == [back, net], "other_shares")
        due = Counter({(who, amount): 1 for who, amount in ((number(self.buyer), back), (number(self.seller), net), (to, fee)) if amount})
        kept = Counter((e["words"][1], e["words"][2]) for e in self.of("Owed"))  # the coin refused this payment: it waits in the contract
        self.must(kept + Counter({(who, amount): n for (_, who, amount), n in self.moved(end["tx"]).items()}) == due, "not_everybody_got_his_share")
        if kept:
            self.say("note", "payment_kept_in_the_contract", payments=sum(kept.values()))
        for tx in self.raw["txs"]:
            if tx["tx"] not in (paid["tx"]["tx"], end["tx"]["tx"]):
                self.must(not self.moved(tx), "money_moved_besides")
        return {"locked": locked, "back": back, "seller": net, "fee": fee, "earned": gross, "how": how, "agreed": agreed,
                "adds up": back + net + fee == locked and sum(end["words"][2:]) + sum(e["words"][3] for e in fees) == locked}

    def moved(self, tx: dict) -> Counter:
        """Payments of the coin of this order into or out of its contract."""
        here = number(self.escrow)
        return Counter(tuple(e["words"]) for e in events({"txs": [tx]})
                       if e["name"] == "Transfer" and e["at"] == number(self.quote["token"]) and here in e["words"][:2])

    def exit(self, end: dict) -> tuple[str, tuple[int, int]]:
        """Which way out was taken, by whom and whether it was open then: after its time a way is closed to one side and open to the other."""
        tx, state, said = end["tx"], STATES[end["words"][1]], self.one("Disputed")
        by, at = tx["from"].lower(), tx["at"]
        how = CALLS.get(tx["input"][2:10]) if tx["to"].lower() == self.escrow else None
        agreed = tuple(said["words"][1:3]) if said else (0, 0)
        states = {"confirm": "Settled", "claim": "Settled", "reject": "Rejected", "dispute": "Rejected", "refund": "Refunded"}
        if not self.must(states.get(how) == state, "exit_does_not_fit"):
            how = {"Settled": "claim", "Rejected": "dispute"}.get(state, "refund")
        who = {self.buyer: "buyer", self.seller: "seller"}.get(by, "somebody else")
        if how == "refund":
            limit, good = self.deliver_by, who == "seller" or at > self.deliver_by
            self.must(self.used is None, "refunded_after_the_delivery")
        elif self.used is None:
            self.say("false", "ended_without_delivery")
            limit, good = None, False
        elif how == "claim":
            limit, good = self.review_by, at > self.review_by
        else:
            limit, good = None if how == "confirm" else self.review_by, who == "buyer" and (how == "confirm" or at <= self.review_by)
        self.must(good, "exit_was_not_open")
        self.must(bool(said) == (state == "Rejected"), "objection_does_not_fit")
        if said and self.used:
            self.must(said["words"][3] == price(self.quote, agreed), "other_price_of_the_objection")
            self.must(all(low <= n <= high for low, n, high in zip(self.sure, agreed, self.used, strict=True)), "objection_below_what_was_confirmed")
            self.must(how != "reject" or agreed == self.sure, "rejection_below_what_was_confirmed")
            if how == "dispute":
                self.must(self.arguments(tx)[1:3] == list(agreed), "objection_does_not_fit")
            self.holds("count of the buyer in its objection", "buyer", "whoever has the answer", True)
        self.way = {"how": how, "by": who, "seconds since payment": at - self.one("Funded")["tx"]["at"],
                    "seconds left": None if limit is None else limit - at, "in time": good}
        return how, agreed

    # -- appeal and correction
    def entries(self, money: dict | None) -> list[dict]:
        found, places = [], set()
        for e in self.events:
            if e["name"] not in ENTRIES or e["words"][0] != number(self.order):
                continue
            kind, side, where = ENTRIES[e["name"]]
            by, tx = e["words"][1], e["tx"]
            places.add(e["at"])
            party = {number(self.buyer): "buyer", number(self.seller): "seller"}.get(by, "reviewer")
            self.must((side or "reviewer") == party and number(tx["from"]) == by, "entry_by_the_wrong_side", entry=kind)
            if kind == "appeal":
                self.must(self.used and tx["at"] <= self.review_by + 7 * DAY and e["words"][4] == tx["at"] + 7 * DAY, "appeal_out_of_time")
            found.append({"entry": kind, "by": party, "digest": bytes32(e["words"][where]), "seconds after the end": tx["at"] - self.one("Closed")["tx"]["at"]
                          if self.one("Closed") else None, "money moved": bool(self.moved(tx))})
        self.must(len(places) <= 1, "several_registers")
        self.must(not found or self.rule == "staged" and self.folder["end"] == "Rejected", "entry_about_an_order_that_was_not_rejected")
        case = self.folder.get("case") or {}
        for side, record in case.items():
            self.record(side, record, found, money)
        for e in found:
            shown = e["digest"] in self.opened
            self.holds(f"{e['entry']}: that it was made", e["by"], "everybody", True)
            self.holds(f"{e['entry']}: its words", e["by"], "whoever is given them with their salt: they are the words entered, not that they are true"
                       if shown else "nobody here: they were not shown", shown)
        return found

    opened: set = frozenset()  # digests of entries whose words are here

    def opens(self, statement: dict) -> str:
        said = {**STATEMENT, **{k: v for k, v in statement.items() if k in STATEMENT}}
        return "0x" + keccak(bytes.fromhex(statement["salt"][2:]) + canonical(said)).hex()

    def record(self, side: str, value, entered: list[dict], money: dict | None) -> None:
        """Whatever a program exported: every signature, entry and amount in it is compared with the chain. Words prove nothing."""
        if isinstance(value, list):
            for v in value:
                self.record(side, v, entered, money)
        if not isinstance(value, dict):
            return
        if isinstance(value.get("order"), str):
            self.must(value["order"].lower() == self.order, "record_of_another_order", side)
        if "money" in value:
            self.must(value["money"] == "unchanged", "entry_claims_money", side)
        shares = [{"back": "back", "seller_net": "seller", "fee": "fee"}, {"to_buyer": "back", "to_seller": "seller"}]
        for names in shares:
            if set(names) <= set(value) and (money or "seller_net" not in value):
                self.must(money and all(str(value[n]) == str(money[m]) for n, m in names.items()), "record_with_other_shares", side)
        if "kind" in value and "text" in value and "salt" in value:  # what one side said about it
            for more in sorted(set(value) - set(STATEMENT) - {"salt"}):  # an entry has no place for an amount, so nobody signed this
                self.say("false", "entry_claims_more_than_it_can", side, field=more)
            digest, by = self.opens(value), {self.buyer: "buyer", self.seller: "seller"}.get(str(value.get("by")).lower(), "reviewer")
            if self.must(any((e["entry"], e["by"], e["digest"]) == (value["kind"], by, digest) for e in entered), "entry_is_not_on_the_chain", side):
                self.opened = {*self.opened, digest}
        elif isinstance(value.get("entry"), str) and isinstance(value.get("digest"), str):
            self.must(any((e["entry"], e["digest"]) == (value["entry"], value["digest"]) for e in entered), "entry_is_not_on_the_chain", side)
        if "signature" in value and (value.get("use") or value.get("receipt")):
            self.receipt(value, "exported_receipt")
        elif "signature" in value and value.get("progress"):
            p = value["progress"]
            self.must(p["orderId"] == self.order and signer(hash_of(PROGRESS, p, self.folder["chain_id"], self.escrow), value["signature"]) == self.buyer,
                      "exported_confirmation_is_not_the_buyers", side)
        for v in value.values():
            self.record(side, v, entered, money)

    # -- losses
    def losses(self, money: dict) -> dict:
        """What each side lost here, the most it could have lost in this order as it stood, and the most under these terms.

        The seller's loss is counted before the fee, which only makes it smaller. Money that a seller gives back by itself, or because it
        did not deliver in time, is its own doing and not counted."""
        q, used, sure, how = self.quote, self.used or (0, 0), self.sure, money["how"]
        counted, lie = self.folder["counted"], self.folder["lie"]
        pair = lambda c: (c["input"], c["output"])  # noqa: E731
        if self.private:
            asked = len(self.private["prompt"])
            arrived, written, basis = (asked, len(self.private["arrived"])), (asked, len(self.private["written"])), "the texts"
        else:
            honest = counted["buyer" if self.lies("seller") else "seller" if lie else "buyer"] or counted["buyer"] or counted["seller"]
            arrived = written = pair(honest) if honest else used
            basis = "the count of the side that is not said to lie" if lie else "the counts of both sides"
        out = {"measured by": basis, "how": how}
        if how != "refund":
            if used[1] > written[1] or used[0] > written[0]:
                self.say("breach", "count_beyond_what_was_written", "seller", characters=[used[0] - written[0], used[1] - written[1]])
            # By the earlier rule a count of zero is how an answer is rejected, and that is nobody's lie.
            if how == "dispute" and (self.rule == "staged" or money["agreed"] != (0, 0)) and money["agreed"][1] < min(used[1], arrived[1]):
                self.say("breach", "objection_below_what_arrived", "buyer", characters=min(used[1], arrived[1]) - money["agreed"][1])
            if self.sure[1] > arrived[1]:
                self.say("breach", "confirmed_more_than_arrived", "buyer", characters=self.sure[1] - arrived[1])
        fair_buyer = price(q, (min(used[0], arrived[0]), max(arrived[1], sure[1]))) if how != "refund" else 0
        fair_seller = price(q, (min(used[0], written[0]), min(used[1], written[1]))) if how != "refund" else 0
        here = price(q, used) - price(q, sure)
        stake = at_stake(self.rule, q)
        any_ = stake["whole order"] if self.rule == "metered" else stake["after a confirmation" if self.sure[0] or self.sure[1] else "before the first confirmation"]
        for side, lost in (("buyer", max(0, money["earned"] - fair_buyer)), ("seller", max(0, fair_seller - money["earned"]))):
            def most(part, side=side):
                if how == "refund" or side == "seller" and how in ("confirm", "claim"):
                    return 0
                return part if how in ("confirm", "claim") else part // 2 if side == "buyer" else part - part // 2
            out[side] = {"lost": lost, "most in this order": most(here), "most under these terms": most(any_)}
            self.must(lost <= most(here) <= most(any_), "lost_more_than_the_rule_allows", side)
        return out

    # -- what others can read
    def privacy(self) -> dict:
        shown = strings(self.folder)
        for part in dicts(self.folder):
            for name, value in part.items():
                if not isinstance(value, str) or not value:  # an output can be a count, too
                    continue
                if name in ("prompt", "output", "arrived", "written"):
                    self.say("false", "text_is_shown", field=name)
                # The words of an appeal need theirs to be checked. If they open the entry on the chain, nothing is left to guess.
                elif "salt" in name.lower() and not (name == "salt" and self.opens(part) in self.opened):
                    self.say("false", "salt_is_shown", field=name, what="with it anybody can try out short texts against their digest")
        if not self.private:
            return {"looked for": "fields only: the texts are not here"}
        secret = {self.private.get(k) for k in ("prompt_salt", "output_salt")} - {None}
        self.must(not any(salt[2:] in s for salt in secret for s in shown) and not any(bytes.fromhex(salt[2:]) in self.public for salt in secret), "salt_is_shown")
        texts = [t for t in {self.private[k] for k in ("prompt", "arrived", "written")} if t]
        parts = {part for t in texts for part in pieces(t)}
        lengths = {e["words"][2] for name in ("Used", "Confirmed", "Disputed") for e in self.of(name)} | {p["progress"]["outputUnits"] for p in self.folder["progress"]}
        guesses = {*texts, *(self.private["written"][:n] for n in lengths), *(self.private["arrived"][:n] for n in lengths)} - {""}
        self.must(not any(t == s for t in texts for s in shown) and not any(p in s for p in parts for s in shown), "text_is_shown", field="somewhere")
        self.must(not any(p.encode(code, "surrogatepass") in self.public for p in parts for code in ("utf-8", "utf-16-le", "utf-16-be")), "text_is_on_the_chain")
        salts = {bytes.fromhex(s[2:]) for s in shown if len(s) == 66 and s.startswith("0x") and set(s[2:]) <= set("0123456789abcdef")}
        for guess in guesses:
            data = guess.encode("utf-8", "surrogatepass")
            tried = [make(data) for make in (keccak, lambda d: hashlib.sha256(d).digest(), lambda d: hashlib.sha3_256(d).digest())]
            tried += [keccak(salt + data) for salt in salts]
            if self.must(not any(d in self.public or d in salts for d in tried), "guess_can_be_confirmed") is False:
                break
        return {"looked for": "texts, their parts and digests of right guesses", "in": "order.json" + (" and the whole chain" if self.public else ""), "guesses": len(guesses)}

    # -- all together
    def result(self) -> dict:
        self.way, money, losses, entries, privacy = None, None, None, [], None
        try:
            self.signatures()
            money = self.money()
            entries = self.entries(money)
            losses = self.losses(money) if money else None
            self.counts()
            privacy = self.privacy()
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError, Unreadable) as error:
            self.say("false", "unreadable", what=type(error).__name__)  # not its message: that could quote what must stay private
        for f in self.found:
            if f["kind"] == "breach" and self.lies(f["by"]):
                f["expected"] = True  # the folder names this side as the one who lies
        good = money is not None and money["adds up"] and not [f for f in self.found if f["kind"] != "note" and not f.get("expected")]
        told = any(f["code"] == "text_is_shown" for f in self.found)  # then this report must not repeat it
        lie = self.folder["lie"] and {k: v for k, v in self.folder["lie"].items() if k != "what"}
        return {"scenario": "not repeated here" if told else self.folder["scenario"], "order": self.order, "rule": self.rule, "market": self.market, "end": self.folder["end"], "good": good,
                "lie": lie, "used": self.used if hasattr(self, "used") else None, "confirmed": getattr(self, "sure", None), "exit": self.way,
                "money": money and {k: v for k, v in money.items() if k not in ("how", "agreed")}, "losses": losses, "entries": entries,
                "evidence": self.evidence, "privacy": privacy, "found": self.found}

    def counts(self) -> None:
        """What both programs noted down for themselves. It proves nothing, but it has to fit."""
        for side, said in self.folder["counted"].items():
            if said and self.used and (said["input"], said["output"]) != self.used:
                if self.folder["lie"]:
                    self.say("note", "counted_otherwise", side, characters=said["output"] - self.used[1])
                else:
                    self.say("false", "counted_otherwise_and_nobody_is_said_to_lie", side, characters=said["output"] - self.used[1])


def strings(value) -> set[str]:
    if isinstance(value, dict):
        return {s for v in value.values() for s in strings(v)}
    if isinstance(value, list):
        return {s for v in value for s in strings(v)}
    return {value} if isinstance(value, str) else set()


def dicts(value):
    if isinstance(value, dict):
        yield value
    for v in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        yield from dicts(v)


def pieces(text: str, size: int = 10) -> set[str]:
    """The text, and every part of it that nobody writes by chance."""
    odd = lambda p: len(set(p)) >= 5 and set(p.lower()) - set("0123456789abcdefx")  # noqa: E731
    return {p for p in ({text} if len(text) >= 4 else set()) | {text[i:i + size] for i in range(max(0, len(text) - size + 1))} if odd(p)}


# -- all folders --------------------------------------------------------------------------------------------------
def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def all_of(raw: dict) -> bytes:
    parts = [p for tx in raw["txs"] for p in (tx["input"], *(x for log in tx["logs"] for x in (log["data"], *log["topics"])))]
    return b"\0".join(bytes.fromhex(p[2:]) for p in parts)


def look(folder: dict, nodes: dict, old: dict) -> tuple[str, dict, bytes]:
    """(from where, the transactions of this order, everything that can be read there)"""
    url, order = folder["rpc"], folder["order"]
    try:
        if url not in nodes:
            node = Node(url)
            nodes[url] = node, node.everything()
        node, public = nodes[url]
        return "chain", node.about(order), public
    except OSError:
        if order not in old:
            raise Unreadable("the chain is gone, and there is no copy of what it said") from None
        return "copy", old[order], all_of(old[order])


def judge(where: Path, copy: bool = False) -> dict:
    kept = where / "chain.json"
    old, results, nodes, said, terms = read(kept) or {}, [], {}, {}, {}
    for path in sorted(where.glob("*/order.json")):
        row = {"folder": path.parent.name, "good": False}
        results.append(row)
        try:
            folder = read(path)
            source, raw, public = look(folder, nodes, old)
            row |= {"source": source, **Judge(folder, raw, read(path.with_name("private.json")), public).result()}
            if folder["order"] in said:
                row["good"] = False
                row["found"].append({"kind": "false", "code": "same_order_twice"})
            said[folder["order"]] = raw
            q = folder["offer"]["quote"]
            name = (f"{folder['rule']}: {q['inputPrice']}/{q['outputPrice']} for 1000 characters, at most {q['maxInput']}+{q['maxOutput']}"
                    + (f", step {q['step']}" if folder["rule"] == "staged" else ""))
            terms[name] = worst(folder["rule"], q)
        except Unreadable as error:
            row["found"] = [{"kind": "false", "code": "unreadable", "what": str(error)}]
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            row["found"] = [{"kind": "false", "code": "unreadable", "what": type(error).__name__}]  # no message: it could quote a text
    if copy:
        kept.write_text(json.dumps(old | said, indent=1), encoding="utf-8")
    return {"good": bool(results) and all(r["good"] for r in results), "orders": results, "worst case by the rule": terms,
            "sources": {name: {"file": file, "text": text, "shown by": test} for name, (file, text, test) in SOURCES.items()}, "salt": SALT,
            "not judged": "which model wrote an answer and whether it is any good; whether a count is right if no text is here; what a copy of the"
                          " chain is worth depends on who made it"}


def table(rows: list[list]) -> str:
    rows = [[str(c) for c in row] for row in rows]
    width = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(row, width, strict=True)).rstrip() for row in rows)


def readable(report: dict) -> str:
    out = ["Money of each order, in units of 0.000001 simulated USDC", table([
        ["order", "rule", "way", "exit", "by", "locked", "back", "seller", "fee", "good"],
        *([r["folder"], r["rule"], "market" if r["market"] else "direct", r["exit"]["how"], r["exit"]["by"], *(r["money"][k] for k in ("locked", "back", "seller", "fee")),
           "yes" if r["good"] else "NO"] if r.get("money") else [r["folder"], *7 * ["-"], "-", "NO"] for r in report["orders"])])]
    lost = [r for r in report["orders"] if r.get("losses")]
    if lost:
        out += ["", "Lost by what the other side said: here / most in this order / most under these terms", table([
            ["order", "lie", "buyer", "seller"], *([r["folder"], r["lie"]["by"] if r["lie"] else "-", *(" / ".join(map(str, r["losses"][s].values())) for s in ("buyer", "seller"))]
                                                   for r in lost)])]
    for name, rows in report["worst case by the rule"].items():
        out += ["", "Worst case, " + name, table([["", "what", "when", "buyer", "seller"], *([r["case"], r["what"], r["when"], r["buyer"], r["seller"]] for r in rows)])]
    found = [[r["folder"], f["kind"], f["code"], f.get("by", ""), " ".join(f"{k}={v}" for k, v in f.items() if k not in ("kind", "code", "by"))]
             for r in report["orders"] for f in r["found"]]
    if found:
        out += ["", "Found", table(found)]
    return "\n".join([*out, "", f"Not judged: {report['not judged']}."])


def main(args=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dir", type=Path)
    parser.add_argument("--json", action="store_true", help="the whole report with evidence, exits and sources")
    parser.add_argument("--copy", action="store_true", help="keep what the chain said in DIR/chain.json")
    options = parser.parse_args(args)
    report = judge(options.dir, options.copy)
    print(json.dumps(report, indent=1) if options.json else readable(report))
    return 0 if report["good"] else 1


if __name__ == "__main__":
    sys.exit(main())
