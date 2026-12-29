"""Finished orders and listed capacity as the chain tells them, for prices that everybody can compute alike.

What was sold is not in the events of the contract, but in the payment itself, which names the digest of the terms.
Orders paid in any other way than by calling the contract directly are left out.
"""

import threading
from dataclasses import dataclass

from eth_utils import keccak
from pydantic import ValidationError
from web3.exceptions import Web3Exception

from .chain import ChainError, MarketChain
from .pricing import HOUR, Market, PriceRule, Sale, Supply, replay
from .protocol import STATES


def service_of(terms_hash: str, delivery_window: int, review_window: int) -> str:
    """The same for exactly the same terms (model, revision, limits, ...) and deadlines."""
    return "0x" + keccak(text=f"{terms_hash.lower()}/{delivery_window}/{review_window}").hex()


@dataclass(frozen=True)
class View:
    """A market state and the last block it takes into account."""

    market: Market
    block: int
    block_hash: str

    @property
    def period(self) -> int:
        return self.market.period

    def price(self, rule: PriceRule) -> int | None:
        return self.market.price(rule)


class Tape:
    """Reads only. Blocks before the hour are final here, so what was read of them is kept; if the last one has
    another hash than before, it is a different chain and everything is read again."""

    def __init__(self, chain: MarketChain):
        self.chain, self._lock = chain, threading.Lock()
        self._forget()

    def _forget(self) -> None:
        self._views: dict[tuple, View] = {}
        self._facts: dict[int, tuple] = {}
        self._times: dict[int, int] = {}
        self._services: dict[str, str | None] = {}
        self._last: tuple[int, str] | None = None

    def view(self, seller: str, service: str, period: int | None = None) -> View:
        """The state for an hour; without one, for the current hour."""
        with self._lock:
            eth = self.chain.w3.eth
            if self._last and (self._last[0] > eth.block_number or self._hash(self._last[0]) != self._last[1]):
                self._forget()
            current = self.chain.now() // HOUR
            period = current if period is None else period
            if period > current:
                raise ChainError("the prices of that hour are not known yet")
            key = (seller, service, period)
            if key not in self._views:
                block, block_hash, sales, supply = self._read(period)
                self._views[key] = View(replay(sales, supply, seller, service, period), block, block_hash)
                self._last = max(self._last or (block, block_hash), (block, block_hash))
                for old in sorted(self._views, key=lambda k: k[2])[:-1000]:
                    del self._views[old]
            return self._views[key]

    def _hash(self, number: int) -> str:
        return "0x" + bytes(self.chain.w3.eth.get_block(number)["hash"]).hex()

    def _time(self, number: int) -> int:
        if number not in self._times:
            self._times[number] = self.chain.w3.eth.get_block(number)["timestamp"]
        return self._times[number]

    def _last_before(self, moment: int) -> int:
        """The last block before a moment; 0, which holds no orders, if there is none."""
        low, high = 0, self.chain.w3.eth.block_number
        while low < high:
            middle = (low + high + 1) // 2
            if self._time(middle) < moment:
                low = middle
            else:
                high = middle - 1
        return low

    def _read(self, period: int) -> tuple:
        if period not in self._facts:
            block = self._last_before(period * HOUR)
            sales = [sale for market in self.chain.markets() for sale in self._sales(market, block)]
            self._facts = {period: (block, self._hash(block), sales, self._supply(block))}
        return self._facts[period]

    def _sales(self, market: MarketChain, block: int) -> list[Sale]:
        events, open_orders, done = market.escrow.events, {}, []
        for log in market.logs(block, events.Funded, events.Delivered, events.Closed):
            args, number = log["args"], log["blockNumber"]
            order = "0x" + bytes(args["orderId"]).hex()
            if log["event"] == "Funded":
                open_orders[order] = [args, log["transactionHash"], self._time(number), None]
            elif log["event"] == "Delivered":
                open_orders[order][3] = self._time(number)
            elif STATES[args["state"]] == "Settled":
                paid, tx, funded, delivered = open_orders[order]
                if service := self._service(market, order, tx):
                    done.append(Sale(order, paid["buyer"], paid["seller"], service, paid["amount"], funded, delivered,
                                     self._time(number)))
        return done

    def _service(self, market: MarketChain, order: str, tx) -> str | None:
        if order not in self._services:
            sent, found = self.chain.w3.eth.get_transaction(tx), None
            if sent["to"] == market.deployment.escrow:
                try:
                    _, given = market.escrow.decode_function_input(sent["input"])
                    quote = given["q"]
                    terms = given["terms"] if market.bound else quote["termsHash"]
                    found = service_of("0x" + bytes(terms).hex(), quote["deliveryWindow"], quote["reviewWindow"])
                except (ValueError, KeyError, TypeError, Web3Exception):
                    pass
            self._services[order] = found
        return self._services[order]

    def _supply(self, block: int) -> list[Supply]:
        from .market import Listing

        events, found, latest = self.chain.board.events, [], {}
        for log in self.chain.logs(block, events.Listed, events.Withdrawn):
            args, at = log["args"], self._time(log["blockNumber"])
            key = (args["seller"], bytes(args["serviceId"]))
            if (old := latest.pop(key, None)) and old[1] > at:  # replaced or withdrawn before its time was over
                found[old[0]] = Supply(**{**vars(found[old[0]]), "end": at})
            if log["event"] == "Withdrawn":
                continue
            try:
                listing = Listing.model_validate_json(args["data"])
            except (ValidationError, ValueError):
                continue
            latest[key] = (len(found), args["expiresAt"])
            found.append(Supply(
                args["seller"], listing.binding.node if listing.binding else "",
                service_of(listing.terms.hash(), listing.delivery_window, listing.review_window),
                listing.capacity, at, args["expiresAt"]))
        return found
