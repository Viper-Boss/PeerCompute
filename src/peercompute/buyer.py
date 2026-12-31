"""Buyer: checks an offer before paying, and a delivery before confirming."""

import json
import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from . import exposure, losslimit, payment, recovery
from .backends import is_loopback
from .chain import UNREACHABLE, Chain, ChainError, NotSigned, Order, Refused, Unsure
from .fleet import SeatProof, check_proof
from .local import file_lock, read_private, remove_private, write_private
from .protocol import (
    CHAIN_ID,
    NOWHERE,
    PROTOCOL,
    Delivery,
    InferenceRequest,
    Offer,
    ProtocolError,
    Reservation,
    ResultFetch,
    SignedFetch,
    SignedInference,
    SignedReservation,
    SignedSlotRequest,
    SlotRequest,
    digest,
    new_salt,
    require_signer,
    salted_digest,
    sign,
)
from .verify import ConsistencyVerifier, Verdict, Verifier, local_problems

MAX_RESPONSE = 4_000_000
# What must be left of a reservation when a transaction is sent: time to be mined and to send the request.
RESERVATION_MARGIN, LONGEST_RESERVATION = 10, 300
RETRY = {"running", "busy", "chain_unavailable", "rate_limited"}


class BuyerError(RuntimeError):
    pass


class ProviderRefused(BuyerError):
    def __init__(self, code: str, message: str, retry_after: int | None = None):
        super().__init__(f"{code}: {message}" + (f"; try again in {retry_after} s" if retry_after else ""))
        self.code, self.retry_after = code, retry_after


class OverLossLimit(BuyerError):
    """This order could cost more in a dispute than the buyer allows for one. Said before anything is authorised or paid."""

    def __init__(self, loss: int, limit: int):
        super().__init__(f"this order could cost you {loss} base units in a dispute, more than the {limit} you allow for one order")
        self.loss, self.limit = loss, limit


class LossUnknown(BuyerError):
    """There is a limit for the loss of one order, but it cannot be compared: so there is no new order."""


def loss_limit(home: Path) -> exposure.BuyerLimit | None:
    try:
        return losslimit.load(home)
    except losslimit.Damaged as error:
        raise LossUnknown(f"{error}; no new order until then") from None


def require_loss_limit(home: Path, quote) -> None:
    """Reads the file each time: the limit may have been lowered, or the file damaged, a moment ago."""
    try:
        exposure.require_buyer(loss_limit(home), quote)
    except exposure.OverLimit as over:
        raise OverLossLimit(over.loss, over.limit) from None
    except exposure.Unknown:
        raise LossUnknown("what this order could cost in a dispute cannot be computed, so your limit refuses it") from None


BLOCKED = {
    "unreachable": "the test chain cannot be asked about order {}",
    "maybe_paid": "the payment of order {} may still go through",
    "unreadable": "the record of order {} is damaged and its quote may still be paid",
    "in_progress": "another program is working on the orders, order {} among them",
    "not_delivered": "order {} is paid and the seller can still deliver",
    "refund_due": "order {} is paid and overdue; get the refund first",
    "undecided": "order {} was delivered; accept or reject it first",
    "same_question": "the same question is still with the seller of order {}",
    "other_market": "the same question is still open in the other market, order {}",
    "already_switched": "order {} was already replaced by another purchase",
    "same_seller": "order {} was with this very seller",
    "no_record": "there is no record of order {} here",
    "records_unread": "a folder with the records of your orders cannot be read, so nobody can say whether one of them was paid",
}


class Blocked(BuyerError):
    """Nothing was paid and the question went nowhere. `order` is the one to ask about instead, if its number is known."""

    def __init__(self, code: str, order: str | None = None, wait: int | None = None):
        super().__init__(BLOCKED[code].format(order) + "; nothing was paid and your question was not sent."
                         + (f" See `buyer status {order}`" if order else ""))
        self.code, self.order, self.wait = code, order, wait


class UnusableRecord(BuyerError):
    """The file of an order exists, but must not be used for it. Messages never quote what is in it."""


@dataclass
class Purchase:
    """Everything needed to resume after a crash. Contains the prompt, so it is kept in a private file."""

    url: str
    offer: Offer
    sent: SignedInference
    fund_tx: str | None = None
    delivery: Delivery | None = None
    # Whether `delivery` passed every check, the one against the chain included, when it was received.
    # None in records of earlier versions, which kept a first delivery whether it had passed or not.
    delivery_ok: bool | None = None
    # False until right before the payment is sent. None in records of earlier versions: unknown.
    payment_sent: bool | None = None
    # The order that this one replaces with another seller, see failover.py.
    instead_of: str | None = None
    # How long the seller said "busy" to this program after the payment. Not stored.
    busy_seconds: float = 0.0

    @property
    def order_id(self) -> str:
        return self.sent.request.orderId

    def to_json(self) -> str:
        return json.dumps(
            {
                "url": self.url,
                "offer": self.offer.model_dump(),
                "sent": self.sent.model_dump(),
                "fund_tx": self.fund_tx,
                "delivery": self.delivery and self.delivery.model_dump(),
                "delivery_ok": self.delivery_ok,
                "payment_sent": self.payment_sent,
                **({"instead_of": self.instead_of} if self.instead_of else {}),
            }
        )

    @classmethod
    def from_json(cls, text: str) -> "Purchase":
        raw = json.loads(text)
        # By type: in Python 0 == False and 1 == True, but in a record a number is a mistake, not a verdict.
        for name, kinds in (("url", str), ("fund_tx", str | None), ("delivery", dict | None)):
            if not isinstance(raw[name], kinds):
                raise ValueError(name)
        if not isinstance(delivery_ok := raw.get("delivery_ok"), bool | None):
            raise ValueError("delivery_ok")
        if not isinstance(payment_sent := raw.get("payment_sent"), bool | None):
            raise ValueError("payment_sent")
        if (instead_of := raw.get("instead_of")) is not None and not re.fullmatch(ORDER_ID, instead_of):
            raise ValueError("instead_of")
        return cls(
            raw["url"],
            Offer.model_validate(raw["offer"]),
            SignedInference.model_validate(raw["sent"]),
            raw["fund_tx"],
            Delivery.model_validate(raw["delivery"]) if raw["delivery"] is not None else None,
            delivery_ok,
            payment_sent,
            instead_of,
        )


def require_all_known(chain: Chain, home: Path, buyer: str) -> None:
    """Before a new order is written down. Whoever has lost sight of a paid one may be about to pay for the same again. An order that
    another folder pays later than that does not stop this one any more."""
    if any(payment.records(home, folder) is None for folder in payment.FOLDERS):  # else it looks as if they were lost, or as if there were none
        raise Blocked("records_unread")
    if missing := recovery.lost(chain, home, buyer):
        raise BuyerError(f"{len(missing)} paid orders have no record here, for example {min(missing)}: this folder is an old backup, or"
                         " another folder or program uses the same wallet. Nothing was paid now. `buyer reconcile` names them, and after"
                         " reading `buyer reconcile --accept`, with the programs of this folder closed, lets it buy again")


def check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment or not parts.hostname:
        raise BuyerError("provider url must be plain, like https://host[:port]")
    if parts.scheme != "https" and not (parts.scheme == "http" and is_loopback(parts.hostname)):
        raise BuyerError("provider url must use https (http is allowed for this machine only)")
    return url.rstrip("/")


ORDER_ID = r"0x[0-9a-f]{64}"


def _check_id(order_id: str) -> None:
    if not re.fullmatch(ORDER_ID, order_id):
        raise BuyerError("not an order id")


def stored_purchase(home: Path, order_id: str) -> Purchase | None:
    """The buyer's record of exactly this order, if there is one. The only way records are read.

    Creates nothing: no folder, no lock, no key. The name of a file proves nothing, since files get restored or
    copied by hand; the order id is recomputed from the signed quote, and request and result must name it too.
    """
    _check_id(order_id)
    try:
        purchase = Purchase.from_json(read_private(home / "orders" / f"{order_id}.json"))
        named = {purchase.order_id, digest(purchase.offer.quote, purchase.offer.escrow)}
        if purchase.delivery:
            named.add(purchase.delivery.receipt.orderId)
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):  # the details may quote the prompt
        raise UnusableRecord(f"the local record of order {order_id} is damaged; it was left unchanged") from None
    except OSError:  # a folder of that name, no permission, ...
        raise UnusableRecord(f"the local record of order {order_id} cannot be read") from None
    if named != {order_id}:
        raise UnusableRecord(f"the local record of order {order_id} belongs to another order; it was left unchanged")
    return purchase


def recorded_orders(home: Path) -> tuple[list[str], int] | None:
    """Order ids by file name, sorted, and how many other files there are. None if there is no folder.

    Only a name that is exactly an order id counts; any other could be anything, so it is not even passed on.
    """
    try:
        names = [path.name for path in (home / "orders").iterdir()]
    except (FileNotFoundError, NotADirectoryError):
        return None
    ids = sorted(name[:-5] for name in names if re.fullmatch(ORDER_ID + r"\.json", name))
    return ids, sum(not name.startswith(".") for name in names) - len(ids)


@dataclass(frozen=True)
class SavedAnswer:
    """What can be said without any network about the answer in a buyer's record. All commands show this one view."""

    order_id: str
    problems: list[str]  # found now, in the stored content itself
    delivery_ok: bool | None  # noted when it was received; includes the check against the chain

    @classmethod
    def of(cls, purchase: Purchase | None) -> "SavedAnswer | None":
        if purchase is None or purchase.delivery is None:
            return None
        found = local_problems(purchase.offer, purchase.sent, purchase.delivery)
        return cls(purchase.order_id, found, purchase.delivery_ok)

    @property
    def viewable(self) -> bool:
        return not self.problems and self.delivery_ok is not False

    @property
    def command(self) -> str:
        return f"buyer result {self.order_id}{' --show' if self.viewable else ''}"

    def fields(self) -> dict:
        return {
            "locally_consistent": not self.problems,
            "checks_when_received": {True: "passed", False: "failed", None: "not recorded"}[self.delivery_ok],
            "viewable": self.viewable,
        }

    def trouble(self) -> str:
        return "it does not pass the checks" if self.problems else "it failed the checks when it was received"


class BuyerService:
    def __init__(self, chain: Chain, home: Path, verifier: Verifier | None = None, client=None):
        self.chain, self.home, self.orders = chain, home, home / "orders"
        self.address = chain.account and chain.account.address  # without a key, only reading works
        self.escrow = chain.deployment.escrow
        self.verifier = verifier or ConsistencyVerifier()
        self.http = client or httpx.Client(timeout=30, follow_redirects=False)

    def _call(self, method: str, url: str, body: dict | None = None, timeout: float = 30) -> dict:
        try:
            with self.http.stream(method, url, json=body, timeout=timeout) as response:
                data = bytearray()
                for chunk in response.iter_bytes():
                    data += chunk
                    if len(data) > MAX_RESPONSE:
                        raise BuyerError("provider response is too large")
            parsed = json.loads(data)
        except httpx.HTTPError as error:
            raise ConnectionError(f"provider unreachable: {type(error).__name__}") from error
        except ValueError as error:
            raise BuyerError("provider sent something that is not JSON") from error
        if response.status_code != 200 or not isinstance(parsed, dict):
            detail = parsed if isinstance(parsed, dict) else {}
            later = detail.get("retry_after_s")
            raise ProviderRefused(str(detail.get("error", response.status_code)), str(detail.get("message", "")),
                                  later if type(later) is int and 0 < later <= 86400 else None)
        return parsed

    def info(self, url: str, timeout: float = 30) -> dict:
        return self._call("GET", check_url(url) + "/v0/info", timeout=timeout)

    def request_offer(self, url: str, max_spend: int, seller: str | None = None, weights: str | None = None) -> Offer:
        raw = self._call("POST", f"{check_url(url)}/v0/quotes/{self.address}")
        try:
            offer = Offer.model_validate(raw)
        except ValidationError as error:
            raise ProtocolError("malformed offer") from error
        self.check_offer(offer, max_spend, seller, weights)
        return offer

    def check_offer(self, offer: Offer, max_spend: int, seller: str | None = None, weights: str | None = None) -> None:
        """Compare with what this buyer knows independently, never with what the provider claims."""
        quote, now = offer.quote, self.chain.now()
        for problem, bad in (
            ("unsupported protocol", offer.protocol != PROTOCOL),
            ("quote is for another chain", offer.chain_id != CHAIN_ID),
            ("quote uses an unknown escrow contract", offer.escrow != self.escrow),
            ("quote uses an unknown token", quote.token != self.chain.deployment.token),
            ("quote is for another buyer", quote.buyer != self.address),
            ("quote is from an unexpected seller", seller is not None and quote.seller != seller),
            ("the seller is the maintenance address of the market",
             self.chain.fee_bps > 0 and quote.seller == self.chain.deployment.maintenance),
            ("terms do not match the signed quote", offer.terms_hash() != quote.termsHash),
            ("weights are not the expected ones", weights is not None and offer.terms.weights_sha256 != weights),
            ("quote has expired", quote.expiresAt <= now),
            ("quote is valid for suspiciously long", quote.expiresAt > now + 3600 + 60),
            (f"price {quote.amount} is above the limit {max_spend}", quote.amount > max_spend),
        ):
            if bad:
                raise ProtocolError(problem)
        require_signer(quote, self.escrow, offer.signature, quote.seller)
        if (offer.binding is not None) != self.chain.bound:
            raise ProtocolError("orders of this contract must name a node" if self.chain.bound else
                                "the quote names a node, which this contract does not know")
        if offer.binding is not None:
            node = self.chain.node(offer.binding.node)
            if node is None or node.seller != quote.seller:
                raise ProtocolError("the quote names a node of somebody else")
            if node.version != offer.binding.version:
                raise ProtocolError("the node has another configuration by now")

    def fund(self, url: str, offer: Offer, prompt: str, max_tokens: int, temperature_milli: int = 0, seed: int = 0,
             *, before_payment: Callable[[], None] | None = None, reserve: bool = False,
             guard: Callable[[str], None] | None = None, instead_of: str | None = None) -> Purchase:
        """Spends test money. Call only after the user agreed to this exact offer.

        Repeating a call with the same offer and request resumes it and never pays twice. A different request
        for the same offer is refused, and the recorded order stays as it is.

        With `reserve`, the seller must keep a slot for this order before anything is authorised or paid. It is
        given back if it does not come to a payment.

        `guard` gets the order id and may refuse, before anything is written or sent. It runs under the lock of the
        order folder, so what it finds stays true until this order is paid.
        """
        if not 0 < len(prompt) <= offer.terms.max_prompt_chars:
            raise BuyerError(f"prompt must have 1 to {offer.terms.max_prompt_chars} characters")
        if not 0 < max_tokens <= offer.terms.max_output_tokens:
            raise BuyerError(f"output length must be 1 to {offer.terms.max_output_tokens} tokens")
        order_id = digest(offer.quote, self.escrow)
        if self.orders.exists() and not self.orders.is_dir():
            raise Blocked("records_unread")
        with self._locked():
            purchase = self._read(order_id)
            recorded = purchase is not None
            if guard and self.chain.order(order_id).state == "None":
                guard(order_id)
            if purchase is None:
                self._require_new_within(url, offer, reserve)
                require_all_known(self.chain, self.home, self.address)
                if (held := self.chain.balance(self.address)) < offer.quote.amount:
                    raise BuyerError(f"insufficient balance: have {held}, need {offer.quote.amount}")
                sent = self._sign_request(order_id, prompt, max_tokens, temperature_milli, seed)
                purchase = Purchase(check_url(url), offer, sent, payment_sent=False, instead_of=instead_of)
                self._write(purchase)  # before any money moves
            else:
                old = purchase.sent.request
                same = (purchase.sent.prompt, old.maxTokens, old.temperatureMilli, old.seed)
                if same != (prompt, max_tokens, temperature_milli, seed) or purchase.offer != offer:
                    raise BuyerError(f"order {order_id} already has a different request; it was left unchanged")
            self._pay(purchase, before_payment, reserve, recorded)
        return purchase

    def require_loss_limit(self, quote) -> None:
        """Refuses an order that could cost this buyer more in a dispute than it allows, see losslimit.py."""
        require_loss_limit(self.home, quote)

    def _require_new_within(self, url: str, offer: Offer, reserved: bool) -> None:
        """Before anything is written down. An order whose payment is on its way or done is not a new one."""
        order_id = digest(offer.quote, self.escrow)
        if self.chain.order(order_id).state != "None":
            return
        self.chain.require_quiet(order_id)
        try:
            self.require_loss_limit(offer.quote)
            payment.require_certain(self.chain, self.home, Blocked, wait=60, folders=("staged", "streams"))  # the others: see failover.py
        except (BuyerError, ChainError, *UNREACHABLE):
            if reserved:  # maybe before this call
                with suppress(BuyerError, ConnectionError):
                    self.release(url, order_id)
            raise

    def _slot_request(self, order_id: str, release: bool) -> dict:
        request = SlotRequest(orderId=order_id, release=int(release), issuedAt=int(time.time()))
        return SignedSlotRequest(request=request, signature=sign(request, self.escrow, self.chain.account)).model_dump()

    def reserve(self, url: str, offer: Offer) -> Reservation:
        """Have a slot kept for this quote. Repeating it gets the same reservation. Nothing is paid."""
        self.require_loss_limit(offer.quote)  # nobody keeps a slot for an order that would be refused
        order_id = digest(offer.quote, self.escrow)
        raw = self._call("POST", f"{check_url(url)}/v0/reservations", self._slot_request(order_id, False))
        try:
            signed = SignedReservation.model_validate(raw)
        except ValidationError as error:
            raise ProtocolError("malformed reservation") from error
        got, bound = signed.reservation, offer.binding
        require_signer(got, self.escrow, signed.signature, offer.quote.seller)
        node = self.chain.node(bound.node) if bound else None
        if (got.orderId, got.buyer, got.node, got.version, got.pool) != (
            order_id, self.address, *((bound.node, bound.version, node and node.pool) if bound else (NOWHERE, 0, NOWHERE))
        ):
            raise ProtocolError("the reservation is for something else")
        left = got.expiresAt - time.time()
        if not RESERVATION_MARGIN <= left <= LONGEST_RESERVATION + 5:
            raise BuyerError("the reservation is over or about to end; get a new quote" if left < RESERVATION_MARGIN
                             else "the reservation lasts too long; are both clocks right?")
        return got

    def check_seat(self, url: str, offer: Offer) -> SeatProof:
        """For sellers with several machines: most of them signed that one seat is kept for this very order."""
        order_id = digest(offer.quote, self.escrow)
        raw = self._call("POST", f"{check_url(url)}/v0/seat", self._fetch(order_id))
        try:
            proof = SeatProof.model_validate(raw)
        except ValidationError as error:
            raise ProtocolError("malformed promise of a seat") from error
        check_proof(proof, self.escrow, order_id, offer.quote.seller, offer.quote.expiresAt + offer.quote.deliveryWindow)
        return proof

    def release(self, url: str, order_id: str) -> None:
        """Give a reserved slot back. It would end by itself soon, too."""
        self._call("POST", f"{check_url(url)}/v0/reservations", self._slot_request(order_id, True), timeout=5)

    def _pay(self, purchase: Purchase, before_payment: Callable[[], None] | None = None, reserve: bool = False, recorded: bool = True) -> None:
        if purchase.fund_tx is not None:
            return
        if self.chain.order(purchase.order_id).state == "None":
            # Should this fail or its answer get lost, the contract still accepts one payment per quote.
            if self.chain.block_time() > purchase.offer.quote.expiresAt:
                raise ChainError("InvalidQuote: the quote has expired; nothing was authorised or paid")
            self.chain.require_quiet(purchase.order_id)  # an earlier attempt may have sent it already
            if purchase.payment_sent is not False and self.chain.sending():  # in the next block it may come too late, but it is still under way
                raise Unsure("a transaction that was sent is under way")
            if purchase.payment_sent is not False:  # it is not paid once more, but nothing is given back or forgotten either
                self.require_loss_limit(purchase.offer.quote)
            paying, first = False, purchase.payment_sent is False
            try:
                with payment.turn(self.chain, purchase.offer.quote.expiresAt - self.chain.now()):
                    left = self._prepare(purchase, before_payment, reserve, recorded)
                    # From here on the payment may have happened, whatever is heard of it. The slot is kept.
                    paying = purchase.payment_sent = True
                    self._write(purchase)
                    purchase.fund_tx = payment.pay(self.home, self.chain, purchase.offer, purchase.order_id, purchase.offer.quote.amount, left)
            except BaseException as error:
                if paying:
                    if isinstance(error, Refused) and (first or isinstance(error, NotSigned)):  # else it says nothing about the earlier attempt
                        self._unpaid(purchase, reserve, first)
                elif isinstance(error, NotSigned) or isinstance(error.__cause__, NotSigned):
                    self._unpaid(purchase, reserve, first)
                elif reserve:  # also if the user stops it: nothing was paid, so nobody should wait for this slot
                    with suppress(BuyerError, ConnectionError, ChainError, *UNREACHABLE):
                        self.release(purchase.url, purchase.order_id)
                        # The slot is given back and this quote gets no other. Nothing is left to resume, unless an
                        # authorisation got no answer: then the record stays, so that nobody forgets about it.
                        if not (payment.allowing(self.home, self.chain, purchase.order_id, recorded) if first else self.chain.sending()):
                            remove_private(self.orders / f"{purchase.order_id}.json")
                raise
        else:
            purchase.fund_tx = self.chain.find_fund_tx(purchase.order_id)
        self._write(purchase)

    def _unpaid(self, purchase: Purchase, reserved: bool, first: bool) -> None:
        """The account would not sign, or the node or the contract would not take it: nothing was paid and nothing is left. If that was
        the first attempt, this is certain whatever another program with this wallet has under way, and whether the chain answers now or
        not. An earlier one may still be."""
        try:
            if not first and self.chain.sending() or self.chain.order(purchase.order_id).state != "None":
                return
        except (ChainError, *UNREACHABLE):
            if not first:
                return
        purchase.payment_sent = False
        self._write(purchase)
        if reserved:
            remove_private(self.orders / f"{purchase.order_id}.json")
            with suppress(BuyerError, ChainError, ConnectionError, *UNREACHABLE):
                self.release(purchase.url, purchase.order_id)

    def _prepare(self, purchase: Purchase, before_payment: Callable[[], None] | None, reserve: bool, recorded: bool) -> int:
        """Everything up to the payment, and how much the contract may take then. The last check always comes after the last authorisation."""
        def check():
            if reserve:
                self.reserve(purchase.url, purchase.offer)
            if before_payment:
                before_payment()
            self.require_loss_limit(purchase.offer.quote)  # last, because the limit may be lowered at any time

        if self.chain.now() > purchase.offer.quote.expiresAt:  # there may have been others before this one
            raise ChainError("InvalidQuote: the quote has expired; nothing was authorised or paid")
        check()
        # An earlier attempt may have got as far as the authorisation. Only this buyer can make the escrow
        # use it, and only for the amount of a quote.
        had = self.chain.allowance()
        left = payment.allow(self.home, self.chain, purchase.order_id, purchase.offer.quote.amount, recorded)
        if had < left:
            try:
                check()
            except (BuyerError, ProtocolError, ChainError, ConnectionError, *UNREACHABLE) as error:
                raise BuyerError(f"token approval succeeded, but the last check failed: {error}; "
                                 "the allowance can remain, no order was funded") from error
        return left

    def _sign_request(self, order_id: str, prompt: str, max_tokens: int, temperature_milli: int, seed: int):
        salt = new_salt()
        request = InferenceRequest(
            orderId=order_id,
            promptDigest=salted_digest(salt, prompt),
            maxTokens=max_tokens,
            temperatureMilli=temperature_milli,
            seed=seed,
        )
        return SignedInference(
            request=request,
            prompt=prompt,
            prompt_salt=salt,
            signature=sign(request, self.escrow, self.chain.account),
        )

    def collect(self, purchase: Purchase, wait: float = 300) -> Verdict:
        """Get the result, if necessary by starting the order. Safe to repeat: an order runs at most once.

        The question leaves this computer only if the seller says that the order was not started and the chain
        that it still can be. After anything unclear (a timeout, a limit, trouble with the chain) the seller is
        asked for the result first, because the order may have started. "busy" is clear: it was not.
        """
        stop, unstarted, refused_at = time.monotonic() + wait, False, None
        while True:
            try:
                if unstarted:
                    path, body = "/v0/inference", purchase.sent.model_dump()
                else:
                    path, body = "/v0/result", self._fetch(purchase.order_id)
                asked, unstarted = unstarted, False
                if asked and refused_at is not None:  # still waiting for a slot until this request got one
                    purchase.busy_seconds = time.monotonic() - refused_at
                raw = self._call("POST", purchase.url + path, body, timeout=max(1, stop - time.monotonic()))
                break
            except ProviderRefused as error:
                if error.code == "not_started" and not asked:
                    self._require_startable(purchase)
                    unstarted = True
                    if time.monotonic() < stop:
                        continue
                    raise
                if error.code not in RETRY or time.monotonic() + 1 > stop:
                    raise
                unstarted = asked and error.code == "busy"
                if unstarted and refused_at is None:
                    refused_at = time.monotonic()
            except ConnectionError:
                if time.monotonic() + 1 > stop:
                    raise
            time.sleep(1)
        try:
            delivery = Delivery.model_validate(raw)
        except ValidationError as error:
            raise ProtocolError("malformed delivery") from error
        order = self.chain.order(purchase.order_id)
        verdict = self.verifier.check(purchase.offer, purchase.sent, delivery, order)
        purchase.delivery, purchase.delivery_ok = delivery, verdict.ok
        self._record(purchase, keep_old=not verdict.ok)
        return verdict

    def _fetch(self, order_id: str) -> dict:
        fetch = ResultFetch(orderId=order_id, issuedAt=self.chain.now())
        return SignedFetch(fetch=fetch, signature=sign(fetch, self.escrow, self.chain.account)).model_dump()

    def seller_times(self, purchase: Purchase) -> dict | None:
        """What the seller says it measured for this order. None if it does not say or says nonsense."""
        try:
            raw = self._call("POST", purchase.url + "/v0/timing", self._fetch(purchase.order_id), timeout=5)
        except (BuyerError, ConnectionError, ChainError, *UNREACHABLE):
            return None
        times = {name: raw.get(name) for name in ("waited_s", "inference_s", "end_to_end_s")}
        good = all(type(t) in (int, float) and 0 <= t < 1e6 for t in times.values())
        return times if good and max(times["waited_s"], times["inference_s"]) <= times["end_to_end_s"] + 0.01 else None

    def _require_startable(self, purchase: Purchase) -> None:
        """The seller says that the order has not begun. Is it still this order, paid and in time?"""
        def refused(why: str, code: str = "not_started") -> ProviderRefused:
            return ProviderRefused(code, why + "; your question was not sent again")

        try:
            order, now = self.chain.order(purchase.order_id), self.chain.block_time()
        except (ChainError, *UNREACHABLE):
            raise refused("the seller has not started this order, and the test chain cannot be asked whether it"
                          " still can") from None
        quote = purchase.offer.quote
        if order.state != "Funded":
            known = "does not know it" if order.state == "None" else f"says it is {order.state}"
            raise refused(f"the seller has not started this order, and the test chain {known}", "not_funded")
        if (order.buyer, order.seller, order.amount) != (quote.buyer, quote.seller, quote.amount):
            raise refused("the order on the test chain differs from the one recorded here")
        if now > order.deliver_by:
            raise refused("the seller did not start this order before the delivery deadline")

    def order(self, order_id: str) -> Order:
        return self.chain.order(order_id)

    def close(self, action: str, order_id: str) -> str:
        return self.chain.close(action, order_id)

    # -- records ------------------------------------------------------------------------------------
    def _locked(self):
        return file_lock(self.orders / ".lock", wait=90)

    def _write(self, purchase: Purchase) -> None:
        write_private(self.orders / f"{purchase.order_id}.json", purchase.to_json())

    def _read(self, order_id: str) -> Purchase | None:
        return stored_purchase(self.home, order_id)

    def _record(self, purchase: Purchase, keep_old: bool) -> None:
        """Add a delivery to the stored order without losing anything already stored."""
        with self._locked():
            stored = self._read(purchase.order_id) or purchase
            if stored.sent != purchase.sent:
                raise BuyerError("the stored order has a different request; it was left unchanged")
            if stored.delivery is None or not keep_old:
                stored.delivery, stored.delivery_ok = purchase.delivery, purchase.delivery_ok
            stored.fund_tx = stored.fund_tx or self.chain.find_fund_tx(purchase.order_id)
            purchase.fund_tx = stored.fund_tx
            self._write(stored)

    def load(self, order_id: str) -> Purchase:
        """A record that is safe to act on. It holds a signed request, which would work without this key."""
        purchase = self._read(order_id)
        if purchase is None:
            raise BuyerError("no such order in this buyer's records")
        if purchase.offer.quote.buyer != self.address:
            raise UnusableRecord(f"the local record of order {order_id} belongs to another buyer")
        if purchase.offer.escrow != self.escrow:
            raise UnusableRecord(f"order {order_id} was made with another escrow contract than the configured one")
        return purchase

    def list_ids(self) -> list[str]:
        found = recorded_orders(self.home)
        return found[0] if found else []
