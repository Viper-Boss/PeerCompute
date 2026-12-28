"""Pluggable delivery checks. A future proof system would be another Verifier."""

from dataclasses import dataclass
from typing import Protocol

from .chain import Order
from .protocol import (
    NOT_PROOF,
    Delivery,
    Offer,
    ProtocolError,
    SignedInference,
    digest,
    require_signer,
    salted_digest,
)


@dataclass(frozen=True)
class Verdict:
    ok: bool
    problems: tuple[str, ...]
    proves_model: bool
    note: str


class Verifier(Protocol):
    def check(self, offer: Offer, sent: SignedInference, delivery: Delivery, order: Order) -> Verdict: ...


class ConsistencyVerifier:
    """Is this the answer the seller signed and committed to, for this order and this request?"""

    def check(self, offer: Offer, sent: SignedInference, delivery: Delivery, order: Order) -> Verdict:
        receipt, problems = delivery.receipt, []
        try:
            require_signer(receipt, offer.escrow, delivery.signature, offer.quote.seller)
        except ProtocolError as error:
            problems.append(str(error))
        for name, actual, expected in (
            ("order id", receipt.orderId, digest(offer.quote, offer.escrow)),
            ("request", receipt.requestDigest, digest(sent.request, offer.escrow)),
            ("model terms", receipt.termsHash, offer.terms.hash()),
            ("output digest", receipt.outputDigest, salted_digest(delivery.output_salt, delivery.output)),
            ("on-chain digest", order.output_digest, receipt.outputDigest),
        ):
            if actual != expected:
                problems.append(f"{name} does not match")
        if receipt.completionTokens > sent.request.maxTokens:
            problems.append("reported output is longer than requested")
        return Verdict(not problems, tuple(problems), False, NOT_PROOF)
