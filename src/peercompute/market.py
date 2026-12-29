"""The market: who sells what, what an order would cost whom, and where the money of past orders went.

Everything here is rebuilt from the public events of the test chain, by every node for itself. There is no central
list and no server. What a listing claims is unverified: it only helps to find a seller. A purchase relies on the
seller's freshly signed quote, compared with the listing the buyer chose.
"""

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from itertools import pairwise
from typing import Annotated, Literal

from eth_utils import keccak
from pydantic import Field, ValidationError

from .buyer import BuyerError, BuyerService
from .chain import ChainError, MarketChain, NodeMarketChain
from .config import ProviderConfig
from .evidence import HOUR, PoolConfig
from .nodes import current_binding, read_bindings, read_nodes
from .pricing import GuardedRule, PriceRule
from .protocol import STATES, Address, Binding, Message, Offer, PricedOffer, ProtocolError, Terms, UInt, _canonical, fee_on
from .tape import Tape, View, service_of

NAME = r"[a-z0-9][a-z0-9-]{0,39}"
MAX_LISTING = 2048  # bytes; the contract refuses more


class Listing(Message):
    """What a seller publishes. For this prototype only sellers on this very computer can be listed."""

    # 2: for a node, whose current configuration it names. 3: with a price that moves, with or without a node.
    # Earlier versions of this program do not know 3 and leave such a listing out; they never misread its price.
    version: Literal[1, 2, 3]
    name: str = Field(pattern=f"^{NAME}$")
    url: str = Field(pattern=r"^http://127\.0\.0\.1:[1-9][0-9]{0,4}$")
    market: Address  # the settlement contract; it stands for the token and the fee rules, too
    price: Annotated[int, Field(gt=0, lt=2**256, strict=True)]  # the total, or with a rule its cap
    capacity: Annotated[int, Field(ge=1, le=64, strict=True)]  # inferences at the same time
    delivery_window: UInt
    review_window: UInt
    terms: Terms
    binding: Binding | None = None
    pricing: GuardedRule | PriceRule | None = None  # in this order: written as the first that fits

    @property
    def service(self) -> str:
        return service_of(self.terms.hash(), self.delivery_window, self.review_window)

    def to_bytes(self) -> bytes:
        return _canonical(self.model_dump(exclude_none=True))


def service_id(name: str) -> bytes:
    if not re.fullmatch(NAME, name):
        raise BuyerError("a service name has 1 to 40 characters: a to z, 0 to 9 and -")
    return keccak(text=name)


@dataclass
class Entry:
    """The latest word of one seller about one of its services."""

    seller: str
    service: bytes
    revision: int
    state: str  # "active", "expired", "withdrawn" or "invalid"
    expires_at: int | None = None
    listing: Listing | None = None
    # What one request costs now, as this reader computes it. None if a price that follows the market has no ground.
    price: int | None = field(default=None, compare=False)
    basis: View | None = field(default=None, compare=False, repr=False)

    @property
    def stable(self) -> str:
        """Breaks ties. A registered node keeps its place under another name."""
        return self.node or self.ref.lower()

    @property
    def node(self) -> str | None:
        return self.listing.binding.node if self.listing and self.listing.binding else None

    @property
    def ref(self) -> str:
        return f"{self.seller}/{self.listing.name}"


def read_board(chain: MarketChain, *, block: int | None = None) -> tuple[list[Entry], int]:
    """The current entry of every service, whatever its state, and how many older revisions were replaced.

    A replaced revision never comes back: if the newest one is unusable or withdrawn, so is the service.
    """
    last = chain.height() if block is None else block
    now, latest, seen = chain.w3.eth.get_block(last)["timestamp"], {}, set()
    known = read_nodes(chain.node_market(), last) if chain.deployment.node_market else {}
    events = chain.board.events
    for log in chain.logs(last, events.Listed, events.Withdrawn):
        args = log["args"]
        key, revision = (args["seller"], bytes(args["serviceId"])), args["revision"]
        seen.add((*key, revision))
        if key in latest and latest[key].revision >= revision:
            continue
        entry = latest[key] = Entry(*key, revision, "withdrawn")
        if log["event"] == "Listed":
            entry.expires_at, entry.listing = args["expiresAt"], _parse(args["data"], key, chain, known)
            entry.state = "invalid" if entry.listing is None else "active" if entry.expires_at > now else "expired"
    _set_prices(chain, latest.values())
    return list(latest.values()), len(seen) - len(latest)


def _set_prices(chain: MarketChain, entries) -> None:
    tape = None
    for entry in entries:
        if entry.state != "active":
            continue
        entry.price = entry.listing.price
        if rule := entry.listing.pricing:
            tape = tape or Tape(chain)
            entry.basis = tape.view(entry.seller, entry.listing.service)
            entry.price = entry.basis.price(rule)


def _parse(data: bytes, key: tuple[str, bytes], chain: MarketChain, known: dict) -> Listing | None:
    try:
        listing = Listing.model_validate_json(data)
    except (ValidationError, ValueError):
        return None
    if (listing.version == 3) != (listing.pricing is not None) or listing.pricing and listing.price != listing.pricing.cap:
        return None
    if listing.version == 1 or listing.version == 3 and listing.binding is None:
        settled_by, belongs = chain.deployment.market, listing.binding is None
    else:  # the node must be the publisher's own, and the configuration still the current one
        settled_by, bound = chain.deployment.node_market, listing.binding
        node = known[bound.node][-1] if bound and bound.node in known else None
        belongs = node is not None and (node.seller, node.version) == (key[0], bound.version)
    usable = (keccak(text=listing.name) == key[1] and listing.market == settled_by and belongs
              and int(listing.url.rsplit(":", 1)[1]) < 65536 and key[0] != chain.maintenance)
    return listing if usable else None


def choose(entries: list[Entry], model: str = "", max_price: int | None = None, seller: str | None = None,
           certified: Collection[str] = (), scores: Mapping[str, float] | None = None) -> list[Entry]:
    """Active listings that fit: nodes with a valid certification first, then by score, then by total price.

    The rest of the order only has to be the same for everybody and to survive a new name for a listing."""
    found = [e for e in entries if e.state == "active" and e.price is not None and model.casefold() in e.listing.terms.model.casefold()
             and (max_price is None or e.price <= max_price)
             and (seller is None or e.seller.lower() == seller.lower())]
    return sorted(found, key=lambda e: (e.node is None or e.node not in certified, -(scores or {}).get(e.ref, 0),
                                        e.price, e.stable))


PRICES = ("now", "base", "floor", "cap", "fallback", "seen")  # amounts in the following, for whoever writes them as text


def price_view(entry: Entry) -> dict:
    """How the current price came about, computed by the reader. Fixed prices say so.

    `source` is whose number it starts from; without one, `status` says why there is no price. Only orders that ended
    before `as_of` count. `seen` is what they were paid; `base` may still be on its way there."""
    rule = entry.listing.pricing
    if rule is None:
        return {"mode": "fixed"}
    market, base = entry.basis.market, entry.basis.market.base(rule)
    return {
        "mode": rule.mode, "now": entry.price, "base": base, "demand_bps": market.push(rule),
        "up_bps": rule.up_bps, "down_bps": rule.down_bps, "floor": rule.floor, "cap": rule.cap,
        "negotiable": rule.negotiable, "status": market.reason(rule), "source": market.source(rule), "rule": rule.rule,
        "as_of": market.period * HOUR, "valid_until": (market.period + 1) * HOUR,
        **({"seen": market.by(rule).seen, "sample": asdict(market.by(rule).sample)} if rule.mode == "market" else {}),
        **({"fallback": rule.fallback} if rule.rule == 2 else {}),
    }


def find(entries: list[Entry], ref: str) -> Entry:
    seller, _, name = ref.partition("/")
    wanted = service_id(name)
    for entry in entries:
        if entry.seller.lower() == seller.lower() and entry.service == wanted:
            if entry.state != "active":
                raise BuyerError(f"this listing is {entry.state}; nothing was paid. `market list` shows current ones")
            return entry
    raise BuyerError("no such listing; use SELLER/NAME as `market list` shows it")


def at_revision(chain: MarketChain, ref: str, revision: int) -> Entry:
    entry = find(read_board(chain)[0], ref)
    if entry.revision != revision:
        raise BuyerError(f"the listing changed: you named revision {revision}, now it is {entry.revision}."
                         " Nothing was paid; look at it again with `market quote`")
    return entry


def readiness(entry: Entry, info: dict, *, reserved: bool = False) -> str:
    """With a reservation, the order already has its place and its slot, which others see as taken."""
    listing = entry.listing
    binding = listing.binding and listing.binding.model_dump()
    rule = listing.pricing and listing.pricing.model_dump()
    if (info.get("seller"), info.get("escrow"), info.get("terms"), info.get("delivery_window"),
        info.get("review_window"), info.get("node"), info.get("pricing")) != (
        entry.seller, listing.market, listing.terms.model_dump(), listing.delivery_window, listing.review_window,
        binding, rule
    ) or rule is None and info.get("price") != str(listing.price):  # a price that moves is checked with the quote
        return "differs from listing"
    if info.get("accepting") is not True:
        return "paused"
    if reserved:
        return "available"
    if info.get("has_free_place") is not True:
        return "full"
    if info.get("can_start") is not True:
        return "busy" if info.get("can_start") is False else "capacity unknown"
    return "available"


def availability(service: BuyerService, entry: Entry) -> str:
    """What the seller says right now. Uses no place for an order: no quote is requested."""
    try:
        return readiness(entry, service.info(entry.listing.url, timeout=3))
    except (BuyerError, ConnectionError):
        return "unreachable"


def recheck(service: BuyerService, entry: Entry, offer: Offer, priced: PricedOffer | None = None) -> None:
    """After human confirmation and again after a new token approval, each time with a reserved slot.
    Nothing can prevent an update of the listing while the funding transaction is in flight.
    """
    info = service.info(entry.listing.url, timeout=3)
    state = readiness(entry, info, reserved=True)
    if state != "available":
        raise BuyerError(f"provider is {state}; no order was funded")
    if info.get("fleet"):
        service.check_seat(entry.listing.url, offer)
    current = find(read_board(service.chain)[0], entry.ref)
    if current != entry:
        raise BuyerError("the listing changed before payment; look again with market quote")
    service.check_offer(offer, entry.listing.price, entry.seller)
    check_against_listing(offer, current, priced)


def availabilities(service: BuyerService, entries: list[Entry]) -> list[str]:
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(lambda entry: availability(service, entry), entries))


def costs(chain: MarketChain, amount: int) -> dict:
    """What an order of this amount would do. Only an estimate until the order has ended."""
    fee, part = fee_on(amount, chain.fee_bps), amount // 2
    part_fee = fee_on(part, chain.fee_bps)
    return {
        "buyer_pays_in_total": amount,
        "seller_gross": amount,
        "maintenance_fee": fee,
        "seller_net": amount - fee,
        "fee_percent": "1",
        "maintenance_address": chain.maintenance,
        "settlement_contract": chain.deployment.escrow,
        "if_you_reject": {"back_to_you": amount - part, "seller_net": part - part_fee, "maintenance_fee": part_fee},
        "if_not_delivered": {"back_to_you": amount, "seller_net": 0, "maintenance_fee": 0},
    }


def check_against_listing(offer: Offer, entry: Entry, priced: PricedOffer | None = None) -> None:
    """The signed quote decides what is paid; it must be what the buyer chose. A lower price is a change, too.

    For a price that moves, the quote must come with its ground, already checked by `negotiation.check_priced`.
    A seller cannot get around that by answering like an earlier version."""
    listing, quote = entry.listing, offer.quote
    if rule := listing.pricing:
        if priced is None or priced.offer != offer:
            raise ProtocolError("the quote says nothing about how its price came about; nothing was paid")
        right = rule.floor <= quote.amount <= rule.cap and priced.tag.rule == rule.digest()
    else:
        right = priced is None and quote.amount == listing.price
    for what, same in (
        ("price", right),
        ("terms", offer.terms == listing.terms),
        ("node", offer.binding == listing.binding),
        ("deadlines", (quote.deliveryWindow, quote.reviewWindow) == (listing.delivery_window, listing.review_window)),
    ):
        if not same:
            raise ProtocolError(f"the seller's {what} differ from the listing; nothing was paid")


# -- selling ----------------------------------------------------------------------------------------
def listing_from(config: ProviderConfig, name: str, chain: MarketChain) -> Listing:
    offer = config.offer
    rule = config.pricing.rule() if config.pricing else None
    price = rule.cap if rule else offer.price
    if price > chain.max_amount():
        raise ChainError(f"the market accepts at most {chain.max_amount()} per order")
    try:
        listing = Listing(
            version=3 if rule else 2 if chain.bound else 1, pricing=rule, binding=current_binding(chain, config) if chain.bound else None, name=name, url=f"http://127.0.0.1:{config.server.public_port}", market=chain.deployment.escrow,
            price=price, capacity=offer.max_concurrency, delivery_window=offer.delivery_window,
            review_window=offer.review_window, terms=config.terms,
        )
    except ValidationError:
        raise BuyerError("cannot be listed: check the service name and that public_port is not 0") from None
    if len(listing.to_bytes()) > MAX_LISTING:
        raise BuyerError("the terms are too long for a listing")
    return listing


def publish(chain: MarketChain, listing: Listing, lifetime: int) -> dict:
    """Creates, changes or renews. If another change got in between, the contract refuses this one."""
    service, expires_at = service_id(listing.name), chain.block_time() + lifetime
    revision = chain.revision(service) + 1
    tx = chain.publish(service, revision, expires_at, listing.to_bytes())
    return {"listing": f"{chain.account.address}/{listing.name}", "revision": revision, "expires_at": expires_at, "tx": tx}


def own_listing(chain: MarketChain, name: str) -> Entry:
    service = service_id(name)
    for entry in read_board(chain)[0]:
        if (entry.seller, entry.service) == (chain.account.address, service):
            return entry
    raise BuyerError("this seller has never listed a service of that name")


# -- books ------------------------------------------------------------------------------------------
@dataclass
class Account:
    """One order as the events tell it."""

    buyer: str
    seller: str
    amount: int
    state: str = "Funded"
    to_buyer: int = 0
    seller_net: int = 0
    gross: int = 0
    fee: int = 0
    fee_events: int = field(default=0, repr=False)

    @property
    def closed(self) -> bool:
        return self.state not in ("Funded", "Delivered")

    def consistent(self, bps: int) -> bool:
        if not self.closed:
            return self.fee_events == self.to_buyer == self.seller_net == 0
        expected = {"Settled": self.amount, "Rejected": self.amount // 2, "Refunded": 0}.get(self.state)
        return (self.gross == expected and self.fee == fee_on(self.gross, bps) and self.fee_events == (self.gross > 0)
                and self.seller_net == self.gross - self.fee and self.to_buyer + self.gross == self.amount)


def read_books(chain: MarketChain, last: int) -> dict[str, Account]:
    """Built anew from all events up to `last`, each counted once, so reading again changes nothing."""
    events, books = chain.escrow.events, {}
    for log in chain.logs(last, events.Funded, events.Delivered, events.Closed, events.FeePaid):
        args = log["args"]
        order_id = "0x" + bytes(args["orderId"]).hex()
        if log["event"] == "Funded":
            books[order_id] = Account(args["buyer"], args["seller"], args["amount"])
            continue
        order = books[order_id]  # the contract accepts nothing for an order that was not paid
        if log["event"] == "Delivered":
            order.state = "Delivered"
        elif log["event"] == "Closed":
            order.state = STATES[args["state"]]
            order.to_buyer, order.seller_net = args["toBuyer"], args["toSeller"]
        else:
            order.gross, order.fee, order.fee_events = args["gross"], args["fee"], order.fee_events + 1
    return books


def pool_configs(chain: NodeMarketChain, block: int) -> list[PoolConfig]:
    """What was declared for each pool in the last 24 complete hours, as `evidence.pool_report` needs it.

    One piece per hour and configuration. Nothing that is published later changes a piece of a past hour, so
    a seller cannot shake off an independent measurement by registering or listing something new. Where the
    nodes of one pool declare different hardware there is no piece, and so no judgement. A node stands for all
    its listings, whatever their names. All of this is declared by sellers; it is not a measurement.
    """
    stop = chain.w3.eth.get_block(block)["timestamp"] // HOUR * HOUR
    known, terms, times = read_nodes(chain, block), defaultdict(list), {}
    for log in chain.logs(block, chain.board.events.Listed):
        try:
            listing = Listing.model_validate_json(log["args"]["data"])
        except (ValidationError, ValueError):
            continue
        bound, number = listing.binding, log["blockNumber"]
        if bound and bound.node in known and known[bound.node][0].seller == log["args"]["seller"]:
            if number not in times:
                times[number] = chain.w3.eth.get_block(number)["timestamp"]
            terms[bound.node, bound.version].append((times[number], listing.terms.hash()))
    pools = defaultdict(list)
    for version in (v for versions in known.values() for v in versions):
        if version.until is None or version.until > stop - 24 * HOUR:
            pools[version.pool].append(version)
    found = []
    for pool, members in pools.items():
        changes = {t for v in members for t in (v.since, v.until) if t is not None}
        for hour in range(stop - 24 * HOUR, stop, HOUR):
            for start, end in pairwise(sorted({hour, hour + HOUR, *(t for t in changes if hour < t < hour + HOUR)})):
                active = sorted((v for v in members if v.since <= start and (v.until is None or v.until >= end)),
                                key=lambda v: v.node)
                hardware = {v.hardware for v in active}
                if len(hardware) != 1 or None in hardware:
                    continue
                offered = sorted({h for v in active for t, h in terms[v.node, v.version] if t < end})
                [declared] = hardware
                found.append(PoolConfig(
                    pool, _digest([start, [(v.node, v.version) for v in active]]), start, end, declared.gpu_count,
                    _digest([declared.model_dump(), offered]) if offered else "", frozenset(v.node for v in active),
                    tuple(_digest([declared.model_dump(), [one]]) for one in offered) if len(offered) > 1 else ()))
    return found


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def ledgers(chain: MarketChain, order_id: str | None = None, party: str | None = None) -> dict:
    """The books of all market contracts of this deployment in one view."""
    views, missing = [], None
    for contract in chain.markets():
        try:
            views.append(ledger(contract, order_id, party))
        except BuyerError as error:  # the order is in the other contract, or in none
            missing = error
    if not views:
        raise missing
    if len(views) == 1:
        return views[0]
    whole, one = views[0]["whole_market"], views[0]
    return {
        "market": one["market"],
        "node_market": views[1]["market"],
        "maintenance_address": one["maintenance_address"],
        "orders": [{**order, "contract": view["market"]} for view in views for order in view["orders"]],
        "whole_market": {
            "orders": dict(sum((Counter(v["whole_market"]["orders"]) for v in views), Counter())),
            **{key: sum(v["whole_market"][key] for v in views)
               for key in ("locked", "maintenance_fees_booked", "kept_after_failed_payments", "held_by_contract")},
            "balance_of_maintenance_address": whole["balance_of_maintenance_address"],
        },
        "books_agree": all(v["books_agree"] for v in views),
        "orders_that_do_not_add_up": [i for v in views for i in v["orders_that_do_not_add_up"]],
    }


def ledger(chain: MarketChain, order_id: str | None = None, party: str | None = None) -> dict:
    """Estimated, locked and booked amounts are kept apart: only what a finished order paid out is booked."""
    for _ in range(10):  # until nothing happened between the events and the balances
        books = read_books(chain, chain.height())
        locked, held, kept = chain.balance(chain.deployment.escrow), chain.balance(chain.maintenance), chain.owed()
        if read_books(chain, chain.height()) == books:
            break
    else:
        raise ChainError("the market is too busy to compare its books with the balances; try again")
    if order_id is not None and order_id not in books:
        raise BuyerError("the market has no payment for this order; direct orders are not listed here")
    bound = read_bindings(chain) if chain.bound else {}
    view, wrong = [], [i for i, order in books.items() if not order.consistent(chain.fee_bps)]
    for number, order in books.items():
        if order_id not in (None, number) or party and party.lower() not in (order.buyer.lower(), order.seller.lower()):
            continue
        entry = {"order": number, "state": order.state, "seller": order.seller}
        if order_id or party:  # no list of all customers, although anybody could make one from the chain
            entry["buyer"] = order.buyer
        if number in bound:
            entry |= {"node": bound[number][0].node, "configuration": bound[number][0].version}
        if order.closed:
            entry["booked"] = {"back_to_buyer": order.to_buyer, "seller_net": order.seller_net,
                               "maintenance_fee": order.fee}
        else:
            fee = fee_on(order.amount, chain.fee_bps)
            entry["locked"] = order.amount
            entry["estimate_if_settled"] = {"seller_net": order.amount - fee, "maintenance_fee": fee}
        view.append(entry)
    open_amount = sum(order.amount for order in books.values() if not order.closed)
    fees = sum(order.fee for order in books.values())
    return {
        "market": chain.deployment.escrow,
        "maintenance_address": chain.maintenance,
        "orders": view,
        "whole_market": {
            "orders": dict(Counter(order.state for order in books.values())),
            "locked": open_amount,
            "maintenance_fees_booked": fees,
            "kept_after_failed_payments": kept,
            "held_by_contract": locked,
            "balance_of_maintenance_address": held,
        },
        # More than expected is possible: anyone can send tokens to an address, and its owner may spend them.
        "books_agree": not wrong and locked >= open_amount + kept,
        "orders_that_do_not_add_up": wrong,
    }
