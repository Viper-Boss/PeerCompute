"""Finding sellers without a common server: peers pass on short-lived statements that the sellers signed.

A statement says what is offered and how full the pool is. It proves only who said it and when. A peer keeps the newest
one of each gateway and refuses everything that is over, not yet valid, older than what it knows, or signed by somebody
else, so a listing recorded earlier cannot be played back. Nothing here reserves or sells: before paying, the buyer
still asks the seller for a quote and checks the promise of a seat (see fleet.py).

SIMULATED: peers are objects in one program; there is no transport to other computers here.
"""

import time
from collections.abc import Iterable
from dataclasses import dataclass

from eth_utils import keccak
from pydantic import ValidationError

from .market import Entry, Listing
from .protocol import Beacon, Message, ProtocolError, Signature, digest, require_signer, sign

LONGEST = 60  # seconds a statement is valid at most
MAX_AHEAD = 5  # seconds the clock of a seller may be ahead
FRESH = 15  # older statements are still shown, but not as the present state
UNKNOWN = 2**32 - 1  # for `Beacon.freeWithin`
MOST = 1000  # statements one peer keeps


class Announcement(Message):
    beacon: Beacon
    listing: str  # as on the notice board, see market.Listing
    signature: Signature


def listing_digest(listing: str) -> str:
    return "0x" + keccak(text=listing).hex()


def announce(seller, escrow: str, gateway: str, listing: str, sequence: int, view: dict | None, now: int,
             fleet: str = "0x" + 32 * "00", lifetime: int = LONGEST, withdrawn: bool = False) -> Announcement:
    """`view`: from `fleet.Gateway.view`. Without a majority it says so, instead of repeating an earlier number.
    `sequence`: must grow, also after a restart; the time in milliseconds does."""
    sure = bool(view and view["confirmed"]) and not withdrawn
    beacon = Beacon(
        seller=seller.address, gateway=gateway, listing=listing_digest(listing), fleet=fleet, sequence=sequence,
        withdrawn=int(withdrawn), seats=view["seats"] if view else 0, free=view["free"] if sure else 0, confirmed=int(sure),
        freeWithin=view["free_within_s"] if sure else UNKNOWN, issuedAt=now, expiresAt=now + lifetime)
    return Announcement(beacon=beacon, listing=listing, signature=sign(beacon, escrow, seller))


@dataclass
class _Known:
    said: Announcement
    listing: Listing
    named: str
    contradictory: bool = False


class Peer:
    """What one participant knows. Everything is checked here, whoever passed it on."""

    def __init__(self, escrow: str, *, wall=time.time):
        self.escrow, self._wall = escrow, wall
        self._known: dict[tuple[str, str, str], _Known] = {}
        self.refused: dict[str, int] = {}

    def take(self, said: Announcement) -> str:
        """"new", "known", or why it was refused."""
        result = self._take(said)
        if result not in ("new", "known"):
            self.refused[result] = self.refused.get(result, 0) + 1
        return result

    def _take(self, said: Announcement) -> str:
        beacon, now = said.beacon, int(self._wall())
        if beacon.expiresAt <= now:
            return "expired"
        if beacon.issuedAt > now + MAX_AHEAD:
            return "from the future"
        if not 0 < beacon.expiresAt - beacon.issuedAt <= LONGEST:
            return "valid for too long"
        if beacon.free > beacon.seats or beacon.listing != listing_digest(said.listing):
            return "does not fit together"
        try:
            listing = Listing.model_validate_json(said.listing)
        except ValidationError:
            return "does not fit together"
        key, named = (beacon.seller, beacon.gateway, listing.name), digest(beacon, self.escrow)
        known = self._known.get(key)
        if known and named == known.named:
            return "known"
        if known and beacon.sequence < known.said.beacon.sequence:
            return "older than known"
        try:
            require_signer(beacon, self.escrow, said.signature, beacon.seller)
        except ProtocolError:
            return "bad signature"
        if known and beacon.sequence == known.said.beacon.sequence:
            known.contradictory = True  # the seller signed two different things under one number: believe neither
            return "contradictory"
        if not known and len(self._known) >= MOST:
            self._forget(now)
            if len(self._known) >= MOST:
                return "no room"
        self._known[key] = _Known(said, listing, named)
        return "new"

    def _forget(self, now: int) -> None:
        """Only what is so old that nothing it replaced could still be valid."""
        for key in [k for k, v in self._known.items() if v.said.beacon.issuedAt + LONGEST + 2 * MAX_AHEAD <= now]:
            del self._known[key]

    def exchange(self, other: "Peer") -> int:
        """Both pass on what they know and is still valid. How much was new to either."""
        now, news = int(self._wall()), 0
        for giver, taker in ((self, other), (other, self)):
            for known in list(giver._known.values()):
                if known.said.beacon.expiresAt > now:
                    news += taker.take(known.said) == "new"
        return news

    def view(self, board: Iterable[Entry] | None = None) -> list[dict]:
        """What to show. A number without a time would be worth nothing, so each one has its age.

        `board`: the notice board of the chain, which decides whether a listing still exists and what it says.
        Without it, because the chain cannot be reached, everything is shown and nothing may be asked for."""
        now, rows = int(self._wall()), []
        listed = None if board is None else {e.ref: e.listing for e in board if e.state == "active"}
        fleets: dict[tuple[str, str], set[str]] = {}
        for (seller, _, name), known in self._known.items():
            if known.said.beacon.expiresAt > now and not known.said.beacon.withdrawn:
                fleets.setdefault((seller, name), set()).add(known.said.beacon.fleet)
        for (seller, gateway, name), known in sorted(self._known.items()):
            beacon = known.said.beacon
            age = max(0, now - beacon.issuedAt)
            if known.contradictory or len(fleets.get((seller, name), ())) > 1:  # two fleets could sell one seat twice
                state = "contradictory"
            elif beacon.expiresAt <= now:
                state = "expired"
            elif beacon.withdrawn:
                state = "withdrawn"
            elif listed is not None and listed.get(f"{seller}/{name}") != known.listing:
                state = "not listed"
            elif not beacon.confirmed:
                state = "unconfirmed"
            else:
                state = "fresh" if age <= FRESH else "old"
            sure = state in ("fresh", "old")
            rows.append({
                "listing": f"{seller}/{name}", "gateway": gateway, "state": state, "age_s": age,
                "valid_for_s": max(0, beacon.expiresAt - now), "seats": beacon.seats or None,
                "free": beacon.free if sure else None,
                "free_within_s": beacon.freeWithin if sure and beacon.freeWithin != UNKNOWN else None,
                "may_ask": listed is not None and state == "fresh" and beacon.free > 0, "source": "seller"})
        return rows
