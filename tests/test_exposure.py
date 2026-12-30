"""What an order can cost either side in a dispute, against a model of the contracts written here, and against the contracts.

Shown elsewhere, and not again here: that the contracts split as `charge` and `split_use` say (test_streaming.py::
test_split_matches_the_contract, test_staged.py::test_exposure_is_the_split_of_the_contract), that nobody gets further than one step
or below a confirmation (test_seller_shield.py), what whole programs lose (test_metered_losses.py, test_usage_nodes.py), and what an
order that runs already can still cost (test_casefile.py, test_budget.py).
"""

import json
import random
from itertools import product

import pytest
from usdc_settlement import Run

from peercompute import exposure
from peercompute.chain import ChainError
from peercompute.exposure import BuyerLimit, OverLimit, Unknown, of, require_buyer, require_seller, ways
from peercompute.protocol import NOWHERE, UNIT, MeteredQuote, Progress, Quote, SignedProgress, StagedQuote, sign

COMMON = {"buyer": "0x" + "11" * 20, "seller": "0x" + "22" * 20, "token": "0x" + "33" * 20, "termsHash": NOWHERE, "nonce": NOWHERE,
          "expiresAt": 1, "deliveryWindow": 600, "reviewWindow": 600}
TOP = 2**64 - 1


def fixed(amount):
    return Quote(amount=amount, **COMMON)


def by_use(price_in, price_out, most_in, most_out, step=None):
    said = COMMON | {"unit": UNIT, "inputPrice": price_in, "outputPrice": price_out, "maxInput": most_in, "maxOutput": most_out}
    return MeteredQuote(**said) if step is None else StagedQuote(**said, step=step, patience=30, node=NOWHERE)


# -- the contracts, written down once more ---------------------------------------------------------------
def worth(q, used):  # chargeFor: rounded down once, for the sum of both parts
    return (q.inputPrice * used[0] + q.outputPrice * used[1]) // 1000


def paid(whole, sure=0):  # dispute and reject: an odd unit goes to the buyer
    return sure + (whole - sure) // 2


def worst(q, confirmed: bool) -> tuple[int, int, int]:
    """(buyer objects, buyer silent, seller): everything that the seller may report, with everything that may be true."""
    objects = silent = seller = 0
    step = q.step if isinstance(q, StagedQuote) else q.maxOutput
    for asked in range(q.maxInput + 1):  # how long the question really is
        for sure in range(q.maxOutput + 1) if confirmed else (0,):
            floor = (asked, sure) if confirmed else (0, 0)
            longest = min(q.maxOutput, sure + step)
            for true in product((asked,), range(sure, longest + 1)):
                # A seller who lies: with a confirmation the length of the question is fixed, and without one it is not.
                for told in product((asked,) if confirmed else range(asked, q.maxInput + 1), range(true[1], longest + 1)):
                    silent = max(silent, worth(q, told) - worth(q, true))
                    objects = max(objects, paid(worth(q, told), worth(q, true)) - worth(q, true))
                # A buyer who lies: as little as the contract lets it say.
                seller = max(seller, worth(q, true) - paid(worth(q, true), worth(q, floor)))
    return objects, silent, seller


def said(part) -> tuple[int, int, int]:
    return part.buyer_objects, part.buyer_silent, part.seller


# -- never too low, and too high by rounding at most -------------------------------------------------------
def test_fixed_price():
    for amount in range(1, 300):  # reject: `o.amount - o.amount / 2` goes back
        back = amount - amount // 2
        found = of(fixed(amount))
        assert said(found.first) == (amount - back, amount, amount - (amount - back)) and found.confirmed is None and found.locked == amount
        assert (found.buyer(), found.buyer(False), found.seller()) == (amount, amount // 2, back)


@pytest.mark.parametrize("staged", [False, True])
def test_every_small_order_by_use(staged):
    """Steps of one character and longer than the longest answer, questions for nothing, and sums that leave a rest."""
    raised = set()
    for prices in product((0, 1, 999, 1500, 400_000), (1, 333, 1000, 2469)):
        for sizes in product((0, 1, 3), (1, 2, 5), (1, 2, 5, 9) if staged else (None,)):
            q = by_use(*prices, *sizes)
            locked = worth(q, (q.maxInput, q.maxOutput))
            if locked == 0:
                with pytest.raises(Unknown):  # no contract takes it
                    of(q)
                continue
            found = of(q)
            assert found.locked == locked and said(found.first) == worst(q, False), (prices, sizes)
            if not staged:
                assert found.confirmed is None and found.first.buyer_silent == locked
                continue
            true, bound = worst(q, True), said(found.confirmed)
            assert all(t <= b <= t + 1 for t, b in zip(true, bound, strict=True)), (prices, sizes, true, bound)
            raised.add(bound != true)
            assert (found.buyer(), found.buyer(False), found.seller()) == tuple(max(a, b) for a, b in (
                (found.first.buyer_silent, bound[1]), (found.first.buyer_objects, bound[0]), (found.first.seller, bound[2])))
    assert raised == ({True, False} if staged else set()), "both happen: reached exactly, and rounded up"


def test_two_roundings_can_make_the_last_step_dearer_than_the_first():
    q = by_use(0, 1500, 7, 10, 1)  # 1.5 units: the first character costs 1, the second one 2
    assert said(of(q).first) == (0, 1, 1) and said(of(q).confirmed) == worst(q, True) == (1, 2, 1)
    assert of(q).buyer() == 2 and of(q).view()["worst"] == {"buyer_objects": "1", "buyer_silent": "2", "seller": "1"}


def test_a_step_longer_than_the_answer_does_not_put_the_question_at_stake_again():
    q = by_use(100_000, 1000, 50, 4, 200)
    assert of(q).first.buyer_silent == of(q).locked == 5004
    assert said(of(q).confirmed) == worst(q, True) == (2, 4, 2), "a confirmed question is owed"


@pytest.mark.parametrize("step", [None, 1, TOP])
def test_the_largest_numbers(step):
    q = by_use(TOP, TOP, TOP, TOP, step)
    found = of(q)
    assert found.locked == 2 * TOP * TOP // 1000 == int(found.view()["locked"])
    assert found.buyer() == (found.locked if step != 1 else (TOP * TOP + TOP) // 1000) and found.buyer(False) + found.seller() == found.buyer()
    most = 2**256 - 1
    assert (of(fixed(most)).buyer(), of(fixed(most)).buyer(False), of(fixed(most)).seller()) == (most, most // 2, most // 2 + 1)


def test_loss_of_the_seller_is_before_the_fee():
    """1 % of what is paid, rounded down: after it the loss is never larger, and hardly smaller."""
    def net(gross):
        return gross - gross // 100
    for whole in range(1, 1200):
        loss = of(fixed(whole)).seller()
        after = net(whole) - net(paid(whole))
        assert after <= loss <= after + loss // 100 + 1


# -- real orders -------------------------------------------------------------------------------------------
@pytest.fixture
def run(rpc):
    r = Run(rpc)
    for method, value in (("evm_setIntervalMining", 0), ("evm_setAutomine", True)):  # a block for each transaction, and none in between
        r.chains["buyer"].w3.provider.make_request(method, [value])
    return r


def cost(run, field, quote_of, used=None, confirmed=None, silent=False) -> tuple[object, int]:
    """(the quote, what the buyer paid) of an order that was delivered and then rejected, or not objected to."""
    quote, order, signature = run.offer(field, **quote_of)
    buyer, seller = run.at("buyer", field), run.at("seller", field)
    before = run.has()
    buyer.approve(of(quote).locked)
    buyer._send(run.paying(field, quote, signature))
    if used is None:
        seller.deliver(order, "0x" + "11" * 32)
    else:
        more = ()
        if isinstance(quote, StagedQuote):
            progress = Progress(orderId=order, inputUnits=used[0], outputUnits=confirmed or 0, textDigest="0x" + "22" * 32)
            more = (None if confirmed is None else SignedProgress(progress=progress, signature=sign(progress, buyer.deployment.escrow, run.buyer)),)
        with pytest.raises(ChainError):  # the largest that the contract takes: one more is refused
            seller.deliver_use(order, "0x" + "11" * 32, used[0], used[1] + 1, *more)
        seller.deliver_use(order, "0x" + "11" * 32, *used, *more)
    there = buyer.escrow.functions
    if silent:
        run.later(605)
        seller._send(there.claim(order))
    else:
        buyer._send(there.dispute(order, 0, 0) if isinstance(quote, MeteredQuote) else there.reject(order))
    after = run.has()
    gone = before["buyer"] - after["buyer"]
    assert after["maintenance"] - before["maintenance"] == (gone // 100 if "market" in field else 0) and sum(after.values()) == sum(before.values())
    return quote, gone


@pytest.mark.parametrize("field", ["escrow", "market", "node_market"])
def test_contracts_with_a_fixed_price_reach_the_bound(run, field):
    for silent in (False, True):
        quote, gone = cost(run, field, {"amount": 1001}, silent=silent)
        found = of(quote)
        assert gone == (found.buyer() if silent else found.buyer(False))
        assert silent or found.locked - gone == found.seller() == 501


@pytest.mark.parametrize("field", ["metered", "metered_market", "staged", "staged_market"])
def test_contracts_by_use_reach_the_bound(run, field):
    """The seller reports as much as it can. If nothing of it is true, that is the loss of the buyer. If all is, that of the seller."""
    agreed = {"inputPrice": 1500, "outputPrice": 2469, "maxInput": 3, "maxOutput": 462}
    cases = [((3, 462), None, 0)]
    if field.startswith("staged"):
        cases = [((3, 100), None, 0), ((3, 101), 1, worth(by_use(1500, 2469, 3, 462), (3, 1)))]
    for used, confirmed, sure in cases:
        for silent in (False, True):
            quote, gone = cost(run, field, agreed, used, confirmed, silent)
            found = of(quote).first if confirmed is None else of(quote).confirmed
            assert gone - sure == (found.buyer_silent if silent else found.buyer_objects)
            assert silent or worth(quote, used) - gone == found.seller
            assert found.buyer_silent % 2 == 1, "there was an odd unit to give away"
    if field == "staged":
        price = run.at("buyer", field).escrow.functions.chargeFor(TOP, TOP, TOP, TOP).call()
        assert price == of(by_use(TOP, TOP, TOP, TOP, 1)).locked, "the contract does not overflow either"


# -- limits ---------------------------------------------------------------------------------------------------
QUOTES = [fixed(1001), by_use(1500, 2469, 3, 462), by_use(1500, 2469, 3, 462, 100), by_use(0, 1500, 7, 10, 1)]


@pytest.mark.parametrize("quote", QUOTES)
def test_equal_is_allowed_and_one_unit_more_is_not(quote):
    found = of(quote)
    for silent in (True, False):
        loss = found.buyer(silent)
        require_buyer(BuyerLimit(loss, silent), quote)
        with pytest.raises(OverLimit) as error:
            require_buyer(BuyerLimit(loss - 1, silent), quote)
        assert (error.value.side, error.value.loss, error.value.limit) == ("buyer", loss, loss - 1)
    require_seller(found.seller(), quote)
    for limit in (found.seller() - 1, 0):
        with pytest.raises(OverLimit) as error:
            require_seller(limit, quote)
        assert error.value.side == "seller"
    require_buyer(None, quote)
    require_seller(None, quote)


def test_a_limit_of_nothing():
    """Not even a price of one unit: the buyer who objects gets it back, and for the seller it is gone."""
    one = fixed(1)
    require_buyer(BuyerLimit(0, silent=False), one)
    for refused in (lambda: require_buyer(BuyerLimit(0), one), lambda: require_seller(0, one)):
        with pytest.raises(OverLimit):
            refused()
    for wrong in (-1, 1.5, "8000", True, None):
        with pytest.raises(ValueError):
            BuyerLimit(wrong)
    with pytest.raises(ValueError):
        BuyerLimit(1, silent=None)


def test_what_cannot_be_computed_is_no_loss_of_nothing():
    good = by_use(1000, 1000, 5, 5, 2)

    def change(q, **more):
        return q.model_copy(update=more)
    unknown = [
        None, {}, good.model_dump(), "quote", object(), StagedQuote.model_construct(unit=UNIT), Quote.model_construct(),
        change(good, unit="0x" + "44" * 32), change(QUOTES[1], unit=NOWHERE), change(good, step=0), change(good, step=-1), change(good, step=None),
        change(good, inputPrice=-1), change(good, outputPrice=1.5), change(good, outputPrice=TOP + 1), change(good, maxInput="5"), change(good, maxOutput=True),
        change(good, inputPrice=0, outputPrice=0), change(good, maxInput=0, maxOutput=0), by_use(1, 1, 1, 1), by_use(1, 1, 1, 1, 1),
        change(QUOTES[0], amount=0), change(QUOTES[0], amount=-5), change(QUOTES[0], amount=2**256), change(QUOTES[0], amount=10.0)]
    for quote in unknown:
        for asked in (of, lambda q: require_buyer(BuyerLimit(10**80), q), lambda q: require_seller(10**80, q), lambda q: ways(q, "buyer", 1)):
            with pytest.raises(Unknown):
                asked(quote)
        require_buyer(None, quote)  # whoever set no limit is not kept from anything
        require_seller(None, quote)


# -- ways out ---------------------------------------------------------------------------------------------------
NAMES = {"shorter_question": "maxInput", "shorter_answer": "maxOutput", "shorter_step": "step", "cheaper": "outputPrice"}


def fits(quote, side, limit, silent) -> bool:
    try:
        require_buyer(BuyerLimit(limit, silent), quote) if side == "buyer" else require_seller(limit, quote)
    except OverLimit:
        return False
    return True


def check_ways(quote, side, limit, silent) -> set[str]:
    """Each by itself is enough, one more is not, and what is not named would not have helped."""
    found = ways(quote, side, limit, silent)
    if fits(quote, side, limit, silent):
        assert found == []
        return set()
    by_name = {w["way"]: w["most"] for w in found}
    assert len(by_name) == len(found) and found[-1]["way"] == "raise_limit" and all(set(w) == {"way", "most"} for w in found)
    most = int(by_name.pop("raise_limit"))
    assert fits(quote, side, most, silent) and not fits(quote, side, most - 1, silent)
    assert ("object_in_time" in by_name) == (side == "buyer" and silent and fits(quote, side, limit, False))
    assert by_name.pop("object_in_time", None) is None
    for way, name in ({"cheaper": "amount"} if isinstance(quote, Quote) else NAMES).items():
        if not hasattr(quote, name):
            continue
        now = getattr(quote, name)

        def with_(n, name=name):
            return fits(quote.model_copy(update={name: n}), side, limit, silent)
        if way in by_name:
            most = int(by_name.pop(way))
            assert 0 < most < now and with_(most) and (most + 1 == now or not with_(most + 1))
        else:
            for n in {*range(1, min(now, 12)), now - 1} - {0}:
                try:
                    assert not with_(n), (way, n)
                except Unknown:  # nothing would be left of the price
                    continue
    assert by_name == {}, "no others"
    return {w["way"] for w in found}


def test_ways_are_enough_and_the_largest():
    dice, seen = random.Random(41), {}
    prices, sizes = (0, 1, 999, 1500, 100_000, 400_000), (1, 2, 5, 11, 200, 4000)
    for _ in range(4000):
        rule = dice.choice(("fixed", "metered", "staged"))
        quote = fixed(dice.choice((1, 2, 3, dice.randint(1, 10**7)))) if rule == "fixed" else by_use(
            dice.choice(prices), dice.choice(prices[1:]), dice.choice(sizes), dice.choice(sizes), dice.choice(sizes) if rule == "staged" else None)
        side, silent = dice.choice(("buyer", "seller")), dice.random() < 0.5
        try:
            found = of(quote)
        except Unknown:
            continue
        loss = found.buyer(silent) if side == "buyer" else found.seller()
        limit = dice.choice((0, 1, loss // 2, max(0, loss - 1), loss, dice.randint(0, loss)))
        seen.setdefault((rule, side), set()).update(check_ways(quote, side, limit, silent))
    least = {"cheaper", "raise_limit"}
    use = least | {"shorter_question", "shorter_answer"}
    assert seen == {("fixed", "buyer"): least | {"object_in_time"}, ("fixed", "seller"): least,
                    ("metered", "buyer"): use | {"object_in_time"}, ("metered", "seller"): use,
                    ("staged", "buyer"): use | {"object_in_time", "shorter_step"}, ("staged", "seller"): use | {"shorter_step"}}


def test_only_what_really_helps_is_said():
    quote = by_use(100_000, 400_000, 100, 2000, 200)  # the question costs 10000, and a step 80000
    # Not a shorter question: a step alone is all that this limit allows, and nothing would be left to ask.
    assert ways(quote, "buyer", 80_000) == [
        {"way": "shorter_answer", "most": "175"}, {"way": "shorter_step", "most": "175"}, {"way": "cheaper", "most": "350004"},
        {"way": "object_in_time", "most": None}, {"way": "raise_limit", "most": "90000"}]
    assert [w["way"] for w in ways(quote, "seller", 40_000)] == ["shorter_answer", "shorter_step", "cheaper", "raise_limit"]
    assert ways(quote, "buyer", 80_000, silent=False) == ways(quote, "seller", 45_000) == []
    assert {"way": "shorter_question", "most": "50"} in ways(quote, "buyer", 85_000)
    assert [w["way"] for w in ways(quote, "buyer", 5000)] == ["raise_limit"], "the question alone is dearer"
    assert ways(fixed(1001), "seller", 100) == [{"way": "cheaper", "most": "200"}, {"way": "raise_limit", "most": "501"}]
    json.dumps(ways(quote, "buyer", 0))
    with pytest.raises(ValueError):
        ways(quote, "somebody", 1)


def test_the_module_says_what_it_does_not_cover():
    for word in ("model", "any good", "gas", "before the maintenance fee", "money is locked"):
        assert word in exposure.__doc__
    assert of(QUOTES[0]).view()["says_nothing_about_quality"] is True
