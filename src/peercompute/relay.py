"""The passing on of listings (see discovery.py), connected to the seller's program and to the buyer's hall.

A seller's program adds its signed statements to what `/v0/info` says anyway. The hall takes them from there and passes
them on between three peers, which are objects inside the hall: one in segment A, one in segment B, and the buyer's own,
which is in B and hears of A only through B.

SIMULATED: both segments, the connection between them and the cut are inside this one program. Nothing is sent to
other computers, no port is opened, and no address is learned from a statement: sellers are found on the notice board of
the local test chain, as before. What a statement says never replaces a check before the payment. It can only stop one.
"""

import logging
import sqlite3
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from eth_utils import keccak
from pydantic import ValidationError

from . import market
from .buyer import BuyerError
from .chain import UNREACHABLE, ChainError
from .discovery import FRESH, LONGEST, MAX_AHEAD, Announcement, Peer, announce, best, capacity
from .protocol import NOWHERE

log = logging.getLogger("peercompute.relay")
LOOK_AGAIN = 5  # seconds for which a seller's program believes what it read on the notice board
SAY_AGAIN = 2  # seconds for which the same statement is given to everybody
MOST_AT_ONCE = 20  # statements one seller may hand over
SIDES = ("A", "B")
YOU = "B"


# -- the seller ----------------------------------------------------------------------------------------
class Announcer:
    """What this seller's program says about its own listings. Signed here, valid for a minute at most."""

    def __init__(self, service, *, wall=time.time):
        self._service, self._wall, self._lock = service, wall, threading.Lock()
        self._read_at, self._listed = None, {}  # name -> (text of the listing, revision)
        self._gone: dict[str, tuple[str, int]] = {}  # name -> (text, until when to say that it was withdrawn)
        self._said: tuple[float, bool, list[Announcement]] | None = None

    def look_again(self) -> None:
        """The owner has just changed the notice board."""
        with self._lock:
            self._read_at = self._said = None

    def _read(self, now: float) -> None:
        if self._read_at is not None and 0 <= now - self._read_at < LOOK_AGAIN:
            return
        service = self._service
        here = f"http://127.0.0.1:{service.config.server.public_port}"
        own = {e.listing.name: (e.listing.to_bytes().decode(), e.revision) for e in market.read_board(service.chain)[0]
               if e.state == "active" and e.seller == service.address
               and (e.listing.market, e.listing.url) == (service.escrow, here)}
        for name, (text, _) in self._listed.items():
            if name not in own:
                self._gone[name] = text, int(now) + LONGEST + 2 * MAX_AHEAD
        self._gone = {n: g for n, g in self._gone.items() if n not in own and g[1] > now}
        self._read_at, self._listed = now, own

    def _seats(self) -> tuple[dict, str, str] | None:
        """How full it is, who says so, and which seats are meant: two listings with the same ones count once.
        None if the owner does not publish it."""
        service = self._service
        accepting = service.takes_orders()
        if service.fleet is not None:
            view, gateway = service.fleet.view(), service.fleet.account.address
            fleet = service.fleet.members.digest()
        elif service.config.server.publish_load:
            load, gateway = service._load(accepting), service.address
            shared = load.get("pool")
            both = [load, *([shared] if shared else [])]
            free = max(0, min(n["slots"] - n["running"] - n["reserved"] for n in both))
            view = {"confirmed": True, "seats": (shared or load)["slots"], "free": free,
                    "free_within_s": 0 if free else load["free_within_s"]}
            where = service._pool_id if shared and service._pool_id != NOWHERE else str(service.config.server.public_port)
            if service._slots.card:  # its seats count once for each address that sells on it
                where = service._slots.card.identity()
            fleet = "0x" + keccak(text=f"PeerCompute seats {service.address} {where}").hex()
        else:
            return None
        if view["confirmed"] and not accepting:
            view = {**view, "free": 0, "free_within_s": None}
        return view, gateway, fleet

    def statements(self) -> list[Announcement] | None:
        """None: this seller makes none. Empty: nothing is listed, or the chain cannot be asked."""
        service = self._service
        if not service.chain.fee_bps:
            return None
        with self._lock:  # around the seats, too: a later number must not carry an earlier count
            now = self._wall()
            if (seats := self._seats()) is None:
                return None
            try:
                self._read(now)
            except (ChainError, *UNREACHABLE):
                return []
            view, gateway, fleet = seats
            # Whether it can say anything at all is news at once: nobody shall see an outage that is over, or miss one.
            if self._said and 0 <= now - self._said[0] < SAY_AGAIN and self._said[1] == bool(view["confirmed"]):
                return self._said[2]
            texts = [(text, False) for text, _ in self._listed.values()] + [(text, True) for text, _ in self._gone.values()]
            made = []
            if texts:
                # Counts up over a restart and also if the clock is set back.
                number = max(int(now * 1000), (service.store.setting("announced") or 0) + 1)
                service.store.put("announced", number)
                made = [announce(service.chain.account, service.escrow, gateway, text, number, view, int(now), fleet,
                                 withdrawn=gone) for text, gone in texts[:MOST_AT_ONCE]]
            self._said = now, bool(view["confirmed"]), made
            return made

    def view(self) -> dict:
        """For the owner: what buyers are told right now."""
        said = self.statements()
        if said is None:
            return {"offered": False, "why": "direct" if not self._service.chain.fee_bps else "not published", "listings": []}
        now, found = int(self._wall()), []
        for statement in said:
            b, name = statement.beacon, market.Listing.model_validate_json(statement.listing).name
            found.append({
                "name": name, "revision": self._listed.get(name, (None, None))[1], "withdrawn": bool(b.withdrawn),
                "confirmed": bool(b.confirmed), "at": b.issuedAt, "valid_for_s": max(0, b.expiresAt - now), "seats": b.seats,
                "free": b.free if b.confirmed else None,
                "free_within_s": b.freeWithin if b.confirmed and b.freeWithin < 2**31 else None})
        return {"offered": True, "why": None, "listings": found}


# -- the buyer -----------------------------------------------------------------------------------------
class NotConfirmed(BuyerError):
    """A new order is not placed, because nobody can say for certain that this offer stands. Nothing was paid."""

    def __init__(self, code: str):
        super().__init__(f"the listing is not confirmed: {code}")
        self.code = code


class Relay:
    def __init__(self, home: Path, contracts, *, wall=time.time):
        folder = home / "relay"
        try:
            self.peers = {name: Peer(contracts, wall=wall, path=folder / f"{name.lower()}.sqlite") for name in (*SIDES, "you")}
            self._db = sqlite3.connect(folder / "sides.sqlite", check_same_thread=False, isolation_level=None)
            self._db.execute("CREATE TABLE IF NOT EXISTS sides (seller TEXT PRIMARY KEY, side TEXT NOT NULL)")
        except (sqlite3.DatabaseError, ValidationError):
            # Starting without it could bring back what was withdrawn.
            raise BuyerError(f"what was known about the listings cannot be read; wait a minute, then delete {folder}") from None
        self._sides = dict(self._db.execute("SELECT seller, side FROM sides"))
        self._lock, self.cut, self.unreadable = threading.RLock(), False, 0

    def close(self) -> None:
        with self._lock:
            for peer in self.peers.values():
                peer.close()
            self._db.close()

    def side(self, seller: str) -> str:
        """Made up: sellers go to the two segments in turn, and stay there. Another program over this folder may have been first."""
        with self._lock:
            if seller not in self._sides:
                self._db.execute("INSERT OR IGNORE INTO sides SELECT ?, CASE count(*) % 2 WHEN 0 THEN ? ELSE ? END FROM sides",
                                 (seller, *SIDES))
                [(self._sides[seller],)] = self._db.execute("SELECT side FROM sides WHERE seller=?", (seller,)).fetchall()
            return self._sides[seller]

    def reaches(self, seller: str) -> bool:
        return self.side(seller) == YOU or not self.cut

    def set_cut(self, cut: bool) -> None:
        with self._lock:
            self.cut = cut
            self._pass_on()

    def _pass_on(self) -> None:
        if not self.cut:
            self.peers["A"].exchange(self.peers["B"])
        self.peers["you"].exchange(self.peers[YOU])

    def hear(self, seller: str, info: dict) -> None:
        """What a seller handed to the peer of its own segment. It may only speak for itself."""
        said = info.get("announcements")
        for raw in said[:MOST_AT_ONCE] if isinstance(said, list) else ():
            try:
                statement = Announcement.model_validate(raw)
            except ValidationError:
                statement = None
            if statement is None or statement.beacon.seller != seller:
                self.unreadable += 1
                continue
            self.peers[self.side(seller)].take(statement)

    def look(self, entries: Sequence[market.Entry], infos: Sequence[dict], board: Sequence[market.Entry] | None = None) -> list[dict]:
        """For each entry how it is known, how old that is, and whether a new order may be placed."""
        with self._lock:
            for seller in dict.fromkeys(e.seller for e in entries):
                self.side(seller)
            for entry, info in zip(entries, infos, strict=True):
                self.hear(entry.seller, info)
            self._pass_on()
            rows = self.peers["you"].view(entries if board is None else board)
            return [self._judge(e, info, best(rows, e.ref)) for e, info in zip(entries, infos, strict=True)]

    def _judge(self, entry: market.Entry, info: dict, row: dict | None) -> dict:
        reached = self.reaches(entry.seller)
        view = {"segment": self.side(entry.seller), "reached": reached, "relayed": self.side(entry.seller) != YOU, "simulated": True,
                "source": None, "state": None, "at": None, "age_s": None, "valid_for_s": None, "seats": None, "free": None,
                "free_within_s": None}
        if row:
            view |= {k: row[k] for k in ("state", "at", "age_s", "valid_for_s", "seats", "free", "free_within_s")} | {"source": "statement"}
        if not reached:
            why = "cut off"
        elif info.get("announcements") is None:  # an earlier program, or an owner who does not publish the load
            why = None if info else "unreachable"
            view |= {"source": "direct", "state": None, "at": None, "age_s": None, "valid_for_s": None, "seats": None, "free": None,
                     "free_within_s": None} if info else {}
        else:
            why = None if row and row["state"] == "fresh" else row["state"] if row else "no statement"
        return view | {"may_order": why is None, "why": why}

    def require(self, service, entry: market.Entry) -> None:
        """Right before anything binding. Asks the seller again and raises unless its statement is new and fits."""
        info = service.info(entry.listing.url, timeout=3) if self.reaches(entry.seller) else {}
        [found] = self.look([entry], [info])
        if not found["may_order"]:
            raise NotConfirmed(found["why"])

    def summary(self, board: Sequence[market.Entry]) -> dict:
        with self._lock:
            # Seats nobody can be asked for now are unknown, however new the last statement is.
            rows = [r if self.reaches(r["listing"].partition("/")[0]) or r["state"] != "fresh" else r | {"state": "old"}
                    for r in self.peers["you"].view(board)]
            sides = [self.side(s) for s in dict.fromkeys(e.seller for e in board if e.state == "active")]
            refused: dict[str, int] = {"unreadable": self.unreadable} if self.unreadable else {}
            for peer in self.peers.values():
                for why, count in peer.refused.items():
                    refused[why] = refused.get(why, 0) + count
            return {"simulated": True, "cut": self.cut, "you": YOU, "sellers": {s: sides.count(s) for s in SIDES},
                    "capacity": capacity(rows), "refused": refused, "fresh_for_s": FRESH}
