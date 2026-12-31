"""One local address for programs that want answers: POST /v1/chat/completions, as many of them know it already.

It listens on this computer only and needs a key of its own. Behind it every request becomes an ordinary order: paid by
use where the seller offers that, otherwise with one fixed price. What a request may cost and what all of them together
may cost is said by the owner at the start. A larger request is refused before anything is paid.

`Idempotency-Key` is required, because programs repeat requests that seem lost: the same key always leads to the same
order. Nothing is confirmed by itself; the owner decides, or the review time ends.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from . import comparison, failover, losslimit, negotiation, recovery, payment, selection, wallet
from . import market as trading
from .budget import GAS
from .buyer import Blocked, BuyerError, BuyerService, OverLossLimit, ProviderRefused, loss_limit, require_all_known, stored_purchase
from .chain import UNREACHABLE, ChainError, MarketChain, NotSigned
from .compat import Incompatible
from .local import LockedError, hold_lock
from .metered import MeteredBuyer, StagedBuyer, Stream, Tariff, TooLow, whole
from .protocol import FINISH, ProtocolError, digest, units
from .tape import Tape
from .webui import BLOCKED, UNDER_WAY, UNREACHED, Problem, explain, label, of_payment, plain

log = logging.getLogger("peercompute.api")
TRY = 3  # sellers that are asked in turn, as long as nothing was paid
GO_ON = {"busy", "unconfirmed", "paused", "full", "too_many_reservations", "rate_limited", "seller_loss_limit"}
ANY_STEP = -1
OVER = ("Settled", "Rejected", "Refunded")
LIST_MISSING = ("本机的请求清单（requests.sqlite）不见了，而这个文件夹用过 market api。没有它，就不知道哪些请求付过款，也算不出总额度用了多少，"
                "所以现在不接新单，也不重发请求。这次没有签名，也没有付款；这个请求以前是否付过款无法判断，请在订单列表里核对。"
                "旧订单仍可查看、确认、争议和退款。请保留这个文件夹，不要删除任何东西；关闭使用它的程序，把同一时期备份里的 requests.sqlite "
                "放回去，再重新启动。较早的备份会漏掉之后的订单。")
LIST_BEHIND = ("本机的请求清单（requests.sqlite）不完整：有按量订单已经付款或可能已付款，清单里却没有对应的请求。可能是放回了较早的备份，或旧版程序新建了空清单。"
               "同一个请求可能会再付一次款，也算不出总额度用了多少，所以现在不接新单，也不重发请求。这次没有签名，也没有付款；"
               "这个请求以前是否付过款，请在订单列表里核对。旧订单仍可查看、确认、争议和退款。程序不会改写或重建清单。请保留这个文件夹，不要删除任何东西；"
               "关闭使用它的程序，先另存现在的 requests.sqlite，再放回与订单文件同一时期的备份，然后重新启动。")


@dataclass(frozen=True)
class Wish:
    """What a request asks for. Its digest belongs to the key."""

    prompt: str
    model: str = "auto"
    max_spend: int = 0
    named: bool = True  # whether the request named this limit; otherwise what is left of the budget may be less
    max_chars: int | None = None  # of the answer, if it is paid by use
    max_tokens: int | None = None  # of the answer, if it has a fixed price
    temperature_milli: int = 0
    seed: int = 0
    listing: str | None = None
    billing: Literal["auto", "metered", "fixed"] = "auto"
    # Characters of a step that were agreed to: 0 for the earlier rule, ANY_STEP, or None if the seller may choose the rule.
    step: int | None = None
    preview: bool = False  # nothing beyond one step before the owner says "continue"; only there, too
    shown: tuple[dict, dict] | None = None  # model and prices as the owner saw them. Anything else is not paid
    stop_at: int | None = None  # stop the answer before it costs more; only where the buyer confirms in steps

    def digest(self) -> str:
        """Without the limit, so that a request may be repeated with another one. An order that exists keeps its own."""
        said = [v for k, v in self.__dict__.items() if k not in ("max_spend", "named", "step", "stop_at", "preview", "shown")]
        return hashlib.sha256(json.dumps(said, ensure_ascii=True).encode()).hexdigest()


@dataclass
class Job:
    key: str
    kind: str | None = None  # "metered" or "fixed", once a seller was chosen
    order: str | None = None
    text: str = ""
    over: bool = False
    trouble: Problem | None = None
    stream: Stream | None = None
    why: str | None = None  # an order with a fixed price was made. Not known any more after a restart
    usage: dict | None = None  # tokens of an order with a fixed price, as the seller reported them
    prompt: str = field(default="", repr=False)
    asked: int = 0  # the most that was to be locked, for the last seller who was asked
    answered: set[str] | None = None  # only for the page, where one question gets one order at a time: those that were over then
    tried: tuple | None = None  # the contract and the number of that order. Kept if it was not paid and has no record
    done: threading.Event = field(default_factory=threading.Event)

    def add(self, piece: str) -> None:
        self.text += piece


class Shown:
    """Tariffs kept for some seconds, only to show what an order could cost while somebody types. A seller answers a limited
    number of requests, for all its buyers together. Whatever leads to a payment asks anew and checks the signed quote."""

    SECONDS, MOST = 10, 50

    def __init__(self):
        self._lock, self._kept = threading.Lock(), OrderedDict()

    def get(self, key: tuple, ask: Callable[[], Tariff | None]) -> Tariff | None:
        with self._lock:
            kept = self._kept.setdefault(key, SimpleNamespace(lock=threading.Lock(), until=0.0, tariff=None))
            self._kept.move_to_end(key)
            while len(self._kept) > self.MOST:
                self._kept.popitem(last=False)
        with kept.lock:  # who comes meanwhile waits for the same answer
            if time.monotonic() >= kept.until:
                kept.tariff = ask()  # after a failure the next one asks again
                kept.until = time.monotonic() + self.SECONDS
            return kept.tariff


class Requests:
    def __init__(self, chain: MarketChain, home: Path, *, budget: int | None = None, client=None, trust=None, evidence=(), workers: int = 4,
                 relay=None):
        """budget: for all requests of this folder together, whether made now or earlier. None: no limit but the one each names."""
        self.chain, self.home, self.client, self.trust, self.evidence = chain, home, client, trust, evidence
        self.budget, self.jobs, self.relay = budget, {}, relay
        # Paid by use, by the kind of the rule. Those confirmed in steps come first.
        kinds = ((StagedBuyer, chain.staged()), (MeteredBuyer, chain.metered()))
        self.buyers = {kind.name: kind(contract, home, client) for kind, contract in kinds if contract}
        self._lock, self._order_locks = threading.RLock(), {}
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="api")
        self._only, self._shown, self._agreed = None, Shown(), set()
        home.mkdir(parents=True, exist_ok=True)
        # `market api` writes its key after this list, so where the key is there was a list. An empty one in its place would look like a
        # folder in which nothing was paid yet. Then nothing is written, and nothing new is ordered. The key is not read here.
        self.missing = (home / "api-key").exists() and not (home / "requests.sqlite").exists()
        self._db = sqlite3.connect(":memory:" if self.missing else home / "requests.sqlite", check_same_thread=False, isolation_level=None)
        # `cap`: the most it can cost. `cost`: what it did cost, once that is final. No question is kept here.
        self._db.execute("CREATE TABLE IF NOT EXISTS requests (key TEXT PRIMARY KEY, body TEXT NOT NULL, kind TEXT, order_id TEXT,"
                         " cap INTEGER NOT NULL, cost INTEGER, at INTEGER NOT NULL)")

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            if self._only is not None:
                os.close(self._only)
                self._only = None

    def require_list(self) -> None:
        """Before anything new, and before a figure or an answer that only the list could give."""
        if self.missing:
            raise Problem("list_missing", LIST_MISSING, 409)
        if self._left_out():
            raise Problem("list_behind", LIST_BEHIND, 409)

    def _left_out(self) -> bool:
        """Whether an order was paid for a request that is not on the list. Then it is an older one, or was begun anew.

        The record of an order paid by use names the request that led to it, if one did, and the list had both before that record was
        written. So the records are looked for first. An order with a fixed price does not say where it came from: nothing is guessed."""
        there = [(buyer, path.stem) for buyer in self.buyers.values() for path in payment.records(self.home, buyer.folder) or ()
                 if path.stem not in self._agreed]
        listed = there and set(self._sql("SELECT key, order_id FROM requests"))
        for buyer, order_id in there:
            try:
                stream = buyer.record(order_id)
            except BuyerError:  # damaged, or of another market: it says nothing about this list
                continue
            if stream is None:
                continue
            if stream.key is None or (stream.key, order_id) in listed:
                self._agreed.add(order_id)  # the key in a record never changes, so it need not be read again
                continue
            if buyer.chain.order(order_id).state != "None" or stream.payment_sent and not failover.passed(
                    stream.offer.quote.expiresAt, buyer.chain.block_time()):
                return True
        return False

    def _alone(self, then: str) -> None:
        """Only one program at a time may order from this folder, or two of them could pay for the same key. It keeps the folder until it
        ends, so waiting does not help."""
        with self._lock:
            if self._only is None:
                try:
                    self._only = hold_lock(self.home / "requests.lock")
                except LockedError:
                    raise Problem("folder_taken", f"这个文件夹里已有另一个程序在处理按量订单，同一时间只能有一个。{then}") from None

    def _sql(self, sql: str, *args) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # -- money --------------------------------------------------------------------------------------
    def _cost(self, kind: str, order_id: str, cap: int) -> tuple[int, bool]:
        """What an order costs as far as is known, and whether that is final. Unknown counts as the most possible."""
        buyer = self.buyers.get(kind)
        for chain in [buyer.chain] if buyer else self.chain.contracts():
            order = chain.order(order_id)
            if order.state == "None":
                continue
            if order.state == "Refunded":
                return 0, True
            if buyer and order.state in OVER and buyer.record(order_id) is None:
                cost = order.amount - recovery.closed(chain, order_id)[0]
            elif buyer:
                stream = buyer.record(order_id)
                cost = int(buyer.view(stream)["cost"]) if stream and order.state != "Funded" else cap
            else:
                cost = order.amount // 2 if order.state == "Rejected" else order.amount
            return cost, order.state in OVER
        return cap, False

    def used(self, apart: bool = False) -> dict:
        """Of the budget, which is for all requests. Open orders count with the most they can still cost.

        apart: also how much of it is paid by use, and how much belongs to requests for which no seller was chosen yet. The rest has a
        fixed price: `open` names those of them that are not over in these sums, for whoever shows them next to the orders."""
        self.require_list()
        spent, held, still_open = Counter(), Counter(), []
        for key, kind, order_id, cap, cost in self._sql("SELECT key, kind, order_id, cap, cost FROM requests"):
            final = cost is not None
            if not final and order_id:
                cost, final = self._cost(kind, order_id, cap)
                if final:
                    self._sql("UPDATE requests SET cost=? WHERE key=?", cost, key)
            sort = "undecided" if order_id is None else "fixed" if kind == "fixed" else "by use"
            if final:
                spent[sort] += cost
            else:
                held[sort] += cap if cost is None else cost
                still_open += [order_id] if sort == "fixed" else []
        said = {"budget": self.budget and str(self.budget), "spent": str(spent.total()), "held": str(held.total()),
                "left": None if self.budget is None else str(max(0, self.budget - spent.total() - held.total()))}
        return said | {"by_use": {"spent": str(spent["by use"]), "held": str(held["by use"])}, "undecided": str(held["undecided"]),
                       "open": still_open} if apart else said

    def counted(self) -> set[str] | None:
        """The orders that `used` is about. One with a fixed price is on record as well: who adds those up must not count it twice.
        None: the list does not say it now."""
        try:
            return {order_id for order_id, in self._sql("SELECT order_id FROM requests WHERE order_id IS NOT NULL")}
        except sqlite3.Error:
            return None

    def at_stake(self, listing: str, revision: int, most_in: int, most_out: int) -> dict:
        """What an order paid by use could cost by the prices announced some seconds ago at most. Asks for no quote and takes no
        place. Only to look at: nothing is decided by it."""
        entry = trading.at_revision(self.chain, listing, revision)  # another revision is noticed at once

        def ask() -> Tariff | None:
            return Tariff.best(BuyerService(self.chain, self.home, client=self.client).info(entry.listing.url, timeout=3), self.chain.deployment)

        tariff = self._shown.get((entry.ref, entry.revision), ask) if self.buyers else None
        if tariff is None:
            raise Problem("not_metered", "这个卖家不提供按量计费。", 409)
        if most_in > tariff.max_input or most_out > tariff.max_output:
            raise Problem("too_long", "问题或回答长度超过卖家允许的上限。没有付款。", 400)
        return losslimit.compare(self.home, tariff.quote(most_in, most_out))

    # -- one request --------------------------------------------------------------------------------
    @staticmethod
    def _named(key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()

    def begin(self, key: str, wish: Wish, once: Callable[[], str | None] | None = None) -> Job:
        """The job of this key: the one that is running or done, one that is taken up again, or a new one.

        once: no new one for a question that is still with a seller, under another key or with a fixed price. It names the order
        that is about to be paid elsewhere for this question, if there is one."""
        self.require_list()
        if not whole(wish.prompt):
            raise Problem("bad_text", "问题里有不完整的字符，请检查后重新输入。没有付款。", 400)
        named, body = self._named(key), wish.digest()
        steps = "steps:" + body  # an earlier program must not take the key of such an order for unused
        with self._lock:
            self._alone("没有付款。请在那个程序里按量下单，或先关闭它。固定价订单不受影响。")
            row = next(iter(self._sql("SELECT body, kind, order_id, cap FROM requests WHERE key=?", named)), None)
            if row and row[0] not in (body, steps):
                raise Problem("other_body", "这个 Idempotency-Key 已用于另一个请求。没有付款。", 422)
            job = self.jobs.get(named)
            if row and job and not (job.over and job.trouble):
                return job
            if row and (again := self._again(named, *row[1:])):
                return again
            self.require_certain()  # that one first, whatever its key and its question were
            before = payment.answered(self.chain, self.home, wish.prompt, Blocked) if once else None
            if once:
                self.require_other_question(wish.prompt)
                if order_id := once():
                    raise Blocked("same_question", order_id)
            if row:  # nothing was paid for it
                self._sql("DELETE FROM requests WHERE key=?", named)
            left = self.used()["left"]
            if left is not None and not wish.named and int(left):
                wish = replace(wish, max_spend=min(wish.max_spend, int(left)))
            if left is not None and wish.max_spend > int(left):
                raise Problem("budget", f"总额度只剩 {left} 个基本单位，不够这次请求的最高支出。没有付款。", 402)
            self._sql("INSERT INTO requests (key, body, cap, at) VALUES (?,?,?,?)", named, body, wish.max_spend, int(time.time()))
            job = self.jobs[named] = Job(named, asked=wish.max_spend, prompt=wish.prompt, answered=before)
            self._pool.submit(copy_context().run, self._guarded, job, lambda: self._new(job, wish))
            return job

    def require_certain(self) -> None:
        payment.require_certain(self.chain, self.home, Blocked)

    def require_other_question(self, prompt: str) -> None:
        """For the page, where nobody means to buy the same answer twice at the same time."""
        for job in list(self.jobs.values()):  # those that may be about to pay
            if not job.over and job.stream is None and failover.same_question(job.prompt, prompt):
                raise Problem("same_question", BLOCKED["same_question"], 409, order=job.order)
        if found := payment.still_open(self.chain, self.home, prompt, Blocked):
            raise Blocked("same_question", *found)

    def _again(self, named: str, kind: str | None, order_id: str | None, cap: int) -> Job | None:
        """After a restart, or after trouble. None only if it is certain that nothing was paid."""
        if order_id is None:
            return None
        if buyer := self.buyers.get(kind):
            stream = buyer.record(order_id)
            if stream is None:
                return self._require_unpaid(kind, order_id)
            if buyer.chain.order(order_id).state == "None":
                if not stream.payment_sent or failover.passed(stream.offer.quote.expiresAt, buyer.chain.block_time()):
                    return None
                raise Problem("maybe_paid", "这次请求的付款结果还不确定，请稍后用同一个 Idempotency-Key 重试。", 409, order=order_id)
            job = Job(named, kind, order_id, stream.text, stream=stream)
            work = lambda: self._read(job, stream)  # noqa: E731
        else:
            purchase = stored_purchase(self.home, order_id)
            if purchase is None:
                return self._require_unpaid(kind, order_id)
            old = failover.standing(self.chain, self.home, order_id)
            if old.code == "never_paid":
                return None
            if old.code in failover.UNCLEAR:
                raise failover.Blocked(old.code, order_id, old.wait)
            job = Job(named, kind, order_id)
            service = BuyerService(self.chain.settling(purchase.offer.escrow), self.home, client=self.client)
            work = lambda: self._collect(job, service, purchase)  # noqa: E731
        self.jobs[named] = job
        self._pool.submit(copy_context().run, self._guarded, job, work)
        return job

    def _require_unpaid(self, kind: str, order_id: str) -> None:
        """The record of an order is written before it is paid. Without one it was not, or the record was lost since."""
        buyer = self.buyers.get(kind)
        contracts = [buyer.chain] if buyer else self.chain.contracts()
        if any(chain.order(order_id).state != "None" for chain in contracts) or any(chain.under_way(order_id) for chain in contracts):
            raise Problem("record_lost", "这个请求已经付过款，但本机的订单记录丢了，所以不会再付一次。请先运行 buyer reconcile 对账。", 409)

    def _guarded(self, job: Job, work: Callable[[], None]) -> None:
        try:
            work()
        except BaseException as error:
            job.trouble = explain(error)
            log.warning("request stopped: %s", job.trouble.code)
            with suppress(Exception):
                self._forget_unpaid(job)
        finally:
            job.over = True
            job.done.set()

    def _forget_unpaid(self, job: Job) -> None:
        folder = self.buyers[job.kind].folder if job.kind in self.buyers else "orders"
        there = [] if job.order is None else payment.records(self.home, folder)
        if there is not None and job.order not in {path.stem for path in there}:  # else this key could buy the same once more
            self._sql("DELETE FROM requests WHERE key=?", job.key)
            job.order = None

    def _offers(self, wish: Wish) -> list[trading.Entry]:
        """In the order the market recommends: certified first, then the score, then the price."""
        board = {e.ref: e for e in trading.read_board(self.chain)[0] if e.listing}
        report = comparison.compare(self.chain, BuyerService(self.chain, self.home, client=self.client), trust=self.trust, evidence=self.evidence,
                                    relay=self.relay)
        found = selection.select(report["rows"], selection.Wish(), int(time.time()), report["block"], report["unpriced"])
        return [e for v in found["chosen"] if (e := board.get(v["node"]))
                and (wish.model == "auto" or e.listing.terms.model == wish.model) and wish.listing in (None, e.ref)]

    def _new(self, job: Job, wish: Wish) -> None:
        loss_limit(self.home)  # a limit that cannot be read refuses every order
        self.require_certain()
        require_all_known(self.chain, self.home, self.chain.account.address)  # before a seller keeps a place for nothing
        offers = self._offers(wish)
        if not offers:
            raise Problem("no_offer", "现在没有能接这个请求的卖家。没有付款。", 503)
        trouble, asked = None, 0
        for entry in offers:
            if asked == TRY:
                break
            service = BuyerService(self.chain.settling(entry.listing.market), self.home, client=self.client)
            try:
                info = service.info(entry.listing.url, timeout=3)
                tariff = Tariff.best(info, self.chain.deployment) if self.buyers and wish.billing != "fixed" else None
                if tariff is None and wish.billing == "metered":
                    trouble = trouble or Problem("not_metered", "这个卖家不提供按量计费。没有付款。", 503)
                    continue
                if tariff is None and self.buyers and wish.billing == "auto" and wish.max_tokens is None:
                    trouble = trouble or Problem("fixed_only", "这个卖家只有固定价，而你没有表示接受。没有付款。"
                                                 "要接受，请写 peercompute.billing = fixed，或用 max_tokens 写明长度。", 409)
                    continue
                if tariff and not tariff.step and wish.step == ANY_STEP:
                    trouble = trouble or Problem("other_rule", "这个卖家只支持旧的按量规则：拒收时最多退一半，不能分段确认。没有付款。"
                                                 "要接受，请写 peercompute.earlier_rule = true。", 409)
                    continue
                asked += 1
                if tariff:
                    return self._metered(job, wish, entry, info, tariff)
                job.why = "asked for" if wish.billing == "fixed" else (
                    "the seller does not sell by use" if self.buyers else "this market has no contract for paying by use")
                return self._fixed(job, wish, service, entry)
            except (ProviderRefused, ConnectionError, Problem, Incompatible, OverLossLimit) as error:
                if job.order or isinstance(error, ProviderRefused) and error.code not in GO_ON:
                    raise
                if isinstance(error, OverLossLimit):  # known from the prices alone: another seller may fit
                    asked -= 1
                trouble = error
        raise trouble

    def _chosen(self, job: Job, kind: str, order_id: str, cap: int) -> None:
        """Written down before anything is paid, so that this key can never lead to a second order."""
        job.kind, job.order, job.asked = kind, order_id, cap
        self._sql("UPDATE requests SET kind=?, order_id=?, cap=? WHERE key=?", kind, order_id, cap, job.key)
        if kind == "staged":
            self._sql("UPDATE requests SET body='steps:' || body WHERE key=? AND body NOT LIKE 'steps:%'", job.key)

    def _metered(self, job: Job, wish: Wish, entry: trading.Entry, info: dict, tariff: Tariff) -> None:
        if wish.max_tokens is not None:
            raise Problem("unit", "按量计费以字符为单位，请用 peercompute.max_output_chars 代替 max_tokens。没有付款。", 400)
        most_in = units(wish.prompt)
        if wish.stop_at and not tariff.step:
            raise Problem("no_steps", "这个卖家用旧规则，中途停止的花费没有保证，不能设“花到多少就停”。没有付款。", 409)
        if wish.preview and not tariff.step:
            raise Problem("no_steps", "这个卖家用旧规则，不能先看一段再决定。没有付款。", 409)
        terms = {k: label(v) if isinstance(v, str) else v for k, v in entry.listing.terms.model_dump().items()}
        if wish.shown and wish.shown != (terms, tariff.public()):
            raise Problem("other_terms", "卖家的模型、单价或服务条件和页面显示的不同。没有付款，请重新核对。", 409)
        if wish.step not in (None, tariff.step or 0) and not (wish.step == ANY_STEP and tariff.step):
            raise Problem("other_rule", "卖家的分段确认规则与你同意的不同。没有付款，请重新核对。", 409)
        most = wish.max_chars or affordable(tariff, most_in, wish.max_spend)
        if most_in > tariff.max_input or most > tariff.max_output:
            raise Problem("too_long", "问题或回答长度超过卖家允许的上限。没有付款。", 400)
        if most < 1 or tariff.cost(most_in, most) > wish.max_spend:
            raise Problem("over_budget", "最高支出不够这次请求。没有付款。", 402)
        if wish.stop_at and wish.stop_at < tariff.cost(most_in, min(tariff.step, most)):  # the signed quote is looked at again
            raise Problem("budget_too_small", "“花到多少就停”低于问题加第一段的价格，无法保证不超支。没有付款。", 402)
        buyer = self.buyers["staged" if tariff.step else "metered"]
        buyer.require_loss_limit(tariff.quote(most_in, most))  # before a slot is taken. The signed quote is looked at again
        offer = buyer.quote(entry.listing.url, entry.seller, most_in, most, wish.max_spend)
        listed = (offer.terms, offer.binding) == (entry.listing.terms, entry.listing.binding)
        if not listed or (other := tariff.differs(offer.quote)):
            buyer.decline(entry.listing.url, offer)
            raise ProtocolError(f"the offer differs from what the seller announced: {other}" if listed else "the offer differs from the listing")
        self._chosen(job, buyer.name, digest(offer.quote, buyer.escrow), offer.cap)
        job.tried = buyer.chain, job.order, offer.quote.expiresAt
        stream = job.stream = self._buy(buyer, job, wish, entry, info, offer)
        self._read(job, stream)

    def _confirmed(self, entry: trading.Entry) -> None:
        if self.relay is not None:
            self.relay.require(BuyerService(self.chain, self.home, client=self.client), entry)

    def _buy(self, buyer, job, wish, entry, info, offer) -> Stream:
        def unchanged():
            if trading.find(trading.read_board(self.chain)[0], entry.ref) != entry:
                raise BuyerError("the listing changed before payment")
            self._confirmed(entry)

        lock, asked = buyer.orders / ".lock", False
        try:
            try:
                with payment.only_once(self.chain, self.home, wish.prompt, Blocked, job.order, job.answered) if job.answered is not None else nullcontext():
                    wallet.agree(buyer.chain, offer, lock)
                    asked = True
                    return buyer.buy(entry.listing.url, offer, wish.prompt, wish.temperature_milli, wish.seed, key=job.key, listing=entry.ref,
                                     seats=entry.listing.market if info.get("fleet") else None, before_payment=unchanged, budget=wish.stop_at,
                                     preview=wish.preview)
            except (NotSigned, Blocked):
                if not asked:
                    with suppress(BuyerError, ChainError, *UNREACHABLE):
                        buyer.stop(SimpleNamespace(order_id=job.order, url=entry.listing.url))  # the seller need not keep the slot
                raise
        except BaseException as error:
            wallet.take_back(buyer.chain, lock, job.order, error)
            raise
        finally:
            if buyer.record(job.order) is None:  # certainly unpaid: another seller may be asked
                job.order = job.kind = None
                self._sql("UPDATE requests SET kind=NULL, order_id=NULL, cap=? WHERE key=?", wish.max_spend, job.key)

    def _read(self, job: Job, stream: Stream) -> None:
        left = stream.offer.quote.deliveryWindow + 30
        self.buyers[job.kind].run(stream, job.add, wait=left)
        if stream.problems:
            raise Problem("bad_answer", "收到的内容没有通过校验。钱还锁着，由你决定下一步。", 502)

    def _fixed(self, job: Job, wish: Wish, service: BuyerService, entry: trading.Entry) -> None:
        if wish.max_chars is not None:
            raise Problem("unit", "这个卖家只按次收费，长度以 token 为单位，请用 max_tokens。没有付款。", 400)
        if entry.price is None or entry.price > wish.max_spend:
            raise Problem("over_budget", "最高支出不够这次请求。没有付款。", 402)
        priced = negotiation.request_priced(service, entry, wish.max_spend, Tape(service.chain)) if entry.listing.pricing else None
        offer = priced.offer if priced else service.request_offer(entry.listing.url, wish.max_spend, entry.seller)
        trading.check_against_listing(offer, entry, priced)
        service.require_loss_limit(offer.quote)  # nothing is reserved yet, so another seller may be asked

        def guard(order_id: str) -> None:
            failover.guard(service.chain, self.home, wish.prompt, entry.seller, order_id)
            self._chosen(job, "fixed", order_id, offer.quote.amount)
            job.tried = service.chain, order_id, offer.quote.expiresAt

        most = min(offer.terms.max_output_tokens, wish.max_tokens or offer.terms.max_output_tokens)
        def last_look() -> None:
            trading.recheck(service, entry, offer, priced)
            self._confirmed(entry)

        purchase = service.fund(entry.listing.url, offer, wish.prompt, most, wish.temperature_milli, wish.seed, reserve=True, guard=guard,
                                before_payment=last_look)
        self._collect(job, service, purchase)

    def _collect(self, job: Job, service: BuyerService, purchase) -> None:
        verdict = service.collect(purchase, wait=purchase.offer.quote.deliveryWindow + 30)
        if not verdict.ok:
            raise Problem("bad_answer", "收到的结果没有通过校验。钱还锁着，由你决定下一步。", 502)
        receipt = purchase.delivery.receipt
        job.usage = {"prompt_tokens": receipt.promptTokens, "completion_tokens": receipt.completionTokens,
                     "total_tokens": receipt.promptTokens + receipt.completionTokens}
        job.add(purchase.delivery.output)

    # -- for the owner ------------------------------------------------------------------------------
    def of(self, order_id: str) -> Stream:
        return self._stream(order_id)[1]

    def _stream(self, order_id: str) -> tuple[MeteredBuyer, Stream]:
        if not self.buyers:
            raise Problem("no_metered", "这条测试链没有按量计费合约。", 409)
        live = next((j for j in list(self.jobs.values()) if j.order == order_id and j.stream), None)
        for name, buyer in self.buyers.items():
            if live and live.kind == name:
                return buyer, live.stream
            if not live and (stream := buyer.record(order_id)):
                return buyer, stream
        raise Problem("no_record", "本机没有这笔订单的记录。", 404)

    def _work(self, order_id: str) -> tuple[bool, Problem | None]:
        """Whether this program is working on it, and what stopped it. The job itself goes on meanwhile, so nobody should keep that."""
        job = next((j for j in list(self.jobs.values()) if j.order == order_id), None)
        over = job is None or job.over  # first: nothing about it changes any more after that
        return not over, job.trouble if job and over else None

    def view(self, order_id: str, look: payment.Look | None = None) -> dict:
        """In this order: the work, the chain, and the record. A payment is noted before it is sent and before the work on it is over.
        Read the other way round, an old record next to new work looks like an order that was never paid."""
        writing, trouble = self._work(order_id)
        buyer, stream = self._stream(order_id)
        # The time first: only if the chain does not know the order after the last moment to pay, it never will.
        now, order, quote = buyer.chain.block_time(), buyer.chain.order(order_id), stream.offer.quote
        code, under_way = trouble and trouble.code, False
        said, look = buyer.view(stream, (order, now)), look or payment.Look(self.home)
        if order.state == "None":
            if (kept := buyer.record(order_id)) is None:  # anew: the first look only told which chain to ask
                raise Problem("no_record", "本机没有这笔订单的记录。", 404)
            paid = payment.before(look, order_id, stream.offer.cap, contract=buyer.chain, payment_sent=kept.payment_sent,
                                  expires_at=quote.expiresAt, now=now, record=True, working=writing, code=code)
            if paid["state"] == "unknown" and not writing:
                said["under_way"] = True
        else:
            under_way = not writing and order.state in ("Funded", "Delivered") and buyer.chain.under_way(order_id, order.state)
            paid = payment.after(look, buyer.chain, order_id, order, now, charged=int(said["cost"]), read=stream.problems is not None,
                                 working=writing, under_way=under_way, code=None if trouble and trouble.unsure else code)
        words = None if writing else of_payment(paid, trouble)[0]
        if under_way:
            said["under_way"], words, said["actions"] = True, UNDER_WAY, [a for a in said["actions"] if a not in ("confirm", "dispute", "reject", "refund")]
        return {**said, "model": label(said["model"]), "writing": writing, "trouble": words, "payment": paid}

    def streams(self) -> dict:
        found, gone, look = [], 0, payment.Look(self.home)
        try:
            newest = sorted((pair for buyer in self.buyers.values() for pair in buyer.dated()), reverse=True)
        except OSError:  # its words name the folder
            raise Problem("records_unread", "本机的按量订单文件夹现在读不了，订单列表不可用，也不能判断付款状态。"
                          "这不表示没有订单或没有付款，请不要重复下单。", 503) from None
        for _, order_id in newest[:50]:
            try:
                found.append(self.view(order_id, look))
            except Problem as error:
                if error.code != "no_record":
                    raise
                gone += 1  # since the folder was read: nothing was paid for it
            except (BuyerError, ChainError, *UNREACHABLE) as error:
                found.append({"order": order_id, "state": "unknown", "actions": [], "trouble": explain(error).message,
                              "payment": payment.cannot_be_asked(order_id, code=explain(error).code)})
        used = None
        with suppress(ChainError, Problem, *UNREACHABLE):  # the orders are named all the same
            used = self.used(apart=True) if self.buyers else None
        return {"offered": bool(self.buyers), "orders": found, "total": len(newest) - gone, "used": used,
                "gas": self._gas() if self.buyers else None, "allowances": look.allowances(self.chain)}

    def _gas(self) -> dict | None:
        """Test ETH for one more order, estimated from the usual size of the transactions, and what there is. In wei."""
        try:
            eth = self.chain.w3.eth
            return {"expected": str(sum(GAS.values()) * eth.gas_price), "balance": str(eth.get_balance(self.chain.account.address))}
        except UNREACHABLE:
            return None

    def resume(self, order_id: str) -> dict:
        """Read on after a restart of this program. Starts and pays nothing that was not started or paid."""
        buyer, stream = self._stream(order_id)
        with self._lock:
            self._alone("订单没有变化。请在那个程序里继续阅读，或先关闭它。")
            running = any(j.order == order_id and not j.over for j in self.jobs.values())
            if stream.problems is None and not running and not self._again(stream.key or order_id, buyer.name, order_id, 0):
                raise Problem("not_funded", "这一单没有付款，没有内容可读。", 409)
        return self.view(order_id)

    def progress(self, key: str) -> dict:
        """Of a request made a moment ago, with the text so far. For the page of its owner."""
        job = self.jobs.get(self._named(key))
        if job is None:
            for kind, order_id in self._sql("SELECT kind, order_id FROM requests WHERE key=?", self._named(key)):
                if kind in self.buyers and (stream := self.buyers[kind].record(order_id)):  # from before a restart
                    view, paid = self._looked_at(order_id, int(stream.offer.cap))
                    words, code = of_payment(paid, None) if view else (UNREACHED, "unreachable")
                    return {"order": order_id, "text": stream.text, "over": True, "trouble": words, **({"code": code} if code else {}),
                            "view": view, "payment": paid}
            self.require_list()  # the page takes "no record" for "not paid"
            raise Problem("no_record", "本机没有这个请求的记录。", 404)
        over, order = job.over, job.order if job.stream or job.over and job.kind in self.buyers else None
        view, paid = self._looked_at(order, job.asked) if order else (None, self._unpaid(job, over))
        words, code = (None, None) if not over else of_payment(paid, job.trouble) if view or not order else (UNREACHED, "unreachable")
        return {"order": order, "text": job.stream.text if job.stream else job.text, "over": over, "trouble": words,
                **({"code": code} if code else {}), **({"blocked_by": job.trouble.order} if over and job.trouble and job.trouble.order else {}),
                "view": view, "payment": paid}

    def _looked_at(self, order_id: str, asked: int) -> tuple[dict | None, dict]:
        """While the chain is silent, at least which order it is about."""
        try:
            view = self.view(order_id)
            return view, view["payment"]
        except (ChainError, *UNREACHABLE):
            return None, payment.cannot_be_asked(order_id, asked)

    def _unpaid(self, job: Job, over: bool) -> dict:
        """Of a request that has not come to a payment that anybody could look at, or never will."""
        look, code = payment.Look(self.home), job.trouble.code if over and job.trouble else None
        if job.tried is None:
            return payment.before(look, None, job.asked, working=not over, code=code)
        contract, order_id, until = job.tried
        try:
            now, order = contract.block_time(), contract.order(order_id)  # as in `view`
            if order.state != "None":  # paid at this very moment, or in a block that replaced another one
                cost = order.amount - (recovery.closed(contract, order_id)[0] if order.state in OVER else 0)  # the kind is not known any more
                return payment.after(look, contract, order_id, order, now, charged=cost, read=False, working=not over, code=code)
            stream = self.buyers[job.kind].record(order_id) if job.kind in self.buyers else None
            return payment.before(look, order_id, job.asked, contract=contract, payment_sent=bool(stream and stream.payment_sent),
                                  expires_at=until, now=now, record=stream is not None, working=not over, code=code)
        except (BuyerError, ChainError, *UNREACHABLE):
            return payment.cannot_be_asked(order_id, job.asked, code)

    def text(self, order_id: str) -> dict:
        _, stream = self._stream(order_id)
        return {"prompt": stream.sent.prompt, "text": stream.text, "problems": len(stream.problems or ())}

    def act(self, order_id: str, action: str, cost: str | None = None) -> dict:
        """cost: what the owner saw when agreeing to pay."""
        buyer, stream = self._stream(order_id)
        with self._lock:
            lock = self._order_locks.setdefault(order_id, threading.Lock())
        more = {}
        with lock:
            now = buyer.view(stream)
            done = {"confirm": "Settled", "dispute": "Rejected", "reject": "Rejected", "refund": "Refunded"}.get(action)
            if done and now["state"] == done:
                return self.view(order_id) | {"already": True}
            if action not in now["actions"]:
                raise Problem("not_now", "这个操作现在不能做，请刷新后查看状态。", 409)
            if action == "confirm" and cost is not None and cost != now["cost"]:
                raise Problem("other_amount", "金额与订单不一致，没有操作。")
            if action == "fetch":
                self.resume(order_id)
            elif action == "stop":
                buyer.stop(stream)
            elif action == "continue":
                more["heard"] = buyer.go_on(stream)  # if not, the seller may have stopped waiting already
            elif action == "reject":
                buyer.reject(stream)
            elif action == "dispute":
                most, reported = stream.counted, now["reported"]
                buyer.dispute(stream, (min(most[0], reported["input"]), min(most[1], reported["output"])))
            else:
                buyer.chain.close(action, order_id)
        return self.view(order_id) | {"already": False, **more}

    def lower(self, order_id: str, budget: int) -> dict:
        """Another budget for an answer that is still arriving."""
        buyer, stream = self._stream(order_id)
        if buyer.name != "staged":
            raise Problem("no_steps", "这一单用旧规则，不能中途改上限。你可以立即停止。", 409)
        if "stop" not in buyer.view(stream)["actions"]:
            raise Problem("not_now", "这一单已经写完或结束，不能再改上限。", 409)
        try:
            buyer.lower(stream, budget)
        except TooLow as error:
            raise Problem("too_low", f"已确认的部分加下一段最多要花 {plain(error.least)} 模拟 USDC，上限不能更低。你可以立即停止。", 409) from None
        return self.view(order_id)


def affordable(tariff: Tariff, input_units: int, spend: int) -> int:
    """The longest answer that costs no more than this, question included."""
    if tariff.output_price == 0:
        return tariff.max_output
    return max(0, min(tariff.max_output, ((spend + 1) * 1000 - 1 - tariff.input_price * input_units) // tariff.output_price))


# -- HTTP -------------------------------------------------------------------------------------------
class Part(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text"]
    text: str


class Said(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "developer", "user", "assistant"]
    content: str | list[Part]


class Ours(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_spend: int | None = Field(None, ge=1, description="base units of mUSD for this request")
    max_output_chars: int | None = Field(None, ge=1)
    listing: str | None = Field(None, max_length=200)
    billing: Literal["auto", "metered", "fixed"] = "auto"
    stop_at: int | None = Field(None, ge=1, description="stop the answer before it costs more base units than this")
    preview: bool = Field(False, description="stop after one step unless POST /v1/orders/{order}/continue comes in time; needs stream")
    # A weaker rule is never taken without a word: the caller has to accept it before anything is paid.
    earlier_rule: bool = Field(False, description="paid by use also by the earlier rule, without confirmations in steps")
    steps_only: bool = Field(False, description="never by the earlier rule, whatever else is said")


class Chat(BaseModel):
    """Fields that would be ignored are refused instead, so that nobody pays for something else than was asked for."""

    model_config = ConfigDict(extra="forbid")
    model: str = Field(max_length=200)
    messages: list[Said] = Field(min_length=1, max_length=200)
    stream: bool = False
    max_tokens: int | None = Field(None, ge=1)
    temperature: float = Field(0, ge=0, le=2)
    seed: int = Field(0, ge=0, lt=2**53)
    n: Literal[1] = 1
    user: str | None = None
    peercompute: Ours = Ours()

    def prompt(self) -> str:
        said = [(m.role, m.content if isinstance(m.content, str) else "".join(p.text for p in m.content)) for m in self.messages]
        return said[0][1] if len(said) == 1 and said[0][0] == "user" else "\n\n".join(f"{role}: {text}" for role, text in said)


def api_app(requests: Requests, key: str, port: int, most: int) -> FastAPI:
    """`most`: base units one request may cost if it names no lower limit."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def fail(code: str, message: str, status: int) -> JSONResponse:
        return JSONResponse({"error": {"message": message, "type": "peercompute_error", "code": code}}, status)

    def authorize(authorization: str = Header(""), host: str = Header("")):
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise Problem("wrong_address", "请使用终端显示的地址。", 403)
        if not hmac.compare_digest(authorization.encode(), f"Bearer {key}".encode()):
            raise Problem("no_key", "密钥不正确。", 401)

    def trouble(_, error: Exception):
        said = explain(error)
        return fail(said.code, said.message, said.status)

    for kind in (Problem, BuyerError, ProtocolError, ChainError, LockedError, *UNREACHABLE):
        app.add_exception_handler(kind, trouble)

    @app.exception_handler(RequestValidationError)
    def invalid(_, error):  # never echoes the input
        names = sorted({".".join(str(p) for p in e["loc"][1:3]) for e in error.errors()})[:5]
        return fail("invalid", "不支持或格式不对的字段：" + label("、".join(names)), 400)

    def about(job: Job) -> dict:
        by_use = job.kind in requests.buyers
        said = {"order": job.order, "billing": "metered" if by_use else job.kind,
                "usage_counted_by": "both sides, in characters" if by_use else "seller"}
        if job.kind == "fixed" and job.why:
            said["fixed_because"] = job.why
        if by_use and job.stream:
            view = requests.view(job.order)
            said |= {k: view[k] for k in ("state", "counted", "reported", "count_differs", "cost", "cap", "fee", "first_ms", "chars_per_s",
                                          "reconnects", "finish", "simulated", "rule", "step", "confirmed", "at_risk", "budget", "preview", "if_ended_now", "gas") if k in view}
        return said

    def finish(job: Job) -> str:
        """Programs know only this word. An answer that ended for want of a confirmation is cut, too, and must not look whole."""
        cut = job.stream and job.stream.end and FINISH[job.stream.end.receipt.finish] in ("limit", "unconfirmed")
        return "length" if cut else "stop"

    @app.post("/v1/chat/completions", dependencies=[Depends(authorize)])
    async def chat(wanted: Chat, idempotency_key: Annotated[str | None, Header(max_length=200)] = None):
        if not idempotency_key:
            raise Problem("no_idempotency_key", "请带上 Idempotency-Key 请求头：同一个键不会重复下单。", 400)
        ours = wanted.peercompute
        if (ours.max_spend or most) > most:
            raise Problem("over_budget", "超过启动时设定的单次上限。没有付款。", 402)
        wish = Wish(wanted.prompt(), wanted.model, ours.max_spend or most, ours.max_spend is not None, ours.max_output_chars, wanted.max_tokens,
                    round(wanted.temperature * 1000), wanted.seed, ours.listing, ours.billing,
                    None if ours.earlier_rule and not ours.steps_only else ANY_STEP, ours.preview,
                    stop_at=ours.stop_at)
        if not wish.prompt:
            raise Problem("invalid", "问题是空的。", 400)
        if ours.preview and not wanted.stream:
            raise Problem("invalid", "先看一段再决定（preview）需要同时设 stream: true，否则看不到内容。没有付款。", 400)
        job = await asyncio.to_thread(requests.begin, idempotency_key, wish)
        named, at = "chatcmpl-" + job.key[:24], int(time.time())

        if not wanted.stream:
            while not job.over:
                await asyncio.sleep(0.05)
            if job.trouble:
                return fail(job.trouble.code, job.trouble.message, job.trouble.status)
            return JSONResponse({
                "id": named, "object": "chat.completion", "created": at, "model": wanted.model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": job.text}, "finish_reason": finish(job)}],
                **({"usage": job.usage} if job.usage else {}), "peercompute": await asyncio.to_thread(about, job)})
        while not (job.text or job.over):  # so that a refusal before the first word is an ordinary one
            await asyncio.sleep(0.03)
        if job.trouble and not job.text:
            return fail(job.trouble.code, job.trouble.message, job.trouble.status)

        def event(delta: dict, reason: str | None = None, **more) -> str:
            return "data: " + json.dumps({"id": named, "object": "chat.completion.chunk", "created": at, "model": wanted.model, "choices": [
                {"index": 0, "delta": delta, "finish_reason": reason}], **more}) + "\n\n"

        async def events():
            sent, heard, told = 0, time.monotonic(), False
            yield event({"role": "assistant", "content": ""})
            while True:
                over, text = job.over, job.text  # in this order: nothing is added once it is over
                if len(text) > sent:
                    yield event({"content": text[sent:]})
                    sent, heard = len(text), time.monotonic()
                if over:
                    break
                if not told and getattr(job.stream, "preview", None) and job.stream.asked_at:  # which order, and how long
                    told = True
                    yield event({}, peercompute=await asyncio.to_thread(about, job))
                if time.monotonic() - heard > 10:
                    yield ": waiting\n\n"
                    heard = time.monotonic()
                await asyncio.sleep(0.03)
            if job.trouble:
                yield "data: " + json.dumps({"error": {"message": job.trouble.message, "type": "peercompute_error", "code": job.trouble.code}}) + "\n\n"
                return
            yield event({}, finish(job), **({"usage": job.usage} if job.usage else {}), peercompute=await asyncio.to_thread(about, job))
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers={"cache-control": "no-store"})

    @app.get("/v1/models", dependencies=[Depends(authorize)])
    def models():
        names = sorted({e.listing.terms.model for e in trading.read_board(requests.chain)[0] if e.state == "active"})
        return {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "peercompute"} for n in ["auto", *names]]}

    @app.get("/v1/usage", dependencies=[Depends(authorize)])
    def usage():
        return requests.used() | {"max_per_request": str(most)}

    @app.get("/v1/orders", dependencies=[Depends(authorize)])
    def orders():
        return requests.streams()

    @app.post("/v1/orders/{order}/{action}", dependencies=[Depends(authorize)])
    def act(order: Annotated[str, Field(pattern=r"^0x[0-9a-f]{64}$")], action: Literal["stop", "continue", "fetch", "confirm", "dispute", "reject", "refund"]):
        return requests.act(order, action)

    return app
