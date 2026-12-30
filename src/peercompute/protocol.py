"""Wire types, hashes and EIP-712 signatures shared by buyer and provider."""

import json
import secrets
from typing import Annotated, Any, Literal

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_serializer

PROTOCOL = "peercompute/0.1"
CHAIN_ID = 31337
FEE_BPS = 100  # of what the seller earns, for orders made through the market
STATES = ("None", "Funded", "Delivered", "Settled", "Refunded", "Rejected")
NOT_PROOF = (
    "Checks cover signatures, ids and digests only. They do not prove that the named model ran."
)


PRICED_UNITS = 1000
# What both sides count when an answer is paid by use. Tokens are not used: only the seller could count them.
UNIT = "0x" + keccak(text="PeerCompute unit 1: Unicode code points of the prompt and of the answer").hex()


class ProtocolError(ValueError):
    """A message is malformed, badly signed, or does not match what was agreed."""


Address = Annotated[
    str, Field(pattern=r"^0x[0-9a-fA-F]{40}$"), AfterValidator(to_checksum_address)
]
Bytes32 = Annotated[str, Field(pattern=r"^0x[0-9a-f]{64}$")]
Signature = Annotated[str, Field(pattern=r"^0x[0-9a-f]{130}$")]
UInt = Annotated[int, Field(ge=0, lt=2**64, strict=True)]


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Terms(Message):
    """What is being sold. The model fields are the provider's own claim."""

    model: str = Field(max_length=200)
    revision: str = Field(max_length=200)
    weights_sha256: str = Field(pattern=r"^([0-9a-f]{64}|none)$")
    quantization: str = Field(max_length=50)
    license: str = Field(max_length=100)
    backend: str = Field(pattern=r"^(simulated|openai)$")
    max_prompt_chars: UInt
    max_output_tokens: UInt

    def hash(self) -> str:
        return _hex(keccak(_canonical(self.model_dump())))


class Quote(Message):
    buyer: Address
    seller: Address
    token: Address
    amount: Annotated[int, Field(gt=0, lt=2**256, strict=True)]
    termsHash: Bytes32
    expiresAt: UInt
    deliveryWindow: UInt
    reviewWindow: UInt
    nonce: Bytes32


class Binding(Message):
    """The seller's node, and which of its declared configurations. Only orders of the node market have one."""

    node: Bytes32
    version: Annotated[int, Field(gt=0, lt=2**64, strict=True)]


class Offer(Message):
    protocol: str
    chain_id: int
    escrow: Address
    terms: Terms
    quote: Quote
    signature: Signature
    binding: Binding | None = None

    @model_serializer(mode="wrap")
    def _without_empty_binding(self, handler):
        """Earlier versions refuse fields they do not know, so other offers must look as they always did."""
        data = handler(self)
        if data["binding"] is None:
            del data["binding"]
        return data

    def terms_hash(self) -> str:
        """What the signed quote has to commit to."""
        if self.binding is None:
            return self.terms.hash()
        kind = keccak(text="BoundTerms(bytes32 terms,bytes32 node,uint64 version)")
        parts = (bytes.fromhex(self.terms.hash()[2:]), bytes.fromhex(self.binding.node[2:]))
        return _hex(keccak(kind + b"".join(parts) + self.binding.version.to_bytes(32, "big")))


class InferenceRequest(Message):
    orderId: Bytes32
    promptDigest: Bytes32
    maxTokens: UInt
    temperatureMilli: Annotated[int, Field(ge=0, le=2000, strict=True)]
    seed: UInt


class SignedInference(Message):
    request: InferenceRequest
    prompt: str
    prompt_salt: Bytes32
    signature: Signature


class ResultFetch(Message):
    orderId: Bytes32
    issuedAt: UInt


class SignedFetch(Message):
    fetch: ResultFetch
    signature: Signature


class SlotRequest(Message):
    """The buyer of a quote asks for a slot before paying, or gives it back. The order id covers the rest: buyer,
    price, terms and, for a node, its configuration."""

    orderId: Bytes32
    release: UInt = Field(le=1)
    issuedAt: UInt


class SignedSlotRequest(Message):
    request: SlotRequest
    signature: Signature


NOWHERE = "0x" + 32 * "00"  # node and pool of a seller without one


class Reservation(Message):
    """Signed by the seller: until then a slot is kept for this order. It is no payment and no promise after that."""

    orderId: Bytes32
    buyer: Address
    node: Bytes32
    version: UInt
    pool: Bytes32
    expiresAt: UInt


class SignedReservation(Message):
    reservation: Reservation
    signature: Signature


class NodeChallenge(Message):
    """Signed by a seller to have a node certified; its digest is also what the World ID proof is bound to."""

    verifier: Address
    seller: Address
    node: Bytes32
    action: Bytes32
    environment: UInt
    nonce: Bytes32
    expiresAt: UInt


class MeterStatement(Message):
    """What an independent meter found in one clock hour, or in the part of it in which `config` applied. The
    contents, an exact list of outputs, are covered by their digest."""

    meter: Address
    pool: Bytes32
    config: Bytes32
    workload: Bytes32
    hour: UInt
    ceilingMilli: UInt  # benchmark: thousandths of a token per second and card, all requests together
    outputs: Bytes32
    environment: UInt
    issuedAt: UInt


class MeterCorrection(Message):
    """A meter takes back one of its own statements, named by its digest. The statement itself is kept."""

    meter: Address
    statement: Bytes32
    reason: UInt
    environment: UInt
    issuedAt: UInt


class Objection(Message):
    """A seller disagrees with a measurement (`about` is the digest of a statement) or a rejection (an order id).

    It decides nothing. `text` is a salted digest: the wording stays with the seller."""

    seller: Address
    kind: UInt = Field(le=1)
    about: Bytes32
    reason: UInt
    text: Bytes32
    issuedAt: UInt


class Independence(Message):
    """A reviewer says whether a customer is independent of a seller, see counterparties.py. A later one replaces it."""

    reviewer: Address
    seller: Address
    pair: Bytes32  # of the two addresses
    independent: UInt = Field(le=1)
    issuedAt: UInt


class PriceTag(Message):
    """Signed by the seller together with a quote whose price follows a rule: what the price was computed from.

    The buyer computes it again from its own chain. `amount` is what the quote says; it differs from `listAmount`
    only after a negotiation, and is then lower."""

    orderId: Bytes32
    rule: Bytes32
    period: UInt
    block: UInt
    blockHash: Bytes32
    base: Annotated[int, Field(gt=0, lt=2**256, strict=True)]
    demand: Annotated[int, Field(ge=-10_000, le=10_000, strict=True)]
    listAmount: Annotated[int, Field(gt=0, lt=2**256, strict=True)]
    amount: Annotated[int, Field(gt=0, lt=2**256, strict=True)]


class PricedOffer(Message):
    """Version 2 of a quote: the offer as it always was, and the ground for its price."""

    version: Literal[2] = 2
    offer: Offer
    tag: PriceTag
    signature: Signature


class PriceBid(Message):
    """Signed by a buyer who asks for a lower price. No order, and no promise to pay."""

    buyer: Address
    seller: Address
    rule: Bytes32
    terms: Bytes32
    session: Bytes32
    round: UInt
    previous: Bytes32  # digest of the answer before, or zero
    period: UInt
    amount: Annotated[int, Field(gt=0, lt=2**256, strict=True)]
    issuedAt: UInt


class SignedBid(Message):
    bid: PriceBid
    signature: Signature


class PriceAnswer(Message):
    """Signed by the seller. With `accepted`, a quote at this amount comes with it; that quote is the lock."""

    bid: Bytes32
    accepted: UInt = Field(le=1)
    amount: Annotated[int, Field(gt=0, lt=2**256, strict=True)]
    orderId: Bytes32  # zero unless accepted


class SignedAnswer(Message):
    answer: PriceAnswer
    signature: Signature
    offer: PricedOffer | None = None


class Receipt(Message):
    orderId: Bytes32
    requestDigest: Bytes32
    termsHash: Bytes32
    outputDigest: Bytes32
    promptTokens: UInt
    completionTokens: UInt
    completedAt: UInt


class Delivery(Message):
    output: str
    output_salt: Bytes32
    receipt: Receipt
    signature: Signature
    deliver_tx: Bytes32 | None = None


# -- one pool of seats behind several machines, see fleet.py ------------------------------------------
class SeatClaim(Message):
    """Signed by a machine of a fleet that wants one seat for one order, until then."""

    fleet: Bytes32  # digest of the membership, so that votes under different memberships never add up
    seat: UInt
    orderId: Bytes32
    gateway: Address
    until: UInt
    nonce: Bytes32


class SeatVote(Message):
    """Signed by a machine that promises to let nobody else have this seat until the claim ends."""

    claim: Bytes32
    voter: Address


class Beacon(Message):
    """Signed by the seller: how full a pool is right now, for passing on from peer to peer. Valid for a short time."""

    seller: Address
    gateway: Address
    listing: Bytes32  # digest of the listing it is about
    fleet: Bytes32
    sequence: UInt  # counts up for each gateway and listing
    withdrawn: UInt = Field(le=1)
    seats: UInt
    free: UInt
    confirmed: UInt = Field(le=1)  # whether most machines of the fleet could be asked
    freeWithin: UInt  # seconds until a seat is free at the latest; UNKNOWN if nobody can say
    issuedAt: UInt
    expiresAt: UInt


# -- streaming and pay by use, see streaming.py --------------------------------------------------------
class MeteredQuote(Message):
    """Like `Quote`, but with prices for 1000 units and limits instead of one amount."""

    buyer: Address
    seller: Address
    token: Address
    unit: Bytes32
    inputPrice: UInt
    outputPrice: UInt
    maxInput: UInt
    maxOutput: UInt
    termsHash: Bytes32
    expiresAt: UInt
    deliveryWindow: UInt
    reviewWindow: UInt
    nonce: Bytes32


class MeteredOffer(Message):
    """The signed terms of an answer that is paid by use."""

    protocol: Literal["peercompute-metered/1"] = "peercompute-metered/1"
    chain_id: int
    escrow: Address
    quote: MeteredQuote
    terms: Terms
    binding: Binding | None = None
    signature: Signature

    def terms_hash(self) -> str:
        return Offer.model_construct(terms=self.terms, binding=self.binding).terms_hash()

    @property
    def cap(self) -> int:
        return charge(self.quote, self.quote.maxInput, self.quote.maxOutput)


class StagedQuote(Message):
    """Like `MeteredQuote`, with the rule for confirming in steps: see PeerComputeStaged.sol."""

    buyer: Address
    seller: Address
    token: Address
    unit: Bytes32
    inputPrice: UInt
    outputPrice: UInt
    maxInput: UInt
    maxOutput: UInt
    step: UInt  # most characters of the answer beyond the buyer's last confirmation
    patience: UInt  # seconds the seller waits for a confirmation before the answer ends there
    node: Bytes32  # that the order counts for; zero without one
    termsHash: Bytes32
    expiresAt: UInt
    deliveryWindow: UInt
    reviewWindow: UInt
    nonce: Bytes32


class StagedOffer(MeteredOffer):
    protocol: Literal["peercompute-staged/1"] = "peercompute-staged/1"
    quote: StagedQuote


class Progress(Message):
    """The buyer confirms that so much has arrived. The next one replaces it. It says nothing about the quality."""

    orderId: Bytes32
    inputUnits: UInt
    outputUnits: UInt
    textDigest: Bytes32  # of the answer up to here, with the salt of the question, which both sides have


class SignedProgress(Message):
    progress: Progress
    signature: Signature


class QuoteRequest(Message):
    """Signed by a buyer who wants a quote together with a slot. It names sizes only, not the question."""

    buyer: Address
    maxInput: UInt
    maxOutput: UInt
    issuedAt: UInt
    nonce: Bytes32


class SignedQuoteRequest(Message):
    request: QuoteRequest
    signature: Signature


class StreamRequest(Message):
    orderId: Bytes32
    promptDigest: Bytes32
    temperatureMilli: Annotated[int, Field(ge=0, le=2000, strict=True)]
    seed: UInt


class SignedStream(Message):
    request: StreamRequest
    prompt: str
    prompt_salt: Bytes32
    signature: Signature


class StreamRead(Message):
    """The buyer reads an answer from this character on, as often as necessary. Reading runs nothing."""

    orderId: Bytes32
    offset: UInt
    issuedAt: UInt


class SignedRead(Message):
    request: StreamRead
    signature: Signature


class StreamStop(Message):
    orderId: Bytes32
    issuedAt: UInt


class SignedStop(Message):
    request: StreamStop
    signature: Signature


class UsageReceipt(Message):
    orderId: Bytes32
    requestDigest: Bytes32
    termsHash: Bytes32
    outputDigest: Bytes32
    inputUnits: UInt
    outputUnits: UInt
    finish: UInt = Field(le=3)  # an index of FINISH
    completedAt: UInt


# "unconfirmed": the buyer did not confirm in time what had arrived, so nothing more was written.
FINISH = ("complete", "limit", "stopped", "unconfirmed")


class StreamEnd(Message):
    """After the last character: what the seller signs for, once it is on the chain."""

    receipt: UsageReceipt
    output_salt: Bytes32
    signature: Signature
    deliver_tx: Bytes32 | None = None


def units(text: str) -> int:
    """Unicode code points. In JavaScript: `[...text].length`."""
    return len(text)


def charge(quote: MeteredQuote, input_units: int, output_units: int) -> int:
    """As the contract computes it: rounded down once, for both parts together."""
    return (quote.inputPrice * input_units + quote.outputPrice * output_units) // PRICED_UNITS


def split_use(quote: MeteredQuote | StagedQuote, reported: tuple[int, int], counted: tuple[int, int]) -> tuple[int, int]:
    """(back to the buyer, for the seller before the fee) if the buyer counted less than the seller reported."""
    whole, common = charge(quote, *reported), charge(quote, *counted)
    gross = common + (whole - common) // 2
    return charge(quote, quote.maxInput, quote.maxOutput) - gross, gross


def exposure(quote: StagedQuote) -> dict[str, dict[str, int]]:
    """The most that each side can lose by what the other one says or leaves out, once the answer was delivered.

    buyer: pays more than for what arrived, although it objects in time. buyer_silent: the same without an objection.
    seller: gets less than for what it wrote. Before the first confirmation the question is at stake, too."""
    found, step = {}, min(quote.step, quote.maxOutput)  # no answer is longer than agreed, however long a step may be
    # Rounding down once for both parts can make the last step one unit dearer than it is by itself: so it is rounded up.
    for name, worth in (("before_first_confirmation", charge(quote, quote.maxInput, step)),
                        ("after_a_confirmation", -(-quote.outputPrice * step // PRICED_UNITS))):
        worth = min(worth, charge(quote, quote.maxInput, quote.maxOutput))
        found[name] = {"buyer": worth // 2, "buyer_silent": worth, "seller": worth - worth // 2}
    return found


_TYPES: dict[type[Message], list[tuple[str, str]]] = {
    Quote: [
        ("buyer", "address"),
        ("seller", "address"),
        ("token", "address"),
        ("amount", "uint256"),
        ("termsHash", "bytes32"),
        ("expiresAt", "uint64"),
        ("deliveryWindow", "uint64"),
        ("reviewWindow", "uint64"),
        ("nonce", "bytes32"),
    ],
    InferenceRequest: [
        ("orderId", "bytes32"),
        ("promptDigest", "bytes32"),
        ("maxTokens", "uint64"),
        ("temperatureMilli", "uint64"),
        ("seed", "uint64"),
    ],
    NodeChallenge: [
        ("verifier", "address"),
        ("seller", "address"),
        ("node", "bytes32"),
        ("action", "bytes32"),
        ("environment", "uint64"),
        ("nonce", "bytes32"),
        ("expiresAt", "uint64"),
    ],
    MeterStatement: [
        ("meter", "address"),
        ("pool", "bytes32"),
        ("config", "bytes32"),
        ("workload", "bytes32"),
        ("hour", "uint64"),
        ("ceilingMilli", "uint64"),
        ("outputs", "bytes32"),
        ("environment", "uint64"),
        ("issuedAt", "uint64"),
    ],
    MeterCorrection: [("meter", "address"), ("statement", "bytes32"), ("reason", "uint64"), ("environment", "uint64"),
                      ("issuedAt", "uint64")],
    Objection: [("seller", "address"), ("kind", "uint64"), ("about", "bytes32"), ("reason", "uint64"), ("text", "bytes32"),
                ("issuedAt", "uint64")],
    Independence: [("reviewer", "address"), ("seller", "address"), ("pair", "bytes32"), ("independent", "uint64"),
                   ("issuedAt", "uint64")],
    PriceTag: [
        ("orderId", "bytes32"),
        ("rule", "bytes32"),
        ("period", "uint64"),
        ("block", "uint64"),
        ("blockHash", "bytes32"),
        ("base", "uint256"),
        ("demand", "int64"),
        ("listAmount", "uint256"),
        ("amount", "uint256"),
    ],
    PriceBid: [
        ("buyer", "address"),
        ("seller", "address"),
        ("rule", "bytes32"),
        ("terms", "bytes32"),
        ("session", "bytes32"),
        ("round", "uint64"),
        ("previous", "bytes32"),
        ("period", "uint64"),
        ("amount", "uint256"),
        ("issuedAt", "uint64"),
    ],
    PriceAnswer: [("bid", "bytes32"), ("accepted", "uint64"), ("amount", "uint256"), ("orderId", "bytes32")],
    ResultFetch: [("orderId", "bytes32"), ("issuedAt", "uint64")],
    SeatClaim: [("fleet", "bytes32"), ("seat", "uint64"), ("orderId", "bytes32"), ("gateway", "address"), ("until", "uint64"),
                ("nonce", "bytes32")],
    SeatVote: [("claim", "bytes32"), ("voter", "address")],
    Beacon: [
        ("seller", "address"),
        ("gateway", "address"),
        ("listing", "bytes32"),
        ("fleet", "bytes32"),
        ("sequence", "uint64"),
        ("withdrawn", "uint64"),
        ("seats", "uint64"),
        ("free", "uint64"),
        ("confirmed", "uint64"),
        ("freeWithin", "uint64"),
        ("issuedAt", "uint64"),
        ("expiresAt", "uint64"),
    ],
    MeteredQuote: [
        ("buyer", "address"),
        ("seller", "address"),
        ("token", "address"),
        ("unit", "bytes32"),
        ("inputPrice", "uint64"),
        ("outputPrice", "uint64"),
        ("maxInput", "uint64"),
        ("maxOutput", "uint64"),
        ("termsHash", "bytes32"),
        ("expiresAt", "uint64"),
        ("deliveryWindow", "uint64"),
        ("reviewWindow", "uint64"),
        ("nonce", "bytes32"),
    ],
    StagedQuote: [
        ("buyer", "address"),
        ("seller", "address"),
        ("token", "address"),
        ("unit", "bytes32"),
        ("inputPrice", "uint64"),
        ("outputPrice", "uint64"),
        ("maxInput", "uint64"),
        ("maxOutput", "uint64"),
        ("step", "uint64"),
        ("patience", "uint64"),
        ("node", "bytes32"),
        ("termsHash", "bytes32"),
        ("expiresAt", "uint64"),
        ("deliveryWindow", "uint64"),
        ("reviewWindow", "uint64"),
        ("nonce", "bytes32"),
    ],
    Progress: [("orderId", "bytes32"), ("inputUnits", "uint64"), ("outputUnits", "uint64"), ("textDigest", "bytes32")],
    QuoteRequest: [("buyer", "address"), ("maxInput", "uint64"), ("maxOutput", "uint64"), ("issuedAt", "uint64"),
                   ("nonce", "bytes32")],
    StreamRequest: [("orderId", "bytes32"), ("promptDigest", "bytes32"), ("temperatureMilli", "uint64"), ("seed", "uint64")],
    StreamRead: [("orderId", "bytes32"), ("offset", "uint64"), ("issuedAt", "uint64")],
    StreamStop: [("orderId", "bytes32"), ("issuedAt", "uint64")],
    UsageReceipt: [
        ("orderId", "bytes32"),
        ("requestDigest", "bytes32"),
        ("termsHash", "bytes32"),
        ("outputDigest", "bytes32"),
        ("inputUnits", "uint64"),
        ("outputUnits", "uint64"),
        ("finish", "uint64"),
        ("completedAt", "uint64"),
    ],
    SlotRequest: [("orderId", "bytes32"), ("release", "uint64"), ("issuedAt", "uint64")],
    Reservation: [
        ("orderId", "bytes32"),
        ("buyer", "address"),
        ("node", "bytes32"),
        ("version", "uint64"),
        ("pool", "bytes32"),
        ("expiresAt", "uint64"),
    ],
    Receipt: [
        ("orderId", "bytes32"),
        ("requestDigest", "bytes32"),
        ("termsHash", "bytes32"),
        ("outputDigest", "bytes32"),
        ("promptTokens", "uint64"),
        ("completionTokens", "uint64"),
        ("completedAt", "uint64"),
    ],
}


def fee_on(gross: int, bps: int) -> int:
    """The maintenance fee as the contract computes it: a part of the seller's proceeds, rounded down."""
    return gross * bps // 10_000


def _hex(raw: bytes) -> str:
    return "0x" + raw.hex()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def new_salt() -> str:
    return _hex(secrets.token_bytes(32))


def salted_digest(salt: str, text: str) -> str:
    """Salted so that a short prompt or answer cannot be guessed from its public digest."""
    return _hex(keccak(bytes.fromhex(salt[2:]) + text.encode("utf-8", "surrogatepass")))


def _signable(message: Message, escrow: str):
    fields = _TYPES[type(message)]
    data = message.model_dump()
    return encode_typed_data(
        domain_data={
            "name": "PeerCompute",
            "version": "0.1",
            "chainId": CHAIN_ID,
            "verifyingContract": escrow,
        },
        message_types={type(message).__name__: [{"name": n, "type": t} for n, t in fields]},
        message_data={
            n: bytes.fromhex(data[n][2:]) if t == "bytes32" else data[n] for n, t in fields
        },
    )


def digest(message: Message, escrow: str) -> str:
    """EIP-712 digest. For a Quote this is the order id, exactly as the contract computes it."""
    s = _signable(message, escrow)
    return _hex(keccak(b"\x19" + s.version + s.header + s.body))


def sign(message: Message, escrow: str, account) -> str:
    if ask := getattr(account, "sign_typed", None):  # a wallet: it reads the message itself, see wallet.py
        return ask(message, escrow)
    return _hex(bytes(account.sign_message(_signable(message, escrow)).signature))


def require_signer(message: Message, escrow: str, signature: str, expected: str) -> None:
    try:
        signer = Account.recover_message(_signable(message, escrow), signature=signature)
    except Exception as error:
        raise ProtocolError(f"{type(message).__name__}: unreadable signature") from error
    if signer != expected:
        raise ProtocolError(f"{type(message).__name__}: not signed by {expected}")
