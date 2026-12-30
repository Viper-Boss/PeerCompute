"""Where the programs that use one wallet on this computer line up, so that no two of them write a transaction at the same moment.

Two programs may use the same key: two halls on one folder, or on two folders with a copy of the key. The node counts the
transactions of an account, and an allowance is one number for each contract. Whoever reads either of them and acts on it has to be
alone meanwhile. The files here are only locks: their names are digests and they are empty.

This reaches the programs of one user on one computer that know about it. If the folder cannot be used, everything goes on without
it: whoever comes too late is then refused by the node, see chain.Conflict. The desk makes that rare, it is not what prevents harm.
"""

import hashlib
import logging
import os
from pathlib import Path

from .local import LockedError, hold_lock

log = logging.getLogger("peercompute.desk")
NUMBER, ALLOWANCE = 20, 60  # seconds that somebody waits here at the most


def folder() -> Path:
    return Path(os.environ.get("PEERCOMPUTE_WALLETS") or Path.home() / ".peercompute" / "wallets")


def take(what: str, address: str, contract: str = "", *, wait: float) -> int | None:
    """Alone until the handle is closed, or this program ends. None: there is no desk. Raises LockedError if it takes too long."""
    name = hashlib.sha256(f"{address}{contract}".lower().encode()).hexdigest()[:40]
    try:
        return hold_lock(folder() / f"{name}.{what}", wait, strict=True, pause=0.01)
    except LockedError:
        raise
    except (OSError, RuntimeError) as error:  # RuntimeError: this user has no home folder
        log.debug("no lock for the wallet: %s", type(error).__name__)
        return None


def leave(handle: int | None) -> None:
    if handle is not None:
        os.close(handle)
