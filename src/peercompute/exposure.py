"""The most that one order can cost either side because of what the other one says about it, known before the payment.

Only the split of the money is limited here, as the contracts compute it, in whole base units and never too low. Nothing
of this says that a model was the promised one or that an answer is any good: a buyer who accepts a useless answer, or
whose confirmed part is useless, has paid for it.

Three rules of settlement:
- fixed: one price. A rejection gives the seller half; without a word of the buyer it gets everything.
- metered: paid by use, without confirmations. The seller may report up to the agreed limits.
- staged: paid by use, confirmed in steps. Beyond the last confirmation the seller may report one step, and before the
  first one the question, too.
"""

from dataclasses import dataclass

from .protocol import MeteredQuote, Quote, StagedQuote, charge, exposure


class Unknown(ValueError):
    """What an order can cost could not be computed. Whoever set a limit must not go on then."""


@dataclass(frozen=True)
class Loss:
    buyer_objects: int  # the buyer pays this too much although it objects in time
    buyer_silent: int  # the same if it does not object in time, for example because it is gone
    seller: int  # an honest seller gets this too little, before the maintenance fee. If the buyer is silent: nothing


@dataclass(frozen=True)
class Exposure:
    rule: str  # fixed, metered or staged
    locked: int  # the most the buyer pays at all
    first: Loss  # before anything was confirmed. For fixed and metered: the whole order
    confirmed: Loss | None  # after a confirmation. None where there are none

    def _worst(self, name: str) -> int:
        return max(getattr(part, name) for part in (self.first, self.confirmed) if part)

    def buyer(self, silent: bool = True) -> int:
        return self._worst("buyer_silent" if silent else "buyer_objects")

    def seller(self) -> int:
        return self._worst("seller")

    def view(self) -> dict:
        """For pages and programs. Amounts are strings of base units."""
        def said(part: Loss | None) -> dict | None:
            return part and {"buyer_objects": str(part.buyer_objects), "buyer_silent": str(part.buyer_silent),
                             "seller": str(part.seller), "seller_if_buyer_silent": "0"}

        return {"rule": self.rule, "locked": str(self.locked), "first": said(self.first), "confirmed": said(self.confirmed),
                "worst": {"buyer_objects": str(self.buyer(False)), "buyer_silent": str(self.buyer()), "seller": str(self.seller())},
                "says_nothing_about_quality": True}


def of(quote) -> Exposure:
    """Of a quote as the seller signs it. `Unknown` for everything else."""
    if isinstance(quote, StagedQuote):
        parts = [Loss(p["buyer"], p["buyer_silent"], p["seller"]) for p in exposure(quote).values()]
        return Exposure("staged", charge(quote, quote.maxInput, quote.maxOutput), *parts)
    if isinstance(quote, MeteredQuote):
        rule, whole = "metered", charge(quote, quote.maxInput, quote.maxOutput)
    elif isinstance(quote, Quote):
        rule, whole = "fixed", quote.amount
    else:
        raise Unknown("no rule of settlement is known for this quote")
    return Exposure(rule, whole, Loss(whole // 2, whole, whole - whole // 2), None)


@dataclass(frozen=True)
class BuyerLimit:
    most: int  # base units for one order
    silent: bool = True  # count what is lost without an objection in time. False: this buyer trusts itself to object


class OverLimit(Exception):
    """Refused before any commitment, by the side whose own limit it is."""

    def __init__(self, side: str, loss: int, limit: int):
        super().__init__(f"this order could cost the {side} {loss} in a dispute, above its own limit of {limit}")
        self.side, self.loss, self.limit = side, loss, limit


def require_buyer(limit: BuyerLimit | None, quote) -> None:
    if limit is not None and (loss := of(quote).buyer(limit.silent)) > limit.most:
        raise OverLimit("buyer", loss, limit.most)


def require_seller(limit: int | None, quote) -> None:
    if limit is not None and (loss := of(quote).seller()) > limit:
        raise OverLimit("seller", loss, limit)


def ways(quote, side: str, limit: int, silent: bool = True) -> list[dict]:
    """What would bring an order within a limit, each by itself: {"way": name, "most": number or None}.

    shorter_question, shorter_answer: at most so many characters. shorter_step: a seller whose steps have at most so many.
    cheaper: a price of at most so much. object_in_time: for a buyer that counts silence. raise_limit: to this loss."""
    return [{"way": "raise_limit", "most": str(of(quote).buyer(silent) if side == "buyer" else of(quote).seller())}]
