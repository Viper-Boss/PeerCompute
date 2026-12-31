"""A long invented history of one buyer on a local test chain, in seconds, for the bill: see bill_nodes.py and `hall_demo.py --history`.

Real transactions of simulated wallets, and the record files that the buyer's program writes. No seller's program runs: the sellers are
test keys that sign their quotes here. Every question and answer is a made-up sentence, every coin is worthless.

`World.notes` says what each order has cost. That is worked out here by the rules of the contracts, written once more by hand, from the
prices and counts that were chosen: neither read from an event nor asked from the program that is to be checked.

An order is wished for as (contract, end, record). See KINDS, ENDS, RECORDS, and NEVER_PAID for those that no contract knows.
"""

import json
import os
import random
import secrets
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from eth_account import Account
from eth_utils import keccak, to_checksum_address

from peercompute import devchain
from peercompute.buyer import Purchase
from peercompute.chain import Chain, Deployment
from peercompute.local import load_or_create_key, write_private
from peercompute.metered import StagedStream, Stream
from peercompute.protocol import (
    CHAIN_ID,
    NOWHERE,
    PROTOCOL,
    UNIT,
    Binding,
    Delivery,
    InferenceRequest,
    MeteredOffer,
    MeteredQuote,
    Offer,
    Progress,
    Quote,
    Receipt,
    SignedInference,
    SignedProgress,
    SignedStream,
    StagedOffer,
    StagedQuote,
    StreamEnd,
    StreamRequest,
    Terms,
    UsageReceipt,
    digest,
    new_salt,
    salted_digest,
    sign,
)

QUESTION, ANSWER = "虚构账单问题", "虚构账单回答"  # with a number behind; both must never appear in a report
MODELS = ("示例模型 甲", "示例模型 乙", "示例模型 丙")
DAY, FEE_PERCENT = 86_400, 1
# name: how it is paid, whether through the market, and the folder of its records
KINDS = {"direct": ("fixed", False, "orders"), "market": ("fixed", True, "orders"), "node": ("fixed", True, "orders"),
         "metered": ("metered", False, "streams"), "metered-market": ("metered", True, "streams"),
         "staged": ("staged", False, "staged"), "staged-market": ("staged", True, "staged")}
# name: state on the chain, and who sends it
ENDS = {"funded": ("Funded", None), "delivered": ("Delivered", None),
        "confirmed": ("Settled", "buyer"), "claimed": ("Settled", "seller"),  # the buyer said nothing in time
        "rejected": ("Rejected", "buyer"), "disputed": ("Rejected", "buyer"),  # only by use: the buyer counted less
        "given back": ("Refunded", "seller"), "overdue": ("Refunded", "buyer"),
        "rejected, kept": ("Rejected", "buyer"), "given back, kept": ("Refunded", "seller"),  # the coin refused the buyer, so the contract keeps it
        "rejected, collected": ("Rejected", "buyer"),  # the same, and it was fetched later
        "confirmed, seller kept": ("Settled", "buyer")}  # here the coin refused the seller, which changes nothing for the buyer
# What became of the file of an order that was paid.
RECORDS = ("kept", "earlier form", "missing", "damaged", "of another order", "behind", "twice")
# Orders that no contract knows: state, why, and whether what they can have cost at most is known.
NEVER_PAID = {"not sent": ("unpaid", None, False), "expired": ("unpaid", None, False), "expired, earlier form": ("unpaid", None, False),
              "perhaps paid": ("unknown", "maybe_paid", True), "gone from the chain": ("unknown", "not_on_the_chain", True),
              "another contract": ("unknown", "other_contract", True), "damaged": ("unknown", "unreadable", False),
              "twice": ("unknown", "listed_twice", True)}
GAS, PRICE_OF_GAS = 600_000, 10**10


@dataclass
class Note:
    """What was done, by the one who did it. Amounts are smallest units; None: nobody can know."""

    order: str
    contract: str
    kind: str
    way: str
    seller: str
    model: str
    wish: tuple[str, str, str]
    state: str  # as the bill has to say it
    chain: str  # state in the contract
    why: str | None
    locked: int | None
    back: int | None = None  # what the contract gave back and the buyer has
    kept: int | None = None  # what it owes the buyer still
    seller_net: int | None = None
    fee: int | None = None
    at_most: int | None = None
    at: int | None = None  # time of the block with the payment
    seller_kept: bool = False


class World:
    def __init__(self, rpc: str, deployment: Deployment, home: Path, step: int = 15):
        """home: the folder of the buyer, with its key or without one. step: seconds that pass on the chain before a delivery and
        before an end; more than the shortest window of the contract, so that deadlines pass."""
        self.rpc, self.deployment, self.home, self.step = rpc, deployment, Path(home), step
        self.buyer = load_or_create_key(self.home)
        self.chain = Chain(rpc, deployment, self.buyer)
        market = self.chain.market()
        self.contracts = {"direct": self.chain.direct(), "market": market, "node": market.node_market(), "metered": self.chain.direct().metered(),
                          "metered-market": market.metered(), "staged": self.chain.direct().staged(), "staged-market": market.staged()}
        self.notes: list[Note] = []
        self.minted, self._number, self._some = 0, 0, random.Random(45)
        self.sellers = [Account.create() for _ in MODELS]
        for seller in self.sellers:
            devchain.faucet(rpc, deployment, seller.address, 0)
        nodes = self.contracts["node"].nodes
        self._send([(s, nodes.functions.configure(keccak(text="node"), keccak(text="pool"), 1, b"made up")) for s in self.sellers])
        self._nodes = {s.address: "0x" + bytes(nodes.functions.nodeId(s.address, keccak(text="node")).call()).hex() for s in self.sellers}

    # -- the chain ------------------------------------------------------------------------------------------------
    def _ask(self, method: str, *values):
        said = self.chain.w3.provider.make_request(method, list(values))
        if "error" in said:
            raise RuntimeError(f"the test chain refuses {method}")
        return said.get("result")

    def pass_time(self) -> None:
        self._ask("evm_increaseTime", self.step)
        self._ask("evm_mine")

    def _send(self, calls: list) -> list[dict]:
        """(account, call) in their order; the receipts. The first one of an account is handed over last: the others wait for its
        number, so all of them come into one block. That is quick, and gives orders of the same moment."""
        eth, last, by_account, sent = self.chain.w3.eth, {}, {}, []
        for account, call in calls:
            number = last[account.address] = last.get(account.address, eth.get_transaction_count(account.address, "pending") - 1) + 1
            written = call.build_transaction({"from": account.address, "nonce": number, "chainId": CHAIN_ID, "gas": GAS, "value": 0,
                                              "maxFeePerGas": PRICE_OF_GAS, "maxPriorityFeePerGas": 0})
            signed = account.sign_transaction(written)
            by_account.setdefault(account.address, []).append(signed.raw_transaction)
            sent.append(signed.hash)
        for raws in by_account.values():
            for raw in reversed(raws):
                eth.send_raw_transaction(raw)
        receipts, stop_at = [], time.monotonic() + 60
        for tx in sent:
            while (said := self._ask("eth_getTransactionReceipt", "0x" + bytes(tx).hex())) is None:
                if time.monotonic() > stop_at:
                    raise RuntimeError("no block for a transaction of the invented history")
                time.sleep(0.05)
            if int(said["status"], 16) != 1:
                raise RuntimeError(f"transaction {len(receipts)} of {len(sent)} of the invented history was reverted")
            receipts.append({"tx": "0x" + bytes(tx).hex(), "block": int(said["blockNumber"], 16)})
        return receipts

    def _issuer(self, what: str, account: str) -> None:
        """The issuer of the coin blocks an account, or lets it go."""
        coin = self.chain.token.functions
        self.chain.w3.eth.wait_for_transaction_receipt(coin[what](account).transact({"from": coin.issuer().call()}))

    # -- what is signed --------------------------------------------------------------------------------------------
    def _offer(self, name: str, seller, windows: tuple[int, int], expires: int, big: bool, escrow: str | None = None):
        """An offer like that of a seller's program, and what was chosen for it."""
        kind, _, _ = KINDS[name]
        number = self._number
        terms = Terms(model=MODELS[self.sellers.index(seller)], revision="none", weights_sha256="none", quantization="none", license="none",
                      backend="simulated", max_prompt_chars=4000, max_output_tokens=512)
        binding = Binding(node=self._nodes[seller.address], version=1) if name == "node" else None
        terms_hash = Offer.model_construct(terms=terms, binding=binding).terms_hash()
        said = {"buyer": self.buyer.address, "seller": seller.address, "token": self.deployment.token, "termsHash": terms_hash, "expiresAt": expires,
                "deliveryWindow": windows[0], "reviewWindow": windows[1], "nonce": new_salt()}
        escrow = escrow or self.contracts[name].deployment.escrow
        if kind == "fixed":
            amount = 2**53 + 2 * number + 1 if big else self._some.randrange(40_001, 400_000, 2)  # odd: half of it is no whole number
            quote = Quote(amount=amount, **said)
            return Offer(protocol=PROTOCOL, chain_id=CHAIN_ID, escrow=escrow, terms=terms, quote=quote, signature=sign(quote, escrow, seller),
                         **({"binding": binding} if binding else {})), amount
        prices = {"unit": UNIT, "inputPrice": self._some.randrange(100_001, 200_000, 2), "outputPrice": self._some.randrange(400_001, 900_000, 2),
                  "maxInput": self._some.randrange(20, 60), "maxOutput": self._some.randrange(200, 900)}
        if kind == "metered":
            quote, made = MeteredQuote(**prices, **said), MeteredOffer
        else:
            quote, made = StagedQuote(**prices, **said, step=100, patience=5, node=NOWHERE), StagedOffer
        amount = (prices["inputPrice"] * prices["maxInput"] + prices["outputPrice"] * prices["maxOutput"]) // 1000
        return made(chain_id=CHAIN_ID, escrow=escrow, quote=quote, terms=terms, signature=sign(quote, escrow, seller)), amount

    def _record(self, name: str, offer, paid: bool | None):
        """The record of this order, as the buyer's program makes it right before the payment."""
        order, salt, question = digest(offer.quote, offer.escrow), new_salt(), f"{QUESTION}{self._number}"
        if KINDS[name][0] == "fixed":
            asked = InferenceRequest(orderId=order, promptDigest=salted_digest(salt, question), maxTokens=64, temperatureMilli=0, seed=0)
            return Purchase("http://127.0.0.1:9", offer, SignedInference(request=asked, prompt=question, prompt_salt=salt,
                            signature=sign(asked, offer.escrow, self.buyer)), payment_sent=paid)
        asked = StreamRequest(orderId=order, promptDigest=salted_digest(salt, question), temperatureMilli=0, seed=0)
        return (StagedStream if KINDS[name][0] == "staged" else Stream)(
            "http://127.0.0.1:9", offer, SignedStream(request=asked, prompt=question, prompt_salt=salt, signature=sign(asked, offer.escrow, self.buyer)),
            payment_sent=paid)

    def path(self, name: str, order: str) -> Path:
        return self.home / KINDS[name][2] / f"{order}.json"

    def _answer(self, job: "_Job") -> tuple:
        """The delivery in the record, and the call of the seller that commits to it."""
        record, offer, contract, order = job.record, job.offer, self.contracts[job.note.wish[0]], job.note.order
        text, salt, now = (ANSWER + "测" * 200)[:job.output], new_salt(), self.chain.block_time()
        done, asked = salted_digest(salt, text), digest(record.sent.request, offer.escrow)
        if job.note.kind == "fixed":
            receipt = Receipt(orderId=order, requestDigest=asked, termsHash=offer.quote.termsHash, outputDigest=done, promptTokens=job.input,
                              completionTokens=job.output, completedAt=now)
            record.delivery = Delivery(output=text, output_salt=salt, receipt=receipt, signature=sign(receipt, offer.escrow, job.seller))
            record.delivery_ok = True
            return job.seller, contract.escrow.functions.deliver(order, done)
        receipt = UsageReceipt(orderId=order, requestDigest=asked, termsHash=offer.quote.termsHash, outputDigest=done, inputUnits=job.input,
                               outputUnits=job.output, finish=0, completedAt=now)
        record.text, record.started, record.problems = text, True, []
        record.end = StreamEnd(receipt=receipt, output_salt=salt, signature=sign(receipt, offer.escrow, job.seller))
        if job.note.kind == "metered":
            return job.seller, contract.escrow.functions.deliver(order, done, job.input, job.output)
        record.confirmed = record.signed = job.confirmed
        said = Progress(orderId=order, inputUnits=job.input, outputUnits=job.confirmed, textDigest=salted_digest(record.sent.prompt_salt, text[:job.confirmed]))
        signed = SignedProgress(progress=said, signature=sign(said, offer.escrow, self.buyer))
        return job.seller, contract.escrow.functions.deliver(order, done, job.input, job.output, (said.inputUnits, said.outputUnits, said.textDigest), signed.signature)

    # -- many orders at once --------------------------------------------------------------------------------------
    def add(self, wishes, big: bool = False) -> list[Note]:
        """Pays these orders and brings each to its end. Fifteen at once, so that they spread over the time of the chain."""
        wishes, made = list(wishes), []
        for first in range(0, len(wishes), 15):
            group = wishes[first:first + 15]
            made += self._never_paid([w for w in group if w[1] in NEVER_PAID]) + self._paid([w for w in group if w[1] not in NEVER_PAID], big)
        self.notes += made
        return made

    def _paid(self, wishes: list, big: bool) -> list[Note]:
        if not wishes:
            return []
        jobs, now = [], self.chain.block_time()
        for name, end, kept in wishes:
            self._number += 1
            seller = self.sellers[self._number % len(self.sellers)]
            offer, amount = self._offer(name, seller, (10 if end == "overdue" else 6 * DAY, 10 if end == "claimed" else 6 * DAY), now + DAY, big)
            record = self._record(name, offer, True)
            note = Note(record.order_id, offer.escrow, KINDS[name][0], "market" if KINDS[name][1] else "direct", seller.address, offer.terms.model,
                        (name, end, kept), "settled" if ENDS[end][1] else "open", ENDS[end][0], None, amount)
            jobs.append(_Job(note, offer, record, seller, len(record.sent.prompt), self._some.randrange(41, 100), self._some.randrange(41)))
            write_private(self.path(name, note.order), record.to_json())
        total = sum(j.note.locked for j in jobs)
        devchain.faucet(self.rpc, self.deployment, self.buyer.address, total)
        self.minted += total
        coin, allowed = self.chain.token.functions, {}
        for job in jobs:
            allowed[job.offer.escrow] = allowed.get(job.offer.escrow, 0) + job.note.locked
        calls = [(self.buyer, coin.approve(escrow, amount)) for escrow, amount in allowed.items()]
        calls += [(self.buyer, self.contracts[j.note.wish[0]].funding(j.offer)) for j in jobs]
        for job, receipt in zip(jobs, self._send(calls)[len(allowed):], strict=True):
            job.record.fund_tx, job.note.at = receipt["tx"], self.chain.w3.eth.get_block(receipt["block"])["timestamp"]
        self.pass_time()
        self._send([self._answer(j) for j in jobs if j.note.wish[1] not in ("funded", "given back", "given back, kept", "overdue")])
        self.pass_time()
        self._end(jobs)
        for job in jobs:
            self._keep(job)
        return [j.note for j in jobs]

    def _end(self, jobs: list["_Job"]) -> None:
        actions = {"confirmed": "confirm", "claimed": "claim", "rejected": "reject", "disputed": "dispute", "given back": "refund", "overdue": "refund"}

        def calls(*ends) -> list:
            found = []
            for job in (j for j in jobs if j.note.wish[1] in ends):
                name, end, _ = job.note.wish
                who = self.buyer if ENDS[end][1] == "buyer" else job.seller
                action, more = actions[end.split(",")[0]], ()
                if end == "disputed":
                    more = job.input, job.counted
                elif action == "reject" and job.note.kind == "metered":  # that contract has no other word for it
                    action, more = "dispute", (0, 0)
                found.append((who, self.contracts[name].escrow.functions[action](job.note.order, *more)))
                self._work_out(job)
            return found

        self._send(calls(*actions))
        for blocked, ends in ((lambda job: self.buyer.address, ("rejected, kept", "given back, kept", "rejected, collected")),
                              (lambda job: job.seller.address, ("confirmed, seller kept",))):
            if some := [j for j in jobs if j.note.wish[1] in ends]:
                accounts = {blocked(j) for j in some}
                for account in accounts:
                    self._issuer("blacklist", account)
                self._send(calls(*ends))
                for account in accounts:
                    self._issuer("unBlacklist", account)
        for name in {j.note.wish[0] for j in jobs if j.note.wish[1] == "rejected, collected"}:
            contract = self.contracts[name]
            self._send([(self.buyer, contract.escrow.functions["withdraw"](self.buyer.address))])
            for note in (*self.notes, *(j.note for j in jobs)):  # it is always all that the contract has kept for the buyer
                if note.contract == contract.deployment.escrow and note.kept:
                    note.back, note.kept = note.back + note.kept, 0

    def _work_out(self, job: "_Job") -> None:
        """The rules by hand. What the seller earns before the fee:"""
        note, end = job.note, job.note.wish[1]
        if ENDS[end][0] == "Refunded":
            gross = 0
        elif note.kind == "fixed":
            gross = note.locked if ENDS[end][0] == "Settled" else note.locked // 2
        else:
            def price(output: int) -> int:
                return (job.offer.quote.inputPrice * job.input + job.offer.quote.outputPrice * output) // 1000

            gross = whole = price(job.output)
            if ENDS[end][0] == "Rejected":
                agreed = price(job.counted) if end == "disputed" else price(job.confirmed) if note.kind == "staged" else 0
                gross = agreed + (whole - agreed) // 2
        note.fee = gross * FEE_PERCENT // 100 if note.way == "market" else 0
        note.seller_net, back = gross - note.fee, note.locked - gross
        lost = ", kept" in end or ", collected" in end
        note.back, note.kept, note.seller_kept = 0 if lost else back, back if lost else 0, end == "confirmed, seller kept"

    def _keep(self, job: "_Job") -> None:
        """The record at the end, or what is left of it."""
        (name, _, kept), order = job.note.wish, job.note.order
        path, text = self.path(name, order), job.record.to_json()
        if kept == "missing":
            return path.unlink()
        if kept == "earlier form":  # before the program noted whether a payment was sent, and what an answer had passed
            text = _earlier(text)
        elif kept == "damaged":
            text = text[:len(text) // 2]
        elif kept == "of another order":
            offer, _ = self._offer(name, job.seller, (DAY, DAY), self.chain.block_time() - 60, False)
            text = self._record(name, offer, False).to_json()
        elif kept == "behind":  # from a backup made before the payment
            job.record.payment_sent, job.record.fund_tx = False, None
            text = job.record.to_json()
        elif kept == "twice":
            write_private(self.path("staged" if name != "staged" else "direct", order), text)
        write_private(path, text)

    def of_another_wallet(self) -> str:
        """A record of somebody else's order in the same folder, as when folders were put together by hand. It is no order of this buyer."""
        self._number += 1
        me, self.buyer = self.buyer, Account.create()
        try:
            offer, _ = self._offer("market", self.sellers[0], (DAY, DAY), self.chain.block_time() + DAY, False)
            record = self._record("market", offer, True)
        finally:
            self.buyer = me
        write_private(self.path("market", record.order_id), record.to_json())
        return record.order_id

    def _never_paid(self, wishes: list) -> list[Note]:
        made, now = [], self.chain.block_time()
        for name, case, _ in wishes:
            self._number += 1
            seller, (state, why, known) = self.sellers[self._number % len(self.sellers)], NEVER_PAID[case]
            elsewhere = to_checksum_address("0x" + "e" * 40) if case == "another contract" else None
            offer, amount = self._offer(name, seller, (DAY, DAY), now - 60 if case.startswith("expired") else now + 30 * DAY, False,
                                        elsewhere)
            record = self._record(name, offer, case not in ("not sent",))
            if case in ("gone from the chain", "another contract"):
                record.fund_tx = "0x" + secrets.token_hex(32)
            text = record.to_json()
            if case == "expired, earlier form":
                text = _earlier(text)
            elif case == "damaged":
                text = text[:len(text) // 3]
            elif case == "twice":
                write_private(self.path("staged" if name != "staged" else "direct", record.order_id), text)
            write_private(path := self.path(name, record.order_id), text)
            if case == "damaged":  # an old one: nobody can still pay for its quote
                os.utime(path, (time.time() - DAY,) * 2)
            made.append(Note(record.order_id, offer.escrow, KINDS[name][0], "market" if KINDS[name][1] else "direct", seller.address, offer.terms.model,
                             (name, case, "kept"), state, "None", why, 0 if state == "unpaid" else None, at_most=amount if known else None))
        return made


@dataclass
class _Job:
    note: Note
    offer: object
    record: object
    seller: object
    input: int
    output: int
    confirmed: int  # by the buyer while reading, only where that is possible

    @property
    def counted(self) -> int:
        """Of the answer, by a buyer who disagrees: less than the seller says, not less than was confirmed."""
        return (self.confirmed + self.output) // 2


def _earlier(text: str) -> str:
    said = json.loads(text)
    return json.dumps({k: v for k, v in said.items() if k not in ("payment_sent", "delivery_ok", "instead_of")})


# -- a whole history ----------------------------------------------------------------------------------------------
FIXED = [("market", "claimed", "kept"), ("direct", "rejected, collected", "kept"), ("market", "confirmed", "missing"), ("direct", "confirmed", "damaged"),
         ("node", "rejected", "kept"), ("direct", "given back", "kept"), ("market", "perhaps paid", "kept"), ("direct", "overdue", "kept"),
         ("market", "confirmed", "earlier form"), ("direct", "confirmed", "earlier form"), ("node", "rejected, kept", "kept"), ("direct", "not sent", "kept"),
         ("market", "expired", "kept"), ("direct", "expired, earlier form", "kept"), ("market", "damaged", "kept"), ("node", "gone from the chain", "kept"),
         ("direct", "another contract", "kept"), ("market", "rejected", "of another order"), ("market", "confirmed", "twice"), ("direct", "twice", "kept"),
         ("market", "given back, kept", "kept"), ("node", "confirmed, seller kept", "kept"), ("market", "confirmed", "behind"), ("direct", "funded", "kept"),
         ("market", "delivered", "kept"), ("node", "funded", "missing"), ("direct", "delivered", "damaged")]
BY_USE = [("metered-market", "claimed", "kept"), ("metered", "rejected, collected", "kept"), ("staged-market", "disputed", "kept"),
          ("staged", "disputed", "kept"), ("metered-market", "disputed", "kept"), ("metered", "given back", "kept"), ("staged-market", "rejected", "kept"),
          ("staged-market", "confirmed", "missing"), ("metered", "confirmed", "damaged"), ("staged", "overdue", "kept"), ("metered-market", "perhaps paid", "kept"),
          ("staged-market", "rejected, kept", "kept"), ("staged", "not sent", "kept"), ("metered", "expired", "kept"), ("staged-market", "damaged", "kept"),
          ("metered-market", "funded", "kept"), ("staged-market", "delivered", "kept")]
PLAIN_FIXED = [("market", "confirmed"), ("direct", "confirmed"), ("node", "confirmed"), ("market", "rejected"), ("direct", "rejected"), ("market", "given back")]
PLAIN_BY_USE = [("staged-market", "confirmed"), ("metered-market", "confirmed"), ("staged", "confirmed"), ("metered", "confirmed"), ("staged-market", "rejected"),
                ("metered", "rejected"), ("metered-market", "given back")]


def wishes(fixed: int = 104, by_use: int = 54) -> list[tuple[str, str, str]]:
    """So many orders of each way to pay, mixed: every special case once, if there is room, among ordinary ones."""
    def some(count: int, special: list, plain: list) -> list:
        ordinary = [(*plain[n % len(plain)], "kept") for n in range(max(0, count - len(special)))]
        return ordinary[::2] + special[:count] + ordinary[1::2]

    one, other = some(fixed, FIXED, PLAIN_FIXED), some(by_use, BY_USE, PLAIN_BY_USE)
    # Mixed evenly: each at its place between 0 and 1.
    places = [((n + 0.5) / len(many), w) for many in (one, other) for n, w in enumerate(many)]
    return [w for _, w in sorted(places, key=lambda p: p[0])]


def main() -> None:
    """The same with the classes of another version, which this program finds by its PYTHONPATH: what to do comes as JSON, the notes go back."""
    said = json.loads(sys.stdin.read())
    world = World(said["rpc"], Deployment.load(Path(said["deployment"])), Path(said["home"]))
    world.add(tuple(w) for w in said["wishes"])
    print(json.dumps({"minted": world.minted, "notes": [asdict(n) for n in world.notes]}))


if __name__ == "__main__":
    main()
