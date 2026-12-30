"""Makes interop/loss-samples.json: what an order can cost either side, for every program that computes it.

  uv run python tests/loss_samples.py

Nothing here comes from src/peercompute or from the programs for Node. The numbers follow from the rules of settlement in
contracts/src: `charge`, `rejected` and `worst` of scripts/limit_nodes.py, and below the same search for each part of an order.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "interop" / "loss-samples.json"
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

from limit_nodes import charge, rejected

SAFE, TOP, WIDEST = 2**53 - 1, 2**64 - 1, 2**256 - 1  # exact in JavaScript, uint64, uint256
LONGEST = 10**31 - 1  # the largest limit
UNIT = json.loads((ROOT / "interop" / "vectors.json").read_text(encoding="utf-8"))["unit"]
ABOUT = {
    "what": "Orders with invented prices and what each can cost its buyer and its seller because of what the other side says. In base units. "
            "It says nothing about the model or about how good an answer is.",
    "made_by": "tests/loss_samples.py, from the rules of settlement in contracts/src",
    "numbers": "A whole number above 2^53 - 1 stands as {\"int\": \"digits\"}, because many programs read JSON numbers as floating point and round them. "
               "Put the number itself in its place, with a parser that keeps every digit. Amounts in `expected` and in limits are text, as the programs write them.",
    "quotes": "`quote` has only what the loss follows from. `others` are the remaining fields of every quote; the loss does not depend on them.",
    "one_unit_above": "The bound after a confirmation is rounded up, so it can be one unit above the largest loss that is possible. "
                      "Both programs must say the same number, and `possible` is the true one then.",
}


# -- the rule ---------------------------------------------------------------------------------------------
def last_step(asked: int, most: int, step: int, prices: tuple[int, int]) -> int:
    """The most that one more step after a confirmation can add to the price, by trying. A confirmation of no characters counts, too."""
    small = asked * most <= 10**5
    longest = min(step, most)
    # Only the last three digits of what came before matter for the rounding, if a shorter step is never dearer.
    assert small or prices[1] >= 1000
    questions = range(min(asked, 1), asked + 1) if small else range(min(asked, 1), min(asked, 1000) + 1)
    before = range(most + 1) if small else range(min(most - longest, 1000) + 1)
    return max(charge(n, min(c + longest, most), prices) - charge(n, c, prices) for n in questions for c in before)


def part(worth: int) -> dict[str, str]:
    """`worth`: what the seller says beyond what is agreed on."""
    paid = rejected(worth, 0)
    return {"buyer_objects": str(paid), "buyer_silent": str(worth), "seller": str(worth - paid), "seller_if_buyer_silent": "0"}


def expected(kind: str, q: dict) -> tuple[dict, dict | None]:
    """The same JSON as the programs give, and what is really possible after a confirmation if that is less."""
    if kind == "fixed":  # reject: `o.amount - o.amount / 2` goes back
        whole, worths = q["amount"], [q["amount"]]
    else:
        prices = q["inputPrice"], q["outputPrice"]
        whole = charge(q["maxInput"], q["maxOutput"], prices)
        worths = [whole]
        if kind == "staged":
            longest = min(q["step"], q["maxOutput"])
            up = -(-q["outputPrice"] * longest // 1000)
            worths = [charge(q["maxInput"], longest, prices), min(up, whole)]
    parts = [part(w) for w in worths]
    possible = None
    if kind == "staged":
        true = last_step(q["maxInput"], q["maxOutput"], q["step"], prices)
        assert true <= worths[1] <= true + 1
        possible = part(true) if true != worths[1] else None
    said = {"rule": kind, "locked": str(whole), "first": parts[0], "confirmed": parts[1] if len(parts) > 1 else None,
            "worst": {k: str(max(int(p[k]) for p in parts)) for k in ("buyer_objects", "buyer_silent", "seller")}, "says_nothing_about_quality": True}
    return said, possible


def limits(worst: dict) -> list[dict]:
    """At the loss, one unit below and above it, nothing at all, and the largest limit there can be."""
    made = []
    for silent, name in ((True, "buyer_silent"), (False, "buyer_objects")):
        loss = int(worst[name])
        for most in sorted({n for n in (loss - 1, loss, loss + 1, 0, LONGEST) if 0 <= n <= LONGEST}):
            limit = {"most": str(most)} if silent and most == loss else {"most": str(most), "silent": silent}  # silence counts if nothing is said
            made.append({"lossLimit": limit, "buyer_fits": loss <= most})
    loss = int(worst["seller"])
    for most in sorted({n for n in (loss - 1, loss, loss + 1, 0, LONGEST) if 0 <= n <= LONGEST}):
        made.append({"max_loss": str(most), "seller_fits": loss <= most})
    return made


# -- the samples --------------------------------------------------------------------------------------------
def fixed(amount: int) -> dict:
    return {"amount": amount}


def by_use(input_price: int, output_price: int, most_in: int, most_out: int, step: int | None = None) -> dict:
    return {"unit": UNIT, "inputPrice": input_price, "outputPrice": output_price, "maxInput": most_in, "maxOutput": most_out,
            **({} if step is None else {"step": step})}


QUOTES = [
    ("an even price", "fixed", fixed(250_000)),
    ("an odd price", "fixed", fixed(250_001)),
    ("one unit", "fixed", fixed(1)),
    ("two units", "fixed", fixed(2)),
    ("the last amount that floating point has", "fixed", fixed(SAFE)),
    ("one above 2^53", "fixed", fixed(SAFE + 2)),
    ("as much as the largest limit", "fixed", fixed(LONGEST)),
    ("the largest amount, above every limit", "fixed", fixed(WIDEST)),
    ("the whole answer is at stake", "metered", by_use(100_000, 400_000, 5, 100)),
    ("an odd charge", "metered", by_use(100_003, 400_033, 11, 160)),
    ("a question for nothing", "metered", by_use(0, 1500, 7, 3)),
    ("no question", "metered", by_use(100_000, 1500, 0, 3)),
    ("one unit for all of it", "metered", by_use(0, 1000, 1, 1)),
    ("a price above 2^53", "metered", by_use(0, SAFE + 2, 5, 40)),
    ("the largest numbers", "metered", by_use(TOP, TOP, TOP, TOP)),
    ("the first step has the question, too", "staged", by_use(100_003, 400_033, 11, 160, 40)),
    ("the last step is shorter", "staged", by_use(100_000, 400_000, 5, 100, 30)),
    ("steps of one character", "staged", by_use(100_000, 400_001, 5, 100, 1)),
    ("a step as long as the answer", "staged", by_use(100_000, 1500, 3, 5, 5)),
    ("a step longer than the answer does not put the question at stake again", "staged", by_use(100_000, 1000, 50, 4, 200)),
    ("a question for nothing", "staged", by_use(0, 400_033, 11, 160, 40)),
    ("two roundings make a later step one unit dearer than the first", "staged", by_use(0, 1500, 7, 10, 1)),
    ("a bound one unit above what is possible", "staged", by_use(1000, 1500, 1, 1, 1)),
    ("prices below one unit for a character", "staged", by_use(999, 333, 3, 5, 2)),
    ("a price above 2^53", "staged", by_use(SAFE + 4, SAFE + 2, 5, 40, 6)),
    ("the largest numbers, steps of one character", "staged", by_use(TOP, TOP, TOP, TOP, 1)),
    ("the largest numbers, one step", "staged", by_use(TOP, TOP, TOP, TOP, TOP)),
]
GOOD = by_use(1000, 1500, 5, 5, 2)


def without(quote: dict, *names: str) -> dict:
    return {k: v for k, v in quote.items() if k not in names}


UNKNOWN = [
    ("no quote", "staged", None), ("a text", "staged", "quote"), ("a list", "metered", []), ("nothing in it", "staged", {}), ("nothing in it", "fixed", {}),
    ("a rule nobody knows", "hourly", GOOD), ("no price", "staged", without(GOOD, "outputPrice")), ("no unit", "staged", without(GOOD, "unit")),
    ("no step", "staged", without(GOOD, "step")), ("another unit", "staged", GOOD | {"unit": "0x" + 32 * "44"}),
    ("another unit", "metered", without(GOOD, "step") | {"unit": "0x" + 32 * "00"}), ("a step of nothing", "staged", GOOD | {"step": 0}),
    ("a step below nothing", "staged", GOOD | {"step": -1}), ("a step that is null", "staged", GOOD | {"step": None}),
    ("a price below nothing", "staged", GOOD | {"inputPrice": -1}), ("half a unit", "staged", GOOD | {"outputPrice": 1500.5}),
    ("a price as text", "staged", GOOD | {"outputPrice": "1500"}), ("a price that is true", "metered", without(GOOD, "step") | {"outputPrice": True}),
    ("a price too large for its type", "staged", GOOD | {"outputPrice": TOP + 1}), ("a length too large for its type", "metered", without(GOOD, "step") | {"maxOutput": TOP + 1}),
    ("everything for nothing", "staged", GOOD | {"inputPrice": 0, "outputPrice": 0}), ("nothing asked and nothing answered", "metered", without(GOOD, "step") | {"maxInput": 0, "maxOutput": 0}),
    ("less than one unit", "metered", without(GOOD, "step") | {"inputPrice": 1, "outputPrice": 1, "maxInput": 1, "maxOutput": 1}),
    ("an amount of nothing", "fixed", fixed(0)), ("an amount below nothing", "fixed", fixed(-5)), ("an amount too large for its type", "fixed", fixed(WIDEST + 1)),
    ("an amount as text", "fixed", {"amount": "250001"}), ("half a unit", "fixed", {"amount": 250000.5}), ("an amount that is null", "fixed", {"amount": None}),
    ("a whole number written with a point", "fixed", {"amount": 250000.0}), ("a whole number written with an exponent", "fixed", {"amount": 1e22}),
]
# The same for the amount of a buyer and of a seller.
NO_AMOUNT = [
    ("a JSON number may have lost digits", 8000), ("below nothing", "-1"), ("a sign", "+1"), ("a zero in front", "08"), ("nothing", ""), ("a point", "1.5"),
    ("an exponent", "1e3"), ("a space in front", " 8000"), ("a space behind", "8000 "), ("a line end", "8000\n"), ("another base", "0x10"), ("digits of another script", "٨"),
    ("a comma", "8,000"), ("32 digits", "1" + 31 * "0"), ("null", None), ("true", True), ("a list", ["8000"])]
NO_LIMIT = [
    ("null", None), ("a text", "8000"), ("a number", 8000), ("true", True), ("a list", []), ("nothing in it", {}), ("only silence", {"silent": True}),
    *((f"most: {why}", {"most": most, "silent": True}) for why, most in NO_AMOUNT),
    ("silent as text", {"most": "8000", "silent": "true"}), ("silent as number", {"most": "8000", "silent": 1}), ("silent as null", {"most": "8000", "silent": None}),
    ("one more key", {"most": "8000", "silent": True, "version": 1}), ("a key written otherwise", {"Most": "8000"})]


def written(value):
    """As it stands in the file: numbers that would be rounded elsewhere as text in an object of their own."""
    if type(value) is int and abs(value) > SAFE:
        return {"int": str(value)}
    return {k: written(v) for k, v in value.items()} if isinstance(value, dict) else value


def read(value):
    """Back again."""
    if isinstance(value, dict):
        return int(value["int"]) if set(value) == {"int"} else {k: read(v) for k, v in value.items()}
    return value


def samples() -> dict:
    cases = []
    for name, kind, quote in QUOTES:
        said, possible = expected(kind, quote)
        cases.append({"name": name, "kind": kind, "quote": written(quote), "expected": said, **({"possible": possible} if possible else {}),
                      "limits": limits(said["worst"])})
    nobody = {"buyer": "0x" + 20 * "11", "seller": "0x" + 20 * "22", "token": "0x" + 20 * "33"}
    return {
        "about": ABOUT,
        "others": {**nobody, "termsHash": "0x" + 32 * "55", "expiresAt": 1_800_000_300, "deliveryWindow": 600, "reviewWindow": 600, "nonce": "0x" + 32 * "66"},
        "others_in_steps": {"patience": 30, "node": "0x" + 32 * "00"},
        "cases": cases,
        "cannot_be_computed": [{"name": name, "kind": kind, "quote": written(quote)} for name, kind, quote in UNKNOWN],
        "invalid_limits": [{"name": name, "lossLimit": limit} for name, limit in NO_LIMIT] + [{"name": name, "max_loss": most} for name, most in NO_AMOUNT],
    }


def text() -> str:
    """One sample a line, so that a change can be read."""
    parts = []
    for name, value in samples().items():
        inner = ",\n".join("  " + json.dumps(v, ensure_ascii=False) for v in value) if isinstance(value, list) else None
        parts.append(f" {json.dumps(name)}: " + (f"[\n{inner}\n ]" if inner else json.dumps(value, ensure_ascii=False, indent=2).replace("\n", "\n ")))
    return "{\n" + ",\n".join(parts) + "\n}\n"


if __name__ == "__main__":
    FILE.write_bytes(text().encode())
