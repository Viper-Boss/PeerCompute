"""The buyer's trading hall: the steps of `market buy`, one at a time, for a page in the browser.

It decides nothing by itself. Asking for a quote and reserving cost nothing; money is locked only by `pay`, which
names the exact amount; nothing is ever confirmed or rejected without a request that says so. Keys, questions and
answers stay in the private folder of the buyer and in this program. They are in no report and no log.
"""

import logging
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Query
from pydantic import BaseModel, ConfigDict, Field

from . import adaptive, casefile, comparison, disputes, failover, losslimit, negotiation, pace, payment, sampling, selection, settlement, wallet
from . import review as reviewing
from . import market as trading
from .advice import advise
from .api import Requests, Wish
from .buyer import BuyerError, BuyerService, LossUnknown, OverLossLimit, Purchase, SavedAnswer, UnusableRecord, require_all_known, stored_purchase
from .chain import UNREACHABLE, ChainError, MarketChain, NotSigned
from .exposure import BuyerLimit
from .history import SIZES, History
from .market import Entry
from .performance import summary
from .protocol import NOT_PROOF, Offer, PricedOffer, digest, fee_on
from .rebuild import Rebuild
from .relay import Relay
from .statement import Statements
from .tape import Tape
from .webui import BLOCKED, UNDER_WAY, UNREACHED, Problem, Yes, explain, label, new_app, of_payment, unpaid

log = logging.getLogger("peercompute.hall")
MAX_DRAFTS, MAX_ORDERS = 20, 100
STAGED_CHECKS = 300  # of the 1000 in the published result, so that nobody waits long
KEEP = 8  # seconds for which the answers of the sellers are used again
Amount = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,30}$")]  # base units, as text: browsers round large numbers
OrderId = Annotated[str, Field(pattern=r"^0x[0-9a-f]{64}$")]
DONE = {"confirm": "Settled", "reject": "Rejected", "refund": "Refunded"}


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PickWanted(Body):
    model: str = Field("", max_length=80)
    budget: Amount | None = None
    max_seconds: int | None = Field(None, ge=1, le=86400)
    allow_unmeasured: bool = False
    instead_of: OrderId | None = None  # only offers of other sellers, and only once that order has ended
    prefer_certified: bool = True
    fresh: bool = False


class ReviewWanted(Body):
    listing: str = Field(max_length=200)


class DisputeWanted(Body):
    entry: Literal["answer", "rejection-withdrawal"]
    text: str = Field(min_length=1, max_length=disputes.MAX_TEXT)
    with_answer: bool = False  # keep the received answer next to the text, to show both to a reviewer
    agreed: Yes


class FilesWanted(Body):
    files: list[dict] = Field(min_length=1, max_length=casefile.MAX_FILES)


class EvidenceWanted(Body):
    with_answer: bool = False


class CheckWanted(Body):
    seed: int = Field(sampling.SEED, ge=0, lt=2**53)


class CutWanted(Body):
    cut: bool


class QuoteWanted(Body):
    listing: str = Field(max_length=200)
    revision: int = Field(ge=1)
    budget: Amount
    instead_of: OrderId | None = None
    haggle: bool = False  # bid for less first, never above the budget


class StreamWanted(Body):
    key: str = Field(pattern=r"^[0-9a-zA-Z-]{16,64}$")  # made by the page for each question, so that two clicks are one order
    listing: str = Field(max_length=200)
    prompt: str = Field(min_length=1)
    max_chars: int = Field(ge=1, lt=2**32)
    max_spend: Amount
    stop_at: Amount | None = None
    preview: bool = False
    shown: list[dict] | None = Field(None, min_length=2, max_length=2)  # model and prices as the page got them, compared with what holds now
    step: int = Field(ge=0, lt=2**32)  # of the rule the page showed: 0 for the earlier one, without confirmations
    agreed: Yes


class LimitWanted(Body):
    most: str | None = Field(pattern=rf"^({losslimit.AMOUNT})$")  # null: no limit any more
    silent: bool = True


class ExposureWanted(Body):
    listing: str = Field(max_length=200)
    revision: int = Field(ge=1)
    input: int = Field(ge=0, lt=2**32)
    output: int = Field(ge=1, lt=2**32)


class LowerWanted(Body):
    stop_at: Amount


class StreamAction(Body):
    agreed: Yes
    cost: str | None = Field(None, pattern=r"^[0-9]{1,30}$")


class PayWanted(Body):
    amount: Amount  # what the page showed; anything else than the signed quote is refused
    prompt: str = Field(min_length=1)
    max_tokens: int = Field(ge=1)
    temperature_milli: int = Field(0, ge=0, le=2000)
    seed: int = Field(0, ge=0, lt=2**32)
    agreed: Yes
    order: OrderId | None = None  # as the page showed it: finds the payment even if this program was started anew since
    new_seller: str | None = Field(None, max_length=42)  # to replace an order, the page repeats whom the user agreed to


class ActionWanted(Body):
    amount: Amount
    agreed: Yes
    without_answer: bool = False


class WalletAnswer(Body):
    """What the person in front of the simulated wallet does. The wallet checks it, not the hall."""

    id: str = Field(default="", max_length=64)
    mark: str = Field(default="", max_length=64)
    agreed: bool = False
    account: int | None = Field(default=None, ge=0, le=1)
    chain: int | None = Field(default=None, ge=1)


@dataclass
class Draft:
    """A signed quote that was not paid yet. Kept in memory: after a restart a new quote is asked for."""

    id: str
    entry: Entry
    service: BuyerService
    offer: Offer
    priced: PricedOffer | None
    budget: int
    info: dict
    state: str = "quoted"  # quoted, reserved, paying, paid, failed, cancelled
    held_until: int | None = None
    trouble: Problem | None = None
    instead_of: failover.Standing | None = None
    question: str = field(default="", repr=False)  # once it is about to be paid
    answered: set[str] | None = None  # the earlier orders with this question that were over then
    paid_out: bool | None = None  # after a failure: whether money may have moved
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def order_id(self) -> str:
        return digest(self.offer.quote, self.service.escrow)


@dataclass(frozen=True)  # replaced and never changed, so whoever has got one has what was true at one moment
class Job:
    phase: str
    trouble: Problem | None = None
    about: dict = field(default_factory=dict)  # to show it while, or if, there is no record of a payment
    offer: tuple | None = None  # its contract and until when its quote can be paid
    started: float = field(default_factory=time.monotonic)


def _charged(order) -> int:
    """What an order with a fixed price has cost, once it is over."""
    return {"Settled": order.amount, "Rejected": order.amount // 2}.get(order.state, 0)


def _shown(terms) -> dict:
    return {k: label(v) if isinstance(v, str) else v for k, v in terms.model_dump().items()}


class Hall:
    def __init__(self, chain: MarketChain, home: Path, client=None, trust=None, evidence=(), workers: int = 8,
                 relay: Relay | None = None):
        self.chain, self.home, self.client, self.trust, self.evidence = chain, home, client, trust, evidence
        self.address = chain.account.address
        self.wallet = chain.account if isinstance(chain.account, wallet.WalletAccount) else None
        self.fees = Rebuild(chain)
        self.history = History(chain, self.address, home)
        self.statements = Statements(chain, self.history, home)
        self.jobs: dict[str, Job] = {}
        self._drafts: dict[str, Draft] = {}
        self._lock, self._order_locks = threading.Lock(), {}
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="hall")
        self._look_lock, self._seen = threading.Lock(), None
        self._check_lock = threading.Lock()
        self._asking = threading.Lock()  # so that two ways to pay for one question do not overlook each other
        self._closed_at: dict[tuple[str, str], int] = {}
        self.relay = relay  # the simulated passing on of listings, if it is switched on
        self.streams = Requests(chain, home, client=client, trust=trust, evidence=evidence, relay=relay)

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        self.streams.close()
        if self.relay is not None:
            self.relay.close()

    def _service(self, contract) -> BuyerService:
        return BuyerService(contract, self.home, client=self.client)

    # -- looking ------------------------------------------------------------------------------------
    def state(self) -> dict:
        with self._lock:
            drafts = [d for d in self._drafts.values() if d.state in ("quoted", "reserved", "paying")]
        return {
            "address": self.address, "balance": str(self.chain.balance(self.address)), "now": self.chain.now(),
            "drafts": [self._draft_view(d) for d in drafts], "not_proof": NOT_PROOF,
        }

    def _look(self, fresh: bool = True) -> dict:
        """What the sellers of this computer say now, or said a moment ago: typing a filter must not flood them."""
        with self._look_lock:
            if fresh or self._seen is None or time.monotonic() - self._seen[0] > KEEP:
                report = comparison.compare(self.chain, self._service(self.chain), trust=self.trust, evidence=self.evidence,
                                            relay=self.relay)
                self._seen = time.monotonic(), report
            return self._seen[1]

    def pick(self, wanted: PickWanted) -> dict:
        """The offers that fit, best first, and the others with the reason. Asks for no quote and pays nothing."""
        old = self._ended(wanted.instead_of) if wanted.instead_of else None
        wish = selection.Wish(wanted.model.strip(), wanted.budget and int(wanted.budget), wanted.max_seconds,
                              wanted.allow_unmeasured, old and old.seller, wanted.prefer_certified)
        report = self._look(wanted.fresh)
        found = selection.select(report["rows"], wish, int(time.time()), report["block"], report["unpriced"])
        shown = self.market(report)
        rows = {row["node"]: row for row in shown.pop("rows")}
        mine = self._measured(rows)
        for row in rows.values():
            row.update({"measured": None, "pace": None, **mine.get(row["node"], {})})
        return {**shown, "total": len(report["rows"]) + len(report["unpriced"]), "quotes": "none yet",
                "rows": [{**rows[v["node"]], "pick": v} for v in found["chosen"] if v["node"] in rows],
                "excluded": [{"model": label(rows[v["node"]]["terms"]["model"]) if v["node"] in rows else None,
                              "relay": rows.get(v["node"], {}).get("relay"), "queue": rows.get(v["node"], {}).get("queue"), **v}
                             for v in found["excluded"]]}

    def _measured(self, rows: dict[str, dict]) -> dict[str, dict]:
        """How fast the answers came that this buyer read here, by listing and only of the model listed there now.
        Nobody else's figures are in it. `pace` compares them with what the seller says of the same day."""
        found: dict[str, list] = {}
        for buyer in self.streams.buyers.values():
            dated = []
            with suppress(OSError):  # the market is there without them, too
                dated = buyer.dated()
            for at, order_id in sorted(dated, reverse=True)[:50]:
                try:
                    stream = buyer.record(order_id)
                except BuyerError:
                    continue
                if stream and stream.listing in rows and _shown(stream.offer.terms) == rows[stream.listing]["terms"] \
                        and stream.end and (stream.first_ms is not None or stream.speed):
                    # The file changes again with every decision about the order, perhaps days after the answer.
                    found.setdefault(stream.listing, []).append(
                        (min(at, stream.end.receipt.completedAt), stream.first_ms, stream.speed, stream.offer.terms.backend == "simulated"))
        return {ref: {
            "measured": {**summary([s[1:3] for s in seen], int(max(s[0] for s in seen))), "answers": len(seen),
                         "simulated": any(s[3] for s in seen)},
            "pace": pace.judge([s[:3] for s in seen], rows[ref].get("streaming"))} for ref, seen in found.items()}

    # -- the simulated passing on of listings --------------------------------------------------------
    def _confirmed(self, service: BuyerService, entry: Entry) -> None:
        if self.relay is not None:
            self.relay.require(service, entry)

    def cut(self, cut: bool) -> dict:
        """SIMULATED. Orders already made are not touched."""
        if self.relay is None:
            raise Problem("no_relay", "没有开启挂牌转发模拟。请用 --simulate-segments 启动交易大厅。")
        self.relay.set_cut(cut)
        with self._look_lock:
            self._seen = None
        return self.relay.summary(trading.read_board(self.chain)[0])

    def review(self, wanted: ReviewWanted) -> dict:
        """Why one listing has its score. No seller is asked."""
        return reviewing.review(self.chain, wanted.listing, trust=self.trust, evidence=self.evidence)

    # -- appeals, apart from settlement -------------------------------------------------------------
    def dispute(self, order_id: str) -> dict:
        """The public entries about one of the buyer's orders, with a fixed price or paid by use."""
        if self._by_use(order_id) is None:
            self._record(order_id)
        return disputes.public_view(self.chain, order_id, self.trust)

    def _held(self, order_id: str) -> casefile.Held:
        stream = self._by_use(order_id)
        return casefile.of_stream(stream) if stream is not None else casefile.of_purchase(self._record(order_id)[0])

    def case(self, order_id: str) -> dict:
        """Everything about one order that matters in a disagreement. The seller's console shows the same."""
        return casefile.view(self.chain, order_id, "buyer", self.address, self._held(order_id), self.home, self.trust)

    def case_evidence(self, order_id: str, wanted: EvidenceWanted) -> dict:
        return casefile.evidence(self.chain, order_id, self._held(order_id), self.home, wanted.with_answer)

    def _by_use(self, order_id: str):
        try:
            return self.streams.of(order_id)
        except Problem:
            return None

    def enter(self, order_id: str, wanted: DisputeWanted) -> dict:
        stream, output = self._by_use(order_id), None
        if stream is not None:
            if wanted.with_answer:
                if stream.end is None or stream.problems:
                    raise Problem("no_answer", "本机没有通过校验的结果，不能附上。")
                output = stream.text, stream.end.output_salt
            done = disputes.submit(self.chain, self.home, wanted.entry, order_id, wanted.text,
                                   **({"output": output} if "with_answer" in wanted.model_fields_set else {}))
            return self.dispute(order_id) | {"already": done["already"]}
        purchase, service = self._record(order_id)
        if wanted.with_answer:
            saved = SavedAnswer.of(purchase)
            if not (saved and saved.viewable):
                raise Problem("no_answer", "本机没有通过校验的结果，不能附上。")
            output = purchase.delivery.output, purchase.delivery.output_salt
        done = disputes.submit(service.chain, self.home, wanted.entry, order_id, wanted.text,
                               **({"output": output} if "with_answer" in wanted.model_fields_set else {}))
        return self.dispute(order_id) | {"already": done["already"]}

    def stream(self, wanted: StreamWanted) -> dict:
        """One question, paid by use, with the limits the page showed. The same key again finds the same order. Another key
        gets no second order for a question that is still with a seller, unlike a program that says so with its keys."""

        def paying() -> str | None:
            return next((d.order_id for d in list(self._drafts.values())
                         if d.state == "paying" and failover.same_question(d.question, wanted.prompt)), None)

        wish = Wish(wanted.prompt, max_spend=int(wanted.max_spend), max_chars=wanted.max_chars, listing=wanted.listing, billing="metered",
                    step=wanted.step, preview=wanted.preview, shown=wanted.shown and tuple(wanted.shown),
                    stop_at=wanted.stop_at and int(wanted.stop_at))
        with self._asking:
            self.streams.begin(wanted.key, wish, once=paying)
        return self.streams.progress(wanted.key)

    def check(self, seed: int) -> dict:
        """The simulated study of spot checks. It looks at no seller, and nothing here keeps or uses the result."""
        with self._check_lock:  # one at a time
            return sampling.study(seed)

    def staged_check(self) -> dict:
        """The simulated comparison of fixed and staged checks, with its first blind checks only. Nothing uses it."""
        with self._check_lock:
            return adaptive.study(checks=STAGED_CHECKS)

    def market(self, report: dict | None = None) -> dict:
        """Asks the listed sellers of this computer how they are. No quote, no key and no money is involved."""
        report = report or self._look()
        board = trading.read_board(self.chain)[0]
        listed = {e.ref: e for e in board if e.listing}
        rows = []
        for row in comparison.exact(report)["rows"]:
            listing = listed[row["node"]].listing if listed.get(row["node"]) else None
            if listing is None:  # withdrawn at this very moment
                continue
            seller, _, name = row["node"].partition("/")
            rows.append({**row, "seller": seller, "name": label(name), "terms": _shown(listing.terms),
                "delivery_window": listing.delivery_window, "review_window": listing.review_window})
        return {"rows": rows, "relay": self.relay and self.relay.summary(board), "block": report["block"], "timestamp": report["timestamp"],
                "without_a_price": report["without_a_price"], "observed_at": int(time.time())}

    # -- from a quote to the payment ----------------------------------------------------------------
    def quote(self, wanted: QuoteWanted) -> dict:
        """A signed quote, checked against the listing and the budget. No slot is taken and nothing is sent to the
        chain."""
        old = self._ended(wanted.instead_of) if wanted.instead_of else None
        self._require_certain()
        entry, budget = trading.at_revision(self.chain, wanted.listing, wanted.revision), int(wanted.budget)
        if old and entry.seller == old.seller:
            raise failover.Blocked("same_seller", old.order)
        service = self._service(self.chain.settling(entry.listing.market))
        require_all_known(self.chain, service.home, service.address)
        self._confirmed(service, entry)
        priced = None
        if entry.listing.pricing:
            if wanted.haggle:
                priced, _ = negotiation.negotiate(service, entry, budget, Tape(service.chain))
                if priced is None:
                    raise Problem("no_agreement", "双方的价格范围没有谈拢，没有成交，也没有付款。")
            else:
                priced = negotiation.request_priced(service, entry, budget, Tape(service.chain))
        offer = priced.offer if priced else service.request_offer(entry.listing.url, budget, entry.seller)
        trading.check_against_listing(offer, entry, priced)
        info = service.info(entry.listing.url)
        if not isinstance(info.get("reservations"), dict):
            raise Problem("old_seller", "卖家的程序版本太旧，不能预留名额，没有付款。")
        draft = Draft(secrets.token_urlsafe(9), entry, service, offer, priced, budget, info, instead_of=old)
        with self._lock:
            for old in [d for d in self._drafts.values() if d.state in ("quoted", "failed", "cancelled")]:
                del self._drafts[old.id]
            if len(self._drafts) >= MAX_DRAFTS:
                self._drafts = {i: d for i, d in self._drafts.items() if d.state in ("reserved", "paying")}
            self._drafts[draft.id] = draft
        return self._draft_view(draft)

    def _draft(self, draft_id: str) -> Draft:
        with self._lock:
            draft = self._drafts.get(draft_id)
        if draft is None:
            raise Problem("no_draft", "这份报价已不在了。如果点过付款，请先在“我的订单”里核对；没有的话，请重新获取报价。", 404)
        return draft

    def draft(self, draft_id: str) -> dict:
        return self._draft_view(self._draft(draft_id))

    def _draft_view(self, d: Draft) -> dict:
        quote, costs = d.offer.quote, trading.costs(d.service.chain, d.offer.quote.amount)
        left = d.held_until and max(0, d.held_until - int(time.time()))
        pricing = trading.price_view(d.entry)
        return {
            "id": d.id, "state": d.state, "order": d.order_id, "listing": d.entry.ref, "revision": d.entry.revision,
            "seller": d.entry.seller, "model": label(d.offer.terms.model), "price": str(quote.amount),
            "budget": str(d.budget), "fee": str(costs["maintenance_fee"]), "seller_net": str(costs["seller_net"]),
            "if_rejected": {k: str(v) for k, v in costs["if_you_reject"].items()},
            "pricing": {k: str(v) if k in trading.PRICES and v is not None else v
                        for k, v in pricing.items()},
            "price_block": d.priced and d.priced.tag.block, "list_price": d.priced and str(d.priced.tag.listAmount),
            "expires_in": max(0, quote.expiresAt - d.service.chain.now()), "held_for": left,
            "delivery_window": quote.deliveryWindow, "review_window": quote.reviewWindow,
            "max_prompt_chars": d.offer.terms.max_prompt_chars, "max_output_tokens": d.offer.terms.max_output_tokens,
            "schedule": comparison.schedule(d.info, int(time.time())),
            "trouble": d.trouble and {"error": d.trouble.code, "message": d.trouble.message}, "may_be_paid": d.paid_out,
            "instead_of": d.instead_of and {"order": d.instead_of.order, "seller": d.instead_of.seller,
                                            "amount": str(d.instead_of.amount), "back": str(d.instead_of.back)},
            **losslimit.compare(self.home, quote),
        }

    def set_limit(self, wanted: LimitWanted) -> dict:
        """The most one order may cost this buyer in a dispute. Orders that are paid already go on as they are."""
        losslimit.save(self.home, None if wanted.most is None else BuyerLimit(int(wanted.most), wanted.silent))
        return losslimit.view(self.home)

    @contextmanager
    def _within_limit(self, draft: Draft):
        """Over the own limit nothing is paid. Then the seller need not keep the slot, and this quote gets no other."""
        try:
            draft.service.require_loss_limit(draft.offer.quote)
            yield
        except (OverLossLimit, LossUnknown) as error:
            if draft.state == "reserved":
                with suppress(BuyerError, ConnectionError):
                    draft.service.release(draft.entry.listing.url, draft.order_id)
                draft.state, draft.trouble, draft.paid_out = "failed", explain(error), False
            raise

    def _require_certain(self) -> None:
        """No price is asked for and no slot is taken for an order that would be refused at the end, see payment.py."""
        self.streams.require_list()
        payment.require_certain(self.chain, self.home, failover.Blocked)

    def reserve(self, draft_id: str) -> dict:
        """The seller keeps a slot for a short time. Still nothing on the chain. Again: the same reservation."""
        draft = self._draft(draft_id)
        with draft.lock:
            if draft.state not in ("quoted", "reserved"):
                raise Problem("not_open", "这份报价已经用过或取消了。")
            self._require_certain()
            with self._within_limit(draft):
                self._confirmed(draft.service, draft.entry)
                got = draft.service.reserve(draft.entry.listing.url, draft.offer)
            draft.state, draft.held_until = "reserved", got.expiresAt
        return self._draft_view(draft)

    def cancel(self, draft_id: str) -> dict:
        """Before the payment. Sends nothing to the chain; the slot is given back, or ends by itself."""
        draft = self._draft(draft_id)
        with draft.lock:
            if draft.state in ("paying", "paid"):
                raise Problem("too_late_to_cancel", "已经开始付款，不能取消。请在“我的订单”里查看。")
            if draft.state == "reserved":
                try:
                    draft.service.release(draft.entry.listing.url, draft.order_id)
                except (BuyerError, ConnectionError):
                    pass
            draft.state = "cancelled"
        with self._lock:
            self._drafts.pop(draft_id, None)
        return {"cancelled": True, "paid": False}

    def pay(self, draft_id: str, wanted: PayWanted) -> dict:
        """The one place that locks money. A second click, and any later one, finds the draft taken."""
        if wanted.order and draft_id not in self._drafts and stored_purchase(self.home, wanted.order) is not None:
            return {"order": wanted.order, "already": True}
        draft = self._draft(draft_id)
        quote, terms = draft.offer.quote, draft.offer.terms
        with draft.lock:
            if wanted.order is not None and wanted.order != draft.order_id:
                raise Problem("other_order", "订单号与这份报价不一致。本次没有提交付款，请先核对原单。")
            if draft.state in ("paying", "paid"):
                return {"order": draft.order_id, "already": True}
            if draft.state != "reserved":
                raise Problem("not_reserved", "请先预留名额，再确认付款。")
            if int(wanted.amount) != quote.amount or quote.amount > draft.budget:
                raise Problem("other_amount", "金额与报价不一致，没有付款。请重新核对。")
            if draft.instead_of and wanted.new_seller != quote.seller:
                raise Problem("new_seller", "换卖家需要你确认新的卖家，没有付款。")
            if len(wanted.prompt) > terms.max_prompt_chars or wanted.max_tokens > terms.max_output_tokens:
                raise Problem("too_long", "问题或输出长度超过卖家允许的上限，没有付款。")
            if quote.expiresAt <= draft.service.chain.now():
                raise Problem("expired", "报价已过期，没有付款。请重新获取报价。")
            if draft.held_until <= time.time():
                raise Problem("reservation_over", "预留已结束，没有付款。请重新获取报价。")
            # `fund` asks both again under its lock. Here they only give a quick answer, before the wallet is asked.
            self._require_certain()
            with self._within_limit(draft):
                self._guard(draft, wanted.prompt, draft.order_id)
            with self._asking:
                if not draft.instead_of:
                    draft.answered = payment.answered(self.chain, self.home, wanted.prompt, failover.Blocked)
                    self.streams.require_other_question(wanted.prompt)
                draft.state, draft.question = "paying", wanted.prompt
            self.jobs[draft.order_id] = Job("paying", about={
                "amount": str(quote.amount), "seller": quote.seller, "model": label(terms.model)}, offer=(draft.service.chain, quote.expiresAt))
        self._pool.submit(copy_context().run, self._run, draft, wanted)  # with the context, see offline.py: BEGUN
        return {"order": draft.order_id, "already": False}

    def _run(self, draft: Draft, wanted: PayWanted) -> None:
        service, order_id = draft.service, draft.order_id

        def last_look() -> None:
            trading.recheck(service, draft.entry, draft.offer, draft.priced)
            self._confirmed(service, draft.entry)

        lock, asked = self.home / "orders" / ".lock", False

        def pay() -> Purchase:
            nonlocal asked
            with payment.only_once(self.chain, self.home, wanted.prompt, failover.Blocked, order_id, draft.answered):
                wallet.agree(service.chain, draft.offer, lock, draft.held_until - time.time())
                asked = True
                return service.fund(
                    draft.entry.listing.url, draft.offer, wanted.prompt, wanted.max_tokens, wanted.temperature_milli,
                    wanted.seed, reserve=True,
                    before_payment=last_look,
                    guard=lambda new: self._guard(draft, wanted.prompt, new),
                    instead_of=draft.instead_of and draft.instead_of.order)

        try:
            try:
                purchase = pay()
            except (NotSigned, failover.Blocked):
                if not asked:
                    with suppress(BuyerError, ChainError, *UNREACHABLE):
                        service.release(draft.entry.listing.url, order_id)
                raise
        except BaseException as error:
            wallet.take_back(service.chain, lock, order_id, error)
            draft.trouble = unpaid(explain(error))
            # `fund` removes the record if it is certain that nothing was paid. Otherwise the order list has it.
            draft.paid_out = (self.home / "orders" / f"{order_id}.json").exists()
            draft.state = "failed"
            self.jobs[order_id] = Job("failed", draft.trouble, self.jobs[order_id].about, self.jobs[order_id].offer)
            log.warning("payment stopped: %s", draft.trouble.code)
            return
        draft.state = "paid"
        self._collect(service, purchase)

    def _collect(self, service: BuyerService, purchase: Purchase) -> None:
        order_id = purchase.order_id
        self.jobs[order_id] = Job("working")
        try:
            verdict = service.collect(purchase, wait=min(purchase.offer.quote.deliveryWindow + 30, 3600))
            self.jobs[order_id] = Job("received") if verdict.ok else Job(
                "failed", Problem("bad_answer", "收到的结果没有通过校验，因此不显示。钱还锁着，由你决定下一步。"))
        except BaseException as error:
            self.jobs[order_id] = Job("failed", explain(error))
            log.warning("no answer yet: %s", self.jobs[order_id].trouble.code)

    # -- orders -------------------------------------------------------------------------------------
    def orders(self) -> dict:
        """From the private records and the chain, so also those of an earlier start or of the command line."""
        # The work first: a payment that is made meanwhile has its record by the time the folder is read.
        work = [i for i, job in list(self.jobs.items())[::-1] if job.about or job.phase == "working"]
        names, look = self._newest(), payment.Look(self.home)
        found, gone = [], 0
        for order_id in [i for i in work if i not in names] + names:
            if len(found) == MAX_ORDERS:
                break
            try:
                found.append(self.order(order_id, look))
            except Problem as error:
                if error.code != "no_record":
                    raise
                gone += 1  # removed since the folder was read, and nobody here works on it
        counted = self.streams.counted()  # `market api` buys at a fixed price, too, and its requests are in `used` of the orders by use
        found = [o | {"counted": None if counted is None else o["order"] in counted} for o in found]
        return {"orders": found, "total": len({*work, *names}) - gone, "allowances": look.allowances(self.chain)}

    def _newest(self) -> list[str]:
        """The orders on record, the one that was changed last first. A folder that cannot be read is not one without orders."""
        if (on_record := payment.records(self.home, "orders")) is None:
            raise Problem("records_unread", "本机的订单文件夹现在读不了，不能列出订单。这不表示没有订单，也不表示没有付款。", 503)
        dated = []
        for path in on_record:
            try:
                dated.append((path.stat().st_mtime, path.stem))
            except OSError:  # gone or not readable, which `order` finds out. If it is there, it must not get lost below the limit
                dated.append((float("inf"), path.stem))
        return [order_id for _, order_id in sorted(dated, reverse=True)]

    def _record(self, order_id: str) -> tuple[Purchase, BuyerService]:
        purchase = stored_purchase(self.home, order_id)
        if purchase is None:
            raise Problem("no_record", "本机没有这笔订单的记录。", 404)
        contract = self.chain.settling(purchase.offer.escrow)
        if contract is None:
            raise Problem("other_chain", "这笔订单属于另一条测试链。")
        service = self._service(contract)
        try:
            return service.load(order_id), service
        except UnusableRecord:
            raise
        except BuyerError:  # removed since the look above, because the payment was refused
            raise Problem("no_record", "本机没有这笔订单的记录。", 404) from None

    # -- another seller, after the first order has ended ---------------------------------------------
    def _standing(self, order_id: str) -> failover.Standing:
        if (self.home / "orders" / f"{order_id}.json").exists():
            return failover.standing(self.chain, self.home, order_id)
        if payment.records(self.home, "orders") is None:  # it may have been paid all the same
            raise failover.Blocked("records_unread")
        job = self.jobs.get(order_id)
        if not job or not job.about or job.phase != "failed":
            raise failover.Blocked("no_record" if not job else "in_progress", order_id)
        # The record was removed because it was certain that nothing had been paid.
        return failover.Standing(order_id, "never_paid", "None", job.about["seller"], int(job.about["amount"]))

    def _ended(self, order_id: str) -> failover.Standing:
        found = self._standing(order_id)
        if not found.ended:
            raise failover.Blocked(found.code, order_id, found.wait)
        return found

    def _guard(self, draft: Draft, question: str, new_order: str) -> None:
        old = draft.instead_of and draft.instead_of.order
        failover.guard(draft.service.chain, self.home, question, draft.offer.quote.seller, new_order, old,
                       removed=bool(old) and not (self.home / "orders" / f"{old}.json").exists())

    def switch(self, order_id: str) -> dict:
        """Whether this question may go to another seller now, and if not, what to do about the first order."""
        found = self._standing(order_id)
        purchase = failover.record(self.home, order_id) if found.ended else None
        view = {"order": order_id, "allowed": found.ended, "code": found.code, "state": found.state,
                "seller": found.seller, "amount": found.amount and str(found.amount), "wait": found.wait,
                "back": None if found.back is None else str(found.back),
                "message": None if found.ended else BLOCKED[found.code]}
        if purchase:  # the buyer's own words, for the buyer's own page, once no other seller can still answer them
            view |= {"model": label(purchase.offer.terms.model), "question": purchase.sent.prompt,
                     "max_tokens": purchase.sent.request.maxTokens}
        return view

    def _never_paid(self, order_id: str, job: Job, look: payment.Look) -> dict:
        """Without a record nothing was paid. A payment that is about to be made has one."""
        (contract, until), working = job.offer or (None, 0), job.phase == "paying"
        try:
            now = contract and contract.block_time()
        except (ChainError, *UNREACHABLE):
            now = None
        return payment.before(look, order_id, int(job.about["amount"]), contract=contract, expires_at=until, now=now, working=working,
                              code=job.trouble and job.trouble.code)

    def _unreadable(self, order_id: str, error: Exception, look: payment.Look) -> dict:
        return {"order": order_id, "state": "unusable", "actions": [], "trouble": explain(error).message, "payment": self._unusable(order_id, look)}

    def _unusable(self, order_id: str, look: payment.Look) -> dict:
        """The record cannot be read, but the chain may know the order."""
        with suppress(ChainError, *UNREACHABLE):
            for contract in self.chain.contracts():
                if (order := contract.order(order_id)).state != "None":
                    return payment.after(look, contract, order_id, order, contract.block_time(), charged=_charged(order), read=False, code="bad_record")
        return payment.cannot_be_asked(order_id, code="bad_record")

    def _sent(self, purchase: Purchase) -> bool | None:
        """Whether its payment was sent, by the record as it is now. None: nobody knows."""
        if purchase.payment_sent is not False:
            return purchase.payment_sent
        try:
            kept = stored_purchase(self.home, purchase.order_id)
        except UnusableRecord:
            return None
        return kept.payment_sent if kept else False  # removed, because nothing was sent

    def order(self, order_id: str, look: payment.Look | None = None, again: bool = True) -> dict:
        """In this order: the work, the chain, and whether the record says that a payment was sent. It is noted there before it is sent and
        before the work on it is over. An old record next to a newer look at the chain would say of a paid order that it was not."""
        look, job = look or payment.Look(self.home), self.jobs.get(order_id)
        try:
            purchase, service = self._record(order_id)
        except (Problem, UnusableRecord) as error:
            if isinstance(error, Problem) and error.code == "no_record":
                if job and job.phase == "working":  # it was paid, and somebody has taken its record away
                    return self._unreadable(order_id, error, look)
                if not job or not job.about:
                    raise
                paid = self._never_paid(order_id, job, look)
                if job.phase == "paying" and (not again or (self.home / "orders" / f"{order_id}.json").exists()):
                    if again:  # it was written since, so by now the payment may have been sent. Once more, and only once
                        return self.order(order_id, again=False)
                    return {"order": order_id, "state": "unknown", "actions": [], "answer": None, "phase": job.phase, **job.about,
                            "trouble": "这一单的记录时有时无，现在不能确认付款状态。请稍后刷新，不要重复付款。",
                            "payment": payment.cannot_be_asked(order_id, int(job.about["amount"]))}
                return {"order": order_id, "state": "unpaid", "actions": [], "answer": None, "phase": job.phase,
                        "trouble": job.trouble and job.trouble.message, **job.about, "payment": paid}
            return self._unreadable(order_id, error, look)
        quote, bps = purchase.offer.quote, service.chain.fee_bps
        answer = SavedAnswer.of(purchase)
        half = quote.amount // 2
        view = {
            "order": order_id, "seller": quote.seller, "model": label(purchase.offer.terms.model),
            "amount": str(quote.amount), "way": "market" if bps else "direct",
            "outcomes": {
                "confirm": {"back": "0", "seller": str(quote.amount - fee_on(quote.amount, bps)),
                            "fee": str(fee_on(quote.amount, bps))},
                "reject": {"back": str(quote.amount - half), "seller": str(half - fee_on(half, bps)),
                           "fee": str(fee_on(half, bps))},
                "refund": {"back": str(quote.amount), "seller": "0", "fee": "0"}},
            "answer": None if answer is None else "ready" if answer.viewable else "bad",
            "instead_of": purchase.instead_of,
            "phase": job.phase if job else None, "trouble": job.trouble.message if job and job.trouble else None,
        }
        try:
            # The time first: only if the chain does not know the order after the last moment to pay, it never will.
            now, order = service.chain.block_time(), service.order(order_id)
            busy, trouble = bool(job and job.phase in ("paying", "working")), job.trouble if job else None
            under_way = order.state in ("Funded", "Delivered") and service.chain.under_way(order_id, order.state)
            if order.state == "None":
                paid = payment.before(look, order_id, quote.amount, contract=service.chain, payment_sent=self._sent(purchase),
                                      expires_at=quote.expiresAt, now=now, record=True, working=busy, code=trouble and trouble.code)
            else:
                paid = payment.after(look, service.chain, order_id, order, now, charged=_charged(order), read=answer is not None, working=busy,
                                     under_way=under_way, code=None if trouble is None or trouble.unsure else trouble.code)
        except (ChainError, *UNREACHABLE):
            return view | {"state": "unknown", "actions": [], "trouble": UNREACHED,
                           "payment": payment.cannot_be_asked(order_id, quote.amount)}
        actions = [command.split()[1] for command, _ in advise(order, now, True, order.buyer == self.address).now]
        if order.state == "None":
            actions = []
            view["under_way"] = paid["state"] == "unknown"
        view["trouble"] = None if busy else of_payment(paid, trouble)[0]
        if busy:
            actions = [a for a in actions if a != "fetch"]
        elif under_way:
            view["under_way"], view["trouble"], actions = True, UNDER_WAY, [a for a in actions if a == "fetch"]
        return view | {
            "state": order.state, "actions": actions, "deliver_in": max(0, order.deliver_by - now) if order.deliver_by else None,
            "review_in": max(0, order.review_by - now) if order.review_by else None,
            "times": self._times(service, order_id, order, quote.deliveryWindow), "payment": paid}

    def _times(self, service: BuyerService, order_id: str, order, window: int) -> dict:
        """When each step of an order happened, by the clock of the chain."""
        times = {"locked": order.deliver_by - window if order.deliver_by else None, "deliver_by": order.deliver_by or None,
                 "delivered": order.review_by - order.review_window if order.review_by else None, "review_by": order.review_by or None}
        if order.state in DONE.values():
            known = order_id, order.state
            if known not in self._closed_at:
                chain = service.chain
                try:
                    logs = chain.escrow.events.Closed.get_logs(argument_filters={"orderId": order_id}, from_block=0)
                    self._closed_at[known] = chain.w3.eth.get_block(logs[-1]["blockNumber"])["timestamp"]
                except (IndexError, *UNREACHABLE):  # the time is an extra: without it the order is shown all the same
                    pass
            times["closed"] = self._closed_at.get(known)
        return times

    def fetch(self, order_id: str) -> dict:
        """After a disconnect or a restart. Never pays, and the order runs at most once."""
        purchase, service = self._record(order_id)
        with self._lock:
            job = self.jobs.get(order_id)
            if job is None or job.phase not in ("paying", "working"):
                if service.order(order_id).state == "None":
                    raise Problem("not_funded", "测试链上没有这一单的付款，没有结果可取。")
                self.jobs[order_id] = Job("working")
                self._pool.submit(copy_context().run, self._collect, service, purchase)
        return self.order(order_id)

    def answer(self, order_id: str) -> dict:
        purchase, _ = self._record(order_id)
        saved = SavedAnswer.of(purchase)
        if saved is None:
            raise Problem("no_answer", "本机还没有这一单的结果，请先取回。", 404)
        if not saved.viewable:
            raise Problem("bad_answer", "结果没有通过校验，因此不显示。")
        receipt = purchase.delivery.receipt
        return {"prompt": purchase.sent.prompt, "output": purchase.delivery.output,
                "tokens_in": receipt.promptTokens, "tokens_out": receipt.completionTokens}

    def act(self, order_id: str, action: str, wanted: ActionWanted) -> dict:
        """Confirm, reject or refund, on the buyer's word only. The second of two clicks finds it done."""
        purchase, service = self._record(order_id)
        with self._lock:
            lock = self._order_locks.setdefault(order_id, threading.Lock())
        with lock:
            order = service.order(order_id)
            if order.state == DONE[action]:
                return self.order(order_id) | {"already": True}
            if int(wanted.amount) != purchase.offer.quote.amount:
                raise Problem("other_amount", "金额与订单不一致，没有操作。")
            now = service.chain.block_time()
            allowed = [c.split()[1] for c, _ in advise(order, now, True, order.buyer == self.address).now]
            if action not in allowed:
                raise Problem("not_now", {
                    "confirm": "卖家还没有交付，不能验收。", "reject": "只有交付后、验收期内才能拒收。",
                    "refund": "还没到退款时间。付款后要等交付期限过去，才能要求退款。"}[action])
            saved = SavedAnswer.of(stored_purchase(self.home, order_id))
            if action == "confirm" and not (saved and saved.viewable) and not wanted.without_answer:
                raise Problem("no_answer", "你还没有收到通过校验的结果。请先取回结果，或明确选择仍要付款。")
            service.close(action, order_id)
        return self.order(order_id) | {"already": False}


    def money(self, order_id: str) -> dict:
        """Where the money of one order is, checked against the chain. Only reads, see statement.py."""
        def about() -> tuple[str, dict] | None:
            job = self.jobs.get(order_id)
            return (job.phase, job.about | ({"contract": job.offer[0].deployment.escrow} if job.offer else {})) if job and job.about else None

        if (said := self.statements.of(order_id, about)) is None:
            raise Problem("no_record", "本机和测试链上都没有这个钱包的这一单。", 404)
        return said


PAGES = {"/": "hall.html", "/static/ui.css": "ui.css", "/static/ui.js": "ui.js", "/static/hall.js": "hall.js",
         "/static/fees.js": "fees.js", "/static/checks.js": "checks.js", "/static/stream.js": "stream.js",
         "/static/market.js": "market.js", "/static/wallet.js": "wallet.js", "/static/orders.js": "orders.js",
         "/static/case.js": "case.js", "/static/limit.js": "limit.js", "/static/payment.js": "payment.js",
         "/static/bill.js": "bill.js", "/static/bill.css": "bill.css", "/static/statement.js": "statement.js", "/static/statement.css": "statement.css",
         "/static/offline.js": "offline.js", "/static/offline.css": "offline.css"}


def hall_app(hall: Hall) -> FastAPI:
    app = new_app(PAGES)

    @app.get("/api/state")
    def state():
        return hall.state()

    @app.get("/api/wallet")
    def wallet_():
        return {"wallet": hall.wallet and hall.wallet.view()}

    @app.get("/api/owed")
    def owed():
        """Payments to this buyer that failed and are kept in a contract."""
        sending = hall.chain.sending()  # first: what ends meanwhile must not look as if it never happened
        return {"owed": settlement.waiting(hall.chain, hall.address), **({"sending": True} if sending else {})}

    @app.post("/api/owed/collect")
    def collect(_wanted: Body):
        return {"collected": settlement.collect(hall.chain)}

    @app.post("/api/wallet/{what}")
    def answer_wallet(what: Literal["decide", "switch", "again"], said: WalletAnswer):
        if (held := hall.wallet) is None:
            raise Problem("no_wallet", "这个大厅没有连接模拟钱包。")
        if what == "decide":
            held.decide(said.id, said.mark, said.agreed)
        elif what == "again":
            held.again(said.id)
        else:
            held.switch(said.account, said.chain)
        return {"wallet": held.view()}

    @app.get("/api/limit")
    def limit():
        return losslimit.view(hall.home)

    @app.post("/api/limit")
    def set_limit(wanted: LimitWanted):
        return hall.set_limit(wanted)

    @app.post("/api/streams/exposure")
    def at_stake(wanted: ExposureWanted):
        return hall.streams.at_stake(wanted.listing, wanted.revision, wanted.input, wanted.output)

    @app.get("/api/market")
    def market():
        return hall.market()

    @app.post("/api/pick")
    def pick(wanted: PickWanted):
        return hall.pick(wanted)

    @app.post("/api/relay")
    def relay(wanted: CutWanted):
        return hall.cut(wanted.cut)

    @app.post("/api/review")
    def review(wanted: ReviewWanted):
        return hall.review(wanted)

    @app.get("/api/orders/{order}/switch")
    def switch(order: OrderId):
        return hall.switch(order)

    @app.get("/api/fees")
    def fees():
        return hall.fees.view()

    @app.get("/api/bill")
    def bill(state: Literal["all", "settled", "open", "unpaid", "unknown", "gaps"] = "all", way: Literal["all", "market", "direct"] = "all",
             by: Literal["all", "fixed", "by_use"] = "all", size: Annotated[int, Query(ge=SIZES[0], le=SIZES[1])] = 25,
             page: Annotated[int, Query(ge=1, le=10**9)] = 1, snapshot: Annotated[str | None, Query(max_length=64)] = None):
        return hall.history.open(state, way, by, size, page, snapshot)

    @app.post("/api/quotes")
    def quote(wanted: QuoteWanted):
        return hall.quote(wanted)

    @app.get("/api/quotes/{draft}")
    def draft_(draft: str):
        return hall.draft(draft)

    @app.post("/api/quotes/{draft}/reserve")
    def reserve(draft: str):
        return hall.reserve(draft)

    @app.post("/api/quotes/{draft}/cancel")
    def cancel(draft: str):
        return hall.cancel(draft)

    @app.post("/api/quotes/{draft}/pay")
    def pay(draft: str, wanted: PayWanted):
        return hall.pay(draft, wanted)

    @app.get("/api/orders")
    def orders():
        return hall.orders()

    @app.get("/api/orders/{order}")
    def order_(order: OrderId):
        return hall.order(order)

    @app.get("/api/orders/{order}/money")
    def money(order: OrderId):
        return hall.money(order)

    @app.get("/api/orders/{order}/answer")
    def answer(order: OrderId):
        return hall.answer(order)

    @app.post("/api/orders/{order}/fetch")
    def fetch(order: OrderId):
        return hall.fetch(order)

    @app.get("/api/orders/{order}/dispute")
    def dispute(order: OrderId):
        return hall.dispute(order)

    @app.post("/api/orders/{order}/dispute")
    def enter(order: OrderId, wanted: DisputeWanted):
        return hall.enter(order, wanted)

    @app.get("/api/orders/{order}/case")
    def case(order: OrderId):
        return hall.case(order)

    @app.post("/api/orders/{order}/case/check")
    def case_check(order: OrderId, wanted: FilesWanted):
        return casefile.check(hall.chain, order, wanted.files)

    @app.post("/api/orders/{order}/case/evidence")
    def case_evidence(order: OrderId, wanted: EvidenceWanted):
        return hall.case_evidence(order, wanted)

    @app.get("/api/streams")
    def streams():
        return hall.streams.streams()

    @app.post("/api/streams")
    def stream(wanted: StreamWanted):
        return hall.stream(wanted)

    @app.get("/api/streams/request/{key}")
    def progress(key: str):
        return hall.streams.progress(key)

    @app.get("/api/streams/{order}/text")
    def words(order: OrderId):
        return hall.streams.text(order)

    @app.post("/api/streams/{order}/budget")
    def lower(order: OrderId, wanted: LowerWanted):
        return hall.streams.lower(order, int(wanted.stop_at))

    @app.post("/api/streams/{order}/{action}")
    def decide(order: OrderId, action: Literal["stop", "continue", "fetch", "confirm", "dispute", "reject", "refund"], wanted: StreamAction):
        return hall.streams.act(order, action, wanted.cost)

    @app.post("/api/checks")
    def check(wanted: CheckWanted):
        return hall.check(wanted.seed)

    @app.post("/api/checks/stages")
    def staged(wanted: Body):
        return hall.staged_check()

    @app.post("/api/orders/{order}/{action}")
    def act(order: OrderId, action: Literal["confirm", "reject", "refund"], wanted: ActionWanted):
        return hall.act(order, action, wanted)

    return app
