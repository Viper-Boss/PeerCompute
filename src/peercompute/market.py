"""The market: who sells what, what an order would cost whom, and where the money of past orders went.

Everything here is rebuilt from the public events of the test chain, by every node for itself. There is no central
list and no server. What a listing claims is unverified: it only helps to find a seller. A purchase relies on the
seller's freshly signed quote, compared with the listing the buyer chose.
"""

import re
from collections import Counter
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Annotated, Literal

from eth_utils import keccak
from pydantic import Field, ValidationError

from .buyer import BuyerError, BuyerService
from .chain import ChainError, MarketChain
from .config import ProviderConfig
from .nodes import current_binding, read_bindings, read_nodes
from .protocol import STATES, Address, Binding, Message, Offer, ProtocolError, Terms, UInt, _canonical, fee_on

NAME = r"[a-z0-9][a-z0-9-]{0,39}"
MAX_LISTING = 2048  # bytes; the contract refuses more


class Listing(Message):
    """What a seller publishes. For this prototype only sellers on this very computer can be listed."""

    version: Literal[1, 2]  # 2: for a node, whose current configuration it names
    name: str = Field(pattern=f"^{NAME}$")
    url: str = Field(pattern=r"^http://127\.0\.0\.1:[1-9][0-9]{0,4}$")
    market: Address  # the settlement contract; it stands for the token and the fee rules, too
    price: Annotated[int, Field(gt=0, lt=2**256, strict=True)]
    capacity: Annotated[int, Field(ge=1, le=64, strict=True)]  # inferences at the same time
    delivery_window: UInt
    review_window: UInt
    terms: Terms
    binding: Binding | None = None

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

    @property
    def node(self) -> str | None:
        return self.listing.binding.node if self.listing and self.listing.binding else None

    @property
    def ref(self) -> str:
        return f"{self.seller}/{self.listing.name}"


def read_board(chain: MarketChain) -> tuple[list[Entry], int]:
    """The current entry of every service, whatever its state, and how many older revisions were replaced.

    A replaced revision never comes back: if the newest one is unusable or withdrawn, so is the service.
    """
    now, latest, seen = chain.block_time(), {}, set()
    known = read_nodes(chain.node_market()) if chain.deployment.node_market else {}
    events = chain.board.events
    for log in chain.logs(chain.height(), events.Listed, events.Withdrawn):
        args = log["args"]
        key, revision = (args["seller"], bytes(args["serviceId"])), args["revision"]
        seen.add((*key, revision))
        if key in latest and latest[key].revision >= revision:
            continue
        entry = latest[key] = Entry(*key, revision, "withdrawn")
        if log["event"] == "Listed":
            entry.expires_at, entry.listing = args["expiresAt"], _parse(args["data"], key, chain, known)
            entry.state = "invalid" if entry.listing is None else "active" if entry.expires_at > now else "expired"
    return list(latest.values()), len(seen) - len(latest)


def _parse(data: bytes, key: tuple[str, bytes], chain: MarketChain, known: dict) -> Listing | None:
    try:
        listing = Listing.model_validate_json(data)
    except (ValidationError, ValueError):
        return None
    if listing.version == 1:
        settled_by, belongs = chain.deployment.market, listing.binding is None
    else:  # the node must be the publisher's own, and the configuration still the current one
        settled_by, bound = chain.deployment.node_market, listing.binding
        node = known[bound.node][-1] if bound and bound.node in known else None
        belongs = node is not None and (node.seller, node.version) == (key[0], bound.version)
    usable = (keccak(text=listing.name) == key[1] and listing.market == settled_by and belongs
              and int(listing.url.rsplit(":", 1)[1]) < 65536 and key[0] != chain.maintenance)
    return listing if usable else None


def choose(entries: list[Entry], model: str = "", max_price: int | None = None, seller: str | None = None,
           certified: Collection[str] = ()) -> list[Entry]:
    """Active listings that fit: nodes with a valid certification first, then by total price.

    The rest of the order only has to be the same for everybody and to survive a new name for a listing."""
    found = [e for e in entries if e.state == "active" and model.casefold() in e.listing.terms.model.casefold()
             and (max_price is None or e.listing.price <= max_price)
             and (seller is None or e.seller.lower() == seller.lower())]
    return sorted(found, key=lambda e: (e.node is None or e.node not in certified, e.listing.price, e.seller.lower(),
                                        e.node or "", e.listing.name))


def find(entries: list[Entry], ref: str) -> Entry:
    seller, _, name = ref.partition("/")
    wanted = service_id(name)
    for entry in entries:
        if entry.seller.lower() == seller.lower() and entry.service == wanted:
            if entry.state != "active":
                raise BuyerError(f"this listing is {entry.state}; nothing was paid. `market list` shows current ones")
            return entry
    raise BuyerError("no such listing; use SELLER/NAME as `market list` shows it")


def availability(service: BuyerService, entry: Entry) -> str:
    """What the seller says right now. Uses no place for an order: no quote is requested."""
    listing = entry.listing
    try:
        info = service.info(listing.url, timeout=3)
    except (BuyerError, ConnectionError):
        return "unreachable"
    binding = listing.binding and listing.binding.model_dump()
    if info.get("node") != binding or (info.get("seller"), info.get("escrow"), info.get("price"), info.get("terms")) != (
        entry.seller, listing.market, str(listing.price), listing.terms.model_dump()
    ):
        return "differs from listing"
    if info.get("accepting") is not True:
        return "paused"
    return "available" if info.get("has_free_place") is True else "full"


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


def check_against_listing(offer: Offer, entry: Entry) -> None:
    """The signed quote decides what is paid; it must be what the buyer chose. A lower price is a change, too."""
    listing, quote = entry.listing, offer.quote
    for what, same in (
        ("price", quote.amount == listing.price),
        ("terms", offer.terms == listing.terms),
        ("node", offer.binding == listing.binding),
        ("deadlines", (quote.deliveryWindow, quote.reviewWindow) == (listing.delivery_window, listing.review_window)),
    ):
        if not same:
            raise ProtocolError(f"the seller's {what} differ from the listing; nothing was paid")


# -- selling ----------------------------------------------------------------------------------------
def listing_from(config: ProviderConfig, name: str, chain: MarketChain) -> Listing:
    offer = config.offer
    if offer.price > chain.max_amount():
        raise ChainError(f"the market accepts at most {chain.max_amount()} per order")
    try:
        listing = Listing(
            version=2 if chain.bound else 1, binding=current_binding(chain, config) if chain.bound else None, name=name, url=f"http://127.0.0.1:{config.server.public_port}", market=chain.deployment.escrow,
            price=offer.price, capacity=offer.max_concurrency, delivery_window=offer.delivery_window,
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


def records(chain: MarketChain) -> dict[str, Counter]:
    """How the orders of each seller, and of each node, ended. Counts from the chain, not a judgement.

    Orders of the first market contract name no node, so they count for the seller only."""
    found: dict[str, Counter] = {}
    for contract in chain.markets():
        nodes = read_bindings(contract) if contract.bound else {}
        for order_id, order in read_books(contract, contract.height()).items():
            for key in (order.seller, *((nodes[order_id][0].node,) if order_id in nodes else ())):
                found.setdefault(key, Counter())[order.state] += 1
    return found


def record_view(counts: Counter | None) -> dict:
    counts = counts or Counter()
    return {"settled": counts["Settled"], "refunded": counts["Refunded"], "rejected": counts["Rejected"],
            "open": counts["Funded"] + counts["Delivered"]}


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
               for key in ("locked", "maintenance_fees_booked", "held_by_contract")},
            "balance_of_maintenance_address": whole["balance_of_maintenance_address"],
        },
        "books_agree": all(v["books_agree"] for v in views),
        "orders_that_do_not_add_up": [i for v in views for i in v["orders_that_do_not_add_up"]],
    }


def ledger(chain: MarketChain, order_id: str | None = None, party: str | None = None) -> dict:
    """Estimated, locked and booked amounts are kept apart: only what a finished order paid out is booked."""
    for _ in range(10):  # until nothing happened between the events and the balances
        books = read_books(chain, chain.height())
        locked, held = chain.balance(chain.deployment.escrow), chain.balance(chain.maintenance)
        if read_books(chain, chain.height()) == books:
            break
    else:
        raise ChainError("the market is too busy to compare its books with the balances; try again")
    if order_id is not None and order_id not in books:
        raise BuyerError("the market has no payment for this order; direct orders are not listed here")
    view, wrong = [], [i for i, order in books.items() if not order.consistent(chain.fee_bps)]
    for number, order in books.items():
        if order_id not in (None, number) or party and party.lower() not in (order.buyer.lower(), order.seller.lower()):
            continue
        entry = {"order": number, "state": order.state, "buyer": order.buyer, "seller": order.seller}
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
            "held_by_contract": locked,
            "balance_of_maintenance_address": held,
        },
        # More than expected is possible: anyone can send tokens to an address, and its owner may spend them.
        "books_agree": not wrong and locked >= open_amount,
        "orders_that_do_not_add_up": wrong,
    }
