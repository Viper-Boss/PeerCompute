"""Two real programs that pay from one simulated wallet at the same moment, and a third one with another wallet.

Which program is first is decided by a line that holds one of its calls, see two_programs.py. The programs have order folders of
their own with a copy of the test key, or the same folder. They can agree if they use the same folder for the locks of the wallet.

Shown elsewhere and not repeated here: threads of one program (test_payment_states.py::test_two_contracts_do_not_use_the_same_transaction_number,
::test_requests_at_the_same_time_do_not_stop_each_other) and the locks themselves (test_numbers.py).
"""

import json
import time

import pytest
from node_world import begin, kill
from two_programs import CAP, SPEND, TwoWorld, until


@pytest.fixture
def two(rpc, tmp_path):
    made = []

    def new(**offer):
        made.append(TwoWorld(rpc, tmp_path, **offer))
        return made[-1]

    yield new
    for one in made:
        one.close()


def facts(t, what, said=None):
    """For the report of a run with -s."""
    p = (said or {}).get("payment") or {}
    print("\n" + what, {"sent": t.sent(), "paid": len(t.paid()), "missing": t.missing(), "kept": t.kept(), "allowed": [c.allowance() for c in (t.by_use, t.chain)]},
          (said or {}).get("code"), (said or {}).get("trouble"), {k: p.get(k) for k in ("state", "about", "charged", "allowance", "code", "next")})


def not_paid(said, *codes):
    """A certain no, with a reason that is not the price."""
    p = said["payment"]
    assert said["code"] == p["code"] and said["code"] in codes, (said["code"], said["trouble"])
    assert p["order"] and (p["charged"], p["next"]) == ("0", "order_again")
    assert p["state"] in ("refused", "not_authorised", "authorised_unpaid")
    assert "没有付款" in said["trouble"] or "没有生效" in said["trouble"]
    assert not any(words in said["trouble"] for words in ("价格核对", "预算", "待核实")), said["trouble"]


def is_paid(said):
    assert (said["payment"]["state"], said["trouble"]) == ("confirmed", None), said
    return said


def places_free(t):
    until(lambda: t.kept() == [0, 0], 15, "the free places")


# -- two programs that cannot agree: nothing worse than a certain no ----------------------------------------
@pytest.mark.parametrize("allowed", [True, False], ids=["payment", "allowance"])
def test_a_number_that_was_taken(two, allowed):
    """The first one has signed with a number that the other one uses before."""
    t = two()
    if allowed:
        t.allow(t.by_use, SPEND)
    one, other, before = t.program(), t.program("copy", desk="other"), t.sent()
    one.line.hold()
    one.ask("first")
    one.held()
    is_paid(other.fixed_over(order := other.fixed(shop=1)))
    one.line.release()
    said = one.over("first")
    facts(t, "number taken", said)
    not_paid(said, "number_taken")
    assert t.paid() == [order] and t.missing() == t.price and t.sent() == before + 2, "never again with another number"
    assert t.by_use.allowance() == (SPEND if allowed else 0)
    places_free(t)


def test_a_number_that_waits_with_another_one(two):
    """The other transaction has no block yet, and the node speaks of a price: that of the fee."""
    t = two()
    t.allow(t.by_use, SPEND)
    t.allow(t.chain, t.price)
    one, other, before = t.program(), t.program("copy", desk="other"), t.sent()
    with t.no_blocks():
        one.line.hold()
        one.ask("first")
        one.held()
        order = other.fixed(shop=1)
        until(lambda: t.sent() == before + 1)
        one.line.release()
        said = one.over("first")
        facts(t, "number waits", said)
        not_paid(said, "number_taken")
        until(lambda: t.kept()[0] == 0, 15, "the free place, though the other one is still under way")
    is_paid(other.fixed_over(order))
    assert t.paid() == [order]


def test_displaced_by_a_higher_fee(two):
    """The node takes the second transaction with the same number instead of the first, because the base fee went up between."""
    t = two()
    t.allow(t.by_use, SPEND)
    t.allow(t.chain, t.price)
    one, other, before = t.program(), t.program("copy", desk="other"), t.sent()
    with t.no_blocks():
        one.line.hold()
        one.ask("first")
        one.held()
        base = t.chain.w3.eth.get_block("latest")["baseFeePerGas"]
        t.do("anvil_setNextBlockBaseFeePerGas", hex(base * 3 // 2))
        t.do("evm_mine")
        other.line.hold()
        order = other.fixed(shop=1)
        other.held()
        one.line.release()
        until(lambda: t.sent() == before + 1)
        other.line.release()
        until(lambda: other.line.state()["sent"])
        waiting = one.look("first")["payment"]
        assert waiting["charged"] is None or waiting["next"] == "wait", "as long as the other one has no block, nobody can say"
        t.do("evm_mine")
        said = one.over("first")
        facts(t, "displaced", said)
        not_paid(said, "displaced")
    is_paid(other.fixed_over(order))
    assert t.paid() == [order] and t.sent() == before + 1 and t.by_use.allowance() == SPEND


def test_an_allowance_that_the_other_one_used(two):
    """Between the allowance and the payment of the first one the other one pays through the same contract."""
    t = two()
    one, other = t.program(), t.program("copy", desk="other")
    one.line.hold(method="eth_getTransactionReceipt", what="answer")
    one.ask("first")
    one.held()
    other.ask("second", "other", shop=1)
    second = is_paid(other.over("second"))
    one.line.release()
    said = one.over("first")
    facts(t, "allowance used", said)
    not_paid(said, "chain_refused", "wallet_busy")
    assert t.paid() == [second["order"]] and t.missing() == CAP and t.by_use.allowance() == 0
    places_free(t)


def test_an_allowance_of_the_other_one_under_way(two):
    """The second one has sent nothing itself, so nothing about it is unknown."""
    t = two()
    one, other, before = t.program(), t.program("copy", desk="other"), t.sent()
    with t.no_blocks():
        one.ask("first")
        until(lambda: t.sent() == before + 1)
        other.ask("second", "other", shop=1)
        said = other.over("second")
        facts(t, "allowance under way", said)
        not_paid(said, "wallet_busy")
        assert other.line.state()["sent"] == 0
    is_paid(one.over("first"))
    assert len(t.paid()) == 1 and t.by_use.allowance() == 0


@pytest.mark.parametrize("held", ["ours", "node"])
def test_a_node_program_with_the_same_key(two, held):
    """buyer.mjs knows nothing of the locks. Whoever comes late with its number is refused, and pays nothing."""
    t = two()
    t.allow(t.by_use, SPEND)
    one, other, before = t.program(), t.program("copy", desk="other"), t.sent()  # the other one only lends its line
    options = {"rpc": other.line.url, "key": str(t.tmp / "one" / "test-key"), "deployment": str(t.places), "record": str(t.tmp / "node.json"),
               "way": "market", "url": t.shops[1].url, "seller": t.shops[1].seller, "prompt": "node", "maxOutput": 100, "maxSpend": SPEND}
    if held == "ours":
        t.allow(t.chain, t.price)
        one.line.hold()
        order = one.fixed()
        one.held()
        begin("buyer.mjs", "buy", options).communicate(timeout=60)
        one.line.release()
        said = one.fixed_over(order)
        facts(t, "node first", said)
        p = said["payment"]
        assert (p["code"], p["charged"], p["next"]) == ("number_taken", "0", "order_again") and t.chain.allowance() == t.price
    else:
        other.line.hold()
        late = begin("buyer.mjs", "buy", options)
        other.held()
        order = one.fixed()
        is_paid(one.fixed_over(order))
        other.line.release()
        said, trouble = late.communicate(timeout=60)
        facts(t, "node late")
        assert late.returncode and "nonce" in trouble and t.paid() == [order], (said, trouble)
    kill(late) if held == "node" else None
    assert len(t.paid()) == 1 and t.sent() <= before + 4


# -- two programs that agree: both orders are completed ----------------------------------------------------
@pytest.mark.parametrize("folder", ["copy", "one"], ids=["own folder", "same folder"])
@pytest.mark.parametrize("contract", ["same", "another"])
def test_different_orders_at_the_same_moment(two, folder, contract):
    t = two()
    one, other, before = t.program(), t.program(folder), t.sent()
    one.line.hold()
    one.ask("first")
    one.held()
    press = lambda: other.ask("second", "other", None, shop=1)  # noqa: E731
    order = other.fixed(shop=1) if contract == "another" else None
    told = None if order else press()
    time.sleep(1.5)
    assert other.line.state()["sent"] == 0, "it waits"
    one.line.release()
    first = is_paid(one.over("first"))
    if folder == "one" and told:  # only one program at a time orders by use over one folder: a no at once, before a seller was asked
        assert told["error"] == "locked"
        one.end()
        assert "error" not in press()
    second = is_paid(other.fixed_over(order) if order else other.over("second"))
    facts(t, "both paid", second)
    order = order or second["order"]
    assert sorted(t.paid()) == sorted([first["order"], order]) and t.missing() == CAP + (t.price if contract == "another" else CAP)
    assert t.sent() == before + 4 and (t.by_use.allowance(), t.chain.allowance()) == (0, 0)
    until(lambda: t.runs() == 2, 20, "both answers")
    places_free(t)


# -- another wallet does not wait --------------------------------------------------------------------------
def test_another_wallet_goes_on(two):
    t = two()
    whose = t.wallet("two").address
    one, asked, free = t.program(wallet=False), t.program("copy", wallet=True), t.program("two")

    def buys(n):
        began = time.monotonic()
        free.ask(f"free-{n}", f"question {n}", shop=1)
        is_paid(free.over(f"free-{n}"))
        return round(time.monotonic() - began, 2)

    took = {"nobody waits": buys(0)}
    asked.ask("question", "asked", shop=1)
    until(lambda: asked.said("wallet")["wallet"]["pending"])
    took["a question is open in the wallet"] = buys(1)
    assert not asked.look("question")["over"]
    asked.end()
    one.line.hold()
    one.ask("first")
    one.held()
    took["a transaction has its number and is not sent"] = buys(2)
    assert one.line.state()["held"] == 1 and t.sent() == 0
    one.line.cut()
    one.line.release()
    took["the chain does not answer"] = buys(3)
    print("\nseconds:", json.dumps(took))
    assert len(t.paid(whose)) == 4 and max(took.values()) < took["nobody waits"] + 5


def test_a_folder_of_its_own_stops_at_orders_it_does_not_know(two):
    """The limit of a copied key: a payment that has no record in this folder could be one of its own that was lost. So it makes no new
    order, as after a restored backup (test_recovery.py), and says so before anything is kept or sent."""
    t = two()
    one, other = t.program(), t.program("copy")
    one.ask("first")
    is_paid(one.over("first"))
    before = t.sent()
    other.ask("second", "other", shop=1)
    said = other.over("second")
    facts(t, "later order", said)
    assert said["code"] == "older_records" and t.sent() == before and t.kept()[1] == 0
    one.ask("third", "third", shop=1)
    is_paid(one.over("third"))


@pytest.mark.parametrize("at", ["number", "allowance"])
def test_the_first_program_is_killed(two, at):
    """While it holds the number and has not sent, or between its allowance and its payment. Whoever waits goes on at once."""
    t = two()
    one, other = t.program(), t.program("copy")
    if at == "number":
        one.line.hold()
    else:
        one.line.hold(method="eth_getTransactionReceipt", what="answer")
    one.ask("first")
    one.held()
    other.ask("second", "other", shop=1)
    time.sleep(1)
    assert not other.look("second")["over"] and other.line.state()["sent"] == 0, "it waits"
    began = time.monotonic()
    one.end(kill=True)
    second = is_paid(other.over("second"))
    took = time.monotonic() - began
    print(f"\nkilled with its {at}: the second one was done after {took:.2f} s")
    assert took < 10
    one.line.release()  # what was held gets to the chain only now, after the death of its program
    one.start()
    said = one.over("first")
    facts(t, "after the restart", said)
    assert said["payment"]["charged"] == "0" and "价格核对" not in (said["trouble"] or "")
    assert t.paid() == [second["order"]] and t.missing() == CAP and t.by_use.allowance() == 0
    assert t.sent() == 2, "one allowance and one payment"
