"""Loss limits of buyers and sellers that are programs of their own, and the drill's own idea of the largest loss."""

import json
import random
from pathlib import Path

import limit_nodes
from limit_nodes import INPUT, LONGEST, MOST, OUTPUT, PRICE, QUESTION, STEP, worst
from test_two_nodes import finish, start

from peercompute import exposure
from peercompute.protocol import UNIT, MeteredQuote, StagedQuote

NOBODY, NOTHING = "0x" + 20 * "11", "0x" + 32 * "00"


def said_by_the_program(rule: str, asked: int, most: int, step: int, prices: tuple[int, int]) -> dict[str, int]:
    said = {"buyer": NOBODY, "seller": NOBODY, "token": NOBODY, "unit": UNIT, "inputPrice": prices[0], "outputPrice": prices[1], "maxInput": asked,
            "maxOutput": most, "termsHash": NOTHING, "expiresAt": 1, "deliveryWindow": 600, "reviewWindow": 600, "nonce": NOTHING}
    quote = MeteredQuote(**said) if rule == "metered" else StagedQuote(**said, step=step, patience=30, node=NOTHING)
    found = exposure.of(quote)
    return {"silent": found.buyer(), "objects": found.buyer(False), "seller": found.seller()}


def test_two_ways_to_the_same_bound():
    """One goes through all that the contracts let the other side say, the other one computes. Never too low, one unit too high at most."""
    here = random.Random(41)
    for _ in range(400):
        order = here.randint(1, 8), here.randint(1, 60), here.randint(1, 70), (here.randint(0, 3000), here.randint(1000, 3000))
        for rule in ("metered", "staged"):
            true, said = worst(rule, *order), said_by_the_program(rule, *order)
            assert all(0 <= said[k] - true[k] <= (rule == "staged") for k in true), (rule, order, true, said)
    # For the orders of the drill both are the same, so that "one unit lower" means the same to both.
    for asked in (len(QUESTION), LONGEST):
        for rule in ("metered", "staged"):
            assert worst(rule, asked) == said_by_the_program(rule, asked, MOST, STEP, (INPUT, OUTPUT))


def test_limits_between_programs(tmp_path):
    report = finish(start(tmp_path, Path(limit_nodes.__file__), "--timeout", 550, "--json"), tmp_path, 600)
    assert report["passed"], json.dumps(report, indent=2)
    parts = report["scenarios"]
    assert len({p["name"] for p in parts}) == len(parts) == limit_nodes.LimitRun.scenarios == 20
    refused = [r for p in parts for r in p["refused"]]
    assert {r["code"] for r in refused} == {"over_loss_limit", "seller_loss_limit", "loss_limit_unreadable"}
    assert [r["allowance_left"] for r in refused if r["allowance_left"]] == [PRICE], "only where it was given before the limit was lowered"
    for part in parts:
        for order in part["orders"]:
            gross = order["locked"] - order["back"]
            assert (order["fee"], order["net"]) == ((fee := gross // 100 if part["market"] else 0), gross - fee), order
    lied = [o for p in parts for o in p["orders"] if "loss" in o]
    assert len(lied) == 4 and all(0 < o["loss"] <= o["limit"] for o in lied)
    assert any(o["loss"] == o["limit"] for o in lied), "the limit is no higher than needed"
