"""One pool of seats behind several machines of a seller: a seat is sold only if most of them agree that it is free.

Every machine votes, and promises a seat to one order at a time. More than half of all machines, not of those that can
be reached, have to promise. Two such majorities always share a machine, so one seat can never go to two orders, also
if the machines are split into parts that cannot see each other. The part without a majority sells nothing. If nobody
has a majority, nobody sells.

A claim covers the whole life an order can have, from the reservation to its last delivery deadline. So nothing has to
be renewed while the machines cannot reach each other, and a machine that vanishes blocks its seats only until then.
Clocks may differ by MAX_SKEW: a voter keeps a promise for so much longer, a gateway trusts it for so much shorter.

This protects against mistakes, crashes and lost connections among machines of ONE seller. It is no protection against
a seller who runs all of them and wants to sell twice.

SIMULATED: the machines are objects in one program and `Wires` is no network. There is no other transport here.
"""

import json
import logging
import random
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

from eth_utils import keccak
from pydantic import Field, model_validator

from .protocol import Address, Message, ProtocolError, SeatClaim, SeatVote, Signature, digest, require_signer, sign

log = logging.getLogger("peercompute.fleet")
MAX_SKEW = 5
LONGEST_CLAIM = 2 * 86400  # no order lives longer than a quote (1 hour) and a delivery window (1 day)
ATTEMPTS = 4
VIEW_SECONDS = 2  # how long an answer about the free seats is used again


class Unreachable(ConnectionError):
    """No answer. The request may still have arrived."""


class NoMajority(RuntimeError):
    """Nobody can say for certain which seats are free."""


class Members(Message):
    """Who has a vote. Fixed: another membership is another fleet, whose votes do not count here."""

    seller: Address
    seats: int = Field(ge=1, le=64)
    machines: tuple[Address, ...] = Field(min_length=1, max_length=15)

    @model_validator(mode="after")
    def _distinct(self):
        if len(set(self.machines)) != len(self.machines):
            raise ValueError("a machine is named twice")
        return self

    def digest(self) -> str:
        said = json.dumps([self.seller, self.seats, sorted(self.machines)], separators=(",", ":"))
        return "0x" + keccak(text="PeerCompute fleet " + said).hex()

    @property
    def majority(self) -> int:
        return len(self.machines) // 2 + 1


class SeatProof(Message):
    """What a buyer can check before paying: most machines of the fleet promised this seat to this very order."""

    members: Members
    signature: Signature  # of the seller, under the claim: "these are my machines"
    claim: SeatClaim
    votes: tuple[tuple[SeatVote, Signature], ...] = Field(max_length=15)


def check_proof(proof: SeatProof, escrow: str, order_id: str, seller: str, until: int) -> None:
    """Raises ProtocolError unless enough machines promised one seat to this order at least until then."""
    claim, members = proof.claim, proof.members
    for problem, bad in (
        ("another order", claim.orderId != order_id),
        ("another fleet", members.seller != seller or claim.fleet != members.digest()),
        ("a seat that does not exist", claim.seat >= members.seats),
        ("too short a time", claim.until - MAX_SKEW < until),
    ):
        if bad:
            raise ProtocolError(f"the promise of a seat is for {problem}")
    require_signer(claim, escrow, proof.signature, seller)
    named, voters = digest(claim, escrow), set()
    for vote, signature in proof.votes:
        if vote.claim != named or vote.voter not in members.machines:
            raise ProtocolError("a vote for something else")
        require_signer(vote, escrow, signature, vote.voter)
        voters.add(vote.voter)
    if len(voters) < members.majority:
        raise ProtocolError(f"only {len(voters)} of {len(members.machines)} machines promised the seat")


# -- the machines ------------------------------------------------------------------------------------
class Voter:
    """The memory of one machine: what it promised to whom. On disk before the promise is given.

    A machine that lost its memory must not vote until everything it may have promised is over. So a new file votes
    only after LONGEST_CLAIM, unless `founding` says that this fleet has never sold anything.
    """

    def __init__(self, path: Path, members: Members, escrow: str, account, *, wall=time.time, founding: bool = False):
        if account.address not in members.machines:
            raise ValueError("this machine is no member of the fleet")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.members, self.escrow, self.account, self._wall = members, escrow, account, wall
        self._fleet = members.digest()
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS promised (seat INTEGER PRIMARY KEY, claim TEXT NOT NULL,"
                         " order_id TEXT NOT NULL, gateway TEXT NOT NULL, until INTEGER NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS ended (claim TEXT PRIMARY KEY, until INTEGER NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS about (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        silent = 0 if founding else int(wall()) + LONGEST_CLAIM + 2 * MAX_SKEW
        self._db.execute("INSERT OR IGNORE INTO about VALUES ('fleet', ?), ('silent_until', ?)", (self._fleet, str(silent)))
        about = dict(self._db.execute("SELECT name, value FROM about"))
        if about["fleet"] != self._fleet:
            self._db.close()
            raise ValueError("this memory belongs to another membership")
        self._silent_until = int(about["silent_until"])

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _now(self) -> int:
        now = int(self._wall())
        if now < self._silent_until:
            raise NoMajority("this machine has lost its memory and does not vote yet")
        return now

    def vote(self, claim: SeatClaim, signature: str) -> tuple[SeatVote, str] | None:
        """None if the seat is promised to somebody else. Asking again for the same claim gives the same vote."""
        now = self._now()
        if claim.fleet != self._fleet or claim.gateway not in self.members.machines or claim.seat >= self.members.seats:
            raise ProtocolError("a claim for another fleet")
        require_signer(claim, self.escrow, signature, claim.gateway)
        if not now < claim.until + MAX_SKEW or claim.until > now + LONGEST_CLAIM + MAX_SKEW:
            raise ProtocolError("a claim that is over, or for too long")
        named = digest(claim, self.escrow)
        with self._lock:
            if self._db.execute("SELECT 1 FROM ended WHERE claim=?", (named,)).fetchone():
                return None  # given back already: this request was late
            self._db.execute(
                "INSERT INTO promised VALUES (?,?,?,?,?) ON CONFLICT(seat) DO UPDATE SET claim=excluded.claim,"
                " order_id=excluded.order_id, gateway=excluded.gateway, until=excluded.until WHERE until + ? <= ?",
                (claim.seat, named, claim.orderId, claim.gateway, claim.until, MAX_SKEW, now))
            held = self._db.execute("SELECT claim FROM promised WHERE seat=?", (claim.seat,)).fetchone()[0]
        if held != named:
            return None
        vote = SeatVote(claim=named, voter=self.account.address)
        return vote, sign(vote, self.escrow, self.account)

    def end(self, claim: SeatClaim, signature: str) -> bool:
        """The gateway needs the seat no more. Remembered, so that a late copy of the claim cannot take it again."""
        require_signer(claim, self.escrow, signature, claim.gateway)
        named, now = digest(claim, self.escrow), int(self._wall())
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO ended VALUES (?,?)", (named, claim.until))
            self._db.execute("DELETE FROM promised WHERE claim=?", (named,))
            self._db.execute("DELETE FROM ended WHERE until + ? <= ?", (2 * MAX_SKEW, now))
        return True

    def seats(self) -> dict[int, int]:
        """Promised seats and until when. No order and no gateway is named."""
        now = self._now()
        with self._lock:
            return dict(self._db.execute("SELECT seat, until FROM promised WHERE until + ? > ?", (MAX_SKEW, now)))


class Wires:
    """SIMULATED connections between machines in this one program, in segments that can be cut off from each other.

    `lose_answers` counts requests that arrive but whose answer does not come back. `record` keeps what was sent, to
    deliver it once more later.
    """

    def __init__(self):
        self.machines: dict[str, Voter] = {}
        self.segment: dict[str, str] = {}
        self.cut = False
        self.down: set[str] = set()
        self.lose_answers = 0
        self.record: list[tuple[str, str, tuple]] | None = None
        self._lock = threading.Lock()

    def add(self, voter: Voter, segment: str) -> None:
        self.machines[voter.account.address] = voter
        self.segment[voter.account.address] = segment

    def reaches(self, a: str, b: str) -> bool:
        return not {a, b} & self.down and (a == b or not self.cut or self.segment[a] == self.segment[b])

    def call(self, sender: str, to: str, what: str, *args):
        if not self.reaches(sender, to):
            raise Unreachable(what)
        if self.record is not None:
            self.record.append((to, what, args))
        said = getattr(self.machines[to], what)(*args)
        with self._lock:
            lost = self.lose_answers > 0 and sender != to
            self.lose_answers -= lost
        if lost or not self.reaches(sender, to):
            raise Unreachable(what)
        return said


# -- selling seats -----------------------------------------------------------------------------------
class Gateway:
    """The part of one machine that sells. Its own claims are on disk, so a restart neither loses nor repeats one."""

    def __init__(self, path: Path, members: Members, escrow: str, account, seller, wires: Wires, *, wall=time.time):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.members, self.escrow, self.account, self.seller, self.wires = members, escrow, account, seller, wires
        self._wall, self._lock, self._seen = wall, threading.RLock(), None
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        # `proof` is empty until most machines agreed; `over`: to be given back, until every machine has heard it.
        self._db.execute("CREATE TABLE IF NOT EXISTS claims (nonce TEXT PRIMARY KEY, order_id TEXT NOT NULL, claim TEXT NOT NULL,"
                         " signature TEXT NOT NULL, until INTEGER NOT NULL, proof TEXT, over INTEGER NOT NULL DEFAULT 0)")
        self._db.execute("UPDATE claims SET over=1 WHERE proof IS NULL")  # interrupted by a crash

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _ask(self, what: str, *args) -> dict[str, object]:
        """Answers of the machines that gave one, always asked in the same order: whoever comes first there wins."""
        found = {}
        for machine in sorted(self.members.machines):
            try:
                found[machine] = self.wires.call(self.account.address, machine, what, *args)
            except (Unreachable, NoMajority):
                continue
        return found

    def _taken(self) -> dict[int, int]:
        """Seats that any reachable machine has promised. NoMajority if too few can be asked."""
        answers = self._ask("seats")
        if len(answers) < self.members.majority:
            raise NoMajority(f"{len(answers)} of {len(self.members.machines)} machines answer")
        taken: dict[int, int] = {}
        for promised in answers.values():
            for seat, until in promised.items():
                taken[seat] = max(until, taken.get(seat, 0))
        return taken

    def ready(self) -> bool:
        """Whether a new order could be promised a seat for certain. Without a majority there must be none."""
        try:
            self._taken()
        except NoMajority:
            return False
        return True

    def proof(self, order_id: str) -> SeatProof | None:
        with self._lock:
            row = self._db.execute("SELECT proof FROM claims WHERE order_id=? AND over=0 AND proof IS NOT NULL AND until - ? > ?",
                                   (order_id, MAX_SKEW, int(self._wall()))).fetchone()
        return SeatProof.model_validate_json(row[0]) if row else None

    def take(self, order_id: str, until: int) -> SeatProof | None:
        """One seat for this order until then. None if all are taken, NoMajority if nobody can say for certain."""
        with self._lock:
            if (known := self.proof(order_id)) and known.claim.until >= until + MAX_SKEW:
                return known
            self.give_back(order_id)  # one that is too short: never two seats for one order
            for attempt in range(ATTEMPTS):
                free = set(range(self.members.seats)) - set(self._taken())
                for seat in sorted(free):
                    if made := self._claim(seat, order_id, until + MAX_SKEW):
                        self._seen = None
                        return made
                if not free:
                    break
                # Several asked at the same moment and nobody got most of the votes. All gave them back.
                time.sleep(random.uniform(0, 0.03) * (attempt + 1))
            if self.ready():
                return None
            raise NoMajority("connections were lost while asking")

    def _claim(self, seat: int, order_id: str, until: int) -> SeatProof | None:
        claim = SeatClaim(fleet=self.members.digest(), seat=seat, orderId=order_id, gateway=self.account.address, until=until,
                          nonce="0x" + secrets.token_hex(32))
        signature = sign(claim, self.escrow, self.account)
        self._db.execute("INSERT INTO claims (nonce, order_id, claim, signature, until) VALUES (?,?,?,?,?)",
                         (claim.nonce, order_id, claim.model_dump_json(), signature, until))
        votes = tuple(v for v in self._ask("vote", claim, signature).values() if v)
        if len(votes) >= self.members.majority:
            proof = SeatProof(members=self.members, claim=claim, votes=votes, signature=sign(claim, self.escrow, self.seller))
            self._db.execute("UPDATE claims SET proof=? WHERE nonce=?", (proof.model_dump_json(), claim.nonce))
            return proof
        self._db.execute("UPDATE claims SET over=1 WHERE nonce=?", (claim.nonce,))
        self.tidy()
        return None

    def give_back(self, order_id: str) -> None:
        with self._lock:
            if self._db.execute("UPDATE claims SET over=1 WHERE order_id=? AND over=0", (order_id,)).rowcount:
                self.tidy()

    def keep_only(self, needed: set[str]) -> None:
        """Give back the seats of all other orders, and tell machines that could not be reached before."""
        with self._lock:
            for (order_id,) in self._db.execute("SELECT DISTINCT order_id FROM claims WHERE over=0").fetchall():
                if order_id not in needed:
                    self._db.execute("UPDATE claims SET over=1 WHERE order_id=?", (order_id,))
            self.tidy()

    def tidy(self) -> None:
        """Claims that are over are forgotten once every machine knows, or once no machine can hold them any more."""
        with self._lock:
            self._seen = None
            now = int(self._wall())
            for nonce, claim, signature, until in self._db.execute(
                    "SELECT nonce, claim, signature, until FROM claims WHERE over=1").fetchall():
                heard = self._ask("end", SeatClaim.model_validate_json(claim), signature)
                if len(heard) == len(self.members.machines) or until + 2 * MAX_SKEW <= now:
                    self._db.execute("DELETE FROM claims WHERE nonce=?", (nonce,))
            self._db.execute("UPDATE claims SET over=1 WHERE until + ? <= ?", (2 * MAX_SKEW, now))

    def view(self) -> dict:
        """For both sides. Without a majority the number of free seats is unknown, not zero and not the last one."""
        with self._lock:
            now = self._wall()
            if self._seen is None or not 0 <= now - self._seen["at"] < VIEW_SECONDS:
                self._seen = {"at": now, "said": self._look(int(now))}
            return self._seen["said"]

    def _look(self, now: int) -> dict:
        machines, said = self.members.machines, {
            "seats": self.members.seats, "taken": None, "free": None, "free_within_s": None, "confirmed": False,
            "machines": len(self.members.machines), "needed": self.members.majority, "as_of": now, "simulated": True}
        said["answering"] = sum(self.wires.reaches(self.account.address, m) for m in machines)
        try:
            taken = self._taken()
        except NoMajority:
            return said
        free = self.members.seats - len(taken)
        return said | {"taken": len(taken), "free": free, "confirmed": True,
                       "free_within_s": 0 if free else max(1, min(taken.values()) + MAX_SKEW - now)}


class SimulatedFleet:
    """A whole fleet in this program, for the demonstration and the tests: `machines` voters in two segments."""

    def __init__(self, home: Path, seller, escrow: str, *, seats: int, machines: int = 3, here: int | None = None,
                 wall: Callable[[], float] = time.time):
        from .local import load_or_create_key  # writes a test key for each machine

        keys = [load_or_create_key(home / f"machine-{n + 1}") for n in range(machines)]
        members = Members(seller=seller.address, seats=seats, machines=tuple(k.address for k in keys))
        self.home, self.seller, self.escrow, self.members, self.keys = home, seller, escrow, members, keys
        self.wires, self._wall = Wires(), wall
        founding = not any((home / f"machine-{n + 1}" / "votes.sqlite").exists() for n in range(machines))
        # Segment A has the majority unless `here` says otherwise; an even number is split in half.
        in_a = machines // 2 + machines % 2 if here is None else here
        for n, key in enumerate(keys):
            voter = Voter(home / f"machine-{n + 1}" / "votes.sqlite", members, escrow, key, wall=wall, founding=founding)
            self.wires.add(voter, "A" if n < in_a else "B")

    def gateway(self, machine: int = 0) -> Gateway:
        return Gateway(self.home / f"machine-{machine + 1}" / "claims.sqlite", self.members, self.escrow, self.keys[machine],
                       self.seller, self.wires, wall=self._wall)

    def close(self) -> None:
        for voter in self.wires.machines.values():
            voter.close()
