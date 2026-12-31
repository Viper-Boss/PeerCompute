"""Buyer: answers that are read while they are written, and paid by use. See streaming.py for what is agreed.

Everything is counted here as well, from the characters that really arrived. The seller's count is believed only as
far as it matches. Nothing is ever confirmed without the buyer saying so.
"""

import json
import re
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from pydantic import ValidationError

from . import budget as limits
from . import losslimit, payment
from .buyer import (
    ORDER_ID,
    RETRY,
    Blocked,
    BuyerError,
    BuyerService,
    ProviderRefused,
    UnusableRecord,
    check_url,
    loss_limit,
    require_all_known,
    require_loss_limit,
)
from .chain import UNREACHABLE, ChainError, MeteredChain, NotSigned, Refused, Unsure
from .compat import Incompatible, agree
from .fleet import SeatProof, check_proof
from .local import file_lock, read_private, remove_private, write_private
from .protocol import (
    CHAIN_ID,
    FINISH,
    UNIT,
    NOWHERE,
    MeteredOffer,
    MeteredQuote,
    Progress,
    ProtocolError,
    QuoteRequest,
    ResultFetch,
    SignedFetch,
    SignedProgress,
    SignedQuoteRequest,
    SignedRead,
    SignedStop,
    SignedStream,
    StagedOffer,
    StagedQuote,
    StreamEnd,
    StreamRead,
    StreamRequest,
    StreamStop,
    charge,
    digest,
    exposure,
    fee_on,
    new_salt,
    require_signer,
    salted_digest,
    sign,
    split_use,
    units,
)

SILENCE = 20  # seconds without a word after which a connection counts as lost
LONGEST_QUOTE = 300 + 60


def whole(text: str) -> bool:
    """Half of a character pair could be neither sent nor counted alike by both sides."""
    return not any("\ud800" <= c <= "\udfff" for c in text)


@dataclass(frozen=True)
class Tariff:
    """What a seller announces. Only the signed quote binds."""

    escrow: str
    input_price: int
    output_price: int
    max_input: int
    max_output: int
    delivery_window: int
    review_window: int
    # Only where the buyer confirms in steps: see PeerComputeStaged.sol.
    step: int | None = None
    patience: int | None = None

    @classmethod
    def of(cls, info: dict, escrow: str, kind: str = "metered") -> "Tariff | None":
        said = info.get(kind)
        if not isinstance(said, dict) or said.get("unit") != UNIT or said.get("escrow") != escrow:
            return None
        try:
            prices = [int(said[k]) for k in ("input_price", "output_price") if re.fullmatch(r"\d{1,19}", said[k])]
            limits = [said[k] for k in ("max_input", "max_output", "delivery_window", "review_window",
                                        *(("step", "patience") if kind == "staged" else ()))]
        except (KeyError, TypeError):
            return None
        if len(prices) != 2 or any(type(n) is not int or not 0 < n < 2**32 for n in limits):
            return None
        return cls(escrow, *prices, *limits)

    @classmethod
    def agreed(cls, info: dict, escrow: str, kind: str = "metered") -> "Tariff | None":
        """None only if the seller says that it sells nothing by use. Terms that are there but cannot be used are an
        error: an order that should be paid by use must never quietly become one with a fixed price."""
        if agree(info, kind) is None:
            return None
        if (found := cls.of(info, escrow, kind)) is None:
            raise Incompatible("the seller's terms for paying by use are unreadable, in another unit, or for another market")
        return found

    @classmethod
    def best(cls, info: dict, deployment) -> "Tariff | None":
        """For the market: confirmed in steps if both sides can do that, else by the earlier rule."""
        for kind, escrow in (("staged", deployment.staged_market), ("metered", deployment.metered_market)):
            if escrow and (found := cls.agreed(info, escrow, kind)):
                return found
        return None

    def public(self) -> dict:
        """As the pages get it."""
        return {k: str(v) if k.endswith("price") else v for k, v in self.__dict__.items() if k != "escrow" and v is not None}

    def differs(self, quote) -> str | None:
        """What a quote says otherwise than the seller announced, and so otherwise than the buyer was shown. The total limit
        alone would let pass a dearer question with a cheaper answer, or a review time too short to object in."""
        said = {"input_price": "inputPrice", "output_price": "outputPrice", "delivery_window": "deliveryWindow",
                "review_window": "reviewWindow", "step": "step", "patience": "patience"}
        return next((name.replace("_", " ") for name, field in said.items() if getattr(self, name) != getattr(quote, field, None)), None)

    def quote(self, max_input: int, max_output: int) -> MeteredQuote | StagedQuote:
        """What a quote for this would say about the money, before any seller is asked for one. It binds nobody."""
        nobody = "0x" + 20 * "00"
        said = {"buyer": nobody, "seller": nobody, "token": nobody, "unit": UNIT, "inputPrice": self.input_price,
                "outputPrice": self.output_price, "maxInput": max_input, "maxOutput": max_output, "termsHash": NOWHERE,
                "expiresAt": 0, "deliveryWindow": self.delivery_window, "reviewWindow": self.review_window, "nonce": NOWHERE}
        if self.step is None:
            return MeteredQuote(**said)
        return StagedQuote(**said, step=self.step, patience=self.patience, node=NOWHERE)

    def cost(self, input_units: int, output_units: int) -> int:
        return (self.input_price * input_units + self.output_price * output_units) // 1000


@dataclass
class Stream:
    """All that is needed to go on after a crash. It holds the question and the answer, so its file is private."""

    url: str
    offer: MeteredOffer
    sent: SignedStream
    key: str | None = None  # of the request that led to it, so that this request never leads to another one
    listing: str | None = None
    payment_sent: bool = False
    fund_tx: str | None = None
    started: bool = False
    text: str = ""
    end: StreamEnd | None = None
    problems: list[str] | None = None  # None until the end was checked
    first_ms: int | None = None
    seconds: float = 0.0  # from the first to the last character
    reconnects: int = 0
    # By the clock of this run only. After a restart nobody knows how long the first character took.
    began: float | None = field(default=None, repr=False)
    last_at: float | None = field(default=None, repr=False)

    @property
    def order_id(self) -> str:
        return self.sent.request.orderId

    @property
    def counted(self) -> tuple[int, int]:
        """By this program, from what was sent and what arrived."""
        return units(self.sent.prompt), units(self.text)

    @property
    def reported(self) -> tuple[int, int] | None:
        return self.end and (self.end.receipt.inputUnits, self.end.receipt.outputUnits)

    @property
    def count_differs(self) -> bool:
        """Whether the seller wants to be paid for more than arrived."""
        return self.reported is not None and any(a > b for a, b in zip(self.reported, self.counted, strict=True))

    @property
    def speed(self) -> float | None:
        return round(units(self.text) / self.seconds, 1) if self.seconds > 0 else None

    KINDS = {"url": str, "key": str | None, "listing": str | None, "payment_sent": bool, "fund_tx": str | None,
             "started": bool, "text": str, "problems": list | None, "first_ms": int | None, "seconds": float | int,
             "reconnects": int}
    OFFER = MeteredOffer

    def to_json(self) -> str:
        return json.dumps(self._fields())

    def _fields(self) -> dict:
        return {
            "url": self.url, "offer": self.offer.model_dump(), "sent": self.sent.model_dump(), "key": self.key,
            "listing": self.listing, "payment_sent": self.payment_sent, "fund_tx": self.fund_tx, "started": self.started,
            "text": self.text, "end": self.end and self.end.model_dump(), "problems": self.problems,
            "first_ms": self.first_ms, "seconds": self.seconds, "reconnects": self.reconnects}

    @classmethod
    def from_json(cls, text: str) -> "Stream":
        return cls._from(json.loads(text))

    @classmethod
    def _from(cls, raw: dict) -> "Stream":
        if set(raw) != {*cls.KINDS, "offer", "sent", "end"} or not all(isinstance(raw[k], t) for k, t in cls.KINDS.items()):
            raise ValueError("fields")
        return cls(**{**raw, "offer": cls.OFFER.model_validate(raw["offer"]), "sent": SignedStream.model_validate(raw["sent"]),
                      "end": raw["end"] and StreamEnd.model_validate(raw["end"])})


@dataclass
class StagedStream(Stream):
    confirmed: int = 0  # characters of the answer that the seller knows to be confirmed
    signed: int = 0  # the same for all that was ever signed: the seller may have it although its reply was lost
    budget: int | None = None  # less than the locked maximum, if the buyer wants to be stopped earlier
    halted: bool = field(default=False, repr=False)  # the seller knows that nothing more is wanted
    # Whether the buyer wanted to see one step before going on: True until it said so, then False. None: did not ask for that.
    preview: bool | None = None
    asked_at: float | None = field(default=None, repr=False)  # by the clock of this run, when the seller began to wait for that
    forgot: bool = False  # this record was put back from a backup: more may have been signed than it says
    stored: bool = field(default=False, repr=False)  # read from its file, and nothing has arrived since

    KINDS = {**Stream.KINDS, "confirmed": int}
    LATER = {"signed": int, "budget": int, "preview": bool, "forgot": bool}  # written only where they say something: an earlier version refuses them
    OFFER = StagedOffer

    def _fields(self) -> dict:
        more = {k: v for k, v, usual in (("signed", self.signed, self.confirmed), ("budget", self.budget, None),
                                       ("preview", self.preview, None), ("forgot", self.forgot, False)) if v != usual}
        return {**super()._fields(), "confirmed": self.confirmed, **more}

    @classmethod
    def _from(cls, raw: dict) -> "StagedStream":
        more = {k: raw.pop(k) for k in cls.LATER if k in raw}
        if not all(type(v) is cls.LATER[k] and v >= 0 for k, v in more.items()):
            raise ValueError("fields")
        found = super()._from(raw)
        found.forgot, found.stored = more.get("forgot", False), True
        found.signed, found.budget = max(found.confirmed, more.get("signed", 0)), more.get("budget")
        found.preview = more.get("preview")
        return found

    @property
    def may_be_signed(self) -> int:
        """The seller may hold a confirmation up to here."""
        return self.offer.quote.maxOutput if self.forgot else self.signed


class OtherMarket(BuyerError):
    pass


class TooLow(BuyerError):
    """A budget that can no longer be kept, because more is confirmed already."""

    def __init__(self, least: int):
        super().__init__(f"the budget is below what may already be owed: {least}")
        self.least = least


class MeteredBuyer:
    """`chain`: of the contract for orders paid by use. Records are kept apart from those with a fixed price."""

    name, folder, stream_type = "metered", "streams", Stream

    def __init__(self, chain: MeteredChain, home: Path, client=None):
        self._base = BuyerService(chain, home, client=client)  # for its careful way to call a seller
        self.chain, self.address, self.escrow = chain, self._base.address, chain.deployment.escrow
        self.home, self.orders, self._writing = home, home / self.folder, threading.Lock()
        self._used_gas: dict[str, tuple[str, str]] = {}

    def tariff(self, url: str) -> Tariff | None:
        return Tariff.agreed(self._base.info(url, timeout=3), self.escrow, self.name)

    # -- records ------------------------------------------------------------------------------------
    def record(self, order_id: str) -> Stream | None:
        if not re.fullmatch(ORDER_ID, order_id):
            raise BuyerError("not an order id")
        try:
            found = self.stream_type.from_json(read_private(self.orders / f"{order_id}.json"))
            same = {order_id} == {found.order_id, digest(found.offer.quote, found.offer.escrow)}
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OSError):
            same = False
        if not same:
            raise UnusableRecord(f"the local record of order {order_id} is damaged; it was left unchanged")
        if found.offer.escrow != self.escrow:  # this contract knows nothing of it, which must not look like "unpaid"
            raise OtherMarket(f"order {order_id} belongs to another market or test chain; use the deployment file of that one")
        return found

    def dated(self) -> list[tuple[float, str]]:
        """The orders on record, each with the time of its last change. An OSError if the folder cannot be read to its end: `glob` would
        hide that, and it is not the same as no orders."""
        try:
            paths = list(self.orders.iterdir())
        except FileNotFoundError:  # no order was made yet
            return []
        found = []
        for path in paths:
            if re.fullmatch(ORDER_ID + r"\.json", path.name):
                try:
                    found.append((path.stat().st_mtime, path.stem))
                except FileNotFoundError:  # removed at this moment, because nothing was paid
                    pass
                except OSError:  # it is there, so it must not get lost below the limit of a list
                    found.append((float("inf"), path.stem))
        return found

    def ids(self) -> list[str]:
        """Newest first."""
        return [order_id for _, order_id in sorted(self.dated(), reverse=True)]

    def _save(self, stream: Stream) -> None:
        with self._writing:
            write_private(self.orders / f"{stream.order_id}.json", stream.to_json())

    # -- up to the payment --------------------------------------------------------------------------
    def quote(self, url: str, seller: str, max_input: int, max_output: int, max_spend: int, weights: str | None = None) -> MeteredOffer:
        """A signed quote with a slot that is kept for a short time. Nothing is paid."""
        loss_limit(self.home)  # if it cannot be read, no slot is taken for nothing. The prices are not known here yet
        asked = QuoteRequest(buyer=self.address, maxInput=max_input, maxOutput=max_output, issuedAt=int(time.time()),
                             nonce=new_salt())
        raw = self._base._call("POST", check_url(url) + f"/v0/{self.name}/quotes", SignedQuoteRequest(
            request=asked, signature=sign(asked, self.escrow, self.chain.account)).model_dump())
        try:
            offer = self.stream_type.OFFER.model_validate(raw)
        except ValidationError as error:
            raise ProtocolError("malformed offer") from error
        quote, now = offer.quote, self.chain.now()
        for problem, bad in (
            ("quote is for another chain", offer.chain_id != CHAIN_ID),
            ("quote uses an unknown escrow contract", offer.escrow != self.escrow),
            ("quote uses an unknown token", quote.token != self.chain.deployment.token),
            ("quote counts in another unit", quote.unit != UNIT),
            ("quote is for another buyer", quote.buyer != self.address),
            ("quote is from an unexpected seller", quote.seller != seller),
            ("the seller is the maintenance address of the market", quote.seller == self.chain.maintenance),
            ("quote has other limits than asked for", (quote.maxInput, quote.maxOutput) != (max_input, max_output)),
            ("terms do not match the signed quote", offer.terms_hash() != quote.termsHash),
            ("weights are not the expected ones", weights is not None and offer.terms.weights_sha256 != weights),
            ("quote has expired", quote.expiresAt <= now),
            ("quote is valid for suspiciously long", quote.expiresAt > now + LONGEST_QUOTE),
            (f"price {offer.cap} is above the limit {max_spend}", offer.cap > max_spend),
            *self._own_rules(offer),
        ):
            if bad:
                raise ProtocolError(problem)
        require_signer(quote, self.escrow, offer.signature, quote.seller)
        self._check_binding(offer)
        try:
            self.require_loss_limit(quote)
        except BuyerError:
            self.decline(url, offer)
            raise
        return offer

    def require_loss_limit(self, quote) -> None:
        """Refuses an order that could cost this buyer more in a dispute than it allows, see losslimit.py."""
        require_loss_limit(self.home, quote)

    def _own_rules(self, offer: MeteredOffer) -> tuple[tuple[str, bool], ...]:
        return ()

    def _check_binding(self, offer: MeteredOffer) -> None:
        """The contract does not know nodes, so this is all that ties an order paid by use to one."""
        if offer.binding is None:
            return
        node = self.chain.node_market().node(offer.binding.node)
        if node is None or node.seller != offer.quote.seller or node.version != offer.binding.version:
            raise ProtocolError("the quote names a node of somebody else, or an earlier configuration")

    def buy(self, url: str, offer: MeteredOffer, prompt: str, temperature_milli: int = 0, seed: int = 0, *, key: str | None = None,
            listing: str | None = None, seats: str | None = None, budget: int | None = None, preview: bool = False,
            before_payment: Callable[[], None] | None = None) -> Stream:
        """Locks the most this answer can cost. Repeating it with the same offer and question never pays twice.

        seats: for a seller with several machines, the contract under which they promise seats (see fleet.py).
        budget: stop the answer before it costs more than this (see budget.py).
        preview: confirm nothing before `go_on`, so that the answer ends after one step unless the buyer wants more."""
        quote, order_id = offer.quote, digest(offer.quote, self.escrow)
        if not 0 < units(prompt) <= quote.maxInput:
            raise BuyerError("the question is empty or longer than quoted")
        if not whole(prompt):
            raise BuyerError("the question contains half of a character")
        try:
            self.orders.mkdir(parents=True, exist_ok=True)
        except FileExistsError:  # something else stands in its place
            self.decline(url, offer)
            raise Blocked("records_unread") from None
        with file_lock(self.orders / ".lock", wait=60):
            stream = self.record(order_id)
            recorded = stream is not None
            if stream is None:
                try:
                    require_all_known(self.chain, self.orders.parent, self.address)
                except Blocked:
                    self.decline(url, offer)
                    raise
                salt = new_salt()
                request = StreamRequest(orderId=order_id, promptDigest=salted_digest(salt, prompt),
                                        temperatureMilli=temperature_milli, seed=seed)
                sent = SignedStream(request=request, prompt=prompt, prompt_salt=salt,
                                    signature=sign(request, self.escrow, self.chain.account))
                stream = self.stream_type(check_url(url), offer, sent, key, listing)
                try:
                    if budget is not None or preview:
                        self._limit(stream, budget, preview)
                    payment.require_certain(self.chain, self.home, Blocked, self.folder, wait=60)
                except (BuyerError, ChainError, *UNREACHABLE):
                    self._forget(stream)  # the seller need not keep the slot
                    raise
                self._save(stream)  # before any money moves
            elif (stream.sent.prompt, stream.offer) != (prompt, offer):
                raise BuyerError(f"order {order_id} already has a different request; it was left unchanged")
            if self.chain.order(order_id).state != "None":
                stream.payment_sent = True
                stream.fund_tx = stream.fund_tx or self.chain.find_fund_tx(order_id)
                self._save(stream)
                return stream
            self.chain.require_quiet(order_id)  # an earlier attempt may have sent the payment already
            if stream.payment_sent and self._sending():  # in the next block it may come too late, but it is still under way
                raise Unsure("a transaction that was sent is under way")
            paying, first = False, not stream.payment_sent
            try:
                with payment.turn(self.chain, quote.expiresAt - self.chain.now()):
                    left = self._prepare(stream, recorded, seats, before_payment)
                    paying = stream.payment_sent = True
                    self._save(stream)
                    stream.fund_tx = payment.pay(self.home, self.chain, offer, order_id, offer.cap, left)
            except BaseException as error:
                if not paying:
                    if first and not self._allowing(order_id, recorded):
                        self._forget(stream)
                elif isinstance(error, Refused):  # by the wallet, the node or the contract, so nothing was paid by this attempt
                    if first:
                        self._refused(stream)
                    elif isinstance(error, NotSigned) and not self._sending():
                        self._forget(stream)
                raise
            self._save(stream)
        return stream

    def _prepare(self, stream: Stream, recorded: bool, seats: str | None, before_payment: Callable[[], None] | None) -> int:
        """Everything up to the payment, and how much the contract may take then."""
        offer = stream.offer
        if self.chain.now() > offer.quote.expiresAt:  # there may have been others before this one
            raise ChainError("InvalidQuote: the quote has expired; nothing was authorised or paid")
        if self.chain.balance(self.address) < offer.cap:
            raise BuyerError(f"insufficient balance: need {offer.cap}")
        self.chain.require_gas(sum(limits.GAS.values()))  # also for the decision at the end
        self.require_loss_limit(offer.quote)  # before the allowance
        left = payment.allow(self.home, self.chain, stream.order_id, offer.cap, recorded)
        if seats:
            self._check_seat(stream, seats)
        self._check_binding(offer)
        if before_payment:
            before_payment()
        self.require_loss_limit(offer.quote)  # and last, because the limit may be lowered at any time
        return left

    def _refused(self, stream: Stream) -> None:
        """This was the only attempt, and it certainly paid nothing. What another program with this wallet has under way changes nothing
        about that, and neither does a chain that is silent now."""
        with suppress(ChainError, *UNREACHABLE):
            if self.chain.order(stream.order_id).state != "None":
                return
        stream.payment_sent = False
        self._save(stream)
        self._forget(stream)

    def _allowing(self, order_id: str, recorded: bool) -> bool:
        try:
            return payment.allowing(self.home, self.chain, order_id, recorded)
        except (ChainError, *UNREACHABLE):
            return True

    def _sending(self) -> bool:
        try:
            return self.chain.sending()
        except (ChainError, *UNREACHABLE):
            return True

    def _forget(self, stream: Stream) -> None:
        """Certainly nothing was paid: the slot goes back and no record is left."""
        with suppress(BuyerError, ConnectionError, ChainError, *UNREACHABLE):
            self.stop(stream)
        remove_private(self.orders / f"{stream.order_id}.json")

    def _check_seat(self, stream: Stream, seats: str) -> None:
        fetch = ResultFetch(orderId=stream.order_id, issuedAt=self.chain.now())
        raw = self._base._call("POST", stream.url + f"/v0/{self.name}/seat", SignedFetch(
            fetch=fetch, signature=sign(fetch, self.escrow, self.chain.account)).model_dump())
        try:
            proof = SeatProof.model_validate(raw)
        except ValidationError as error:
            raise ProtocolError("malformed promise of a seat") from error
        quote = stream.offer.quote
        check_proof(proof, seats, stream.order_id, quote.seller, quote.expiresAt + quote.deliveryWindow)

    # -- reading ------------------------------------------------------------------------------------
    def run(self, stream: Stream, on_text: Callable[[str], None] | None = None, wait: float = 600) -> Stream:
        """Start the order unless it was, and read to the signed end, over as many connections as it takes."""
        if stream.problems is not None:
            return stream
        stop, last = time.monotonic() + wait, None
        if not stream.started:
            stream.began = time.monotonic()
        try:
            while True:
                try:
                    if not stream.started:
                        self._start(stream)
                    end = self._listen(stream, on_text, stop)
                    if end is not None:
                        self._finish(stream, end)
                        return stream
                    stream.reconnects += 1
                except ProviderRefused as error:
                    if error.code not in RETRY:
                        raise
                    last = error
                except ConnectionError as error:
                    last = error
                    stream.reconnects += stream.started
                if time.monotonic() + 0.5 > stop:
                    raise last or ConnectionError("the seller did not finish in time")
                time.sleep(0.5 if stream.started else 1)
        except ProtocolError as error:
            stream.problems = [str(error)]
            return stream
        finally:
            self._save(stream)

    def _start(self, stream: Stream) -> None:
        order = self.chain.order(stream.order_id)
        if order.state not in ("Funded", "Delivered"):
            raise ProviderRefused("not_funded", f"the order is {order.state} on the chain; the question was not sent")
        self._base._call("POST", stream.url + f"/v0/{self.name}/start", stream.sent.model_dump())
        stream.started = True
        self._save(stream)

    def _listen(self, stream: Stream, on_text, stop: float) -> StreamEnd | None:
        """One connection. None if it broke off, which costs nothing: the next one goes on at the same place."""
        most = stream.offer.quote.maxOutput
        request = StreamRead(orderId=stream.order_id, offset=units(stream.text), issuedAt=int(time.time()))
        body = SignedRead(request=request, signature=sign(request, self.escrow, self.chain.account)).model_dump()
        rest = b""
        try:
            with self._base.http.stream("POST", stream.url + f"/v0/{self.name}/read", json=body, timeout=SILENCE) as response:
                if response.status_code != 200:
                    said = json.loads(response.read())
                    raise ProviderRefused(str(said.get("error")), str(said.get("message", "")))
                for chunk in response.iter_bytes():
                    rest += chunk
                    if len(rest) > most * 12 + 10_000:
                        raise ProtocolError("the seller sends more than was agreed")
                    *lines, rest = rest.split(b"\n")
                    for line in lines:
                        said = json.loads(line)
                        if "text" in said:
                            piece = said["text"]
                            if type(piece) is not str or said.get("at") != units(stream.text):
                                raise ProtocolError("the answer has a gap or an overlap")
                            if units(stream.text) + units(piece) > most:
                                raise ProtocolError("the seller sends more than was agreed")
                            now = time.monotonic()
                            if stream.first_ms is None and stream.began is not None:
                                stream.first_ms = round((now - stream.began) * 1000)
                            if stream.last_at is not None:
                                stream.seconds += now - stream.last_at
                            stream.last_at = now
                            stream.text += piece
                            if on_text:
                                on_text(piece)
                            self._received(stream)
                        elif "confirm" in said:
                            self._received(stream, asked=True)
                        elif "end" in said:
                            return StreamEnd.model_validate(said["end"])
                        elif said.get("failed"):
                            raise ProviderRefused("inference_failed", "no complete answer was produced; the order is being refunded")
                    if time.monotonic() > stop:
                        return None
        except httpx.HTTPError:
            return None
        except (ValueError, AttributeError, KeyError) as error:
            if isinstance(error, ProtocolError):
                raise
            raise ProtocolError("the seller sent something that is not a stream") from error
        return None

    def _received(self, stream: Stream, asked: bool = False) -> None:
        """More has arrived, or the seller asks how much has."""

    def _limit(self, stream: Stream, budget: int | None, preview: bool) -> None:
        raise BuyerError("a budget below the maximum needs a seller with confirmed steps" if budget is not None else
                         "a preview needs a seller with confirmed steps")

    def _finish(self, stream: Stream, end: StreamEnd) -> None:
        """Problems make the answer unusable. A count that differs does not: it is what `dispute` is for."""
        receipt, offer, problems = end.receipt, stream.offer, []
        try:
            require_signer(receipt, self.escrow, end.signature, offer.quote.seller)
        except ProtocolError:
            problems.append("the receipt is not signed by the seller")
        order = self.chain.order(stream.order_id)
        for name, same in (
            ("order id", receipt.orderId == stream.order_id),
            ("request", receipt.requestDigest == digest(stream.sent.request, self.escrow)),
            ("model terms", receipt.termsHash == offer.quote.termsHash),
            ("answer", receipt.outputDigest == salted_digest(end.output_salt, stream.text)),
            ("digest on the chain", order.output_digest == receipt.outputDigest),
            ("count on the chain", (order.input_units, order.output_units) == (receipt.inputUnits, receipt.outputUnits)),
        ):
            if not same:
                problems.append(f"{name} does not match")
        stream.end, stream.problems = end, problems

    # -- what the buyer decides ---------------------------------------------------------------------
    def decline(self, url: str, offer: MeteredOffer) -> None:
        """A quote that will not be paid: the seller need not keep the slot."""
        with suppress(BuyerError, ConnectionError):
            self._stop(check_url(url), digest(offer.quote, self.escrow))

    def stop(self, stream: Stream) -> dict:
        return self._stop(stream.url, stream.order_id)

    def _stop(self, url: str, order_id: str) -> dict:
        request = StreamStop(orderId=order_id, issuedAt=int(time.time()))
        return self._base._call("POST", url + f"/v0/{self.name}/stop", SignedStop(
            request=request, signature=sign(request, self.escrow, self.chain.account)).model_dump(), timeout=30)

    def dispute(self, stream: Stream, counted: tuple[int, int] | None = None) -> str:
        """Pay for this count only and split the rest. Without a count, for what arrived here."""
        return self.chain.dispute(stream.order_id, *(counted or stream.counted))

    # -- for people ---------------------------------------------------------------------------------
    def view(self, stream: Stream, seen: tuple | None = None) -> dict:
        """How it stands, without the question and the answer. Amounts as text. seen: the order and the time of the chain, if just read."""
        quote, bps = stream.offer.quote, self.chain.fee_bps
        order, now = seen or (self.chain.order(stream.order_id), self.chain.block_time())
        delivered = order.state in ("Delivered", "Settled", "Rejected")
        counted, whole = stream.counted, stream.end is not None
        reported = (order.input_units, order.output_units) if delivered else None
        cost = charge(quote, *(reported or counted))
        actions = []
        if order.state == "Delivered":
            actions = ["confirm", "dispute", "reject"] if now <= order.review_by else ["confirm"]
        elif order.state == "Funded":
            actions = ["refund"] if now > order.deliver_by else ["fetch", "stop"]
        if order.state in ("Delivered", "Settled") and stream.problems is None:  # also what was paid while nobody was here
            actions.insert(0, "fetch")
        result = {
            "order": stream.order_id, "state": order.state, "seller": quote.seller, "model": stream.offer.terms.model,
            "simulated": stream.offer.terms.backend == "simulated", "input_price": str(quote.inputPrice), "output_price": str(quote.outputPrice),
            "counted": {"input": counted[0], "output": counted[1], "cost": str(charge(quote, *counted))},
            "reported": reported and {"input": reported[0], "output": reported[1], "cost": str(charge(quote, *reported))},
            # Unknown until the whole answer arrived: what is missing here may only be on its way.
            "count_differs": None if not whole else bool(reported and any(a > b for a, b in zip(reported, counted, strict=True))),
            "max_output": quote.maxOutput, "cost": str(cost), "cap": str(stream.offer.cap), "exposure": losslimit.at_stake(quote),
            "fee": str(fee_on(cost, bps)), "fee_percent": "1" if bps else "0", "back": str(stream.offer.cap - cost),
            "first_ms": stream.first_ms, "chars_per_s": stream.speed, "reconnects": stream.reconnects,
            "gas": self._gas(stream, order.state),
            "finish": stream.end and FINISH[stream.end.receipt.finish], "answer": None if stream.problems is None else
            "bad" if stream.problems else "ready" if stream.text.strip() else "empty", "actions": actions,
            "review_in": max(0, order.review_by - now) if order.state == "Delivered" else None,
            "deliver_in": max(0, order.deliver_by - now) if order.state == "Funded" else None,
        }
        if order.state == "Delivered":
            result["if"] = {}
            for name, count in (("dispute", counted), ("reject", self._due(order))):
                if name == "dispute" and not result["count_differs"]:
                    continue
                low = tuple(min(a, b) for a, b in zip(count, reported, strict=True))
                back, gross = split_use(quote, reported, low)
                result["if"][name] = {"back": str(back), "seller_net": str(gross - fee_on(gross, bps)), "fee": str(fee_on(gross, bps))}
            if not result["count_differs"]:
                actions = result["actions"] = [a for a in actions if a != "dispute"]
        elif order.state in ("Refunded", "None"):
            result |= {"cost": "0", "fee": "0", "back": str(stream.offer.cap)}
        elif order.state == "Rejected":  # how the disputed part was split is in the event
            [log] = self.chain.escrow.events.Closed.get_logs(argument_filters={"orderId": stream.order_id}, from_block=0)
            gross = stream.offer.cap - log["args"]["toBuyer"]
            result |= {"cost": str(gross), "fee": str(gross - log["args"]["toSeller"]), "back": str(log["args"]["toBuyer"])}
        return result | self._rule(stream, order, delivered, actions)

    def _gas(self, stream: Stream, state: str) -> str | None:
        """Test ETH that the buyer's own transactions for this order have used, in wei. Not part of the price."""
        known = self._used_gas.get(stream.order_id)
        if known is None or known[0] != state:
            try:
                known = state, str(self.chain.gas_for(stream.order_id, stream.fund_tx))
            except (ChainError, *UNREACHABLE):
                return None
            self._used_gas[stream.order_id] = known
        return known[1]

    def _due(self, order) -> tuple[int, int]:
        """What is owed even if the buyer rejects the answer."""
        return 0, 0

    def reject(self, stream: Stream) -> str:
        return self.chain.dispute(stream.order_id, 0, 0)

    def _rule(self, stream: Stream, order, delivered: bool, actions: list[str]) -> dict:
        return {"rule": self.name}


class StagedBuyer(MeteredBuyer):
    """Confirms what has arrived while it reads, and nothing else: see PeerComputeStaged.sol.

    A confirmation is cumulative and names the text, so a lost one is simply made again, and none can count twice.
    What was confirmed is owed. It is not a word about the quality, and not the acceptance of the answer."""

    name, folder, stream_type = "staged", "staged", StagedStream

    def __init__(self, *args, **more):
        super().__init__(*args, **more)
        self._signing = threading.Lock()

    def _own_rules(self, offer: StagedOffer) -> tuple[tuple[str, bool], ...]:
        quote = offer.quote
        return (
            ("quote names no size of a step", quote.step < 1),
            ("quote gives no time, or too much, for a confirmation", not 0 < quote.patience < quote.deliveryWindow),
            ("quote counts for another node", quote.node != (offer.binding.node if offer.binding else NOWHERE)),
        )

    def _received(self, stream: StagedStream, asked: bool = False) -> None:
        """At half a step already, so that nobody has to wait as long as all goes well."""
        quote, asked_for = stream.offer.quote, units(stream.sent.prompt)
        if stream.preview:
            if asked:
                stream.asked_at = stream.asked_at or time.monotonic()
                if not stream.halted and self._complete(stream):  # there is nothing to go on with, so nobody need wait
                    with suppress(ConnectionError, ProviderRefused):
                        self.stop(stream)
                    stream.halted = True
            return
        with self._signing:  # the budget may be lowered at this very moment
            if stream.stored and units(stream.text) > stream.signed + quote.step:
                stream.forgot = True  # nobody gets further than one step beyond a confirmation: so there was a later one
            stream.stored = False
            most = limits.may_confirm(quote, asked_for, stream.budget)
            have = min(units(stream.text), max(most, stream.signed))
            if have == stream.confirmed or not asked and 2 * (have - stream.confirmed) < quote.step:
                have = None
            elif have > stream.signed:
                stream.signed = have
                self._save(stream)  # before the seller can have it
        if have is not None:
            self._confirm(stream, asked_for, have)
        elif asked and units(stream.text) > stream.confirmed:
            # One more step could cost too much, so nothing more is confirmed. The seller stops once it has written all that
            # the budget allows, or has already come to the end.
            with suppress(ConnectionError, ProviderRefused):  # it asks again
                if not stream.halted and units(stream.text) >= stream.confirmed + quote.step:
                    self.stop(stream)
                    stream.halted = True
            if stream.confirmed:
                self._confirm(stream, asked_for, stream.confirmed)  # once more: no other will come, so nobody need wait for one

    def _confirm(self, stream: StagedStream, asked_for: int, have: int) -> None:
        said = Progress(orderId=stream.order_id, inputUnits=asked_for, outputUnits=have,
                        textDigest=salted_digest(stream.sent.prompt_salt, stream.text[:have]))
        with suppress(ConnectionError, ProviderRefused):  # the seller asks again
            answer = self._base._call("POST", stream.url + "/v0/staged/confirm", SignedProgress(
                progress=said, signature=sign(said, self.escrow, self.chain.account)).model_dump(), timeout=10)
            if answer.get("confirmed") == have:
                stream.confirmed = have
        self._save(stream)

    @staticmethod
    def _complete(stream: StagedStream) -> bool:
        """The seller asks for a confirmation, but not because the step is used up."""
        return not units(stream.text) == stream.confirmed + stream.offer.quote.step < stream.offer.quote.maxOutput

    def go_on(self, stream: StagedStream) -> bool:
        """The buyer has seen the first step and wants the rest. It says that this much arrived, and no more than that.
        Whether the seller has heard it: if it stopped waiting before, the answer ends where it is."""
        if stream.preview is None:
            raise BuyerError("this order has no preview")
        with self._signing:
            stream.preview = False
            self._save(stream)
        self._received(stream, asked=True)
        return stream.confirmed > 0

    def _limit(self, stream: StagedStream, budget: int | None, preview: bool) -> None:
        stream.preview = preview or None
        if budget is None:
            return
        if limits.may_confirm(stream.offer.quote, units(stream.sent.prompt), budget) < 0:
            raise BuyerError("the budget is below the price of the question and one step")
        stream.budget = budget

    def lower(self, stream: StagedStream, budget: int) -> None:
        """Another budget while the answer arrives. What was signed cannot be taken back, so it may be too late for some."""
        with self._signing:
            if budget < (least := limits.worst(stream.offer.quote, units(stream.sent.prompt), stream.may_be_signed)):
                raise TooLow(least)
            stream.budget = min(budget, stream.offer.cap)
            self._save(stream)

    def _due(self, order) -> tuple[int, int]:
        return order.confirmed_input, order.confirmed_output

    def reject(self, stream: Stream) -> str:
        return self.chain.close("reject", stream.order_id)

    def dispute(self, stream: Stream, counted: tuple[int, int] | None = None) -> str:
        counted, due = counted or stream.counted, self._due(self.chain.order(stream.order_id))
        return self.chain.dispute(stream.order_id, *(max(a, b) for a, b in zip(counted, due, strict=True)))

    def _rule(self, stream: StagedStream, order, delivered: bool, actions: list[str]) -> dict:
        quote = stream.offer.quote
        due = self._due(order) if delivered else (stream.counted[0], stream.confirmed) if stream.confirmed else (0, 0)
        # While it is open, what it costs at most if it ends now. The seller's count is final once it is delivered.
        now = {}
        if order.state == "Funded":
            most = limits.worst(quote, stream.counted[0], stream.may_be_signed)
            now = {"most": str(most), "back_at_least": str(stream.offer.cap - most), "next": str(most - charge(quote, *due))}
        if stream.preview is not None and order.state in ("None", "Funded"):
            # After a restart nobody here knows when the seller began to wait.
            waits = stream.asked_at and stream.began and max(0, int(quote.patience - (time.monotonic() - stream.asked_at)))
            now["preview"] = {
                "state": "continued" if not stream.preview else "complete" if stream.halted else "waiting" if stream.asked_at else "arriving",
                "characters": min(quote.step, quote.maxOutput), "costs_at_most": str(most if stream.forgot else limits.worst(quote, stream.counted[0], 0)),
                "patience": quote.patience, "seconds_left": waits if stream.preview and not stream.halted else None}
            if stream.preview and order.state == "Funded":
                actions.insert(0, "continue")
        return {"rule": self.name, "preview": now.pop("preview", None), "budget": stream.budget and str(stream.budget), "if_ended_now": now or None, "step": quote.step, "patience": quote.patience,
                "confirmed": {"input": due[0], "output": due[1], "cost": str(charge(quote, *due))},
                "at_risk": {when: {who: str(n) for who, n in said.items()} for when, said in exposure(quote).items()}}
