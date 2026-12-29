"""Nodes of sellers: ids that last, declared configurations with the time they applied, and shared hardware.

A declaration is the seller's own claim. It is bound to orders so that it can be looked up later, not because it
has been verified. Orders made before nodes existed can only be attributed to a seller; no node is guessed.
"""

import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from eth_utils import keccak
from pydantic import Field, ValidationError

from .chain import ChainError, NodeMarketChain
from .config import ProviderConfig
from .local import LockedError, file_lock, hold_lock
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


class Pool:
    """What hardware can do at a time, shared by every provider on this computer that uses the same folder.

    One lock file for each inference. The system frees them if a program dies. Whoever looks or takes holds
    the guard, so that looking never makes the pool seem full to somebody else.
    """

    def __init__(self, folder: Path, limit: int):
        self.folder, self.limit = folder, limit

    def _free(self) -> list[int]:
        """Locks all free slots."""
        held = []
        for number in range(self.limit):
            with suppress(LockedError):
                held.append(hold_lock(self.folder / f"slot-{number}"))
        return held

    def used(self) -> int:
        """If nobody can tell, the pool counts as full."""
        try:
            with file_lock(self.folder / "guard", wait=5):
                held = self._free()
                for handle in held:
                    os.close(handle)
        except (LockedError, OSError):
            return self.limit
        return self.limit - len(held)

    def acquire(self) -> int | None:
        try:
            with file_lock(self.folder / "guard", wait=5):
                held = self._free()
                for handle in held[1:]:
                    os.close(handle)
        except (LockedError, OSError):
            return None
        return held[0] if held else None

    def release(self, handle: int) -> None:
        os.close(handle)


def pool(config: ProviderConfig) -> Pool | None:
    node = config.node
    return Pool(node.pool_folder.resolve(), node.pool_concurrency) if node and node.pool_folder else None
