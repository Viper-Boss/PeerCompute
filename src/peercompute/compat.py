"""What a seller can do, in which versions, and which one both sides know.

`/v0/info` names them under `capabilities`, for example {"quote": [1, 2], "metered": [1]}. Sellers of earlier versions
do not have that field; what they offer is read from the fields they do have. The list itself is not signed. It
only decides what is asked for: everything that is paid is signed under a type of its own, for a contract of its
own, so a wrong list can make a trade fail, but never turns one kind of order into another.
"""

from .protocol import PROTOCOL, ProtocolError

# quote 1: one price for one answer. 2: the same with the ground for a price that follows a rule.
# reservation: a slot is kept before the payment. bid: asking for a lower price. metered: paid by use, streamed.
# staged: the same, confirmed by the buyer in steps, for a contract of its own.
KNOWN = {"quote": (1, 2), "reservation": (1,), "bid": (1,), "metered": (1,), "staged": (1,)}


class Incompatible(ProtocolError):
    """Nothing was asked for and nothing was paid."""


def announce(*, priced: bool, metered: bool, staged: bool = False) -> dict[str, list[int]]:
    return {"quote": [1, 2] if priced else [1], "reservation": [1], **({"bid": [1]} if priced else {}),
            **({"metered": [1]} if metered else {}), **({"staged": [1]} if staged else {})}


def offered(info: dict) -> dict[str, tuple[int, ...]]:
    if info.get("protocol") != PROTOCOL:
        raise Incompatible("the seller speaks another protocol")
    found = {"quote": (1, 2) if info.get("pricing") else (1,), **({"reservation": (1,)} if info.get("reservations") else {}),
             **({"bid": (1,)} if info.get("pricing") else {}), **({"metered": (1,)} if info.get("metered") else {})}
    if (said := info.get("capabilities")) is None:
        return found  # before this field existed
    if not isinstance(said, dict) or len(said) > 50 or not all(
            isinstance(v, list) and 0 < len(v) <= 50 and all(type(n) is int and n > 0 for n in v) for v in said.values()):
        raise Incompatible("the seller's list of capabilities is unreadable")
    if any((name in said) != bool(info.get(name)) for name in ("metered", "staged")):
        raise Incompatible("the seller's list of capabilities contradicts its terms")
    return {name: tuple(versions) for name, versions in said.items()}


def agree(info: dict, name: str) -> int | None:
    """The newest version that both know. None if the seller has nothing of the kind.

    Only versions that this program does not know are an error of their own: whoever asked for this capability must
    hear that, instead of getting something else in its place.
    """
    versions = offered(info).get(name)
    if versions is None:
        return None
    if not (common := set(versions) & set(KNOWN[name])):
        raise Incompatible(f"no common version of `{name}`: the seller has {sorted(versions)}, this program {list(KNOWN[name])}")
    return max(common)


def describe(info: dict) -> dict:
    """For people: every capability of either side and what comes of it."""
    theirs, view = offered(info), {}
    for name in sorted(set(theirs) | set(KNOWN))[:60]:
        both = set(theirs.get(name, ())) & set(KNOWN.get(name, ()))
        view[name] = {"seller": list(theirs.get(name, ())), "here": list(KNOWN.get(name, ())), "agreed": max(both, default=None)}
    return {"protocol": PROTOCOL, "announced": "capabilities" in info, "capabilities": view}
