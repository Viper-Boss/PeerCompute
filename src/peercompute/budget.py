"""Buyer: what an answer that is paid by use can still cost, and how it is stopped before it costs too much.

The price is per Unicode character, never per token. The contract keeps everybody below the locked maximum. Below that a
buyer may name a budget of its own, and lower it while the answer arrives. It needs no goodwill of the seller: the contract
accepts no report that goes further than one step beyond the buyer's last signed confirmation, so the program signs none from
which one more step would cost more than the budget. Then it asks the seller to stop.

A confirmation says that characters arrived. It is not a word about how good they are, and not the acceptance of the answer.
"""

from .protocol import PRICED_UNITS, StagedQuote, charge

# Gas of the test chain, roughly and rather too high, for what a buyer sends: permission, payment, and one decision.
# The tests compare this with real transactions. Paid in test ETH, never out of the price.
GAS = {"approve": 60_000, "fund": 420_000, "decide": 200_000}


def reach(quote: StagedQuote, asked: int, budget: int) -> int:
    """The longest answer that costs no more than this, the question included. Less than 0: not even the question."""
    if charge(quote, asked, quote.maxOutput) <= budget:
        return quote.maxOutput
    if charge(quote, asked, 0) > budget:
        return -1
    return ((budget + 1) * PRICED_UNITS - 1 - quote.inputPrice * asked) // quote.outputPrice


def may_confirm(quote: StagedQuote, asked: int, budget: int | None) -> int:
    """Up to which character of the answer a confirmation may go. Less than 0: such an order must not be paid."""
    if budget is None or (longest := reach(quote, asked, budget)) >= quote.maxOutput:
        return quote.maxOutput
    return longest - quote.step


def worst(quote: StagedQuote, asked: int, signed: int) -> int:
    """The most this order costs if nothing more is confirmed, whatever the seller reports and if nobody objects."""
    return charge(quote, asked, min(signed + quote.step, quote.maxOutput))
