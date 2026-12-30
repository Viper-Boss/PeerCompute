"""Seller: answers that are read while they are written, and paid by use. Next to the fixed price, not instead of it.

What both sides agree on before any money is locked, all of it in the signed quote:

- The unit is one Unicode character of the question or the answer, because both sides can count it themselves. Tokens
  are not used: only the seller could count them.
- The most it can cost is the price of the largest allowed question and answer. So much is locked and no more can ever
  be charged: the contract refuses a larger count, and the answer is cut at the limit.
- The receipt names the counts and the digest of the answer and is on the chain before the answer counts as delivered.
- If the buyer counted less: what both agree on is paid, and the difference is split in half. See `split_use`.
- Stopped before the start: everything back. Stopped later: the question and what was written until then is paid.
  Failed for whatever reason on the seller's side: everything back, and it is never run again.

Writing does not depend on the connection. Whoever loses it reads on from the last character; nothing runs twice.

`Streams` sells by this rule, and `StagedStreams` by one under which the buyer confirms what has arrived while it reads.
There the answer never gets further than one step beyond the last confirmation, and only that step can be disputed.
Both sides sign the size of the step before anything is paid. Each kind has its own contract, table and addresses.
"""

import asyncio
import json
import logging
import threading
import time
from collections.abc import AsyncIterator

from .backends import BackendError
from .chain import UNREACHABLE, ChainError, MeteredChain
from .config import MeteredConfig
from .fleet import SeatProof
from .protocol import (
    CHAIN_ID,
    FINISH,
    NOWHERE,
    UNIT,
    MeteredOffer,
    MeteredQuote,
    ProtocolError,
    SignedFetch,
    SignedProgress,
    SignedQuoteRequest,
    SignedRead,
    SignedStop,
    SignedStream,
    StagedOffer,
    StagedQuote,
    StreamEnd,
    UsageReceipt,
    charge,
    digest,
    exposure,
    fee_on,
    new_salt,
    require_signer,
    salted_digest,
    sign,
    units,
)
from .store import NOT_PAUSED, Store

log = logging.getLogger("peercompute.streaming")
MAX_AGE = 120  # seconds, of a signed request
MARGIN = 10  # seconds kept free for the delivery transaction
START_TIME = 30  # seconds the slot is kept after the last moment to pay
UNPAID_LIMIT, UNPAID_WINDOW = 3, 600
READERS = 4  # connections that read one answer at the same time
LAST_MOMENT = 2  # seconds for a last confirmation that is on its way while the buyer says stop
ASK_AGAIN = 1  # seconds after which a missing confirmation is asked for again
BEAT = 5  # seconds without news after which the reader hears that nothing is lost

# quoted -> running -> done -> closed;  quoted | running | done -> failed -> refunded
# quoted -> cancelled (given back, but it could still be paid) -> expired;  quoted -> expired
OPEN = "state NOT IN ('closed', 'refunded', 'expired')"
SCHEMA = """
CREATE TABLE IF NOT EXISTS {table} (
  id TEXT PRIMARY KEY, asked TEXT NOT NULL UNIQUE, buyer TEXT NOT NULL, offer TEXT NOT NULL, made_at INTEGER NOT NULL,
  pay_by INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'quoted', deliver_by INTEGER, request_digest TEXT,
  input_units INTEGER, output TEXT, ended TEXT, first_ms INTEGER, seconds REAL, erase_after INTEGER)
"""


class Live:
    """An answer that is being written."""

    def __init__(self, input_units: int):
        self.input_units, self.text, self.over, self.stop = input_units, "", False, threading.Event()
        self.began, self.first, self.last = time.monotonic(), None, None
        self.enough: float | None = None  # until when a last confirmation is waited for once the buyer wants no more
        self.waited = 0.0  # seconds for the buyer, which are not the model's
        # Characters the buyer has confirmed, and up to where a confirmation is needed now.
        self.confirmed, self.wanted, self.salt, self.news = 0, 0, "", threading.Condition()
        self.repeated = 0  # times that the buyer confirmed the same once more after the end was written

    def add(self, piece: str) -> None:
        self.last = time.monotonic()
        self.first = self.first or self.last
        self.text += piece

    def speed(self) -> float | None:
        """Characters per second after the first ones."""
        span = self.last - self.first if self.first else 0
        return round(units(self.text) / span, 1) if span > 0 else None

    def first_ms(self) -> int | None:
        return round((self.first - self.began) * 1000) if self.first else None


class Streams:
    table, name, offer_type = "streams", "metered", MeteredOffer

    def __init__(self, service, chain: MeteredChain, rules: MeteredConfig | None):
        """Without `rules` nothing new is sold, but open orders are finished."""
        self.service, self.chain, self.rules, self.store = service, chain, rules, service.store
        self.escrow = chain.deployment.escrow
        self.live: dict[str, Live] = {}
        self.ending: dict[str, Live] = {}  # written to the end, but not delivered: the last confirmation may still come
        self.missing: set[str] = set()  # work was done for them, but the chain does not show their payment any more
        self._readers: dict[str, int] = {}
        self._threads: list[threading.Thread] = []
        self._lock = service.by_use_lock
        for row in self._rows(f"SELECT offer FROM {self.table} WHERE {OPEN}"):
            if json.loads(row["offer"])["escrow"] != self.escrow:
                raise ChainError("this folder has open orders paid by use that were made the other way (direct or through"
                                 " the market); run it that way until they are finished, or use another --home")
        self.store._run(f"UPDATE {self.table} SET state='failed' WHERE state='running'")  # interrupted: never run again
        for row in self._rows(f"SELECT id, pay_by FROM {self.table} WHERE state='quoted'"):
            service._slots.reserve(row["id"], row["pay_by"] + START_TIME)

    @classmethod
    def prepare(cls, store: Store) -> bool:
        """Creates the table. Whether there is anything to finish."""
        store._run(SCHEMA.format(table=cls.table))
        return bool(store._all(f"SELECT 1 FROM {cls.table} WHERE {OPEN} LIMIT 1"))

    def _rows(self, sql: str, *args):
        return self.store._all(sql, *args)

    def _row(self, order_id: str):
        rows = self._rows(f"SELECT * FROM {self.table} WHERE id=?", order_id)
        if not rows:
            raise self._refused(404, "unknown_order", "unknown order")
        return rows[0]

    def _move(self, order_id: str, old: str, new: str) -> bool:
        return 1 == self.store._run(f"UPDATE {self.table} SET state=? WHERE id=? AND state=?", new, order_id, old)

    @staticmethod
    def _refused(status: int, code: str, message: str, retry_after: int | None = None):
        from .provider import Refused

        return Refused(status, code, message, retry_after)

    def _require(self, message, signature: str, buyer: str, issued_at: int | None = None) -> None:
        try:
            require_signer(message, self.escrow, signature, buyer)
        except ProtocolError:
            raise self._refused(401, "bad_signature", "not signed by the buyer of this order") from None
        if issued_at is not None and abs(time.time() - issued_at) > MAX_AGE:
            raise self._refused(401, "stale", "signed request is too old; are both clocks right?")

    def announce(self) -> dict | None:
        rules, config = self.rules, self.service.config
        return self._sells() and {
            "escrow": self.escrow, "unit": UNIT, "input_price": str(rules.input_price), "output_price": str(rules.output_price),
            "max_input": config.terms.max_prompt_chars, "max_output": rules.max_output_chars,
            "delivery_window": config.offer.delivery_window, "review_window": config.offer.review_window}

    def _sells(self) -> MeteredConfig | None:
        return self.rules if self.rules and self.rules.earlier_rule else None

    # -- before the payment -------------------------------------------------------------------------
    def quote(self, sent: SignedQuoteRequest) -> MeteredOffer:
        """A quote together with a slot, for a buyer who could pay. Asking again with the same words gets the same."""
        asked, service, rules, config = sent.request, self.service, self.rules, self.service.config
        self._require(asked, sent.signature, asked.buyer, asked.issuedAt)
        if self._sells() is None:
            raise self._refused(404, "not_metered", "this seller sells nothing by use")
        if asked.buyer == service.address:
            raise self._refused(400, "bad_buyer", "buyer and seller must differ")
        if not (0 < asked.maxInput <= config.terms.max_prompt_chars and 0 < asked.maxOutput <= rules.max_output_chars):
            raise self._refused(400, "bad_request", "more than this seller accepts")
        service._ask_guard()
        if service.paused:
            raise self._refused(503, "paused", "provider is not accepting orders")
        named, now = digest(asked, self.escrow), int(time.time())
        with self._lock:
            if known := self._rows(f"SELECT * FROM {self.table} WHERE asked=?", named):
                if known[0]["state"] == "quoted" and known[0]["pay_by"] > now:
                    return self.offer_type.model_validate_json(known[0]["offer"])
                raise self._refused(409, "expired", "this quote is used or over; ask for a new one")
            self._limit_unpaid(asked.buyer, now)
            offer = self._offer(asked.buyer, asked.maxInput, asked.maxOutput)
            order_id, quote = digest(offer.quote, self.escrow), offer.quote
            if not 0 < offer.cap <= self.chain.max_amount():
                raise self._refused(400, "bad_request", "the limit costs nothing, or more than the contract accepts")
            if self.chain.balance(asked.buyer) < offer.cap:
                raise self._refused(402, "insufficient_balance", "a slot is kept only for buyers who could pay")
            limit = config.offer.max_open_orders - self.store.open_count()
            if sum(kind._count() for kind in service.by_use) >= limit:
                raise self._refused(503, "busy", "too many open orders; try again later")
            service.require_loss_limit(quote)  # once more: it may have been lowered while the chain was asked
            if not service._slots.reserve(order_id, quote.expiresAt + START_TIME):
                raise service._busy("no free slot; nothing was reserved")
            try:
                with service._reserving:  # the sweeper must not find a seat without its order
                    service._take_seat(order_id, quote)
                    stored = self.store._run(
                        f"INSERT INTO {self.table} (id, asked, buyer, offer, made_at, pay_by) SELECT ?,?,?,?,?,? WHERE {NOT_PAUSED}",
                        order_id, named, asked.buyer, offer.model_dump_json(), now, quote.expiresAt)
                if not stored:
                    raise self._refused(503, "paused", "provider is not accepting orders")
            except BaseException:
                self._free(order_id)
                raise
        log.info("quoted by use order=%s", order_id)
        return offer

    def _offer(self, buyer: str, max_input: int, max_output: int) -> MeteredOffer:
        service = self.service
        quote = self.draft(buyer, max_input, max_output, self.chain.now() + self.rules.quote_ttl)
        service.require_loss_limit(quote)
        return self.offer_type(chain_id=CHAIN_ID, escrow=self.escrow, quote=quote, terms=service.config.terms,
                            binding=service.binding, signature=sign(quote, self.escrow, service.chain.account))

    def draft(self, buyer: str, max_input: int, max_output: int, expires: int) -> MeteredQuote:
        """What would be signed."""
        service, rules, offer = self.service, self.rules, self.service.config.offer
        draft = MeteredOffer.model_construct(terms=service.config.terms, binding=service.binding)
        return self._quote_type(
            buyer=buyer, seller=service.address, token=self.chain.deployment.token, unit=UNIT, inputPrice=rules.input_price,
            outputPrice=rules.output_price, maxInput=max_input, maxOutput=max_output, termsHash=draft.terms_hash(),
            expiresAt=expires, deliveryWindow=offer.delivery_window, reviewWindow=offer.review_window,
            nonce=new_salt(), **self._rule())

    # What the other kind does differently, up to the payment.
    _quote_type = MeteredQuote

    def _rule(self) -> dict:
        return {}

    def _limit_unpaid(self, buyer: str, now: int) -> None:
        """As for reservations: one unpaid quote at a time for each buyer, and few that come to nothing."""
        recent = sorted((r for kind in self.service.by_use for r in kind._unpaid(buyer, now)), key=lambda r: r["made_at"])
        if current := [r for r in recent if r["state"] == "quoted" and r["pay_by"] > now]:
            raise self._refused(429, "too_many_reservations", "you already have a quote that is not paid",
                                current[0]["pay_by"] - now)
        if len(recent) >= UNPAID_LIMIT:
            raise self._refused(429, "too_many_reservations", "too many quotes without a payment",
                                recent[-UNPAID_LIMIT]["made_at"] + UNPAID_WINDOW - now)

    def _unpaid(self, buyer: str, now: int) -> list:
        return [r for r in self._rows(
            f"SELECT id, made_at, pay_by, state FROM {self.table} WHERE buyer=? AND made_at > ? AND deliver_by IS NULL"
            " AND state IN ('quoted', 'cancelled', 'expired')", buyer, now - UNPAID_WINDOW)
            if r["state"] == "expired" or self.chain.order(r["id"]).state == "None"]

    def _count(self) -> int:
        return self._rows(f"SELECT COUNT(*) n FROM {self.table} WHERE {OPEN}")[0]["n"]

    def _free(self, order_id: str) -> None:
        self.service._slots.cancel(order_id)
        self.service._leave_seat(order_id)

    def needing_seats(self) -> set[str]:
        return {r["id"] for r in self._rows(f"SELECT id FROM {self.table} WHERE state IN ('quoted', 'running')")}

    # -- writing ------------------------------------------------------------------------------------
    def start(self, sent: SignedStream) -> dict:
        """Begins the only run this order will ever get. Asking again only tells how it stands."""
        request, order_id, service = sent.request, sent.request.orderId, self.service
        row = self._row(order_id)
        offer = self.offer_type.model_validate_json(row["offer"])
        self._require(request, sent.signature, offer.quote.buyer)
        if request.promptDigest != salted_digest(sent.prompt_salt, sent.prompt):
            raise self._refused(400, "bad_prompt", "prompt does not match the signed digest")
        if not 0 < units(sent.prompt) <= offer.quote.maxInput:
            raise self._refused(400, "bad_prompt", "prompt is empty or longer than agreed")
        named = digest(request, self.escrow)
        if row["state"] != "quoted":
            return self._standing(row, named)
        self._check_funding(order_id, offer)
        service.may_sell()
        if service.paused or offer.terms != service.config.terms or offer.binding != service.binding:
            self._give_back(order_id, "quoted")
            raise self._refused(503, "refunded", "provider stopped accepting work; the order is being refunded")
        ticket = service._slots.acquire(key=order_id)
        if ticket is None:
            raise service._busy("all slots are in use; retry before the delivery deadline")
        live = Live(units(sent.prompt))
        live.salt, live.waited = sent.prompt_salt, service._slots.switched(ticket)  # loading is not the model's time either
        began = False
        try:
            with self._lock:  # `stop` gives back the seat of an order that was not started
                if self._row(order_id)["state"] == "quoted":
                    try:
                        service._take_seat(order_id, offer.quote)
                    except Exception as error:
                        raise self._refused(503, "busy", getattr(error, "message", "no seat"), 5) from None
                    self.live[order_id] = live
                    began = 1 == self.store._run(
                        f"UPDATE {self.table} SET state='running', request_digest=?, input_units=? WHERE id=? AND state='quoted'"
                        f" AND {NOT_PAUSED}", named, live.input_units, order_id)
                    if not began:
                        del self.live[order_id]
        finally:
            if not began:
                service._slots.release(ticket)
        if not began:
            return self._standing(self._row(order_id), named)
        self.store.count_run()
        thread = threading.Thread(target=self._write, args=(order_id, offer, sent, named, ticket, live), daemon=True)
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()
        return {"state": "running"}

    def _standing(self, row, named: str) -> dict:
        if row["state"] in ("failed", "refunded"):
            raise self._refused(502, "inference_failed", "no complete answer was produced; the order is being refunded")
        if row["state"] in ("cancelled", "expired"):
            raise self._refused(409, "cancelled", "this order was cancelled; a payment is given back")
        if row["state"] == "quoted":  # paused at this very moment
            raise self._refused(503, "busy", "provider is just pausing; retry", 5)
        if row["request_digest"] != named:
            raise self._refused(409, "order_used", "this order already has a different request")
        return {"state": row["state"]}

    def _check_funding(self, order_id: str, offer: MeteredOffer) -> None:
        self.service._require_checked()
        order = self.chain.order(order_id)
        if order.state != "Funded" or order.amount != offer.cap:
            raise self._refused(402, "not_funded", f"order is {order.state} on chain, not Funded")
        self.store._run(f"UPDATE {self.table} SET deliver_by=? WHERE id=?", order.deliver_by, order_id)
        if order.deliver_by - self.chain.now() < self._time_needed(offer):
            self._give_back(order_id, "quoted")
            raise self._refused(409, "too_late", "not enough time left; the order is being refunded")
        self.service.require_depth(self.chain, order_id)

    def _time_needed(self, offer: MeteredOffer) -> int:
        """Seconds before the delivery deadline at which an order must have started."""
        return self.service.config.offer.inference_timeout + self.service._slots.loading() + MARGIN

    def _write(self, order_id: str, offer: MeteredOffer, sent: SignedStream, named: str, ticket, live: Live) -> None:
        """In its own thread, whoever listens. It ends the same way with or without a reader."""
        service, request, most = self.service, sent.request, offer.quote.maxOutput
        try:
            try:
                finish, stop_at = 0, live.began + service.config.offer.inference_timeout
                written_by = time.monotonic() + self._time_until_written(order_id, offer)
                source = service.backend.stream(sent.prompt, min(most, offer.terms.max_output_tokens),
                                                request.temperatureMilli / 1000, request.seed)
                for piece in source:
                    if live.stop.is_set():
                        finish = 2
                        break
                    if time.monotonic() - live.waited > stop_at:
                        raise BackendError("the answer took too long")
                    piece.encode("utf-8")  # half of a character pair could be neither sent nor signed
                    while piece and not finish:
                        room = min(most, self._allowed(live, offer)) - units(live.text)
                        if room > 0:
                            live.add(piece[:room])
                            piece = piece[room:]
                        elif units(live.text) >= most:
                            finish = 1
                        else:
                            finish = self._wait(order_id, live, offer, written_by)
                    if finish:
                        break
                if hasattr(source, "close"):
                    source.close()
                if not live.text and finish == 0:
                    raise BackendError("model server returned no text")
                salt = new_salt()
                receipt = UsageReceipt(
                    orderId=order_id, requestDigest=named, termsHash=offer.quote.termsHash,
                    outputDigest=salted_digest(salt, live.text), inputUnits=live.input_units, outputUnits=units(live.text),
                    finish=finish, completedAt=self.chain.now())
                end = StreamEnd(receipt=receipt, output_salt=salt, signature=sign(receipt, self.escrow, service.chain.account))
                in_time = 1 == self.store._run(
                    f"UPDATE {self.table} SET state='done', output=?, ended=?, first_ms=?, seconds=? WHERE id=? AND state='running'",
                    live.text, end.model_dump_json(), live.first_ms(), round(time.monotonic() - live.began, 3), order_id)
                if in_time:
                    self._written(order_id, live, finish)
                else:
                    log.warning("answer discarded, order was closed meanwhile order=%s", order_id)
            except Exception as error:
                log.warning("streaming failed order=%s error=%s", order_id, type(error).__name__)
                try:
                    self._give_back(order_id, "running")
                except Exception as second:  # the program is ending; the next start finds it and refunds it
                    log.warning("order=%s is left for the next start: %s", order_id, type(second).__name__)
                return
        finally:
            live.over = True
            service._slots.release(ticket)
            service._leave_seat(order_id)
            self.live.pop(order_id, None)
        self._last_word(order_id, offer, live)
        try:
            self._commit(order_id)
        except Exception as error:
            log.warning("delivery pending order=%s error=%s", order_id, type(error).__name__)  # the sweeper tries again

    # Nothing of this is needed if the buyer need not confirm.
    def _allowed(self, live: Live, offer: MeteredOffer) -> int:
        """How long the answer may be for now."""
        return offer.quote.maxOutput

    def _time_until_written(self, order_id: str, offer: MeteredOffer) -> float:
        return 0

    def _wait(self, order_id: str, live: Live, offer: MeteredOffer, written_by: float) -> int:
        """Until more may be written: 0, or how the answer ends (an index of FINISH)."""
        raise AssertionError("never needed")

    def _written(self, order_id: str, live: Live, finish: int) -> None:
        pass

    def _last_word(self, order_id: str, offer: MeteredOffer, live: Live) -> None:
        pass

    def wait(self, timeout: float = 30) -> None:
        """Until nothing is being written any more."""
        for thread in self._threads:
            thread.join(timeout)

    def _commit(self, order_id: str, again: bool = False) -> None:
        """again: the chain has just shown the order as not delivered, so that an earlier transaction no longer counts."""
        end = StreamEnd.model_validate_json(self._row(order_id)["ended"])
        if end.deliver_tx is not None and not again:
            return
        receipt = end.receipt
        try:
            tx = self._deliver(order_id, receipt)
        except (ChainError, *UNREACHABLE):
            if self.chain.order(order_id).output_digest == receipt.outputDigest:
                return  # by the sweeper at the same moment, or before a crash
            raise
        self.store._run(f"UPDATE {self.table} SET ended=? WHERE id=?", end.model_copy(update={"deliver_tx": tx}).model_dump_json(),
                        order_id)
        log.info("delivered by use order=%s", order_id)

    def _deliver(self, order_id: str, receipt: UsageReceipt) -> str:
        return self.chain.deliver_use(order_id, receipt.outputDigest, receipt.inputUnits, receipt.outputUnits)

    def stop(self, sent: SignedStop) -> dict:
        """The buyer wants no more. Before the start everything goes back; afterwards the rest is not written."""
        order_id = sent.request.orderId
        row = self._row(order_id)
        self._require(sent.request, sent.signature, row["buyer"], sent.request.issuedAt)
        with self._lock:
            if self._move(order_id, "quoted", "cancelled"):
                self._free(order_id)
            elif live := self.live.get(order_id) or self.ending.get(order_id):
                live.enough = time.monotonic() + LAST_MOMENT
                live.stop.set()
                with live.news:
                    live.news.notify_all()
        row = self._row(order_id)
        if row["state"] == "cancelled":
            self._settle(row, self.chain.block_time())
        return {"state": self._row(order_id)["state"]}

    def seat(self, sent: SignedFetch) -> SeatProof:
        """The promises of the other machines, for the buyer of the order."""
        self._require(sent.fetch, sent.signature, self._row(sent.fetch.orderId)["buyer"])
        proof = self.service.fleet and self.service.fleet.proof(sent.fetch.orderId)
        if not proof:
            raise self._refused(404, "no_seat", "no seat is kept for this order")
        return proof

    # -- reading ------------------------------------------------------------------------------------
    def read(self, sent: SignedRead) -> AsyncIterator[str]:
        """Lines of JSON from the given character on, until the signed end. Checked before the first line."""
        order_id, at = sent.request.orderId, sent.request.offset
        row = self._row(order_id)
        self._require(sent.request, sent.signature, row["buyer"], sent.request.issuedAt)
        if row["state"] in ("quoted", "cancelled", "expired"):
            raise self._refused(409, "not_started", "no request received yet")
        if row["state"] not in ("failed", "refunded") and row["output"] is None and row["state"] != "running":
            raise self._refused(410, "erased", "the answer was erased after its retention period")
        with self._lock:
            if self._readers.get(order_id, 0) >= READERS:
                raise self._refused(429, "rate_limited", "too many connections read this answer")
            self._readers[order_id] = self._readers.get(order_id, 0) + 1
        return self._lines(order_id, at)

    async def _lines(self, order_id: str, at: int) -> AsyncIterator[str]:
        def line(**said) -> str:
            return json.dumps(said, ensure_ascii=True) + "\n"

        try:
            heard, said_at, before = time.monotonic(), 0.0, None
            while True:
                live, row = self.live.get(order_id), None
                if (asked := self._question(order_id, at)) and (asked != before or time.monotonic() - said_at > ASK_AGAIN):
                    yield line(confirm=asked)
                    said_at, before = time.monotonic(), asked
                    heard = said_at
                text = live.text if live else None
                if live is None:
                    row = await asyncio.to_thread(self._row, order_id)
                    text = row["output"]
                if text is not None and len(text) > at:
                    yield line(at=at, text=text[at:])
                    at, heard = len(text), time.monotonic()
                if row and row["state"] in ("failed", "refunded"):
                    yield line(failed=True)
                    return
                if row and row["ended"]:
                    end = json.loads(row["ended"])
                    if end["deliver_tx"] or row["state"] == "closed":
                        yield line(end=end)
                        return
                if time.monotonic() - heard > BEAT:
                    yield line(waiting=True)
                    heard = time.monotonic()
                await asyncio.sleep(0.03 if live else 0.2)
        finally:
            with self._lock:
                self._readers[order_id] -= 1
                if not self._readers[order_id]:
                    del self._readers[order_id]

    def _question(self, order_id: str, at: int) -> int | None:
        """Up to where this reader, who has `at` characters, is asked to confirm now."""
        return None

    # -- for the owner --------------------------------------------------------------------------------
    def speeds(self, since: int, until: int) -> list[tuple[int | None, float | None]]:
        """Milliseconds to the first character and characters per second, of the answers written in that time by the
        model that is sold now."""
        found, now = [], self.offer_type.model_construct(terms=self.service.config.terms, binding=self.service.binding)
        terms = now.terms_hash()
        for row in self._rows(f"SELECT ended, first_ms, seconds FROM {self.table} WHERE ended IS NOT NULL AND made_at>=? AND made_at<?", since, until):
            said = json.loads(row["ended"])["receipt"]
            if said["outputUnits"] and said["termsHash"] == terms:
                found.append((row["first_ms"], self._pace(row, said["outputUnits"])))
        return found

    @staticmethod
    def _pace(row, made: int) -> float | None:
        """Without the time before the first character: waiting for a slot or for loading is no slow writing."""
        writing = (row["seconds"] or 0) - (row["first_ms"] or 0) / 1000
        return made / writing if writing > 0.001 else None

    def status(self) -> dict:
        """No question and no answer. Buyers appear by the start of their address only."""
        found = []
        for row in self._rows(f"SELECT * FROM {self.table} WHERE {OPEN} OR state='closed' ORDER BY made_at DESC LIMIT 20"):
            offer, live = self.offer_type.model_validate_json(row["offer"]), self.live.get(row["id"])
            end = json.loads(row["ended"])["receipt"] if row["ended"] else None
            made = units(live.text) if live else end["outputUnits"] if end else 0
            used = row["input_units"] or 0
            speed = live.speed() if live else (pace := self._pace(row, made)) and round(pace, 1)
            cost = charge(offer.quote, used, made)
            found.append({
                "order": row["id"], "state": row["state"], "buyer": row["buyer"][:8], "input_units": used, "output_units": made,
                "max_output": offer.quote.maxOutput, "charge": str(cost), "cap": str(offer.cap),
                "fee": str(fee_on(cost, self.chain.fee_bps)), "first_ms": live.first_ms() if live else row["first_ms"],
                "chars_per_s": speed, "finish": FINISH[end["finish"]] if end else None,
                "payment_missing": row["id"] in self.missing, **self._more(row, offer, used)})
        return {"offered": self.announce(), "rule": self.name, "orders": found, "simulated": self.service.config.terms.backend == "simulated"}

    def _more(self, row, offer: MeteredOffer, used: int) -> dict:
        return {}

    # -- housekeeping -------------------------------------------------------------------------------
    def sweep(self, now: int) -> None:
        for row in self._rows(f"SELECT * FROM {self.table} WHERE {OPEN} AND state<>'running'"):
            try:
                self._settle(row, now)
            except Exception as error:
                log.warning("sweep will retry order=%s error=%s", row["id"], type(error).__name__)
        self.store._run(f"UPDATE {self.table} SET output=NULL WHERE output IS NOT NULL AND state IN ('closed', 'refunded')"
                        " AND COALESCE(erase_after, 0) < ?", now)
        self.store._run(f"DELETE FROM {self.table} WHERE state='expired' AND made_at < ?", int(time.time()) - 86400)

    def _settle(self, row, now: int) -> None:
        order_id, state = row["id"], row["state"]
        order = self.chain.order(order_id)
        self._note_missing(order_id, state in ("done", "failed") and order.state == "None")
        if state in ("quoted", "cancelled"):
            if order.state == "None":
                if now > row["pay_by"] and self._move(order_id, state, "expired"):
                    self._free(order_id)
            elif state == "cancelled" or order.state != "Funded" or now > order.deliver_by or self.service.paused:
                self._give_back(order_id, state)
            else:
                self.store._run(f"UPDATE {self.table} SET deliver_by=? WHERE id=?", order.deliver_by, order_id)
        elif state == "failed":
            self._refund(order_id, order)
        elif state == "done":
            if order.state == "Funded" and now <= order.deliver_by:
                self._commit(order_id, again=True)
            elif order.state in ("Funded", "Refunded"):
                self._give_back(order_id, "done")
            elif order.state == "Delivered" and now <= order.review_by:
                pass  # the buyer may still read and decide
            elif order.state != "None":
                if order.state == "Delivered":
                    self.chain.close("claim", order_id)
                    log.info("claimed order=%s", order_id)
                ttl = self.service.config.offer.result_ttl
                keep = max(order.review_by, order.review_by - order.review_window + ttl)
                self.store._run(f"UPDATE {self.table} SET state='closed', erase_after=? WHERE id=? AND state='done'", keep, order_id)

    def _note_missing(self, order_id: str, missing: bool) -> None:
        """It may come back, and is then delivered or given back as if nothing had happened. Until then it is named."""
        if missing and order_id not in self.missing:
            log.warning("the chain does not show the payment any more order=%s", order_id)
        (self.missing.add if missing else self.missing.discard)(order_id)

    def _give_back(self, order_id: str, state: str) -> None:
        if self._move(order_id, state, "failed"):
            if state != "running":
                self._free(order_id)
            try:
                self._refund(order_id, self.chain.order(order_id))
            except Exception as error:
                log.warning("refund pending order=%s error=%s", order_id, type(error).__name__)

    def _refund(self, order_id: str, order) -> None:
        if order.state == "Funded":
            self.chain.close("refund", order_id)
            log.info("refunded order=%s", order_id)
        elif order.state == "None":
            return  # paid, but the connected chain does not know it: kept
        elif order.state != "Refunded":
            self._move(order_id, "failed", "done")  # a delivery believed lost was mined after all
            return
        self._move(order_id, "failed", "refunded")


class StagedStreams(Streams):
    """Confirmed by the buyer in steps, see PeerComputeStaged.sol for what that means for the money."""

    table, name, offer_type, _quote_type = "staged", "staged", StagedOffer, StagedQuote

    @classmethod
    def prepare(cls, store: Store) -> bool:
        found = super().prepare(store)
        if "progress" not in {r["name"] for r in store._all(f"PRAGMA table_info({cls.table})")}:
            store._run(f"ALTER TABLE {cls.table} ADD COLUMN progress TEXT")
        return found

    def _sells(self) -> MeteredConfig | None:
        return self.rules

    def _patience(self) -> int:
        """What the owner wants, as far as the time until the delivery allows it: a third of what the model and the
        delivery leave over. One is for the buyer to start, one for a confirmation, and one for the last word."""
        offer = self.service.config.offer
        return max(1, min(self.rules.confirm_wait, (offer.delivery_window - offer.inference_timeout - MARGIN) // 3))

    def announce(self) -> dict | None:
        said = super().announce()
        return said and {**said, "step": self.rules.step_chars, "patience": self._patience()}

    def _rule(self) -> dict:
        node = self.service.binding.node if self.service.binding else NOWHERE
        return {"step": self.rules.step_chars, "patience": self._patience(), "node": node}

    # -- writing no further than agreed ---------------------------------------------------------------
    def _allowed(self, live: Live, offer: StagedOffer) -> int:
        return live.confirmed + offer.quote.step

    def _time_needed(self, offer: StagedOffer) -> int:
        return super()._time_needed(offer) + 2 * offer.quote.patience

    def _time_until_written(self, order_id: str, offer: StagedOffer) -> float:
        """Seconds from now on after which there is only time left for the last confirmation and the delivery."""
        deadline = self._row(order_id)["deliver_by"]
        return deadline - self.chain.now() - MARGIN - offer.quote.patience

    def _wait(self, order_id: str, live: Live, offer: StagedOffer, written_by: float) -> int:
        """Planned backwards from the delivery deadline: whatever the model may still need of its time is kept free.
        So a buyer who is slow with every confirmation gets a shorter answer, but never one that is not delivered."""
        began = time.monotonic()
        model = self.service.config.offer.inference_timeout - (began - live.began - live.waited)
        until = min(written_by - model, began + offer.quote.patience)
        with live.news:
            live.wanted = units(live.text)
            while not live.stop.is_set() and live.confirmed + offer.quote.step <= live.wanted and time.monotonic() < until:
                live.news.wait(max(0.0, min(1.0, until - time.monotonic())))
            stopped, confirmed = live.stop.is_set(), live.confirmed + offer.quote.step > live.wanted
        # Not one step more for a payment that the chain has taken back.
        finish = 2 if stopped else 0 if confirmed and self._still_paid(order_id) else 3
        live.waited += time.monotonic() - began
        return finish

    def _still_paid(self, order_id: str) -> bool:
        try:
            missing = self.chain.order(order_id).state == "None"
        except (ChainError, *UNREACHABLE):
            return True  # unknown for a moment; the plan for the delivery holds all the same
        self._note_missing(order_id, missing)
        return not missing

    def _written(self, order_id: str, live: Live, finish: int) -> None:
        if finish != 3:  # whoever did not answer just now is not waited for once more
            live.wanted = units(live.text)
            self.ending[order_id] = live

    def _last_word(self, order_id: str, offer: StagedOffer, live: Live) -> None:
        """The slot is free again. A buyer who reads on confirms the end within moments."""
        if order_id not in self.ending:
            return
        until = time.monotonic() + offer.quote.patience
        with live.news:
            # A buyer who says stop after the end will hardly confirm it. One that stopped before may well do.
            while live.confirmed < live.wanted and time.monotonic() < (min(until, live.enough) if live.enough else until):
                live.news.wait(max(0.0, min(1.0, until - time.monotonic())))
        self.ending.pop(order_id, None)

    def confirm(self, sent: SignedProgress) -> dict:
        """Kept on disk before anything more is handed out. Once more, or an older one, changes nothing."""
        said, order_id = sent.progress, sent.progress.orderId
        row = self._row(order_id)
        self._require(said, sent.signature, row["buyer"])
        live = self.live.get(order_id) or self.ending.get(order_id)
        if live is None:
            kept = row["progress"] and SignedProgress.model_validate_json(row["progress"]).progress.outputUnits
            return {"confirmed": kept or 0, "over": True}
        with live.news:
            if said.outputUnits > live.confirmed:
                text = live.text[:said.outputUnits]
                if (said.inputUnits, said.outputUnits, said.textDigest) != (
                        live.input_units, units(text), salted_digest(live.salt, text)):
                    raise self._refused(409, "other_text", "this confirms something else than was written")
                self.store._run(f"UPDATE {self.table} SET progress=? WHERE id=?", sent.model_dump_json(), order_id)
                live.confirmed = said.outputUnits
                live.news.notify_all()
            elif said.outputUnits == live.confirmed and (live.stop.is_set() or order_id in self.ending):
                # Nothing more is written and the buyer repeats itself: that was its last word. Once may only mean that the
                # reply was lost, and that the buyer has not read the end yet. Whoever has nothing to add is asked again.
                live.repeated += 1
                if live.stop.is_set() or live.repeated > 1:
                    live.wanted = live.confirmed
                    live.news.notify_all()
            return {"confirmed": live.confirmed, "over": False}

    def _question(self, order_id: str, at: int) -> int | None:
        live = self.live.get(order_id) or self.ending.get(order_id)
        return live.wanted if live and live.confirmed < live.wanted <= at else None

    def answer(self, order_id: str) -> tuple[str, str] | None:
        """For the owner's own statement in a dispute, as long as it is kept: the text and its salt."""
        rows = self._rows(f"SELECT output, ended FROM {self.table} WHERE id=? AND ended IS NOT NULL", order_id)
        return (rows[0]["output"], json.loads(rows[0]["ended"])["output_salt"]) if rows and rows[0]["output"] is not None else None

    # -- delivering -----------------------------------------------------------------------------------
    def _commit(self, order_id: str, again: bool = False) -> None:
        if order_id not in self.ending:  # the sweeper must not be faster than the last confirmation
            super()._commit(order_id, again)

    def _deliver(self, order_id: str, receipt: UsageReceipt) -> str:
        kept = self._row(order_id)["progress"]
        return self.chain.deliver_use(order_id, receipt.outputDigest, receipt.inputUnits, receipt.outputUnits,
                                      kept and SignedProgress.model_validate_json(kept))

    def _more(self, row, offer: StagedOffer, used: int) -> dict:
        """What the buyer cannot take back any more, and what could be lost at most."""
        done = SignedProgress.model_validate_json(row["progress"]).progress.outputUnits if row["progress"] else 0
        at = exposure(offer.quote)["after_a_confirmation" if done else "before_first_confirmation"]
        return {"step": offer.quote.step, "confirmed_units": done, "secured": str(charge(offer.quote, used, done) if done else 0),
                "at_risk": str(at["seller"])}
