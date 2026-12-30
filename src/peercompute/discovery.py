"""Finding sellers without a common server: peers pass on short-lived statements that the sellers signed.

A statement says what is offered and how full the pool is. It proves only who said it and when. A peer keeps the newest
one of each gateway and refuses everything that is over, not yet valid, older than what it knows, or signed by somebody
else, so a listing recorded earlier cannot be played back. Nothing here reserves or sells: before paying, the buyer
still asks the seller for a quote and checks the promise of a seat (see fleet.py).

With a file, a peer remembers what it knew over a restart. It needs that: a statement that was replaced or withdrawn
may still be valid for up to a minute, and somebody may send it again.

A `Peer` has no transport. In the hall peers are objects in one program (relay.py); between separate programs on this
computer relaynode.py carries what they know. Nothing here connects to other computers.
"""

import sqlite3
import time
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path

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
        freeWithin=view["free_within_s"] if sure and view["free_within_s"] is not None else UNKNOWN, issuedAt=now, expiresAt=now + lifetime)
    return Announcement(beacon=beacon, listing=listing, signature=sign(beacon, escrow, seller))


@dataclass
class _Known:
    said: Announcement
    listing: Listing
    named: str
    rival: Announcement | None = None  # another one with the same number: the seller contradicts itself
    over: bool = False  # seen to have ended; a clock that is set back does not bring it back


class Peer:
    """What one participant knows. Everything is checked here, whoever passed it on."""

    def __init__(self, escrow: str | Collection[str], *, wall=time.time, path: Path | None = None):
        """escrow: the contract, or contracts, of the market this peer belongs to. Statements about another market
        are refused: each is signed for one contract."""
        self.escrows, self._wall = {escrow} if isinstance(escrow, str) else set(escrow), wall
        self._known: dict[tuple[str, str, str], _Known] = {}
        self.refused: dict[str, int] = {}
        self._db = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            self._db.execute("CREATE TABLE IF NOT EXISTS known (seller TEXT, gateway TEXT, name TEXT, said TEXT NOT NULL,"
                             " rival TEXT, PRIMARY KEY (seller, gateway, name))")
            for *key, said, rival in self._db.execute("SELECT * FROM known").fetchall():
                statement = Announcement.model_validate_json(said)
                listing = Listing.model_validate_json(statement.listing)
                self._known[tuple(key)] = _Known(statement, listing, digest(statement.beacon, listing.market),
                                                 rival and Announcement.model_validate_json(rival))

    def close(self) -> None:
        if self._db is not None:
            self._db.close()

    def _keep(self, key: tuple[str, str, str], known: _Known) -> None:
        """Another program over the same file may have heard something newer: that stays, and so does a contradiction."""
        self._known[key] = known
        if self._db is not None:
            number, there = "json_extract(excluded.said, '$.beacon.sequence')", "json_extract(known.said, '$.beacon.sequence')"
            differ = "json_extract(excluded.said, '$.beacon') <> json_extract(known.said, '$.beacon')"
            self._db.execute("INSERT INTO known VALUES (?,?,?,?,?) ON CONFLICT DO UPDATE SET said = excluded.said, rival = CASE"
                             f" WHEN {number} > {there} THEN excluded.rival ELSE coalesce(excluded.rival, CASE WHEN {differ} THEN known.said END) END"
                             f" WHERE {number} > {there} OR ({number} = {there} AND known.rival IS NULL)",
                             (*key, known.said.model_dump_json(), known.rival and known.rival.model_dump_json()))

    def take(self, said: Announcement, passed_on: bool = False) -> str:
        """"new", "known", or why it was refused. Peers that meet often hold older ones; only that is not worth counting."""
        result = self._take(said)
        if result not in ("new", "known") and not (passed_on and result == "older than known"):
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
        if listing.market not in self.escrows:
            return "another market"
        key, named = (beacon.seller, beacon.gateway, listing.name), digest(beacon, listing.market)
        known = self._known.get(key)
        if known and (named == known.named or known.rival and known.rival.beacon == beacon):
            return "known"
        if known and beacon.sequence < known.said.beacon.sequence:
            return "older than known"
        try:
            require_signer(beacon, listing.market, said.signature, beacon.seller)
        except ProtocolError:
            return "bad signature"
        if known and beacon.sequence == known.said.beacon.sequence:
            known.rival = said  # the seller signed two different things under one number: believe neither
            self._keep(key, known)
            return "contradictory"
        if not known and len(self._known) >= MOST:
            self._forget(now)
            if len(self._known) >= MOST:
                return "no room"
        self._keep(key, _Known(said, listing, named))
        return "new"

    def _forget(self, now: int) -> None:
        """Only what is so old that nothing it replaced could still be valid."""
        for key in [k for k, v in self._known.items() if v.said.beacon.issuedAt + LONGEST + 2 * MAX_AHEAD <= now]:
            del self._known[key]
            if self._db is not None:
                self._db.execute("DELETE FROM known WHERE (seller, gateway, name) = (?,?,?)"
                                 " AND json_extract(said, '$.beacon.issuedAt') <= ?", (*key, now - LONGEST - 2 * MAX_AHEAD))

    def valid(self) -> list[Announcement]:
        """What can be passed on now. Both of a contradiction, or the other would believe one of them."""
        now = int(self._wall())
        return [said for known in list(self._known.values()) for said in (known.said, known.rival)
                if said and said.beacon.expiresAt > now]

    def exchange(self, other: "Peer") -> int:
        """Both pass on what they know and is still valid. How much was new to either."""
        return sum(taker.take(said, passed_on=True) == "new"
                   for giver, taker in ((self, other), (other, self)) for said in giver.valid())

    def view(self, board: Iterable[Entry] | None = None) -> list[dict]:
        """What to show. A number without a time would be worth nothing, so each one has its age.

        `board`: the notice board of the chain, which decides whether a listing still exists and what it says.
        Without it, because the chain cannot be reached, everything is shown and nothing may be asked for."""
        now, rows = int(self._wall()), []
        listed = None if board is None else {e.ref: e.listing for e in board if e.state == "active"}
        fleets: dict[tuple[str, str], set[str]] = {}
        for (seller, _, name), known in self._known.items():
            known.over = known.over or known.said.beacon.expiresAt <= now
            if not known.over and not known.said.beacon.withdrawn:
                fleets.setdefault((seller, name), set()).add(known.said.beacon.fleet)
        for (seller, gateway, name), known in sorted(self._known.items()):
            beacon = known.said.beacon
            age = max(0, now - beacon.issuedAt)
            if known.rival or len(fleets.get((seller, name), ())) > 1:  # two fleets could sell one seat twice
                state = "contradictory"
            elif known.over:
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
                "listing": f"{seller}/{name}", "gateway": gateway, "state": state, "age_s": age, "at": beacon.issuedAt,
                "sequence": beacon.sequence, "fleet": beacon.fleet,
                "valid_for_s": 0 if known.over else beacon.expiresAt - now, "seats": beacon.seats or None,
                "free": beacon.free if sure else None,
                "free_within_s": beacon.freeWithin if sure and beacon.freeWithin != UNKNOWN else None,
                "may_ask": listed is not None and state == "fresh" and beacon.free > 0, "source": "seller"})
        return rows


def best(rows: Iterable[dict], listing: str) -> dict | None:
    """The one to go by if several gateways speak for one listing. They share the same seats, so nothing is added up."""
    found = [row for row in rows if row["listing"] == listing]
    return max(found, key=lambda r: (r["state"] == "contradictory", r["state"] == "fresh", r["at"]), default=None)


def capacity(rows: Iterable[dict]) -> dict:
    """Seats that may be asked for now, over all listings. Listings and gateways that use the same seats count once,
    by their newest statement. What is old, unconfirmed or contradictory does not count: it is unknown, not zero."""
    groups: dict[tuple[str, str], dict] = {}
    unknown = set()
    for row in rows:
        of = row["listing"].partition("/")[0], row["fleet"]
        if row["state"] in ("old", "unconfirmed", "contradictory"):
            unknown.add(of)
        elif row["state"] == "fresh" and (of not in groups or (groups[of]["at"], -groups[of]["free"]) < (row["at"], -row["free"])):
            groups[of] = row
    return {"groups": len(groups), "seats": sum(g["seats"] or 0 for g in groups.values()),
            "free": sum(g["free"] for g in groups.values()), "unknown_groups": len(unknown - set(groups))}
