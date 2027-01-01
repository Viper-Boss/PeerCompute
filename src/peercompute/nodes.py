"""Nodes of sellers: ids that last, declared configurations with the time they applied, and shared hardware.

A declaration is the seller's own claim. It is bound to orders so that it can be looked up later, not because it
has been verified. Orders made before nodes existed can only be attributed to a seller; no node is guessed.
"""

import json
import os
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from eth_utils import keccak
from pydantic import Field, ValidationError

from .chain import ChainError, NodeMarketChain
from .config import ProviderConfig
from .local import LockedError, file_lock, hold_lock, read_private, write_private
from .protocol import Binding, Message, _canonical

Text = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,59}$")]


class Hardware(Message):
    """What is published about a node. Limited to a few plain fields, so that nothing private slips in."""

    version: Literal[1] = 1
    gpu: Text
    gpu_count: Annotated[int, Field(ge=0, le=1024, strict=True)]
    vram_gb: Annotated[int, Field(ge=0, le=100_000, strict=True)]
    engine: Text
    pool_concurrency: Annotated[int, Field(ge=1, le=64, strict=True)]

    @classmethod
    def of(cls, config: ProviderConfig) -> "Hardware":
        return cls(**{name: getattr(config.node, name) for name in cls.model_fields if name != "version"})

    def to_bytes(self) -> bytes:
        return _canonical(self.model_dump())


@dataclass(frozen=True)
class Version:
    """One configuration of a node, valid from `since` to just before `until` (None: still valid)."""

    node: str
    seller: str
    version: int
    pool: str
    since: int
    until: int | None
    hardware: Hardware | None  # None if the seller published something unreadable


def read_nodes(chain: NodeMarketChain, block: int | None = None) -> dict[str, list[Version]]:
    """All versions of all nodes, oldest first, rebuilt from the events."""
    found: dict[str, dict[int, tuple]] = {}
    for log in chain.logs(chain.height() if block is None else block, chain.nodes.events.Configured):
        args = log["args"]
        found.setdefault("0x" + bytes(args["node"]).hex(), {})[args["version"]] = (
            args["seller"], "0x" + bytes(args["pool"]).hex(), args["since"], _hardware(args["data"]))
    return {
        node: [Version(node, seller, number, pool, since, versions[number + 1][2] if number + 1 in versions else None,
                       hardware)
               for number, (seller, pool, since, hardware) in sorted(versions.items())]
        for node, versions in found.items()
    }


def _hardware(data: bytes) -> Hardware | None:
    try:
        return Hardware.model_validate_json(data)
    except (ValidationError, ValueError):
        return None


def read_bindings(chain: NodeMarketChain, block: int | None = None) -> dict[str, tuple[Binding, str]]:
    """Which node, configuration and pool each order was sold for: order id -> (binding, pool)."""
    return {
        "0x" + bytes(log["args"]["orderId"]).hex(): (
            Binding(node="0x" + bytes(log["args"]["node"]).hex(), version=log["args"]["version"]),
            "0x" + bytes(log["args"]["pool"]).hex())
        for log in chain.logs(chain.height() if block is None else block, chain.escrow.events.Bound)
    }


# -- for the seller ---------------------------------------------------------------------------------
def _needed(config: ProviderConfig):
    if config.node is None:
        raise ChainError("the configuration has no [node] section")
    return config.node


def _registered(chain: NodeMarketChain, config: ProviderConfig) -> tuple[str, Version | None, bool]:
    """Node id, its current version, and whether that says what the configuration says."""
    wanted = _needed(config)
    node = chain.node_id(wanted.id)
    current = read_nodes(chain).get(node, [None])[-1]
    pool = "0x" + bytes(chain.nodes.functions.poolId(chain.account.address, keccak(text=wanted.pool)).call()).hex()
    return node, current, current is not None and (current.pool, current.hardware) == (pool, Hardware.of(config))


def register(chain: NodeMarketChain, config: ProviderConfig) -> dict:
    """Publish the declared configuration as a new version, unless the current one says the same."""
    node, current, same = _registered(chain, config)
    if same:
        return {"node": node, "version": current.version, "pool": current.pool, "changed": False}
    version = current.version + 1 if current else 1
    tx = chain.configure(config.node.id, config.node.pool, version, Hardware.of(config).to_bytes())
    return {"node": node, "version": version, "pool": chain.node(node).pool, "changed": True, "tx": tx}


def current_binding(chain: NodeMarketChain, config: ProviderConfig) -> Binding:
    node, current, same = _registered(chain, config)
    if not same:
        raise ChainError("the published configuration of this node is missing or differs from the file;"
                         " run `market register` first")
    return Binding(node=node, version=current.version)


UNREADABLE = (LockedError, OSError, ValueError, KeyError, TypeError, AttributeError)


class Pool:
    """What hardware can do at a time, shared by every provider on this computer that uses the same folder.

    One lock file for each inference. The system frees them if a program dies. Whoever looks or takes holds
    the guard, so that looking never makes the pool seem full to somebody else.

    Slots kept for buyers who are about to pay stand in `state.json` with the time at which they end, so they
    outlive a restart and nobody has to clean up. It also says until when each inference can last at most.
    """

    def __init__(self, folder: Path, limit: int, clock=lambda: time.time()):
        self.folder, self.limit, self._clock = folder, limit, clock

    def _read(self) -> tuple[dict[str, int], dict[str, int]]:
        try:
            state = json.loads(read_private(self.folder / "state.json"))
        except FileNotFoundError:
            return {}, {}
        holds, runs = state["holds"], state["runs"]
        if any(type(at) is not int for at in (*holds.values(), *runs.values())):
            raise ValueError("damaged")
        return {key: at for key, at in holds.items() if at > self._clock()}, runs

    def _write(self, holds: dict, runs: dict) -> None:
        write_private(self.folder / "state.json", json.dumps({"holds": holds, "runs": runs}))

    @contextmanager
    def _look(self):
        """Free slots (locked meanwhile), reservations, ends of runs. Handles left in the list are closed after."""
        with file_lock(self.folder / "guard", wait=5):
            free = self._free()
            try:
                yield (free, *self._read())
            finally:
                for _, handle in free:
                    os.close(handle)

    def _free(self) -> list[tuple[int, int]]:
        """Locks all free slots."""
        held = []
        for number in range(self.limit):
            with suppress(LockedError):
                held.append((number, hold_lock(self.folder / f"slot-{number}")))
        return held

    def state(self) -> tuple[int, int, int | None]:
        """Running, reserved, and when the next slot becomes free at the latest, as far as known.
        If nobody can tell, the pool counts as full."""
        try:
            with self._look() as (free, holds, runs):
                numbers = {number for number, _ in free}
                ends = [at for number, at in runs.items() if int(number) not in numbers] + list(holds.values())
                return self.limit - len(free), len(holds), min(ends, default=None)
        except UNREADABLE:
            return self.limit, 0, None

    def active_holds(self, max_entries: int | None = None) -> tuple[dict[str, int], int | None] | None:
        """Unexpired holds currently in the shared pool: (holds, overflow_until), or None if unreadable.

        When `max_entries` is set and more entries exist, returns the first `max_entries` entries
        together with the latest expiry among the uninspected entries so callers stay bounded.
        """
        try:
            with self._look() as (_, holds, _):
                if max_entries is not None and len(holds) > max_entries:
                    items = list(holds.items())
                    return dict(items[:max_entries]), max(at for _, at in items[max_entries:])
                return dict(holds), None
        except UNREADABLE:
            return None

    def used(self) -> int:
        return self.state()[0]

    def reserve(self, key: str, until: int) -> bool:
        """Keep one slot for `key`. Repeating it changes nothing."""
        try:
            with self._look() as (free, holds, runs):
                if key in holds:
                    return True
                if len(free) <= len(holds) or not self._may_hold(key, until, holds, runs, free):
                    return False
                self._write({**holds, key: until}, runs)
                return True
        except UNREADABLE:
            return False

    def prolong(self, key: str, expected_until: int, until: int) -> bool:
        """Change only the matching hold, without freeing its seat while payment is confirming."""
        try:
            with self._look() as (_, holds, runs):
                if holds.get(key) != expected_until:
                    return False
                holds[key] = until
                self._write(holds, runs)
                return True
        except UNREADABLE:
            return False

    def cancel(self, key: str, expected_until: int | None = None) -> bool:
        """Remove this hold from the shared pool. True once confirmed absent or superseded; False if unreadable."""
        try:
            with self._look() as (_, holds, runs):
                current = holds.get(key)
                if current is None or (expected_until is not None and current != expected_until):
                    return True
                holds.pop(key)
                self._write(holds, runs)
                return True
        except UNREADABLE:
            return False

    def acquire(self, key: str | None = None, until: int | None = None) -> int | None:
        """A slot to compute in now, using up the reservation of `key` if there is one."""
        try:
            with self._look() as (free, holds, runs):
                holds.pop(key, None)
                if len(free) <= len(holds) or not self._may_run(key, until, holds, runs, free):
                    return None
                number, handle = free[0]
                runs = {n: at for n, at in runs.items() if int(n) != number} | ({str(number): until} if until else {})
                self._write(holds, runs)
                free.pop(0)
                return handle
        except UNREADABLE:
            return None

    def release(self, handle: int) -> None:
        os.close(handle)

    # For hardware on which not only the number of slots matters, see `card.CardPool`. Called under the guard.
    def _may_hold(self, key: str, until: int, holds: dict, runs: dict, free: list) -> bool:
        return True

    def _may_run(self, key: str | None, until: int | None, holds: dict, runs: dict, free: list) -> bool:
        return True


def pool(config: ProviderConfig) -> Pool | None:
    node = config.node
    return Pool(node.pool_folder.resolve(), node.pool_concurrency) if node and node.pool_folder else None
