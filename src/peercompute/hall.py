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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

from . import comparison, negotiation
from . import market as trading
from .advice import advise
from .buyer import BuyerError, BuyerService, Purchase, SavedAnswer, UnusableRecord, stored_purchase
from .chain import UNREACHABLE, ChainError, MarketChain
from .fees import FeeIndex
from .market import Entry
from .protocol import NOT_PROOF, Offer, PricedOffer, digest, fee_on
from .tape import Tape
from .webui import Problem, Yes, explain, label, new_app

log = logging.getLogger("peercompute.hall")
MAX_DRAFTS, MAX_ORDERS = 20, 100
Amount = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,30}$")]  # base units, as text: browsers round large numbers
OrderId = Annotated[str, Field(pattern=r"^0x[0-9a-f]{64}$")]
DONE = {"confirm": "Settled", "reject": "Rejected", "refund": "Refunded"}


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class QuoteWanted(Body):
    listing: str = Field(max_length=200)
    revision: int = Field(ge=1)
    budget: Amount


class PayWanted(Body):
    amount: Amount  # what the page showed; anything else than the signed quote is refused
    prompt: str = Field(min_length=1)
    max_tokens: int = Field(ge=1)
    temperature_milli: int = Field(0, ge=0, le=2000)
    seed: int = Field(0, ge=0, lt=2**32)
    agreed: Yes


class ActionWanted(Body):
    amount: Amount
    agreed: Yes
    without_answer: bool = False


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
    paid_out: bool | None = None  # after a failure: whether money may have moved
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def order_id(self) -> str:
        return digest(self.offer.quote, self.service.escrow)


@dataclass
class Job:
    phase: str
    trouble: Problem | None = None
    about: dict = field(default_factory=dict)  # to show it while, or if, there is no record of a payment
    started: float = field(default_factory=time.monotonic)


class Hall:
    def __init__(self, chain: MarketChain, home: Path, client=None, trust=None, evidence=(), workers: int = 8):
        self.chain, self.home, self.client, self.trust, self.evidence = chain, home, client, trust, evidence
        self.address = chain.account.address
        self.fees = FeeIndex(chain)
        self.jobs: dict[str, Job] = {}
        self._drafts: dict[str, Draft] = {}
        self._lock, self._order_locks = threading.Lock(), {}
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="hall")

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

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

    def market(self) -> dict:
        """Asks the listed sellers of this computer how they are. No quote, no key and no money is involved."""
        report = comparison.compare(self.chain, self._service(self.chain), trust=self.trust, evidence=self.evidence)
        listed = {e.ref: e for e in trading.read_board(self.chain)[0]}
        rows = []
        for row in comparison.exact(report)["rows"]:
            listing = listed[row["node"]].listing if listed.get(row["node"]) else None
            if listing is None:  # withdrawn at this very moment
                continue
            seller, _, name = row["node"].partition("/")
            rows.append({**row, "seller": seller, "name": label(name), "terms": {
                k: label(v) if isinstance(v, str) else v for k, v in listing.terms.model_dump().items()},
                "delivery_window": listing.delivery_window, "review_window": listing.review_window})
        return {"rows": rows, "block": report["block"], "timestamp": report["timestamp"],
                "without_a_price": report["without_a_price"], "observed_at": int(time.time())}

    # -- from a quote to the payment ----------------------------------------------------------------
    def quote(self, wanted: QuoteWanted) -> dict:
        """A signed quote, checked against the listing and the budget. No slot is taken and nothing is sent to the
        chain."""
        entry, budget = trading.at_revision(self.chain, wanted.listing, wanted.revision), int(wanted.budget)
        service = self._service(self.chain.settling(entry.listing.market))
        priced = None
        if entry.listing.pricing:
            priced = negotiation.request_priced(service, entry, budget, Tape(service.chain))
        offer = priced.offer if priced else service.request_offer(entry.listing.url, budget, entry.seller)
        trading.check_against_listing(offer, entry, priced)
        info = service.info(entry.listing.url)
        if not isinstance(info.get("reservations"), dict):
            raise Problem("old_seller", "卖家的程序版本太旧，不能预留名额，没有付款。")
        draft = Draft(secrets.token_urlsafe(9), entry, service, offer, priced, budget, info)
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
            raise Problem("no_draft", "这份报价已不在了，请重新获取报价。没有付款。", 404)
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
            "pricing": {k: str(v) if k in ("now", "base", "floor", "cap") and v is not None else v
                        for k, v in pricing.items()},
            "price_block": d.priced and d.priced.tag.block,
            "expires_in": max(0, quote.expiresAt - d.service.chain.now()), "held_for": left,
            "delivery_window": quote.deliveryWindow, "review_window": quote.reviewWindow,
            "max_prompt_chars": d.offer.terms.max_prompt_chars, "max_output_tokens": d.offer.terms.max_output_tokens,
            "schedule": comparison.schedule(d.info, int(time.time())),
            "trouble": d.trouble and {"error": d.trouble.code, "message": d.trouble.message}, "may_be_paid": d.paid_out,
        }

    def reserve(self, draft_id: str) -> dict:
        """The seller keeps a slot for a short time. Still nothing on the chain. Again: the same reservation."""
        draft = self._draft(draft_id)
        with draft.lock:
            if draft.state not in ("quoted", "reserved"):
                raise Problem("not_open", "这份报价已经用过或取消了。")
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
        draft = self._draft(draft_id)
        quote, terms = draft.offer.quote, draft.offer.terms
        with draft.lock:
            if draft.state in ("paying", "paid"):
                return {"order": draft.order_id, "already": True}
            if draft.state != "reserved":
                raise Problem("not_reserved", "请先预留名额，再确认付款。")
            if int(wanted.amount) != quote.amount or quote.amount > draft.budget:
                raise Problem("other_amount", "金额与报价不一致，没有付款。请重新核对。")
            if len(wanted.prompt) > terms.max_prompt_chars or wanted.max_tokens > terms.max_output_tokens:
                raise Problem("too_long", "问题或输出长度超过卖家允许的上限，没有付款。")
            if quote.expiresAt <= draft.service.chain.now():
                raise Problem("expired", "报价已过期，没有付款。请重新获取报价。")
            if draft.held_until <= time.time():
                raise Problem("reservation_over", "预留已结束，没有付款。请重新获取报价。")
            draft.state = "paying"
            self.jobs[draft.order_id] = Job("paying", about={
                "amount": str(quote.amount), "seller": quote.seller, "model": label(terms.model)})
        self._pool.submit(self._run, draft, wanted)
        return {"order": draft.order_id, "already": False}

    def _run(self, draft: Draft, wanted: PayWanted) -> None:
        service, order_id = draft.service, draft.order_id
        try:
            purchase = service.fund(
                draft.entry.listing.url, draft.offer, wanted.prompt, wanted.max_tokens, wanted.temperature_milli,
                wanted.seed, reserve=True,
                before_payment=lambda: trading.recheck(service, draft.entry, draft.offer, draft.priced))
        except BaseException as error:
            draft.trouble = explain(error)
            # `fund` removes the record if it is certain that nothing was paid. Otherwise the order list has it.
            draft.paid_out = (self.home / "orders" / f"{order_id}.json").exists()
            draft.state = "failed"
            self.jobs[order_id] = Job("failed", draft.trouble, self.jobs[order_id].about)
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
        folder = self.home / "orders"
        found = sorted(folder.glob("0x*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if folder.exists() else []
        names = [p.stem for p in found]
        waiting = [i for i, job in list(self.jobs.items())[::-1] if job.about and i not in names]
        return {"orders": [self.order(i) for i in (waiting + names)[:MAX_ORDERS]], "total": len(waiting + names)}

    def _record(self, order_id: str) -> tuple[Purchase, BuyerService]:
        purchase = stored_purchase(self.home, order_id)
        if purchase is None:
            raise Problem("no_record", "本机没有这笔订单的记录。", 404)
        contract = self.chain.settling(purchase.offer.escrow)
        if contract is None and purchase.offer.escrow == self.chain.base_escrow:
            contract = self._direct()
        if contract is None:
            raise Problem("other_chain", "这笔订单属于另一条测试链。")
        service = self._service(contract)
        return service.load(order_id), service

    def _direct(self):
        from dataclasses import replace

        from .chain import Chain

        if not hasattr(self, "_plain"):
            self._plain = Chain(self.chain._rpc_url, replace(self.chain.deployment, escrow=self.chain.base_escrow),
                                self.chain.account)
        return self._plain

    def order(self, order_id: str) -> dict:
        try:
            purchase, service = self._record(order_id)
        except (Problem, UnusableRecord) as error:
            if isinstance(error, Problem) and error.code == "no_record":
                job = self.jobs.get(order_id)
                if not job or not job.about:
                    raise
                return {"order": order_id, "state": "unpaid", "actions": [], "answer": None, "phase": job.phase,
                        "trouble": job.trouble and job.trouble.message, **job.about}
            return {"order": order_id, "state": "unusable", "actions": [], "trouble": explain(error).message}
        quote, bps = purchase.offer.quote, service.chain.fee_bps
        answer, job = SavedAnswer.of(purchase), self.jobs.get(order_id)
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
            "phase": job.phase if job else None, "trouble": job.trouble.message if job and job.trouble else None,
        }
        try:
            order, now = service.order(order_id), service.chain.block_time()
        except (ChainError, *UNREACHABLE):
            return view | {"state": "unknown", "actions": [], "trouble": "连不上测试链，暂时不知道订单状态。"}
        actions = [command.split()[1] for command, _ in advise(order, now, True, order.buyer == self.address).now]
        if order.state == "None":
            open_quote = now <= quote.expiresAt
            view["trouble"] = view["trouble"] or (
                "测试链上还没有看到付款。报价到期前仍可能入账，请勿重复购买。" if open_quote
                else "没有付款，报价已过期。这一单不会再扣款。")
            actions = []
        if job and job.phase in ("paying", "working"):
            actions = [a for a in actions if a != "fetch"]
        return view | {
            "state": order.state, "actions": actions, "deliver_in": max(0, order.deliver_by - now) if order.deliver_by else None,
            "review_in": max(0, order.review_by - now) if order.review_by else None}

    def fetch(self, order_id: str) -> dict:
        """After a disconnect or a restart. Never pays, and the order runs at most once."""
        purchase, service = self._record(order_id)
        with self._lock:
            job = self.jobs.get(order_id)
            if job is None or job.phase not in ("paying", "working"):
                if service.order(order_id).state == "None":
                    raise Problem("not_funded", "测试链上没有这一单的付款，没有结果可取。")
                self.jobs[order_id] = Job("working")
                self._pool.submit(self._collect, service, purchase)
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


def hall_app(hall: Hall) -> FastAPI:
    app = new_app({"/": "hall.html", "/static/ui.css": "ui.css", "/static/ui.js": "ui.js", "/static/hall.js": "hall.js",
                   "/static/fees.js": "fees.js"})

    @app.get("/api/state")
    def state():
        return hall.state()

    @app.get("/api/market")
    def market():
        return hall.market()

    @app.get("/api/fees")
    def fees():
        return hall.fees.view()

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

    @app.get("/api/orders/{order}/answer")
    def answer(order: OrderId):
        return hall.answer(order)

    @app.post("/api/orders/{order}/fetch")
    def fetch(order: OrderId):
        return hall.fetch(order)

    @app.post("/api/orders/{order}/{action}")
    def act(order: OrderId, action: Literal["confirm", "reject", "refund"], wanted: ActionWanted):
        return hall.act(order, action, wanted)

    return app
