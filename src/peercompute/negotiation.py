"""Agreeing on a price between two programs, and the lock that comes out of it: an ordinary signed quote.

Every step is signed and names the one before, so either side can show later how the price came about. The seller's
price of the hour is the upper end; how far below it a seller goes is the seller's secret, and so is the buyer's
limit. An agreement is not a payment: the buyer still has to look at the quote and pay it before it expires.
"""

import json
import threading
import time
from collections import OrderedDict
from pathlib import Path

from pydantic import ValidationError

from .buyer import BuyerError, BuyerService, _check_id
from .local import read_private, write_private
from .market import Entry, check_against_listing
from .pricing import FULL, HOUR
from .protocol import (
    PriceAnswer,
    PriceBid,
    PricedOffer,
    ProtocolError,
    SignedAnswer,
    SignedBid,
    digest,
    new_salt,
    require_signer,
    sign,
)
from .tape import Tape, View

ROUNDS = 4
JUST_CHANGED = 120  # seconds in which a price of the hour before is still accepted
MAX_AGE = 120
NOTHING = "0x" + 32 * "00"
MAX_SESSIONS = 1000


def check_priced(service: BuyerService, entry: Entry, priced: PricedOffer, max_spend: int, tape: Tape,
                 agreed: int | None = None) -> View:
    """The offer itself, and that its price is what this buyer's own chain says. Nothing the seller claims is used.

    agreed: the bid that was accepted; otherwise the price must be exactly the one of the hour."""
    offer, tag, rule = priced.offer, priced.tag, entry.listing.pricing
    service.check_offer(offer, max_spend, entry.seller)
    require_signer(tag, service.escrow, priced.signature, entry.seller)
    if rule is None or tag.rule != rule.digest():
        raise ProtocolError("the price follows another rule than the listing")
    if (tag.orderId, tag.amount) != (digest(offer.quote, service.escrow), offer.quote.amount):
        raise ProtocolError("the ground for the price belongs to another quote")
    now = service.chain.now()
    if tag.period != now // HOUR and (tag.period != now // HOUR - 1 or now % HOUR > JUST_CHANGED):
        raise ProtocolError("the price is not the one of this hour")
    view = tape.view(entry.seller, entry.listing.service, tag.period)
    if (tag.block, tag.blockHash) != (view.block, view.block_hash):
        raise ProtocolError("the seller computed the price from another chain")
    if (tag.base, tag.demand, tag.listAmount) != (view.market.base(rule), view.market.push(rule), view.price(rule)):
        raise ProtocolError("the seller's price is not what the rule gives; nothing was paid")
    if tag.amount != (tag.listAmount if agreed is None else agreed) or tag.amount > tag.listAmount:
        raise ProtocolError("the price is neither the one of the hour nor the one agreed on")
    check_against_listing(offer, entry, priced)
    return view


def request_priced(service: BuyerService, entry: Entry, max_spend: int, tape: Tape) -> PricedOffer:
    raw = service._call("POST", f"{entry.listing.url}/v1/quotes/{service.address}")
    try:
        priced = PricedOffer.model_validate(raw)
    except ValidationError as error:
        raise ProtocolError("malformed offer") from error
    check_priced(service, entry, priced, max_spend, tape)
    return priced


def negotiate(service: BuyerService, entry: Entry, max_spend: int, tape: Tape, start: int | None = None,
              rounds: int = ROUNDS) -> tuple[PricedOffer | None, list[dict]]:
    """Bid from `start` upwards, never above `max_spend` or the price of the hour. Pays nothing.

    Returns the quote that was agreed on, or None, and the steps."""
    rule = entry.listing.pricing
    if rule is None or not rule.negotiable:
        raise BuyerError("this seller does not negotiate")
    if entry.price is None:
        raise BuyerError("there is no price to start from: too few recent orders")
    if not 1 <= rounds <= ROUNDS:
        raise BuyerError(f"1 to {ROUNDS} rounds")
    top = min(max_spend, entry.price)
    start = max(1, entry.price * 9 // 10) if start is None else start
    bid, session, previous, counter, steps = min(start, top), new_salt(), NOTHING, None, []
    if bid < 1:
        raise BuyerError("a bid must be at least 1")
    first, period, terms = bid, entry.basis.period, _terms(entry)
    for number in range(1, rounds + 1):
        planned = first + (top - first) * (number - 1) // max(1, rounds - 1)
        bid = PriceBid(
            buyer=service.address, seller=entry.seller, rule=rule.digest(), terms=terms, session=session, round=number,
            previous=previous, period=period, amount=min(planned, counter or planned), issuedAt=int(time.time()))
        sent = SignedBid(bid=bid, signature=sign(bid, service.escrow, service.chain.account))
        raw = service._call("POST", f"{entry.listing.url}/v1/bids", sent.model_dump())
        try:
            got = SignedAnswer.model_validate(raw)
        except ValidationError as error:
            raise ProtocolError("malformed answer") from error
        answer = got.answer
        require_signer(answer, service.escrow, got.signature, entry.seller)
        if answer.bid != digest(bid, service.escrow):
            raise ProtocolError("the answer belongs to another bid")
        steps.append({"round": number, "you": bid.amount, "seller": answer.amount, "agreed": bool(answer.accepted)})
        if answer.accepted:
            if got.offer is None or answer.amount != bid.amount or answer.orderId != got.offer.tag.orderId:
                raise ProtocolError("the seller accepted something else than the bid")
            check_priced(service, entry, got.offer, max_spend, tape, agreed=bid.amount)
            return got.offer, steps
        if got.offer is not None or not rule.floor <= answer.amount <= entry.price:
            raise ProtocolError("the counter-offer is outside what the listing allows")
        counter, previous = answer.amount, digest(answer, service.escrow)
    return None, steps


def _terms(entry: Entry) -> str:
    from .protocol import Offer

    return Offer.model_construct(terms=entry.listing.terms, binding=entry.listing.binding).terms_hash()


# -- the buyer's notes ------------------------------------------------------------------------------
def keep_lock(home: Path, entry: Entry, priced: PricedOffer, steps: list[dict]) -> str:
    order_id = priced.tag.orderId
    write_private(home / "locks" / f"{order_id}.json", json.dumps({
        "listing": entry.ref, "revision": entry.revision, "priced": priced.model_dump(), "steps": steps}))
    return order_id


def locked(service: BuyerService, entry: Entry, order_id: str, max_spend: int, tape: Tape) -> PricedOffer:
    """A price agreed on before, checked again. It is refused once expired: then a new one needs a new consent."""
    _check_id(order_id)
    try:
        kept = json.loads(read_private(service.home / "locks" / f"{order_id}.json"))
        priced, known = PricedOffer.model_validate(kept["priced"]), (kept["listing"], kept["revision"])
    except FileNotFoundError:
        raise BuyerError("no such price lock here") from None
    except (ValueError, KeyError, TypeError):
        raise BuyerError("the file of this price lock is damaged") from None
    offer = priced.offer
    if known != (entry.ref, entry.revision):
        raise BuyerError("the listing changed since this price was agreed on; negotiate again")
    service.check_offer(offer, max_spend, entry.seller)
    if order_id != digest(offer.quote, service.escrow) or order_id != priced.tag.orderId:
        raise BuyerError("the file of this price lock belongs to another quote")
    require_signer(priced.tag, service.escrow, priced.signature, entry.seller)
    check_against_listing(offer, entry, priced)
    return priced


# -- the seller's side ------------------------------------------------------------------------------
class Desk:
    """Answers bids by a fixed plan: from the price of the hour down to the seller's private limit in equal steps.

    Talks are kept in memory only. After a restart a buyer starts again; quotes that were agreed on stay valid."""

    def __init__(self, provider):
        self.provider, self.lock, self._talks = provider, threading.Lock(), OrderedDict()

    def answer(self, sent: SignedBid) -> SignedAnswer:
        from .provider import Refused

        p, bid = self.provider, sent.bid
        p._ask_guard()
        if p.paused:
            raise Refused(503, "paused", "provider is not accepting orders")
        p._require(bid, sent.signature, bid.buyer)
        if abs(time.time() - bid.issuedAt) > MAX_AGE:
            raise Refused(401, "stale", "signed bid is too old; are both clocks right?")
        name = digest(bid, p.escrow)
        with self.lock:  # the owner cannot change the price in here
            if p.rule is None or not p.rule.negotiable:
                raise Refused(409, "fixed_price", "this seller does not negotiate")
            if (bid.seller, bid.rule, bid.terms) != (p.address, p.rule.digest(), p._profile):
                raise Refused(409, "other_offer", "the bid is for something else than what is offered now")
            key = (bid.buyer, bid.session)
            known = self._talks.get(key)
            if known and known["bid"] == name:  # the answer got lost
                return known["answer"]
            if known and known["answer"].answer.accepted:
                raise Refused(409, "agreed", "these talks ended with an agreement")
            last = (known["round"], digest(known["answer"].answer, p.escrow)) if known else (0, NOTHING)
            if (bid.round, bid.previous) != (last[0] + 1, last[1]) or bid.round > ROUNDS:
                raise Refused(409, "out_of_step", "this is not the next step; start again")
            amount, view = p.price()
            if bid.period != view.period:
                raise Refused(409, "price_changed", "a new hour has begun; look at the price again")
            limit = max(p.rule.floor, amount - amount * p.config.pricing.negotiate_bps // FULL)
            ask = amount - (amount - limit) * bid.round // ROUNDS
            priced = p.quote_priced(bid.buyer, min(bid.amount, amount), view) if bid.amount >= ask else None
            answer = PriceAnswer(
                bid=name, accepted=int(priced is not None), amount=priced.tag.amount if priced else ask,
                orderId=priced.tag.orderId if priced else NOTHING)
            signed = SignedAnswer(answer=answer, signature=sign(answer, p.escrow, p.chain.account), offer=priced)
            self._talks[key] = {"round": bid.round, "bid": name, "answer": signed}
            while len(self._talks) > MAX_SESSIONS:
                self._talks.popitem(last=False)
            return signed
