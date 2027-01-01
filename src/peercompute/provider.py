"""Provider: signs quotes, runs each funded order once, and commits the result on the test chain."""

import hmac
import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from . import card, compat, exposure, nodes, pace
from .backends import Backend, BackendError
from .chain import UNREACHABLE, Chain, ChainError, Order
from .config import ProviderConfig
from .fleet import Gateway, NoMajority, SeatProof
from .load_report import MIN_SAMPLES, PoolDiagnosis
from .negotiation import Desk
from .performance import Performance, summary
from .pricing import PriceRule
from .protocol import (
    CHAIN_ID,
    NOT_PROOF,
    NOWHERE,
    PROTOCOL,
    Address,
    Delivery,
    Offer,
    PricedOffer,
    PriceTag,
    ProtocolError,
    Quote,
    Receipt,
    Reservation,
    SignedAnswer,
    SignedBid,
    SignedFetch,
    SignedProgress,
    SignedInference,
    SignedQuoteRequest,
    SignedRead,
    SignedReservation,
    SignedSlotRequest,
    SignedStop,
    SignedStream,
    digest,
    new_salt,
    require_signer,
    salted_digest,
    sign,
)
from .recovery import Check
from .relay import Announcer
from .store import FINISHED, Store
from .streaming import StagedStreams, Streams
from .tape import Tape, View, service_of

log = logging.getLogger("peercompute.provider")
FETCH_MAX_AGE = 120
CHAIN_MARGIN = 10  # seconds kept free for the delivery transaction
WAITING_FOR_BLOCKS = 30  # seconds the slot of a paid order is kept after each question whether it may start
# Against buyers who only occupy slots. Many funded addresses could still do it; that cannot be prevented here.
UNPAID_LIMIT, UNPAID_WINDOW = 3, 600
SLOTS_NOTE = (
    "slots held by this provider; a model server may keep working on a request that timed out here,"
    " so limit its own concurrency too"
)
WHY_NO_QUOTES = {
    "paused": "paused by the owner; `provider resume` takes orders again",
    "resuming": "the pause is just ending; this takes a moment",
    "checking": "the test chain knows paid orders that these records do not, or cannot be asked;"
                " `provider reconcile` names them",
    "full": "as many open orders as max_open_orders allows; places become free when unpaid quotes expire"
            " and when orders are settled, rejected or refunded",
}


class Refused(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.retry_after = status, code, message, retry_after


def _why(error: Exception) -> str:
    """For the log. Errors that are not our own may quote the RPC url, which can contain an access key."""
    return str(error) if isinstance(error, ChainError | Refused) else type(error).__name__


class ProviderService:
    def __init__(self, config: ProviderConfig, chain: Chain, backend: Backend, store: Store,
                 fleet: Gateway | None = None):
        if config.fleet and fleet is None:
            store.close()
            raise ChainError("[fleet] is set, but no machines were given; nothing can be sold safely")
        self.fleet = fleet  # the seats that this computer shares with other machines
        self.config, self.chain, self.store = config, chain, store
        self.address = chain.account.address
        self.escrow = chain.deployment.escrow
        self._require_own_contract()
        self.binding = nodes.current_binding(chain, config) if chain.bound else None
        self._profile = Offer.model_construct(terms=config.terms, binding=self.binding).terms_hash()
        self.rule = config.pricing.rule() if config.pricing else None
        if self.rule and not chain.fee_bps:
            self.store.close()
            raise ChainError("[pricing] works through the market only: add --market, or set a fixed offer.price")
        self._tape = Tape(chain) if chain.fee_bps else None
        self._service = service_of(config.terms.hash(), config.offer.delivery_window, config.offer.review_window)
        self.desk = Desk(self)
        self._pausing = threading.Lock()
        self._releasing = 0
        # "open", "paused" or, for a moment while resuming, "switching". A pause survives a restart.
        self._mode = "paused" if store.setting("paused") else "open"
        self.owner_reachable: Callable[[], bool] = lambda: True  # whether the owner could pause this program right now
        self.guard = None  # with `idle.IdleGuard`: asked before every promise and every start
        self._last_guard_error: str | None = None
        self._pool_id = chain.node(self.binding.node).pool if self.binding else NOWHERE
        self._reserving = threading.Lock()
        self._slots = card.slots(config)
        self.backend = card.backend(config, backend, self._slots)
        self._unrestored_pool_holds = False
        for kept in store.held(int(time.time())):  # promised before a restart
            if not self._slots.reserve(kept["order_id"], kept["until"]):
                self._unrestored_pool_holds = self._slots.pool is not None
                log.warning("cannot keep the slot reserved for order=%s", kept["order_id"])
        self._recover_pending_releases(int(time.time()))
        self.performance = Performance()
        self._asked: dict[str, float] = {}
        self._inference: dict[str, float] = {}
        self._times: dict[str, dict] = {}
        # Orders paid by use, one for each contract: by the earlier rule, and confirmed in steps.
        self.by_use, self.by_use_lock = [], threading.Lock()
        self.streams = self._sales(Streams, self.chain.metered)
        self.staged = self._sales(StagedStreams, self.chain.staged)
        self.announcer = Announcer(self, wall=lambda: time.time())
        self.recovery = Check(self)  # before anything is run or promised
        self._payments_seen = -1  # last block whose payments are in the journal; starts over with each run

    def _sales(self, kind: type[Streams], contract) -> Streams | None:
        """Orders paid by use: if they are offered, or if earlier ones are not finished."""
        unfinished = kind.prepare(self.store)
        if not (unfinished or self.config.metered):
            return None
        try:
            if (chain := contract()) is None:
                if kind is StagedStreams and not unfinished:
                    return None  # an earlier test chain: the earlier rule only
                raise ChainError("[metered] needs a contract that the deployment file does not name;"
                                 " `dev chain` of this version creates one")
            made = kind(self, chain, self.config.metered)
        except BaseException:
            self.store.close()
            raise
        self.by_use.append(made)
        return made

    def _require_own_contract(self) -> None:
        """This run could neither deliver nor settle orders of another contract. It would even take them for unpaid."""
        known = self.chain.deployment
        others = {json.loads(offer)["escrow"] for offer in self.store.open_offers()} - {self.escrow}
        if others - {known.market, known.node_market, self.chain.base_escrow}:
            self.store.close()
            raise ChainError("this folder has open orders of another market or of another test chain; run it with the deployment"
                             " file of that one until they are finished, or use another --home")
        if others:
            self.store.close()
            raise ChainError("this folder has open orders made the other way (direct, through the market, or for a node);"
                             " run it that way until they are finished, or use another --home")

    def adopt(self, config: ProviderConfig) -> None:
        """Another price or other idle rules, for new quotes only. Nobody is in the middle of bargaining meanwhile."""
        with self.desk.lock:
            self.config, self.rule = config, config.pricing.rule() if config.pricing else None

    def require_loss_limit(self, quote) -> None:
        """Before anything is signed for this order. Says nothing about the limit itself, which is the owner's own business."""
        most = self.config.limits and self.config.limits.max_loss
        if most is None:
            return
        try:
            exposure.require_seller(most, quote)
        except (exposure.OverLimit, exposure.Unknown):
            raise Refused(409, "seller_loss_limit", "this order could cost the seller more in a dispute than it accepts for one;"
                          " nothing was signed or reserved") from None

    # -- pausing ------------------------------------------------------------------------------------
    @property
    def paused(self) -> bool:
        return self._mode == "paused"

    @paused.setter
    def paused(self, value: bool) -> None:
        self.store.put("paused", int(value))
        self._mode = "paused" if value else "open"

    def pause(self) -> None:
        """By the owner. Nothing but the owner ends it."""
        with self._pausing:
            self.store.put("paused_by_guard", 0)
            self._last_guard_error = None
            self.paused = True

    # A pause made by the idle guard is an ordinary one, with the same refunds, but it remembers who made it.
    @property
    def open_by_guard(self) -> bool:
        return self.guard is not None and self._mode == "open"

    @property
    def paused_by_owner(self) -> bool:
        return bool(self.paused and not self.store.setting("paused_by_guard"))

    @property
    def last_guard_error(self) -> str | None:
        return self._last_guard_error

    @property
    def releasing_reservations(self) -> bool:
        with self._pausing:
            active = self._releasing > 0
        return active or self._slots.pending_cancels > 0

    @property
    def handoff_complete(self) -> bool:
        return self.paused and not self.releasing_reservations and self._slots.reserved == 0

    def _verified_ended_reservation(self, row, now: int) -> tuple[str, int] | None:
        try:
            signed = SignedReservation.model_validate_json(row["signed"])
            res = signed.reservation
            require_signer(res, self.escrow, signed.signature, self.address)
        except (ValidationError, ValueError, ProtocolError):
            return None
        if (
            res.orderId != row["order_id"]
            or res.pool != self._pool_id
            or type(res.expiresAt) is not int
            or res.expiresAt <= now
            or row["until"] >= res.expiresAt
        ):
            return None
        return res.orderId, res.expiresAt

    def _recover_pending_releases(self, now: int) -> None:
        """Restore shared-pool cancellations for ended unpaid reservations matching active pool holds."""
        pool = self._slots.pool
        if pool is None:
            return
        cap = max(64, pool.limit)
        max_ttl = max(300, self.config.offer.reservation_ttl)
        window = max_ttl + 60
        seen = pool.active_holds(max_entries=cap)
        if seen is not None:
            holds, overflow_until = seen
            if holds:
                for row in self.store.ended_unpaid_reservations_for(list(holds), now):
                    verified = self._verified_ended_reservation(row, now)
                    if verified is not None and holds.get(verified[0]) == verified[1]:
                        self._slots.recover_cancel(verified[0], verified[1])
            if overflow_until is None:
                self._slots.set_unverified(None)
                return
            latest, _ = self.store.ended_unpaid_reservations(now, now - window, limit=1)
            if latest:
                bound = min(overflow_until, latest[0]["made_at"] + max_ttl)
                self._slots.set_unverified(bound if bound > now else None)
            else:
                self._slots.set_unverified(None)
            return
        rows, truncated = self.store.ended_unpaid_reservations(now, now - window, limit=cap)
        for row in rows:
            verified = self._verified_ended_reservation(row, now)
            if verified is not None:
                self._slots.recover_cancel(verified[0], verified[1])
        if truncated and rows:
            cutoff_until = rows[-1]["made_at"] + max_ttl
            self._slots.set_unverified(cutoff_until if cutoff_until > now else None)
        else:
            self._slots.set_unverified(None)

    def _needs_handoff_release(self) -> bool:
        return bool(self._unrestored_pool_holds or self._slots.reserved or self._slots.pending_cancels)

    def _reconcile_pending_releases_locked(self) -> bool:
        """Called under `self._reserving`. Re-check unverified startup recovery and retry pending cancels once."""
        if self._slots.needs_recovery():
            self._recover_pending_releases(int(time.time()))
        return self._slots.flush_cancels()

    def _reconcile_pending_releases(self) -> bool:
        with self._reserving:
            return self._reconcile_pending_releases_locked()

    def _release_unpaid_reservations(self) -> None:
        with self._reserving:
            self._reconcile_pending_releases_locked()
            now = int(time.time())
            for order_id in self.store.end_all_reservations(now):
                self._slots.cancel(order_id)
                self._leave_seat(order_id)
            if self._unrestored_pool_holds:
                # A live reservation lost at startup was absent from both the local slot map
                # and the earlier scan of ended reservations. It is now eligible for verification.
                self._recover_pending_releases(now)
                self._unrestored_pool_holds = False

    def close_for_owner(self, *, retry: bool = True) -> None:
        """Stop at once, without the chain. Unpaid reservations end; `sweep` refunds what was paid and not started;
        a running answer is finished and delivered."""
        releasing = False
        try:
            with self._pausing:
                self._last_guard_error = None
                if not self.paused:
                    self._releasing += 1
                    releasing = True
                    self.store.put("paused_by_guard", 1)
                    self.paused = True
                elif retry and self._releasing == 0 and self._needs_handoff_release():
                    self._releasing += 1
                    releasing = True
                else:
                    return
            self._release_unpaid_reservations()
            self._slots.leave()
        finally:
            if releasing:
                with self._pausing:
                    self._releasing -= 1

    def _classify_guard_error(self, message: str) -> str | None:
        if self.paused_by_owner:
            return "owner_paused"
        if not self.owner_reachable():
            return "owner_unreachable"
        if self.releasing_reservations or "closing previous reservations" in message:
            return "releasing"
        if "cannot check paid orders" in message:
            return "chain_unavailable"
        return None

    def open_for_guard(self) -> bool:
        """False if the owner has paused it, or if the end of the pause cannot be settled with the chain."""
        try:
            self.resume(guard=True)
        except Refused as error:
            self._last_guard_error = self._classify_guard_error(error.message)
            return False
        if self._mode == "open":
            self._last_guard_error = None
            return True
        self._last_guard_error = self._classify_guard_error("")
        return False

    def clear_guard_error(self) -> None:
        with self._pausing:
            self._last_guard_error = None

    def pool_free(self) -> bool:
        return self._slots.pool_free()

    def pool_diagnosis(self) -> PoolDiagnosis:
        return self._slots.pool_diagnosis()

    def other_pool_in_use(self) -> bool:
        return self._slots.other_pool_in_use()

    def may_sell(self) -> bool:
        """Asked before each promise and each start. Closes the provider if its owner could not do so any more, or if
        the idle guard says no. A pause for want of the owner lasts until the owner ends it, after a restart, too."""
        if not self.owner_reachable():
            if not self.paused:
                log.error("the admin port has ended, so the owner cannot pause: no new orders. Open ones are finished"
                          " or given back. Restart this program, then `provider resume`")
            self.close_for_owner()
            return False
        return self.guard is None or self.guard.ready()

    def _ask_guard(self) -> None:
        if self.recovery.holds:  # why is told to the owner only
            raise Refused(503, "paused", "provider is not accepting orders")
        if not self.may_sell():
            # The same words as for any pause: why is nobody else's business.
            raise Refused(503, "paused", "provider is not accepting orders")

    def resume(self, guard: bool = False) -> None:
        """Take orders again. One block, C, separates the payments of the pause from those after it.

        Paid in or before C and not started: refunded. Paid after C: a normal order. C is read only once the
        pause is no longer shown, so whatever was paid while it was shown is refunded, in whatever order the
        quotes are looked at; and C is read before this returns, so whatever is paid afterwards is valid. In
        between ("switching") nothing is quoted or started, and only the block of a payment counts.

        The refunds, C and the end of the pause are stored in one step. If anything fails before that, the
        pause simply goes on; after it, refunds are retried until they succeed, and a marked order never starts.
        """
        with self._pausing:
            if not self.paused or guard and not self.store.setting("paused_by_guard"):
                return
            if not self.owner_reachable():
                raise Refused(503, "still_paused", "the admin port has ended; restart the provider first")
            if self.guard is not None and not guard:  # the owner allows it again; the guard decides when
                self.store.put("paused_by_guard", 1)
                self._last_guard_error = None
                return
            if self._releasing > 0 or not self._reconcile_pending_releases():
                raise Refused(503, "still_paused", "closing previous reservations; retry")
            try:
                for order_id in self.store.quoted_ids():  # the slow part, still paused
                    if self.chain.order(order_id).state == "Funded":
                        self._give_back(order_id, "quoted")
                if not self._reconcile_pending_releases():
                    raise Refused(503, "still_paused", "closing previous reservations; retry")
                self._mode = "switching"
                block = self.chain.height()
                refunds = self.store.end_pause(block, self.chain.paid_until(block))
            except Refused:
                self._mode = "paused"
                raise
            except Exception as error:
                self._mode = "paused"
                log.warning("still paused: cannot check paid orders: %s", type(error).__name__)
                raise Refused(503, "still_paused", "cannot check paid orders on the test chain; retry") from None
            self._slots.back()
            self._last_guard_error = None
            self._mode = "open"
            log.info("taking orders again, for payments after block %s", block)
            for order_id in refunds:
                self._try_refund(order_id)

    # -- seats shared with other machines -------------------------------------------------------------
    def _take_seat(self, order_id: str, quote: Quote) -> None:
        """For the whole life this order can have. Without a clear yes of most machines there is no seat."""
        if self.fleet is None:
            return
        try:
            seat = self.fleet.take(order_id, quote.expiresAt + quote.deliveryWindow)
        except NoMajority:
            raise self._unconfirmed() from None
        if seat is None:
            raise Refused(503, "busy", "all seats of the machines are taken", self.fleet.view()["free_within_s"])

    def _leave_seat(self, order_id: str) -> None:
        if self.fleet is not None:
            self.fleet.give_back(order_id)

    @staticmethod
    def _unconfirmed() -> Refused:
        return Refused(503, "unconfirmed", "cannot confirm with the other machines that a seat is free", 5)

    def _tidy_seats(self) -> None:
        if self.fleet is not None:
            with self._reserving:  # so that no reservation is between its seat and its record
                needed = self.store.needing_seats(int(time.time()))
                self.fleet.keep_only(needed.union(*(kind.needing_seats() for kind in self.by_use)))

    def seat(self, sent: SignedFetch) -> SeatProof:
        """The promises of the other machines, for the buyer of the order."""
        self._require_fetch(sent)
        proof = self.fleet and self.fleet.proof(sent.fetch.orderId)
        if not proof:
            raise Refused(404, "no_seat", "no seat is kept for this order")
        return proof

    # -- quoting ------------------------------------------------------------------------------------
    def _load(self, accepting: bool) -> dict:
        offer = self.config.offer
        return self._slots.report(
            profile=self._profile,
            output_tokens=self.config.terms.max_output_tokens,
            deadline=offer.delivery_window - CHAIN_MARGIN,
            timeout=offer.inference_timeout,
            accepting=accepting,
        )

    def takes_orders(self) -> bool:
        return self._mode == "open" and self.owner_reachable() and not self.recovery.holds and self.store.open_count() < self.config.offer.max_open_orders

    def _speed(self) -> dict | None:
        """First character and pace of the streamed answers, from the last day, but only in full hours and only if there
        are enough: single orders must not show."""
        until = int(time.time()) // 3600 * 3600
        since = until - pace.DAY

        def answers(start, end):
            return [s for kind in self.by_use for s in kind.speeds(max(since, start), min(until, end))]

        if len(found := answers(since, until)) < MIN_SAMPLES:
            return None
        # Also by time of day, as far as there are enough: a busy evening must not be measured against a quiet morning.
        windows = {start: answers(start, start + pace.WINDOW) for start in range(since // pace.WINDOW * pace.WINDOW, until, pace.WINDOW)}
        said = {start: summary(seen, until) for start, seen in windows.items() if len(seen) >= MIN_SAMPLES}
        return summary(found, until) | {"windows": [
            {"from": start, **{k: one[k] for k in ("chars_per_s_p50", "chars_per_s_p5")}} for start, one in said.items()]}

    def price(self, rule: PriceRule | None = None) -> tuple[int, View | None]:
        """What one request costs now. A new price applies to new quotes only; signed ones stay as they are."""
        rule = rule or self.rule  # read once: the owner may change it at any time
        if rule is None:
            return self.config.offer.price, None
        view = self._tape.view(self.address, self._service)
        amount = view.price(rule)
        if amount is None:
            raise Refused(503, "no_price", f"no automatic price: {view.market.reason(rule)}")
        return amount, view

    def _price_or_none(self) -> int | None:
        try:
            return self.price()[0]
        except Refused:
            return None

    def preview(self) -> dict:
        """The price of this hour and what it is based on. Takes no place and promises nothing."""
        rule = self.rule
        if rule is None:
            return {"mode": "fixed", "price": str(self.config.offer.price)}
        view = self._tape.view(self.address, self._service)
        amount, base = view.price(rule), view.market.base(rule)
        return {
            "mode": rule.mode, "rule": rule.model_dump(mode="json"), "rule_digest": rule.digest(),
            "period": view.period, "valid_until": (view.period + 1) * 3600, "block": view.block,
            "block_hash": view.block_hash, "base": base and str(base), "demand_bps": view.market.push(rule),
            "price": amount and str(amount), "status": view.market.reason(rule), "source": view.market.source(rule),
        }

    def info(self) -> dict:
        offer, price = self.config.offer, self._price_or_none()
        extra = {}
        if self.guard is not None:
            self.guard.ready()
        free = self.store.open_count() < offer.max_open_orders if (
            self.chain.fee_bps or self.config.server.publish_load) else None
        if self.config.server.publish_load:
            extra["load"] = self._load(self._mode == "open" and free)
            if self._mode == "open":
                extra["queue"] = self._slots.public()
            if speed := self._speed():
                extra["streaming"] = speed
        if (said := self.announcer.statements()) is not None:
            extra["announcements"] = [s.model_dump() for s in said]
        can_start = self._mode == "open" and self._slots.can_start()
        if self.fleet is not None:
            extra["fleet"] = seats = self.fleet.view()
            if can_start:
                can_start = bool(seats["free"]) if seats["confirmed"] else None  # None: nobody can say
        for kind in self.by_use:
            if said := kind.announce():
                extra[kind.name] = said
        return {
            **extra,
            "protocol": PROTOCOL,
            "capabilities": compat.announce(priced=self.rule is not None, metered="metered" in extra, staged="staged" in extra),
            "chain_id": CHAIN_ID,
            "escrow": self.escrow,
            "token": self.chain.deployment.token,
            "seller": self.address,
            "accepting": not self.paused and price is not None,
            "price": price and str(price),
            **({"pricing": self.rule.model_dump()} if self.rule else {}),
            "terms": self.config.terms.model_dump(),
            "delivery_window": offer.delivery_window,
            "review_window": offer.review_window,
            "notice": NOT_PROOF,
            "reservations": {"seconds": offer.reservation_ttl},
            **({"node": self.binding.model_dump()} if self.binding else {}),
            # Space for another quote is different from a slot to run it.
            **({"has_free_place": free,
                "can_start": can_start}
               if self.chain.fee_bps else {}),
        }

    def quote(self, buyer: str) -> Offer:
        return self._quote(buyer, self.price()[0])

    def quote_priced(self, buyer: str, amount: int | None = None, view: View | None = None) -> PricedOffer:
        """A quote with the ground for its price. `amount` is lower than the price of the hour after negotiating."""
        rule = self.rule
        if rule is None:
            raise Refused(409, "fixed_price", "the price of this seller is fixed; ask for an ordinary quote")
        if view is None:
            amount, view = self.price(rule)
        offer = self._quote(buyer, amount)
        tag = PriceTag(
            orderId=digest(offer.quote, self.escrow), rule=rule.digest(), period=view.period, block=view.block,
            blockHash=view.block_hash, base=view.market.base(rule), demand=view.market.push(rule),
            listAmount=view.price(rule), amount=amount)
        return PricedOffer(offer=offer, tag=tag, signature=sign(tag, self.escrow, self.chain.account))

    def _quote(self, buyer: str, amount: int) -> Offer:
        self._ask_guard()
        if self.paused:
            raise Refused(503, "paused", "provider is not accepting orders")
        if self._mode == "switching":
            raise Refused(503, "busy", "provider is just resuming; retry")
        if buyer == self.address:
            raise Refused(400, "bad_buyer", "buyer and seller must differ")
        if self.fleet is not None and not self.fleet.ready():
            raise self._unconfirmed()
        cfg, full = self.config.offer, Refused(503, "busy", "too many open orders; try again later")
        if self.store.open_count() >= cfg.max_open_orders:  # spares the signature; `add_quote` decides
            raise full
        draft = {"protocol": PROTOCOL, "chain_id": CHAIN_ID, "escrow": self.escrow, "terms": self.config.terms,
                 "binding": self.binding}
        quote = Quote(
            buyer=buyer,
            seller=self.address,
            token=self.chain.deployment.token,
            amount=amount,
            termsHash=Offer.model_construct(**draft).terms_hash(),
            expiresAt=self.chain.now() + cfg.quote_ttl,
            deliveryWindow=cfg.delivery_window,
            reviewWindow=cfg.review_window,
            nonce=new_salt(),
        )
        self.require_loss_limit(quote)
        offer = Offer(
            **draft,
            quote=quote,
            signature=sign(quote, self.escrow, self.chain.account),
        )
        order_id = digest(quote, self.escrow)
        refusal = self.store.add_quote(
            order_id, offer.model_dump_json(), quote.expiresAt, quote.expiresAt + quote.deliveryWindow,
            cfg.result_ttl, cfg.max_open_orders,
        )
        if refusal == "full":
            raise full
        if refusal:
            raise Refused(503, "paused", "provider is not accepting orders")
        log.info("quoted order=%s", order_id)
        return offer

    # -- reserving ----------------------------------------------------------------------------------
    def reserve(self, sent: SignedSlotRequest) -> SignedReservation | None:
        """Keep a slot for the buyer of a quote who is about to pay, or, with `release`, give it back.

        Each quote gets one reservation. Asking again returns the same one; once it is over, a new quote is needed.
        """
        request, order_id = sent.request, sent.request.orderId
        row = self._row(order_id)
        offer = Offer.model_validate_json(row["offer"])
        quote = offer.quote
        self._require(request, sent.signature, quote.buyer)
        if abs(time.time() - request.issuedAt) > FETCH_MAX_AGE:
            raise Refused(401, "stale", "signed request is too old; are both clocks right?")
        if request.release:
            return self._release(order_id, quote.buyer)
        self._ask_guard()
        if self.paused or offer.terms != self.config.terms or offer.binding != self.binding:
            raise Refused(503, "paused", "provider is not accepting this order; nothing was reserved")
        if self._mode == "switching":
            raise Refused(503, "busy", "provider is just resuming; retry", 1)
        if row["state"] != "quoted" or self.chain.order(order_id).state != "None":
            raise Refused(409, "order_used", "this order is paid already and needs no reservation")
        if self.chain.now() > quote.expiresAt:
            raise Refused(409, "expired", "the quote has expired")
        if self.chain.balance(quote.buyer) < quote.amount:
            raise Refused(402, "insufficient_balance", "a slot is kept only for buyers who could pay")
        with self._reserving:
            now = int(time.time())
            if known := self.store.reservation(order_id):
                if known["until"] > now:
                    return SignedReservation.model_validate_json(known["signed"])
                raise Refused(409, "reservation_over", "the reservation of this quote is over; get a new quote")
            self._limit_unpaid(quote.buyer, now)
            if self.paused:  # since the check above
                raise Refused(503, "paused", "provider is not accepting orders")
            until = now + self.config.offer.reservation_ttl
            self.require_loss_limit(quote)  # it may have been lowered since the quote
            reservation = Reservation(
                orderId=order_id, buyer=quote.buyer, pool=self._pool_id, expiresAt=until,
                node=self.binding.node if self.binding else NOWHERE, version=self.binding.version if self.binding else 0,
            )
            signed = SignedReservation(
                reservation=reservation, signature=sign(reservation, self.escrow, self.chain.account))
            if not self._slots.reserve(order_id, until):
                raise self._busy("no free slot; nothing was reserved")
            try:
                self._take_seat(order_id, quote)
                self.store.add_reservation(order_id, quote.buyer, now, until, signed.model_dump_json())
            except BaseException:
                self._slots.cancel(order_id)
                self._leave_seat(order_id)
                raise
        log.info("reserved order=%s for %s s", order_id, until - now)
        return signed

    def _release(self, order_id: str, buyer: str) -> None:
        with self._reserving:
            now = int(time.time())
            if self.store.reservation(order_id) is None:  # so that a request still on its way comes too late
                self.store.add_reservation(order_id, buyer, now, now, None)
            self.store.end_reservation(order_id, now)
            self._slots.cancel(order_id)
            row = self.store.get(order_id)
            if row["state"] == "quoted" and row["deliver_by"] is None:  # a paid order keeps its seat
                self._leave_seat(order_id)

    def _limit_unpaid(self, buyer: str, now: int) -> None:
        """One unpaid reservation at a time for each buyer, and few that come to nothing."""
        recent = [r for r in self.store.unpaid_reservations(buyer, now - UNPAID_WINDOW)
                  if self.chain.order(r["order_id"]).state == "None"]
        if current := [r for r in recent if r["until"] > now]:
            raise Refused(429, "too_many_reservations", "you already have a reservation that is not paid",
                          current[0]["until"] - now)
        if len(recent) >= UNPAID_LIMIT:
            raise Refused(429, "too_many_reservations", "too many reservations without a payment",
                          recent[-UNPAID_LIMIT]["made_at"] + UNPAID_WINDOW - now)

    def _busy(self, message: str) -> Refused:
        return Refused(503, "busy", message, self._slots.next_free())

    def status(self) -> dict:
        """For the owner only."""
        offer, orders, slots, mode = self.config.offer, self.store.counts(), self._slots.used, self._mode
        used = sum(number for state, number in orders.items() if state not in FINISHED)
        reserved = self._slots.reserved
        reason = {"paused": "paused", "switching": "resuming"}.get(mode)
        if reason is None and self.recovery.holds:
            reason = "checking"
        if reason is None and used >= offer.max_open_orders:
            reason = "full"
        return {
            "paused": mode == "paused",
            "price": self.preview(),
            "performance": self.performance.summary(),
            "load": self._load(reason is None),
            "quotes": {"open": reason is None, "reason": reason, "explanation": reason and WHY_NO_QUOTES[reason]},
            "capacity": {
                "open_orders": {
                    "limit": offer.max_open_orders,
                    "used": used,
                    "free": max(0, offer.max_open_orders - used),  # the limit may have been lowered
                },
                "inference": {
                    "limit": self._slots.limit,
                    "used": slots,
                    "reserved": reserved,
                    "pending_releases": self._slots.pending_cancels,
                    "free": max(0, self._slots.limit - slots - reserved),
                    "timeout_seconds": offer.inference_timeout,
                    "note": SLOTS_NOTE,
                },
            },
            **({"idle": self.guard.view()} if self.guard else {}),
            **({"fleet": self.fleet.view()} if self.fleet else {}),
            **{kind.name: kind.status() for kind in self.by_use},
            "announced": self.announcer.view(),
            "speed": self._own_speed(),
            "queue": self._slots.view(),
            "recovery": self.recovery.view(),
            "resumed_after_block": self.store.setting("resumed_after_block"),
            "seller": self.address,
            "balance": str(self.chain.balance(self.address)),
            "orders": orders,
        }

    def _own_speed(self) -> dict:
        """For the owner: also from a single answer, with the number of them."""
        now = int(time.time())
        found = [s for kind in self.by_use for s in kind.speeds(now - 24 * 3600, now + 1)]
        said = summary(found, now) if found else {"first_ms_p50": None, "chars_per_s_p50": None, "sampled_until": None}
        said.pop("samples_at_least", None)
        return said | {"answers": len(found), "simulated": self.config.terms.backend == "simulated",
                       "published": self.config.server.publish_load and self._speed() is not None}

    # -- inference ----------------------------------------------------------------------------------
    def infer(self, sent: SignedInference) -> Delivery:
        request, order_id = sent.request, sent.request.orderId
        row = self._row(order_id)
        offer = Offer.model_validate_json(row["offer"])
        self._require(request, sent.signature, offer.quote.buyer)
        if request.promptDigest != salted_digest(sent.prompt_salt, sent.prompt):
            raise Refused(400, "bad_prompt", "prompt does not match the signed digest")
        if not 0 < len(sent.prompt) <= offer.terms.max_prompt_chars:
            raise Refused(400, "bad_prompt", "prompt is empty or longer than agreed")
        if not 0 < request.maxTokens <= offer.terms.max_output_tokens:
            raise Refused(400, "bad_request", "output length is outside the agreed terms")

        request_digest = digest(request, self.escrow)
        if row["state"] in ("failed", "refunded"):
            return self._existing(order_id)
        if row["state"] != "quoted":
            if row["request_digest"] != request_digest:
                raise Refused(409, "order_used", "this order already has a different request")
            return self._existing(order_id)

        self._check_funding(order_id, offer.quote)
        self._require_open(order_id, offer)
        asked = self._asked_first(order_id)
        waited = time.monotonic() - asked
        ticket = self._slots.acquire(request.maxTokens, offer.quote.termsHash, order_id, waited)
        if ticket is None:
            raise self._busy("all slots are in use; retry before the delivery deadline")
        try:
            try:
                with self._reserving:
                    self._take_seat(order_id, offer.quote)  # the one from the reservation, if it is still there
            except Refused as error:  # paid already: the buyer may try again until the deadline, then it is refunded
                raise Refused(503, "busy", error.message, error.retry_after) from None
            if self.store.start(order_id, request_digest):
                try:
                    delivery = self._run(order_id, offer, sent, request_digest, ticket)
                finally:
                    self._leave_seat(order_id)
                self._answered(order_id, waited + self._slots.switched(ticket), time.monotonic() - asked)
                return delivery
        finally:
            self._slots.release(ticket)
        if self._row(order_id)["state"] == "quoted":  # a pause was stored after the check above
            self._require_open(order_id, offer)
            raise Refused(503, "busy", "provider is just pausing or resuming; retry")
        return self._existing(order_id)

    # Times of the latest orders, by this program's clock and in its memory only.
    def _asked_first(self, order_id: str) -> float:
        with self._reserving:
            while len(self._asked) >= 1000:
                self._asked.pop(next(iter(self._asked)))
            return self._asked.setdefault(order_id, time.monotonic())

    def _answered(self, order_id: str, waited: float, total: float) -> None:
        self.performance.answered(waited, total)
        with self._reserving:
            self._asked.pop(order_id, None)
            while len(self._times) >= 1000:
                self._times.pop(next(iter(self._times)))
            self._times[order_id] = {
                "waited_s": round(waited, 3), "inference_s": self._inference.pop(order_id, None),
                "end_to_end_s": round(total, 3), "ttft_ms": None, "measured_at": int(time.time())}

    def timing(self, sent: SignedFetch) -> dict:
        """What this seller measured for one order, for its buyer only."""
        order_id = sent.fetch.orderId
        self._require_fetch(sent)
        if (known := self._times.get(order_id)) is None:
            raise Refused(404, "not_measured", "no times are kept for this order")
        return known

    def _require_fetch(self, sent: SignedFetch) -> None:
        offer = Offer.model_validate_json(self._row(sent.fetch.orderId)["offer"])
        self._require(sent.fetch, sent.signature, offer.quote.buyer)
        if abs(self.chain.now() - sent.fetch.issuedAt) > FETCH_MAX_AGE:
            raise Refused(401, "stale", "signed fetch is too old")

    def _require_open(self, order_id: str, offer: Offer) -> None:
        """Friendly early answer for a paid order. What actually prevents a start is `Store.start`."""
        self.may_sell()  # closes the provider if the owner is back, or cannot reach it any more
        if self.paused or offer.terms != self.config.terms or offer.binding != self.binding:
            self._give_back(order_id, "quoted")
            raise Refused(503, "refunded", "provider stopped accepting work; the order is being refunded")
        if self._mode == "switching":
            raise Refused(503, "busy", "provider is just resuming; retry")

    def result(self, sent: SignedFetch) -> Delivery:
        self._require_fetch(sent)
        return self._existing(sent.fetch.orderId)

    def _run(self, order_id: str, offer: Offer, sent: SignedInference, request_digest: str, ticket) -> Delivery:
        request = sent.request
        try:
            began = time.monotonic()
            made = self.backend.generate(
                sent.prompt, request.maxTokens, request.temperatureMilli / 1000, request.seed
            )
            duration = max(0.001, time.monotonic() - began - self._slots.switched(ticket))  # loading is no computing
            if made.completion_tokens > request.maxTokens:
                # Known to break the buyer's limit, so it must never become payable.
                raise BackendError("model server exceeded the requested output length")
            salt, now = new_salt(), self.chain.now()
            receipt = Receipt(
                orderId=order_id,
                requestDigest=request_digest,
                termsHash=offer.quote.termsHash,
                outputDigest=salted_digest(salt, made.output),
                promptTokens=made.prompt_tokens,
                completionTokens=made.completion_tokens,
                completedAt=now,
            )
            delivery = Delivery(
                output=made.output,
                output_salt=salt,
                receipt=receipt,
                signature=sign(receipt, self.escrow, self.chain.account),
            )
            in_time = self.store.finish(order_id, delivery.model_dump_json(), now)
        except Exception as error:
            log.warning("inference failed order=%s error=%s", order_id, type(error).__name__)
            self._give_back(order_id, "running")
            raise Refused(502, "inference_failed", "inference failed; the order is being refunded") from None
        if len(self._inference) >= 1000:  # answers that never got on the chain
            self._inference.clear()
        self._inference[order_id] = round(duration, 3)
        self.performance.completed(duration, made.completion_tokens)
        self._slots.completed(ticket, duration, made.completion_tokens)
        if not in_time:
            log.warning("result discarded, order was closed meanwhile order=%s", order_id)
        return self._existing(order_id)

    def _commit(self, order_id: str, again: bool = False) -> Delivery:
        """Put the output digest on chain before showing the output to anyone.

        again: the chain has just shown the order as not delivered, so that an earlier transaction no longer counts."""
        row = self.store.get(order_id)
        if row is None or row["delivery"] is None:
            raise Refused(410, "erased", "the result was erased after its retention period")
        delivery = Delivery.model_validate_json(row["delivery"])
        if delivery.deliver_tx is None or again:
            try:
                tx = self.chain.deliver(order_id, delivery.receipt.outputDigest)
            except (ChainError, *UNREACHABLE) as error:
                # A concurrent caller, or this process before a crash, may have committed it already.
                if self.chain.order(order_id).output_digest == delivery.receipt.outputDigest:
                    return delivery
                log.warning("delivery not committed order=%s error=%s", order_id, _why(error))
                raise Refused(503, "chain_unavailable", "result is ready but not committed; retry") from None
            delivery = delivery.model_copy(update={"deliver_tx": tx})
            self.store.set_delivery(order_id, delivery.model_dump_json())
            log.info("delivered order=%s tx=%s", order_id, tx)
        return delivery

    def _existing(self, order_id: str) -> Delivery:
        state = self._row(order_id)["state"]
        if state == "quoted":
            raise Refused(409, "not_started", "no inference request received yet")
        if state == "running":
            raise Refused(409, "running", "inference is still running")
        if state in ("failed", "refunded"):
            raise Refused(502, "inference_failed", "no result was produced; the order is being refunded")
        return self._commit(order_id)

    def _require_checked(self) -> None:
        if not self.recovery.done:
            raise Refused(503, "busy", "provider is comparing its records with the test chain; retry", 5)

    def _check_funding(self, order_id: str, quote: Quote) -> None:
        self._require_checked()
        order = self.chain.order(order_id)
        if order.state != "Funded":
            raise Refused(402, "not_funded", f"order is {order.state} on chain, not Funded")
        if (order.buyer, order.seller, order.amount) != (quote.buyer, quote.seller, quote.amount):
            raise Refused(402, "not_funded", "on-chain order differs from the quote")
        # Remember it before anything else can fail or refuse: from here on the order must not be taken for unpaid.
        self.store.note_payments({order_id: order.deliver_by})
        if order.deliver_by - self.chain.now() < self.config.offer.inference_timeout + self._slots.loading() + CHAIN_MARGIN:
            self._give_back(order_id, "quoted")
            raise Refused(409, "too_late", "not enough time left; the order is being refunded")
        self.require_depth(self.chain, order_id)

    def require_depth(self, chain: Chain, order_id: str) -> None:
        """A payment in one of the latest blocks may still be taken back by the chain. Until it is deep enough the
        model does not start. The buyer hears "busy", tries again, and keeps its slot as long as it does."""
        if (needed := self.config.offer.payment_blocks) == 1:
            return
        latest, paid = chain.height(), chain.paid_in(order_id)
        depth = 0 if paid is None else max(0, latest - paid + 1)
        if depth < needed:
            self._slots.prolong(order_id, int(time.time()) + WAITING_FOR_BLOCKS)
            raise Refused(503, "busy", f"the payment is in {depth} of the {needed} blocks that this seller waits for", 1)

    def _give_back(self, order_id: str, state: str) -> None:
        # Only refund what is still in the state we decided on; another request may have started it.
        if self.store.move(order_id, state, "failed"):
            self._slots.cancel(order_id)
            if state == "quoted":  # under a run, `infer` gives it back once the machine is free
                self._leave_seat(order_id)
            self._try_refund(order_id)

    def _try_refund(self, order_id: str) -> None:
        try:
            self._refund_failed(order_id)
        except Exception as error:  # already marked as failed, so the sweeper tries again
            log.warning("refund pending order=%s error=%s", order_id, _why(error))

    def _refund_failed(self, order_id: str) -> None:
        """Done only when the chain says so. Every failed order was paid; one the chain does not know stays open."""
        state = self.chain.order(order_id).state
        if state == "Funded":
            log.info("refunded order=%s tx=%s", order_id, self.chain.close("refund", order_id))
        elif state == "None":
            return self._keep(order_id)
        elif state != "Refunded":
            # A delivery believed lost was mined after all: collect or close it like any other.
            self.store.move(order_id, "failed", "done")
            return
        self.store.move(order_id, "failed", "refunded")

    @staticmethod
    def _keep(order_id: str) -> None:
        log.warning("kept: this order was paid, but the connected chain does not know it order=%s", order_id)

    # -- housekeeping -------------------------------------------------------------------------------
    def sweep(self) -> None:
        """Collect overdue payments, return money for work not done, and erase old outputs.

        Deadlines are compared with block time, as the contract does. If the chain cannot be reached nothing
        is erased: whether an output is still needed is only known from the chain.
        """
        if self.guard is not None:
            self.guard.ready()
        self._reconcile_pending_releases()
        now = self.chain.block_time()
        self.recovery.tick()
        self._notice_payments()
        for row in self.store.due(now, self.paused):
            order_id, state = row["id"], row["state"]
            try:
                if state == "quoted":
                    self._settle_quote(order_id, row, now)
                elif state == "failed":
                    self._refund_failed(order_id)
                elif state == "done":
                    order = self.chain.order(order_id)
                    if order.state == "Funded" and now <= order.deliver_by:
                        self._commit(order_id, again=True)
                    elif order.state in ("Funded", "Refunded"):
                        self._give_back(order_id, "done")
                    elif order.state == "None":
                        self._keep(order_id)
                    elif order.state == "Delivered" and now <= order.review_by:
                        pass  # the buyer may still fetch the result and decide
                    else:
                        if order.state == "Delivered":
                            log.info("claimed order=%s tx=%s", order_id, self.chain.close("claim", order_id))
                        self.store.close_order(order_id, self._erase_after(row, order))
            except Exception as error:  # whatever it is, the other orders must not wait for this one
                log.warning("sweep will retry order=%s error=%s", order_id, _why(error))
        for kind in self.by_use:
            kind.sweep(now)
        self._tidy_seats()
        self.store.erase_outputs(now, self.config.offer.result_ttl)
        self.store.forget_reservations(int(time.time()) - 86400)

    def _notice_payments(self) -> None:
        """One query for all payments since the last sweep, so that no unexpired quote has to be asked about."""
        try:
            last = self.chain.height()
            first = self._payments_seen + 1 if self._payments_seen <= last else 0  # else it is another chain
            if first <= last:
                self.store.note_payments(self.chain.payments(first, last))
                self._payments_seen = last
        except Exception as error:
            # Not lost: the next sweep starts at the same block, and at `pay_by` each quote is looked up anyway.
            log.warning("cannot read payments, will retry: %s", _why(error))

    def _settle_quote(self, order_id: str, row, now: int) -> None:
        """An order nobody has started, once `Store.due` picks it. Without a known payment that is after `pay_by`,
        in a block read before the order: if it is unpaid now, it can never be paid any more."""
        order = self.chain.order(order_id)
        if order.state == "None":
            if row["deliver_by"] is not None:
                self._keep(order_id)
            else:
                self.store.forget_quote(order_id)
        elif order.state != "Funded" or now > order.deliver_by or self.paused:
            # `paused` is read after the order: the pause may have ended, and the order been paid, meanwhile.
            # Loses to a request that starts the order at the same moment, and vice versa.
            self._give_back(order_id, "quoted")
        elif row["deliver_by"] != order.deliver_by:
            self.store.note_payments({order_id: order.deliver_by})

    def _erase_after(self, row, order: Order) -> int:
        """Through the review window, and for the promised time since the result went on chain."""
        committed = order.review_by - order.review_window
        promised = row["result_ttl"] or self.config.offer.result_ttl
        return max(order.review_by, committed + promised)

    def _row(self, order_id: str):
        row = self.store.get(order_id)
        if row is None:
            raise Refused(404, "unknown_order", "unknown order")
        return row

    def _require(self, message, signature: str, buyer: str) -> None:
        try:
            require_signer(message, self.escrow, signature, buyer)
        except ProtocolError:
            raise Refused(401, "bad_signature", "not signed by the buyer of this order") from None


# -- HTTP -------------------------------------------------------------------------------------------
class RateLimit:
    """One bucket for everybody: behind a tunnel all callers share an address."""

    def __init__(self, per_minute: int):
        self.rate, self.capacity = per_minute / 60, float(per_minute)
        self.tokens, self.at, self.lock = self.capacity, time.monotonic(), threading.Lock()

    def __call__(self) -> None:
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.at) * self.rate)
            self.at = now
            if self.tokens < 1:
                raise Refused(429, "rate_limited", "too many requests")
            self.tokens -= 1


class BodyLimit:
    """Stop reading a request body as soon as it is too large, whatever its headers claim."""

    def __init__(self, app, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        chunks, size, more = [], 0, True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            more = message.get("more_body", False)
            if size > self.limit:
                error = JSONResponse({"error": "too_large", "message": "request body too large"}, 413)
                return await error(scope, receive, send)
        body = {"type": "http.request", "body": b"".join(chunks), "more_body": False}
        pending = [body]

        async def replay():
            return pending.pop() if pending else await receive()

        return await self.app(scope, replay, send)


def _new_app() -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(Refused)
    def refused(_, error: Refused):
        body = {"error": error.code, "message": error.message}
        if error.retry_after is None:
            return JSONResponse(body, error.status)
        return JSONResponse({**body, "retry_after_s": error.retry_after}, error.status,
                            {"Retry-After": str(error.retry_after)})

    def chain_down(_, error: Exception):  # never shows the error, which may quote the RPC url
        return JSONResponse({"error": "chain_unavailable", "message": "test chain unavailable"}, 503)

    for kind in (ChainError, *UNREACHABLE):
        app.add_exception_handler(kind, chain_down)

    @app.exception_handler(RequestValidationError)
    def invalid(_, error: RequestValidationError):
        # The default handler echoes the input, which may contain the prompt.
        fields = [".".join(map(str, e["loc"])) for e in error.errors()]
        return JSONResponse({"error": "invalid", "message": "invalid fields", "fields": fields}, 422)

    return app


def public_app(service: ProviderService) -> FastAPI:
    """The only surface other people may reach."""
    app = _new_app()
    limit = Depends(RateLimit(service.config.server.requests_per_minute))
    app.add_middleware(BodyLimit, limit=service.config.terms.max_prompt_chars * 12 + 8192)

    @app.get("/v0/info", dependencies=[limit])
    def info():
        return service.info()

    @app.post("/v0/quotes/{buyer}", dependencies=[limit])
    def quote(buyer: Address) -> Offer:
        return service.quote(buyer)

    @app.get("/v1/price", dependencies=[limit])
    def price():
        return service.preview()

    @app.post("/v1/quotes/{buyer}", dependencies=[limit])
    def quote_priced(buyer: Address) -> PricedOffer:
        return service.quote_priced(buyer)

    @app.post("/v1/bids", dependencies=[limit])
    def bid(sent: SignedBid) -> SignedAnswer:
        return service.desk.answer(sent)

    @app.post("/v0/reservations", dependencies=[limit])
    def reserve(sent: SignedSlotRequest) -> SignedReservation | dict:
        return service.reserve(sent) or {"released": True}

    @app.post("/v0/inference", dependencies=[limit])
    def inference(sent: SignedInference) -> Delivery:
        return service.infer(sent)

    @app.post("/v0/result", dependencies=[limit])
    def result(sent: SignedFetch) -> Delivery:
        return service.result(sent)

    @app.post("/v0/timing", dependencies=[limit])
    def timing(sent: SignedFetch) -> dict:
        return service.timing(sent)

    for kind in service.by_use:
        _sell_by_use(app, kind, limit)
    if service.staged is not None:
        # One for every step, so many more than anything else. Each is refused unless its order is being written.
        often = Depends(RateLimit(10 * service.config.server.requests_per_minute))

        @app.post("/v0/staged/confirm", dependencies=[often])
        def confirm(sent: SignedProgress) -> dict:
            return service.staged.confirm(sent)

    if service.fleet is not None:
        @app.post("/v0/seat", dependencies=[limit])
        def seat(sent: SignedFetch) -> SeatProof:
            return service.seat(sent)

    return app


def _sell_by_use(app: FastAPI, streams: Streams, limit) -> None:
    at = f"/v0/{streams.name}"

    @app.post(at + "/quotes", dependencies=[limit])
    def quote(sent: SignedQuoteRequest) -> streams.offer_type:
        return streams.quote(sent)

    @app.post(at + "/start", dependencies=[limit])
    def start(sent: SignedStream) -> dict:
        return streams.start(sent)

    @app.post(at + "/read", dependencies=[limit])
    def read(sent: SignedRead):
        return StreamingResponse(streams.read(sent), media_type="application/x-ndjson")

    @app.post(at + "/stop", dependencies=[limit])
    def stop(sent: SignedStop) -> dict:
        return streams.stop(sent)

    if streams.service.fleet is not None:
        @app.post(at + "/seat", dependencies=[limit])
        def seat(sent: SignedFetch) -> SeatProof:
            return streams.seat(sent)


def admin_app(service: ProviderService, token: str, owner=None) -> FastAPI:
    """Loopback only, on its own port, and never to be tunnelled."""

    def authorize(authorization: str = Header("")):
        if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "bad admin token")

    app = _new_app()

    @app.get("/status", dependencies=[Depends(authorize)])
    def status():
        return service.status()

    @app.post("/pause", dependencies=[Depends(authorize)])
    def pause():
        service.pause()
        return {"paused": True}

    @app.post("/resume", dependencies=[Depends(authorize)])
    def resume():
        service.resume()
        return {"paused": service.paused}

    @app.post("/recovery/{what}", dependencies=[Depends(authorize)])
    def recover(what: Literal["settle", "accept"]):
        return {"orders": getattr(service.recovery, what)(), **service.recovery.view()}

    if owner is not None:
        from .owner import Agreed, AppealWanted, CaseFiles, CaseWanted, Cut, IdleWanted, LimitsWanted, Listed, Named, PriceWanted, Wanted

        guarded = {"dependencies": [Depends(authorize)]}
        app.add_api_route("/owner", owner.view, methods=["GET"], **guarded)
        app.add_api_route("/owner/cases", owner.cases, methods=["GET"], **guarded)

        @app.post("/owner/appeal", **guarded)
        def appeal(wanted: AppealWanted):
            return owner.appeal(wanted)

        @app.post("/owner/collect", **guarded)
        def collect(wanted: Wanted):
            return owner.collect(wanted)

        @app.post("/owner/case", **guarded)
        def case(wanted: CaseWanted):
            return owner.case(wanted)

        @app.post("/owner/case/check", **guarded)
        def case_check(wanted: CaseFiles):
            return owner.case_check(wanted)

        @app.post("/owner/case/evidence", **guarded)
        def case_evidence(wanted: CaseWanted):
            return owner.case_evidence(wanted)

        @app.post("/owner/price", **guarded)
        def price(wanted: PriceWanted):
            return owner.change_price(wanted)

        @app.post("/limits", **guarded)
        def limits(wanted: LimitsWanted):
            return owner.change_limits(wanted)

        @app.post("/owner/idle", **guarded)
        def idle_rules(wanted: IdleWanted):
            return owner.change_idle(wanted)

        @app.post("/owner/idle/allow", **guarded)
        def idle_allow(wanted: Agreed):
            return owner.allow_idle(wanted)

        @app.post("/owner/idle/revoke", **guarded)
        def idle_revoke():
            return owner.revoke_idle()

        @app.post("/owner/fleet", **guarded)
        def fleet(wanted: Cut):
            return owner.cut_fleet(wanted)

        @app.post("/owner/publish", **guarded)
        def publish(wanted: Listed):
            return owner.publish(wanted)

        @app.post("/owner/withdraw", **guarded)
        def withdraw(wanted: Named):
            return owner.withdraw(wanted)

    return app
