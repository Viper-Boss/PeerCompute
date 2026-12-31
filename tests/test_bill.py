"""The money of one order and the sums of many. Every expected number is written down or worked out here in another way."""

import random
from fractions import Fraction

import pytest

from peercompute.bill import FILTERS, Money, fits, judge, sums

BIG = 2**53 + 1
HUGE = 2**256 - 1
MARKET, DIRECT = "0x" + "a1" * 20, "0x" + "b2" * 20
WRONG = ("unknown", None, "does_not_add_up")


def _judge(funded, closed, fees=(), bps=100, by_use=False, delivered=None, kept=0):
    if delivered is None:
        delivered = closed is not None and closed[0] != "Refunded"
    return judge(funded, closed, list(fees), bps, by_use, delivered, kept)


# funded, end, to buyer, to seller, FeePaid, rate, by use
ENDS = [
    (1_000_000, "Settled", 0, 990_000, [(1_000_000, 10_000)], 100, False),
    (1_000_000, "Settled", 0, 1_000_000, [], 0, False),
    (1_000_001, "Rejected", 500_001, 495_000, [(500_000, 5_000)], 100, False),  # the odd unit goes back
    (1_000_001, "Rejected", 500_001, 500_000, [], 0, False),
    (1_000_001, "Refunded", 1_000_001, 0, [], 100, False),
    (1_000_001, "Refunded", 1_000_001, 0, [], 0, False),
    (1, "Settled", 0, 1, [(1, 0)], 100, False),  # a fee of nothing has its event all the same
    (1, "Settled", 0, 1, [], 0, False),
    (1, "Rejected", 1, 0, [], 100, False),  # half of 1 is nothing: no fee and no event
    (99, "Settled", 0, 99, [(99, 0)], 100, False),
    (100, "Settled", 0, 99, [(100, 1)], 100, False),
    (199, "Settled", 0, 198, [(199, 1)], 100, False),
    (199, "Rejected", 100, 99, [(99, 0)], 100, False),
    (201, "Rejected", 101, 99, [(100, 1)], 100, False),
    (9_007_199_254_740_993, "Settled", 0, 8_917_127_262_193_584, [(9_007_199_254_740_993, 90_071_992_547_409)], 100, False),
    (9_007_199_254_740_993, "Rejected", 4_503_599_627_370_497, 4_458_563_631_096_792,
     [(4_503_599_627_370_496, 45_035_996_273_704)], 100, False),
    (1_000, "Settled", 877, 122, [(123, 1)], 100, True),  # the rest goes back
    (1_000, "Settled", 877, 123, [], 0, True),
    (1_000, "Settled", 1_000, 0, [], 100, True),  # nothing was used
    (1_000, "Settled", 0, 990, [(1_000, 10)], 100, True),
    (1_000, "Rejected", 750, 248, [(250, 2)], 100, True),
    (1_000, "Rejected", 1_000, 0, [], 100, True),
    (1_000, "Rejected", 0, 990, [(1_000, 10)], 100, True),  # in steps, all of it may have been confirmed
    (1_000, "Refunded", 1_000, 0, [], 100, True),
]


@pytest.mark.parametrize("funded,end,back,net,fees,bps,by_use", ENDS)
def test_every_end_gives_the_shares_of_its_contract(funded, end, back, net, fees, bps, by_use):
    state, money, problem = _judge(funded, (end, back, net), fees, bps, by_use)
    fee = fees[0][1] if fees else 0
    assert (state, problem) == ("settled", None)
    assert money == Money(funded, back, 0, net, fee) and money.cost == net + fee
    assert money.locked == money.back + money.kept + money.seller + money.fee


def test_close_to_the_largest_number_nothing_is_rounded():
    fee = int(Fraction(HUGE, 100))
    assert _judge(HUGE, ("Settled", 0, HUGE - fee), [(HUGE, fee)])[1] == Money(HUGE, 0, 0, HUGE - fee, fee)
    half = 2**255 - 1  # 2**256 - 1 is odd
    fee = int(Fraction(half, 100))
    assert _judge(HUGE, ("Rejected", 2**255, half - fee), [(half, fee)])[1] == Money(HUGE, 2**255, 0, half - fee, fee)
    assert _judge(HUGE, ("Rejected", 2**255 - 1, half - fee + 1), [(half + 1, fee)]) == WRONG  # one unit too many


def test_of_an_open_order_only_the_locked_amount_is_known():
    for delivered in (False, True):
        state, money, problem = _judge(777, None, delivered=delivered)
        assert (state, problem) == ("open", None) and money.locked == 777
        assert (money.back, money.kept, money.seller, money.fee, money.cost) == (None,) * 5


def test_what_the_contract_keeps_did_not_come_back_and_was_not_spent_either():
    all_kept = _judge(1_001, ("Rejected", 501, 495), [(500, 5)], kept=501)[1]
    assert (all_kept.back, all_kept.kept, all_kept.cost) == (0, 501, 500)
    collected = _judge(1_001, ("Rejected", 501, 495), [(500, 5)], kept=0)[1]
    assert (collected.back, collected.kept, collected.cost) == (501, 0, 500)


@pytest.mark.parametrize("what,args", {
    "paid nothing": dict(funded=0, closed=None),
    "paid less than nothing": dict(funded=-5, closed=None),
    "a fee of an open order": dict(funded=1_000, closed=None, fees=[(1_000, 10)]),
    "something kept of an open order": dict(funded=1_000, closed=None, kept=1),
    "an end that is none": dict(funded=1_000, closed=("Delivered", 0, 990), fees=[(1_000, 10)]),
    "accepted without an answer": dict(funded=1_000, closed=("Settled", 0, 990), fees=[(1_000, 10)], delivered=False),
    "rejected without an answer": dict(funded=1_000, closed=("Rejected", 500, 495), fees=[(500, 5)], delivered=False),
    "refunded after an answer": dict(funded=1_000, closed=("Refunded", 1_000, 0), delivered=True),
    "more back than paid": dict(funded=1_000, closed=("Rejected", 1_001, 0), by_use=True),
    "more back than paid, and the rest agrees": dict(funded=1_000, closed=("Rejected", 1_001, -1), bps=0, by_use=True),
    "less than nothing back": dict(funded=1_000, closed=("Settled", -1, 991), fees=[(1_001, 10)], by_use=True),
    "a refund in part": dict(funded=1_000, closed=("Refunded", 900, 99), fees=[(100, 1)]),
    "a refund in part, by use": dict(funded=1_000, closed=("Refunded", 900, 99), fees=[(100, 1)], by_use=True),
    "a fixed price in part": dict(funded=1_000, closed=("Settled", 1, 990), fees=[(999, 9)]),
    "the odd unit to the seller": dict(funded=1_001, closed=("Rejected", 500, 496), fees=[(501, 5)]),
    "the seller has too much": dict(funded=1_000, closed=("Settled", 0, 991), fees=[(1_000, 10)]),
    "the seller has too little": dict(funded=1_000, closed=("Settled", 0, 989), fees=[(1_000, 10)]),
    "no fee event": dict(funded=1_000, closed=("Settled", 0, 990)),
    "no event of a fee of nothing": dict(funded=99, closed=("Settled", 0, 99)),
    "the fee twice": dict(funded=1_000, closed=("Settled", 0, 990), fees=[(1_000, 10), (1_000, 10)]),
    "another fee": dict(funded=1_000, closed=("Settled", 0, 990), fees=[(1_000, 11)]),
    "a fee of another amount": dict(funded=1_000, closed=("Settled", 0, 990), fees=[(1_001, 10)]),
    "a fee of a refund": dict(funded=1_000, closed=("Refunded", 1_000, 0), fees=[(0, 0)]),
    "a fee without the market": dict(funded=1_000, closed=("Settled", 0, 1_000), fees=[(1_000, 0)], bps=0),
    "1% without the market": dict(funded=1_000, closed=("Settled", 0, 990), fees=[(1_000, 10)], bps=0),
    "more kept than was due": dict(funded=1_000, closed=("Rejected", 500, 495), fees=[(500, 5)], kept=501),
    "less than nothing kept": dict(funded=1_000, closed=("Rejected", 500, 495), fees=[(500, 5)], kept=-1),
}.items())
def test_events_that_contradict_the_rules_give_no_amount(what, args):
    assert _judge(**args) == WRONG, what


# -- rows and sums ------------------------------------------------------------------------------------
def _row(number, state="settled", money=None, way="market", kind="fixed", record="kept", at_most=None, contract="own"):
    names = ("locked", "back", "kept", "cost", "seller_net", "fee")
    values = money or {"unpaid": (0,) * 6}.get(state, (None,) * 6)
    return {"order": f"0x{number:064x}", "contract": {"market": MARKET, "direct": DIRECT}[way] if contract == "own" else contract,
            "kind": kind, "way": way, "state": state, "record": record, "at_most": None if at_most is None else str(at_most),
            **{name: None if value is None else str(value) for name, value in zip(names, values, strict=True)}}


def _open(number, locked, **more):
    return _row(number, "open", (locked, None, None, None, None, None), **more)


def test_nothing_gives_true_zeros_and_no_upper_bound():
    none = {"orders": 0, "cost": "0", "fee": "0"}
    assert sums([]) == {
        "orders": 0, "settled": {"orders": 0, "locked": "0", "back": "0", "kept": "0", "cost": "0", "seller_net": "0", "fee": "0"},
        "market": none, "direct": none, "open": {"orders": 0, "locked": "0"}, "unpaid": {"orders": 0},
        "unknown": {"orders": 0, "at_most": None, "without_amount": 0}, "gaps": 0}


def test_each_state_is_counted_in_its_own_place():
    rows = [
        _row(1, money=(1_001, 0, 501, 500, 495, 5)),
        _row(2, money=(1_000, 877, 0, 123, 123, 0), way="direct", kind="metered", record="missing"),
        _row(3, money=(BIG, 0, 0, BIG, 8_917_127_262_193_584, 90_071_992_547_409), kind="staged", record="older"),
        _open(4, 70_000), _open(5, 5, way="direct", record="differs"),
        _row(6, "unpaid"),
        _row(7, "unknown", at_most=300), _row(8, "unknown", at_most=BIG), _row(9, "unknown", record="unreadable"),
    ]
    assert sums(rows) == {
        "orders": 9,
        "settled": {"orders": 3, "locked": "9007199254742994", "back": "877", "kept": "501", "cost": "9007199254741616",
                    "seller_net": "8917127262194202", "fee": "90071992547414"},
        "market": {"orders": 2, "cost": "9007199254741493", "fee": "90071992547414"},
        "direct": {"orders": 1, "cost": "123", "fee": "0"},
        "open": {"orders": 2, "locked": "70005"}, "unpaid": {"orders": 1},
        "unknown": {"orders": 3, "at_most": "9007199254741293", "without_amount": 1}, "gaps": 3}


def test_unknown_and_open_orders_change_nothing_of_what_was_paid():
    paid = [_row(1, money=(1_000, 0, 0, 1_000, 990, 10))]
    before, after = sums(paid), sums([*paid, _row(2, "unknown", at_most=5_000), _row(3, "unknown"), _open(4, 9_000), _row(5, "unpaid")])
    assert all(before[part] == after[part] for part in ("settled", "market", "direct"))
    assert sums([_row(3, "unknown")])["unknown"] == {"orders": 1, "at_most": None, "without_amount": 1}  # not "0"


def test_the_same_order_twice_is_refused():
    good = _row(1, money=(1_000, 0, 0, 1_000, 990, 10))
    for again in (dict(good), _row(1, "unknown"), good | {"contract": MARKET.upper().replace("0X", "0x"), "order": good["order"].upper()},
                  _row(1, "unknown", contract=None)):  # a damaged record that cannot name its contract
        for rows in ([good, again], [again, good]):
            with pytest.raises(ValueError, match="twice"):
                sums(rows)
    with pytest.raises(ValueError, match="twice"):
        sums([_row(1, "unknown", contract=None)] * 2)
    assert sums([good, _row(1, "unpaid", way="direct")])["orders"] == 2  # another contract


@pytest.mark.parametrize("row", [
    _row(1),  # settled, and nothing known
    _row(1, money=(1_000, 0, 0, 1_000, 990, None)),
    _row(1, money=(1_000, 0, 0, 1_000, 990, 9)),
    _row(1, money=(1_000, 1, 0, 1_000, 990, 10)),
    _row(1, money=(1_000, -1, 0, 1_001, 991, 10)),
    _row(1, "open"), _open(1, "1e3"), _open(1, "1.0"), _open(1, "²"), _open(1, "٣"),
    _open(1, 7) | {"locked": 7},
    _row(1, "unknown") | {"at_most": ""},
    _row(1, "done"),
    _row(1, money=(1, 0, 0, 1, 1, 0)) | {"way": None},
])
def test_a_row_that_says_too_little_is_an_error_and_not_a_zero(row):
    with pytest.raises(ValueError):
        sums([row])


# -- filters ------------------------------------------------------------------------------------------
def test_filters_name_what_they_let_through():
    row = _row(1, money=(1, 0, 0, 1, 1, 0), kind="staged", record="missing")
    assert fits(row, "all", "all", "all") and fits(row, "settled", "market", "by_use") and fits(row, "gaps", "market", "all")
    assert not any((fits(row, "open", "all", "all"), fits(row, "all", "direct", "all"), fits(row, "all", "all", "fixed")))
    assert not fits(row | {"record": "older"}, "gaps", "all", "all")
    nowhere = _row(2, "unknown", record="unreadable", contract=None) | {"way": None, "kind": None}
    assert fits(nowhere, "unknown", "all", "all") and fits(nowhere, "gaps", "all", "all")
    assert not any(fits(nowhere, "all", way, by) for way, by in (("market", "all"), ("direct", "all"), ("all", "fixed"), ("all", "by_use")))
    for wrong in (("paid", "all", "all"), ("all", "", "all"), ("all", "all", "metered"), (None, "all", "all")):
        with pytest.raises(ValueError):
            fits(row, *wrong)


# -- many -----------------------------------------------------------------------------------------------
def _add(parts):
    """The sums of pages added up without the code that made them."""
    total = {}
    for part in parts:
        for name, value in part.items():
            if isinstance(value, dict):
                total.setdefault(name, []).append(value)
            else:
                known = [int(v) for v in (total.get(name), value) if v is not None]
                total[name] = None if not known else str(sum(known)) if isinstance(value, str) or isinstance(total.get(name), str) else sum(known)
    return {name: _add(value) if isinstance(value, list) else value for name, value in total.items()}


def _invent(luck, number):
    """One order as the contracts would end it, with the shares worked out by hand here."""
    way, kind = luck.choice(("market", "direct")), luck.choice(("fixed", "metered", "staged"))
    record = luck.choice(("kept", "kept", "kept", "missing", "unreadable", "older", "differs"))
    funded = luck.choice((1, 2, 99, 100, 101, luck.randrange(1, 10**7), luck.randrange(2**53, 2**60), luck.randrange(2**250, 2**256)))
    case, more = luck.randrange(10), {"way": way, "kind": kind, "record": record}
    if case == 0:
        return _row(number, "unknown", at_most=luck.choice((None, funded)), **more), None
    if case == 1:
        return _row(number, "unpaid", **more), None
    if case == 2:
        assert _judge(funded, None, bps=100 if way == "market" else 0) == ("open", Money(funded), None)
        return _open(number, funded, **more), None
    end = luck.choice(("Settled", "Rejected", "Refunded"))
    if end == "Refunded":
        gross = 0
    elif kind == "fixed":
        gross = funded if end == "Settled" else (funded - funded % 2) // 2
    else:
        gross = luck.randrange(funded + 1)
    fee = int(Fraction(gross, 100)) if way == "market" else 0
    back = funded - gross
    kept = luck.choice((0, 0, back))
    state, money, problem = _judge(funded, (end, back, gross - fee), [(gross, fee)] if way == "market" and gross else [],
                                   100 if way == "market" else 0, kind != "fixed", kept=kept)
    assert (state, problem) == ("settled", None)
    truth = (funded, back - kept, kept, gross, gross - fee, fee)
    assert (money.locked, money.back, money.kept, money.cost, money.seller, money.fee) == truth
    wrong = _judge(funded, (end, back, gross - fee + luck.choice((-1, 1))), [(gross, fee)] if way == "market" and gross else [],
                   100 if way == "market" else 0, kind != "fixed", kept=kept)
    assert wrong == WRONG
    return _row(number, money=truth, **more), truth


def test_random_histories_add_up_in_every_filter_and_on_every_page():
    luck = random.Random(45)
    for size in (0, 1, 50, 51, 100, 101, 151, 400):
        made = [_invent(luck, number) for number in range(size)]
        rows, whole = [row for row, _ in made], sums(row for row, _ in made)
        paid = [truth for _, truth in made if truth]
        assert whole["orders"] == size and whole["settled"] == {"orders": len(paid)} | {
            name: str(sum(t[i] for t in paid)) for i, name in enumerate(("locked", "back", "kept", "cost", "seller_net", "fee"))}
        for way in FILTERS["way"]:
            for by in FILTERS["by"]:
                here = [row for row in rows if fits(row, "all", way, by)]
                states = [[row for row in rows if fits(row, state, way, by)] for state in ("settled", "open", "unpaid", "unknown")]
                assert sorted(r["order"] for part in states for r in part) == [r["order"] for r in here]
                for state in FILTERS["state"]:
                    found = [row for row in rows if fits(row, state, way, by)]
                    for step in (10, 25, 100):
                        pages = [sums(found[i:i + step]) for i in range(0, len(found), step)] or [sums([])]
                        assert _add(pages) == sums(found)
        for name, values in (("way", ("market", "direct")), ("by", ("fixed", "by_use"))):
            parts = [[row for row in rows if fits(row, **{name: value})] for value in values]
            assert _add([sums(part) for part in parts]) == whole
        luck.shuffle(rows)
        assert sums(rows) == whole
