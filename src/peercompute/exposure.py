"""The most that one order can cost either side because of what the other one says about it, known before the payment.

Only the split of the money is limited here, as the contracts compute it, in whole base units and never too low. Nothing
of this says that a model was the promised one or that an answer is any good: a buyer who accepts a useless answer, or
whose confirmed part is useless, has paid for it.

Not covered either: gas; the time that money is locked and a slot is taken; what a seller loses by its own doing, because it
breaks down, is late or gives the money back; and payments that the coin refuses, which wait in the contract for their owner.
What a seller loses is counted before the maintenance fee. The fee is 1 % of what it gets, rounded down, so it is smaller for
less, too: after the fee the loss is never larger than the number here, and at most 1 % and one unit smaller.

Three rules of settlement:
- fixed: one price. A rejection gives the seller half; without a word of the buyer it gets everything.
- metered: paid by use, without confirmations. The seller may report up to the agreed limits.
- staged: paid by use, confirmed in steps. Beyond the last confirmation the seller may report one step, and before the
  first one the question, too.
"""

from dataclasses import dataclass

from .protocol import UNIT, MeteredQuote, Quote, StagedQuote, charge, exposure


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


def _whole(quote) -> int:
    """What is locked. `Unknown` if one of the numbers it is made of is none that the contracts take."""
    try:
        if isinstance(quote, Quote):
            sizes, prices = [], [(quote.amount, 256)]
        else:
            sizes = [quote.maxInput, quote.maxOutput, *([quote.step] if isinstance(quote, StagedQuote) else [])]
            prices = [(quote.inputPrice, 64), (quote.outputPrice, 64)]
            if quote.unit != UNIT:  # a count of anything else is one that the buyer cannot check, and nobody knows what it is worth
                raise Unknown("this quote counts something else than characters")
        if not all(type(n) is int and 0 <= n < 2**bits for n, bits in [*((n, 64) for n in sizes), *prices]):
            raise Unknown("this quote has a number that is none")
        whole = quote.amount if isinstance(quote, Quote) else charge(quote, quote.maxInput, quote.maxOutput)
    except AttributeError as error:
        raise Unknown("this quote is not complete") from error
    if whole == 0 or isinstance(quote, StagedQuote) and quote.step == 0:
        raise Unknown("no contract takes an order without a price or without a step")
    return whole


def of(quote) -> Exposure:
    """Of a quote as the seller signs it. `Unknown` for everything else, and never a loss of zero instead."""
    if not isinstance(quote, (Quote, MeteredQuote, StagedQuote)):
        raise Unknown("no rule of settlement is known for this quote")
    whole = _whole(quote)
    if isinstance(quote, StagedQuote):
        parts = [Loss(p["buyer"], p["buyer_silent"], p["seller"]) for p in exposure(quote).values()]
        return Exposure("staged", whole, *parts)
    return Exposure("fixed" if isinstance(quote, Quote) else "metered", whole, Loss(whole // 2, whole, whole - whole // 2), None)


@dataclass(frozen=True)
class BuyerLimit:
    most: int  # base units for one order
    silent: bool = True  # count what is lost without an objection in time. False: this buyer trusts itself to object

    def __post_init__(self):
        if type(self.most) is not int or self.most < 0 or type(self.silent) is not bool:
            raise ValueError("a limit is a whole number of base units, 0 or more")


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


# What can be made smaller in which quote, in the order in which it is said.
SMALLER = {
    Quote: {"cheaper": "amount"},
    MeteredQuote: {"shorter_question": "maxInput", "shorter_answer": "maxOutput", "cheaper": "outputPrice"},
    StagedQuote: {"shorter_question": "maxInput", "shorter_answer": "maxOutput", "shorter_step": "step", "cheaper": "outputPrice"},
}


def ways(quote, side: str, limit: int, silent: bool = True) -> list[dict]:
    """What would bring an order within a limit, each by itself: {"way": name, "most": number or None}. Nothing if it fits already.

    shorter_question, shorter_answer: at most so many characters. shorter_step: a seller whose steps have at most so many.
    cheaper: a price of at most so many base units: of the order if it is fixed, and by use of 1000 characters of the answer, the
    price of the question unchanged. object_in_time: for a buyer that counts silence. raise_limit: to this loss.
    What does not help by itself is left out: a shorter answer that is still longer than a step, for example."""
    def loss(changed, silent=silent) -> int:
        found = of(changed)
        return found.buyer(silent) if side == "buyer" else found.seller()

    if side not in ("buyer", "seller"):
        raise ValueError("a side is the buyer or the seller")
    if (now := loss(quote)) <= limit:
        return []
    found = []
    for way, name in next(names for kind, names in SMALLER.items() if isinstance(quote, kind)).items():
        if (most := _largest(quote, name, lambda q: loss(q) <= limit)) is not None:
            found.append({"way": way, "most": str(most)})
    if side == "buyer" and silent and loss(quote, False) <= limit:
        found.append({"way": "object_in_time", "most": None})
    return [*found, {"way": "raise_limit", "most": str(now)}]


def _largest(quote, name: str, fits) -> int | None:
    """The largest smaller value, but 1 at least, with which the quote fits and is still one. No loss shrinks when a value grows."""
    def small(value: int) -> bool:
        try:
            return fits(quote.model_copy(update={name: value}))
        except Unknown:  # nothing is left of the price
            return True

    low, high = 0, getattr(quote, name)  # low is small enough, or was not tried; high is not
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if small(middle) else (low, middle)
    if low == 0:
        return None
    try:
        of(quote.model_copy(update={name: low}))
    except Unknown:
        return None
    return low
