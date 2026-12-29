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
    return _hex(bytes(account.sign_message(_signable(message, escrow)).signature))


def require_signer(message: Message, escrow: str, signature: str, expected: str) -> None:
    try:
        signer = Account.recover_message(_signable(message, escrow), signature=signature)
    except Exception as error:
        raise ProtocolError(f"{type(message).__name__}: unreadable signature") from error
    if signer != expected:
        raise ProtocolError(f"{type(message).__name__}: not signed by {expected}")
