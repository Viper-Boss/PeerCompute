"""The buyer's own limit for what one order can cost it in a dispute, see exposure.py for what is counted.

It stands in a private file next to the orders. Everything that pays from this folder reads it again before each step
towards a payment, so a program that only has a key to one of the local addresses can neither raise it nor go around it.
A file that cannot be read is never taken for "no limit".
"""

import json
import os
import re
from pathlib import Path

from . import exposure
from .exposure import BuyerLimit
from .local import read_private, remove_private, write_private

FILE, VERSION, LONGEST = "loss-limit.json", 1, 500
AMOUNT = r"0|[1-9][0-9]{0,30}"  # base units, as text


class Damaged(ValueError):
    """There is a limit, but nobody knows which. Never quotes the file."""

    def __init__(self):
        super().__init__(f"the file {FILE} is damaged or from a later version; set the limit again")


def load(home: Path) -> BuyerLimit | None:
    """None only if none was set."""
    path = home / FILE
    try:
        if len(text := read_private(path)) > LONGEST:  # deep nesting can even end the program while it is parsed
            raise Damaged
        said = json.loads(text)
        if not isinstance(said, dict) or set(said) != {"version", "most", "silent"}:
            raise Damaged
        if type(said["version"]) is not int or said["version"] != VERSION or type(said["silent"]) is not bool:
            raise Damaged
        if not isinstance(said["most"], str) or not re.fullmatch(AMOUNT, said["most"]):
            raise Damaged
    except FileNotFoundError:
        if os.path.lexists(path):  # a link to nowhere
            raise Damaged from None
        return None
    except (ValueError, OSError, RecursionError):
        raise Damaged from None
    return BuyerLimit(int(said["most"]), said["silent"])


def save(home: Path, limit: BuyerLimit | None) -> None:
    """At once or not at all, also in place of a damaged file. For orders that are not paid yet, from now on."""
    if limit is None:
        remove_private(home / FILE)
        return
    if type(limit.most) is not int or not re.fullmatch(AMOUNT, str(limit.most)):
        raise ValueError("a limit is a whole number of base units, not below 0")
    write_private(home / FILE, json.dumps({"version": VERSION, "most": str(limit.most), "silent": bool(limit.silent)}))


def view(home: Path) -> dict:
    """For the owner's own pages and terminal."""
    try:
        limit, damaged = load(home), False
    except Damaged:
        limit, damaged = None, True
    return {"limit": limit and {"most": str(limit.most), "silent": limit.silent}, "damaged": damaged}


def at_stake(quote) -> dict | None:
    """What an order can cost both sides, for people. None if that cannot be computed."""
    try:
        return exposure.of(quote).view()
    except exposure.Unknown:
        return None


def compare(home: Path, quote) -> dict:
    """An order next to the limit, and what would help if it does not fit. Only shows; `require_buyer` refuses."""
    said = view(home)
    if said["limit"]:
        limit = BuyerLimit(int(said["limit"]["most"]), said["limit"]["silent"])
        try:
            loss = exposure.of(quote).buyer(limit.silent)
            fits = loss <= limit.most
            said["limit"] |= {"loss": str(loss), "fits": fits,
                              "ways": [] if fits else exposure.ways(quote, "buyer", limit.most, limit.silent)}
        except exposure.Unknown:
            said["limit"] |= {"loss": None, "fits": False, "ways": []}
    return {"exposure": at_stake(quote), **said}
