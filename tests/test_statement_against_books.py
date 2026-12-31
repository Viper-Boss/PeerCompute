"""The statement of one order against what it does not read itself: the balances of all four sides before and after, settlement.py,
which goes through all orders of all people, and amounts worked out here from the written rules. And every single fact changed."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_bill_against_books import KIND, World
from test_history import Past
from test_usdc import contract_of

from peercompute import devchain, settlement, statement
from peercompute.history import History
from peercompute.protocol import STATES
from peercompute.statement import CHECKS, Statements

SIDES = ("buyer", "seller", "maintenance")
OTHER = "0x" + "ab" * 20


def reader(chain, home):
    return Statements(chain, History(chain, chain.account.address, home), home)


@pytest.fixture
def world(rpc, tmp_path):
    world = World(rpc)
    world.see = reader(world.chains["buyer"], tmp_path)
    world.address = {"buyer": world.buyer.address, "seller": world.seller.address, "maintenance": world.maintenance}
    world.held = lambda field: world.has() | {"in_escrow": world.at("buyer", field).balance(getattr(world.deployment, field))}
    return world


@pytest.fixture
def past(rpc, tmp_path):
    past = Past(rpc, tmp_path)
    past.see = reader(past.chain, past.home)
    return past


def says(found, verdict="agrees"):
    """The amounts as numbers. Nothing is left open, and what is shown adds up to the last unit."""
    assert (found["verdict"], found["why"]) == (verdict, None), found["checks"]
    assert [c["name"] for c in found["checks"]] == list(CHECKS) and all(c["ok"] is True for c in found["checks"])
    got = {name: None if value is None else int(value) for name, value in found["amounts"].items()}
    if verdict == "open":
        assert (got["back"], got["seller_net"], got["fee"], found["waiting"]) == (None,) * 4 and got["in_escrow"] == got["locked"]
    else:
        assert got["locked"] == got["back"] + got["seller_net"] + got["fee"] + got["in_escrow"]
        assert got["in_escrow"] == sum(map(int, found["waiting"].values()))
    return got


def silent(found):
    """No amount at all, and above all no zero. Only what may still be taken is known without this order."""
    assert found["verdict"] in ("differs", "unknown") and found["why"], found
    assert {value for name, value in found["amounts"].items() if name != "allowance_left"} == {None}
    assert found["waiting"] is found["gross"] is None


def run(world, field, way, used=(97, 401), seen=350, blocked=(), **changes):
    """One order from its payment to its end, and what each side then has more or less than before. Works out what is due by the rules."""
    before = world.held(field)
    quote, number, locked = world.pay(field, **changes)
    by_use, there = KIND[field] != "fixed", {who: world.at(who, field) for who in ("buyer", "seller", "stranger")}
    charge = (quote.inputPrice * used[0] + quote.outputPrice * used[1]) // 1000 if by_use else locked
    agreed = (quote.inputPrice * used[0] + quote.outputPrice * min(seen, used[1])) // 1000 if by_use else 0
    if way not in ("Funded", "late seller", "given back"):
        world.answer(field, quote, number, used, seen)
    if way in ("silent buyer", "late seller"):
        world.later(601)
    for who in blocked:
        world.issuer_does(*(("pause",) if who == "pause" else ("blacklist", world.address[who])))
    calls = there["buyer"].escrow.functions
    who, call = {"settled": ("buyer", "confirm"), "disputed": ("buyer", "dispute" if KIND[field] == "metered" else "reject"),
                 "silent buyer": ("stranger", "claim"), "late seller": ("stranger", "refund"), "given back": ("seller", "refund")}.get(way, (None, None))
    if call:
        there[who]._send(calls[call](number, *((used[0], min(seen, used[1])) if call == "dispute" else ())))
    for who in blocked:
        world.issuer_does(*(("unpause",) if who == "pause" else ("unBlacklist", world.address[who])))
    gross = {"settled": charge, "silent buyer": charge, "disputed": agreed + (charge - agreed) // 2}.get(way, 0)
    fee = gross // 100 if field.endswith("market") else 0
    after = world.held(field)
    return SimpleNamespace(number=number, field=field, locked=locked, gross=gross, change={side: after[side] - before[side] for side in after},
                           due={"buyer": locked - gross, "seller": gross - fee, "maintenance": fee})


def compare(world, order, way="", blocked=()):
    """One finished order. Returns what waits in the contract."""
    found = world.see.of(order.number)
    got, due = says(found), order.due
    waits = {who: due[who] if who in blocked or "pause" in blocked else 0 for who in SIDES}
    assert found["waiting"] == {who: str(amount) for who, amount in waits.items()}, (order.field, way)
    assert (got["authorised"], got["allowance_left"], got["locked"], int(found["gross"])) == (order.locked, 0, order.locked, order.gross)
    arrived = {"buyer": got["back"], "seller": got["seller_net"], "maintenance": got["fee"]}
    assert arrived == {who: due[who] - waits[who] for who in SIDES}, (order.field, way)
    assert order.change == {**arrived, "buyer": got["back"] - got["locked"], "in_escrow": got["in_escrow"]}, "the balances say something else"
    return waits


def with_the_books(world, orders):
    """All finished orders at once against settlement.check and against the bill. Returns what was said of each."""
    books = settlement.check(world.chains["buyer"])
    assert books["agrees"], books["problems"]
    theirs = {o["order"]: o for o in books["orders"]}
    bill = {row["order"]: row for row in world.see.history.collect().rows}
    assert theirs.keys() == bill.keys() >= {o.number for o in orders}
    seen = {order.number: world.see.of(order.number) for order in orders}
    for order in orders:
        found, other, row = seen[order.number], theirs[order.number], bill[order.number]
        got, waits = says(found), {who: int(amount) for who, amount in found["waiting"].items()}
        assert (found["contract"], found["way"], found["chain"]) == (
            getattr(world.deployment, order.field), "market" if order.field.endswith("market") else "direct", other["state"])
        whole = [got["locked"], got["back"] + waits["buyer"], got["seller_net"] + waits["seller"], got["fee"] + waits["maintenance"]]
        assert whole == [int(other[name]) for name in ("locked", "back_to_buyer", "seller_net", "maintenance_fee")]
        assert whole == [int(row["locked"]), int(row["back"]) + int(row["kept"]), int(row["seller_net"]), int(row["fee"])]
    return seen


def test_every_contract_and_every_end(world):
    done, opened = [], {}
    for field in KIND:
        for way in ("settled", "disputed", "silent buyer", "late seller", "given back"):
            done.append(order := run(world, field, way))
            assert set(compare(world, order, way).values()) == {0}
        if KIND[field] != "fixed":
            done.append(order := run(world, field, "settled", used=(0, 0)))
            compare(world, order)
            assert order.gross == 0 and order.change["buyer"] == 0
        for state in ("Funded", "Delivered"):
            order = run(world, field, state)
            opened[order.number] = state, order
    for number, (state, order) in opened.items():
        found = world.see.of(number)
        got = says(found, "open")
        assert (found["state"], found["chain"]) == ("open", state)
        assert -order.change["buyer"] == order.change["in_escrow"] == got["in_escrow"] == order.locked
    with_the_books(world, done)


def test_the_fee_is_one_percent_of_what_was_sold_rounded_down(world):
    done = []
    for field in KIND:
        by_use = KIND[field] != "fixed"
        for amount in (1, 99, 100, 101, 199, 201) if field in ("market", "metered_market") else (100, 201):
            for way in ("settled", "disputed"):
                # By use one unit costs one: so many units are sold, and of a disputed answer three units fewer are agreed on.
                changes = {"used": (0, amount), "seen": max(0, amount - 3), "inputPrice": 1000, "outputPrice": 1000} if by_use else {"amount": amount}
                done.append(order := run(world, field, way, **changes))
                assert order.gross == (amount if way == "settled" else max(0, amount - 2) if by_use else amount // 2)
                compare(world, order, (way, amount))
                assert (order.due["maintenance"] == 0) == (order.gross < 100 or not field.endswith("market"))
    with_the_books(world, done)


def test_payments_that_the_coin_refused(world):
    """They wait under the name of their owner, all of an account are collected at once, and the next one waits again."""
    stranger, done = world.chains["stranger"], []
    for field in ("market", "metered_market", "staged_market", "escrow"):
        for blocked in (("buyer",), ("seller",), ("maintenance",), ("pause",)):
            done.append(order := run(world, field, "disputed", blocked=blocked))
            waits = compare(world, order, blocked=blocked)
            assert (sum(waits.values()) > 0) == (blocked != ("maintenance",) or field != "escrow")
        done.append(order := run(world, field, "given back", blocked=("buyer",)))
        assert compare(world, order, blocked=("buyer",))["buyer"] == order.locked

    def waiting():
        seen = with_the_books(world, done)
        return {who: {(o.field, o.number): int(seen[o.number]["waiting"][who]) for o in done} for who in SIDES}

    for who in SIDES:  # one account after the other, and three orders of it at once in each contract
        before, has = waiting(), world.has()
        there = before[who]
        for field in {o.field for o in done}:
            assert world.at("buyer", field).owed(world.address[who]) == sum(v for (f, _), v in there.items() if f == field)
        settlement.collect(stranger, world.address[who])
        assert world.has() == has | {who: has[who] + sum(there.values())}
        assert waiting() == before | {who: dict.fromkeys(there, 0)}, "nobody else got anything"

    again = run(world, "market", "disputed", blocked=("pause",), amount=500)  # less than before, so nobody can take one collection for the other
    compare(world, again, blocked=("pause",))
    seen = with_the_books(world, [*done, again])
    assert all(says(seen[o.number])["in_escrow"] == 0 for o in done), "what was collected before did not come back"
    for who in SIDES:
        settlement.collect(stranger, world.address[who])
    assert {says(found)["in_escrow"] for found in with_the_books(world, [*done, again]).values()} == {0} == {world.held("market")["in_escrow"]}


def test_equal_orders_in_one_block_gifts_and_orders_of_others(past, tmp_path):
    market, seller = contract_of(past.chain, "market"), past.seller
    calls, escrow = market.escrow.functions, market.deployment.escrow
    offers = [past.offered(amount=501) for _ in range(3)]

    def together(*sent):
        past.ask("evm_setAutomine", False)
        for key, call in sent:
            past.ask("eth_sendTransaction", {"from": key.address, "to": call.address, "data": call._encode_transaction_data(), "gas": hex(900_000)})
        past.ask("evm_mine")
        past.ask("evm_setAutomine", True)

    # Each payment has an allowance of its own just before it, and somebody gives the contract the same amount in between.
    devchain.faucet(past.rpc, past.deployment, seller.address, 2 * 501)
    gift = seller, market.token.functions.transfer(escrow, 501)
    together(gift, *((past.key, call) for n, o in enumerate(offers) for call in (market.token.functions.approve(escrow, 501 + n), market.funding(o))))
    assert market.balance(escrow) == 4 * 501
    assert [says(past.see.of(o.id), "open")["in_escrow"] for o in offers] == [501] * 3
    together(*((seller, calls.deliver(o.id, "0x" + "22" * 32)) for o in offers))
    together(gift, *((past.key, calls[what](o.id)) for o, what in zip(offers, ("confirm", "reject", "confirm"), strict=True)))
    seen = [past.see.of(o.id) for o in offers]
    assert [tuple(says(s).values()) for s in seen] == [(501, 2, 501, 0, 496, 5, 0), (502, 2, 501, 251, 248, 2, 0), (503, 2, 501, 0, 496, 5, 0)]
    for found in seen:  # its own movements and nothing of its neighbours: one in, one or two out, and the fee
        moved = [int(e["parts"][0][1]) for e in found["events"] if e["event"] == "Transfer"]
        assert moved == [501, *(int(found["amounts"][name]) for name in ("back", "seller_net", "fee") if found["amounts"][name] != "0")]
    assert settlement.check(past.chain)["agrees"] and market.balance(escrow) == 2 * 501
    for key in (seller, past.chain.w3.eth.account.create()):
        other = reader(type(past.chain)(past.rpc, past.deployment, key), tmp_path / key.address)
        assert {other.of(o.id) for o in offers} == {None} and other.of("0x" + "12" * 32) is None


# -- contradictions ------------------------------------------------------------------------------------
def changed(facts):
    """Every single fact missing, there twice, or a little different."""
    def twisted(e):
        for key, value in e.args.items():
            if key == "state":
                yield from ((f"{e.kind}.state", replace(e, args=e.args | {key: n})) for n in range(len(STATES)) if n != value)
            elif isinstance(value, int):
                yield from ((f"{e.kind}.{key}", replace(e, args=e.args | {key: value + d})) for d in (1, -1))
            elif isinstance(value, str) and len(value) == 42:
                yield f"{e.kind}.{key}", replace(e, args=e.args | {key: OTHER})
        yield f"{e.kind}.tx", replace(e, tx="0x" + "00" * 32)

    for part, name in (("events", ""), ("moves", ""), ("collected", ""), ("kept_all", "all ")):
        all_ = getattr(facts, part)
        for n, e in enumerate(all_):
            yield f"-{name}{e.kind}", replace(facts, **{part: all_[:n] + all_[n + 1:]})
            yield f"2x{name}{e.kind}", replace(facts, **{part: [*all_, replace(e, index=e.index + 1000)]})
            yield from ((name + what, replace(facts, **{part: all_[:n] + [other] + all_[n + 1:]})) for what, other in twisted(e))
    yield "-Approval", replace(facts, approval=None)
    for d in (1, -1):
        yield "Approval.value", replace(facts, approval=replace(facts.approval, args=facts.approval.args | {"value": facts.approval.args["value"] + d}))
        yield from ((name, replace(facts, **{name: getattr(facts, name) + d})) for name in ("spent", "rest"))
        yield from (("owed", replace(facts, owed=facts.owed | {who: amount + d})) for who, amount in facts.owed.items())
    yield from ((name, replace(facts, **{name: value})) for name, value in (
        ("escrow", OTHER), ("maintenance", OTHER), ("bps", 100 - facts.bps), ("by_use", not facts.by_use)))
    stored = facts.stored
    states = ({"state": state} for state in STATES if state != stored.state)
    for other in ({"buyer": OTHER}, {"seller": OTHER}, {"amount": stored.amount + 1}, {"amount": stored.amount - 1}, *states):
        yield "stored", replace(facts, stored=replace(stored, **other))


# These say nothing about an amount: times, counts (the charge is what is checked), and a second copy of a count.
IDLE = {"Funded.deliverBy", "Delivered.reviewBy", "Used.inputUnits", "Used.outputUnits", "Disputed.inputUnits", "Disputed.outputUnits",
        "Delivered.tx", "Used.tx", "Disputed.tx", "FeePaid.tx", "2xUsed", "2xDisputed", "all Owed.tx"}
ROUNDED = {"Used.charge", "Disputed.undisputed"}  # one unit more or less may be rounded away where a half is taken
NOT_YET = {"bps", "maintenance", "by_use"}  # as long as nothing was earned there is no fee


def test_no_single_fact_can_be_wrong_unnoticed(world, monkeypatch):
    """Each one leads to no amount at all, or it says nothing about an amount and all of them stay as they are."""
    cases = {way: run(world, field, way) for field, way in (
        ("escrow", "Funded"), ("metered_market", "Delivered"), ("node_market", "settled"), ("staged", "settled"), ("escrow", "disputed"),
        ("staged_market", "disputed"), ("metered", "disputed"), ("market", "given back"))[::-1]}
    cases = {f"{order.field} {way}": order for way, order in cases.items()}
    cases["metered_market disputed"] = run(world, "metered_market", "disputed", blocked=("pause",))
    for who in SIDES:
        settlement.collect(world.chains["stranger"], world.address[who])
    cases["market disputed"] = run(world, "market", "disputed", blocked=("pause",))
    whole, real, slipped = world.see.history.collect(), statement.read, {}
    monkeypatch.setattr(world.see.history, "collect", lambda: whole)  # the bill stays, so that only one thing changes
    monkeypatch.setattr(statement, "TRIES", 1)
    count = 0
    for name, order in cases.items():
        with monkeypatch.context() as change:
            facts = []
            change.setattr(statement, "read", lambda *asked, facts=facts: facts.append(real(*asked)) or facts[0])
            true = world.see.of(order.number)
            says(true, "open" if order.gross == 0 and order.change["in_escrow"] and order.field != "market" else "agrees")
            for what, wrong in changed(facts[0]):
                change.setattr(statement, "read", lambda *_, wrong=wrong: wrong)
                found, count = world.see.of(order.number), count + 1
                if found["verdict"] in ("agrees", "open"):
                    assert (found["amounts"], found["waiting"], found["gross"]) == (true["amounts"], true["waiting"], true["gross"]), (name, what)
                    slipped.setdefault(name, set()).add(what)
                else:
                    silent(found)
    assert count > 400
    for name, what in slipped.items():
        nothing_yet, free = cases[name].gross == 0, set() if "market" in name else {"maintenance"}
        assert what <= IDLE | free | (ROUNDED if "disputed" in name or nothing_yet else set()) | (NOT_YET | {"-Used"} if nothing_yet else set()), name


def test_two_sources_that_agree_on_something_wrong(world, monkeypatch):
    """The contract and the coin say the same, but it is not what was agreed: only the written rules can tell."""
    def divided(facts, order, fee, to_buyer, gross):
        """As if the contract had divided it like this, and the coin had moved like this."""
        paid, end = facts.moves[0], next(e for e in facts.events if e.kind == "Closed")
        shares = {"buyer": to_buyer, "seller": order.locked - to_buyer - fee, "maintenance": fee}
        said = [replace(end, args=end.args | {"toBuyer": to_buyer, "toSeller": shares["seller"]})]
        if gross:
            said.append(replace(end, index=end.index + 1, kind="FeePaid", args={"maintenance": world.maintenance, "gross": gross, "fee": fee}))
        moves = [replace(paid, tx=end.tx, block=end.block, index=50 + n, args={"from": facts.escrow, "to": world.address[who], "value": amount})
                 for n, (who, amount) in enumerate(shares.items()) if amount]
        return replace(facts, events=[e for e in facts.events if e.kind not in ("Closed", "FeePaid")] + said, moves=[paid, *moves])

    real = statement.read
    # The fee, what goes back, and the amount of which the fee is said to be taken. The first one is right each time.
    for field, way, right, *wrongs in (
            ("market", "settled", (1, 0, 199), (2, 0, 199), (0, 0, 199), (1, 1, 198), (2, 0, 200)),  # rounded up, none, something back
            ("market", "disputed", (0, 100, 99), (1, 100, 99), (1, 100, 199), (0, 99, 100)),  # also of what came back; the odd unit
            ("market", "given back", (0, 199, 0), (1, 198, 199), (1, 198, 1)),  # nothing was sold
            ("escrow", "settled", (0, 0, 0), (1, 0, 199), (0, 0, 199))):  # direct is free
        order = run(world, field, way, amount=199)
        for shares in (right, *wrongs):
            monkeypatch.setattr(statement, "read", lambda *asked, order=order, shares=shares: divided(real(*asked), order, *shares))
            found = world.see.of(order.number)
            if shares == right:
                assert says(found)["fee"] == order.due["maintenance"] == right[0]
            else:
                silent(found)
                assert {c["name"]: c["ok"] for c in found["checks"]}["rules"] is False, (field, way, shares)


def test_what_only_one_check_can_see(world, monkeypatch):
    """So that none of them is there for nothing. Among them what other orders of the same account could hide."""
    first, second = (run(world, "market", "disputed", blocked=("seller",)) for _ in range(2))
    settlement.collect(world.chains["stranger"], world.address["seller"])
    last = run(world, "market", "disputed", blocked=("seller",))  # this waits, while the two before it were collected
    opened, escrow = run(world, "market", "Funded"), world.deployment.market
    assert last.due["seller"] == first.due["seller"] > 0
    real = statement.read

    def seen(order, **changes):
        def read(*asked):
            facts = real(*asked)
            return replace(facts, **{name: how(getattr(facts, name)) for name, how in changes.items()})

        monkeypatch.setattr(statement, "read", read)
        return world.see.of(order.number)

    def noticed(order, *names, verdict="differs", **changes):
        silent(found := seen(order, **changes))
        assert found["verdict"] == verdict and tuple(c["name"] for c in found["checks"] if c["ok"] is not True) == names, (changes.keys(), found["checks"])

    def allowed(value):
        return lambda e: replace(e, args=e.args | {"value": value})

    def twice(sender):
        return lambda moves: [*moves, *(replace(m, index=m.index + 1000) for m in moves if m.args["from"] == sender)]

    # A payment is missing, at the end of the order or when it was collected: then the sum is short as well.
    for order, who in ((first, "buyer"), (last, "buyer"), (first, "seller"), (first, "maintenance")):
        noticed(order, "paid_out", "whole", "bill", moves=lambda moves, who=who: [m for m in moves if m.args["to"] != world.address[who]])
    for order, waits in ((first, 0), (second, 0), (last, last.due["seller"]), (opened, opened.locked)):
        assert says(seen(order), "open" if order is opened else "agrees")["in_escrow"] == waits
        noticed(order, "permitted", approval=lambda e: None, verdict="unknown")
        noticed(order, "permitted", approval=allowed(order.locked - 1), rest=lambda n: None)
        noticed(order, "permitted", approval=allowed(10**15))
        noticed(order, "paid_out", moves=twice(world.address["buyer"]))  # the buyer was charged twice
        if order is not opened:
            noticed(order, "paid_out", moves=twice(escrow))  # and here somebody was paid twice
            noticed(order, "contract", owed=lambda now: {who: amount + 1 for who, amount in now.items()})
            silent(seen(order, collected=lambda all_: []))  # the node left out the collection
            noticed(order, "contract", kept_all=lambda all_: all_[:-1])
        if waits:
            noticed(order, *(("whole",) if order is opened else ()), "contract", held=lambda now, waits=waits: waits - 1)
    fee = {"maintenance": world.maintenance, "gross": 100, "fee": 1}
    noticed(opened, "rules", "paid_out", events=lambda all_: [*all_, replace(all_[0], index=1000, kind="FeePaid", args=fee)])  # before the end
    whole = world.see.history.collect()
    for name in ("locked", "back", "kept", "seller_net", "fee"):
        rows = [row | ({name: str(int(row[name]) + 1)} if row["order"] == first.number else {}) for row in whole.rows]
        monkeypatch.setattr(world.see.history, "collect", lambda rows=rows: replace(whole, rows=rows))
        noticed(first, "bill")


def test_one_payment_is_no_proof_for_another_account(world, monkeypatch):
    """Two accounts collect in the same transaction, as another contract could do it. The payment to one of them is missing."""
    order, real = run(world, "market", "disputed", blocked=("pause",)), statement.read
    for who in SIDES:
        settlement.collect(world.chains["stranger"], world.address[who])

    def together(lost, *asked):
        facts = real(*asked)
        first, txs = facts.collected[0], {e.tx for e in facts.collected}
        collected, moves = ([replace(e, tx=first.tx, block=first.block, block_hash=first.block_hash, index=100 * k + n) if e.tx in txs else e
                             for n, e in enumerate(part)] for k, part in enumerate((facts.collected, facts.moves)))
        return replace(facts, collected=collected, moves=[m for m in moves if m.args["to"] != lost])

    for who in (None, *SIDES):
        monkeypatch.setattr(statement, "read", lambda *asked, who=who: together(world.address.get(who), *asked))
        found = world.see.of(order.number)
        if who is None:
            assert says(found)["in_escrow"] == 0
        else:
            silent(found)


def test_coins_that_left_without_an_order(past):
    """What is said to be still there has to be there."""
    order, escrow = past.order("escrow", "", amount=700), past.deployment.escrow
    assert says(past.see.of(order), "open")["in_escrow"] == 700
    past.ask("anvil_impersonateAccount", escrow)
    past.ask("anvil_setBalance", escrow, hex(10**20))
    past.send(SimpleNamespace(address=escrow), past.chain.token.functions.transfer(past.seller.address, 1))
    assert past.chain.balance(escrow) == 699 and not settlement.check(past.chain)["agrees"]
    silent(past.see.of(order))


# -- looking ---------------------------------------------------------------------------------------------
def test_looking_pays_nothing_and_replaced_blocks_are_read_again(past, monkeypatch):
    kept, changing = past.order(amount=1001), past.order("escrow", "deliver", amount=2001)
    everybody = (past.address, past.seller.address, past.deployment.maintenance, *(c.deployment.escrow for c in past.chain.settlement_contracts()))

    def state():
        eth = past.chain.w3.eth
        return [(eth.get_transaction_count(a), eth.get_balance(a), past.chain.balance(a)) for a in everybody]

    def look(see):
        return [see.of(order) | {"block": None, "as_of": None} for order in (kept, changing)]  # the test chain goes on by itself

    before = state()
    seen = look(past.see)
    assert seen == look(past.see) == look(reader(past.chain, past.home)) and state() == before
    assert (says(seen[0])["fee"], says(seen[1], "open")["in_escrow"]) == (10, 2001)

    mark, there, real = past.ask("evm_snapshot"), contract_of(past.chain, "escrow").escrow.functions, Statements._hash
    ending = [lambda: past.send(past.key, there.confirm(changing))]
    with monkeypatch.context() as change:  # it ends just between the bill and the look at the order: all of it is still said of one block
        change.setattr(Statements, "_hash", lambda self, number: (ending and ending.pop()(), real(self, number))[1])
        assert says(past.see.of(changing), "open")["in_escrow"] == 2001 and not ending
    gone = past.order(amount=3001)
    assert says(past.see.of(changing))["seller_net"] == 2001 and says(past.see.of(gone))["fee"] == 30
    assert past.ask("evm_revert", mark)
    past.send(past.key, there.reject(changing))
    past.later(1)
    now = says(past.see.of(changing))
    assert (now["back"], now["seller_net"], now["fee"], now["in_escrow"]) == (1001, 1000, 0, 0) and past.see.of(kept)["amounts"] == seen[0]["amounts"]
    silent(lost := past.see.of(gone))
    assert (lost["why"], lost["at_most"]) == ("maybe_paid", "3001"), "it may come back, and is no zero"


def test_without_the_chain_nothing_is_known_of_the_order_of_another_wallet(past, monkeypatch):
    mine, other = past.order(amount=1001), past.offered(amount=5, buyer=past.chain.w3.eth.accounts[3])
    past.write("market", other)
    assert past.see.of(other.id) is None

    def away():
        raise statement.Problem("unreachable", "", 503)

    monkeypatch.setattr(past.see.history, "collect", away)
    for order, most in ((mine, "1001"), (other.id, None)):
        silent(found := past.see.of(order))
        assert (found["at_most"], found["seller"] is None, found["amounts"]["allowance_left"]) == (most, most is None, None)
