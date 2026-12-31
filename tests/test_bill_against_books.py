"""The bill of a buyer against three accounts that do not know it: settlement.py, which follows the coins, the balance of the
buyer, and the balance of the maintenance address. Orders of every contract with every end, on a test chain of its own."""

import runpy
from pathlib import Path

import pytest

from peercompute import devchain, settlement
from peercompute.bill import FILTERS, fits, sums
from peercompute.history import History
from peercompute.protocol import Progress, Quote, SignedProgress, StagedQuote, charge, digest, sign

SCRIPT = runpy.run_path(str(Path(__file__).parents[1] / "scripts/usdc_settlement.py"))
START, TERMS = SCRIPT["START"], SCRIPT["TERMS"]
KIND = {"escrow": "fixed", "market": "fixed", "node_market": "fixed", "metered": "metered", "metered_market": "metered",
        "staged": "staged", "staged_market": "staged"}
WAY = {settlement.WAYS[field]: ("market" if field.endswith("market") else "direct", KIND[field]) for field in KIND}
ENDS = {"settled": "Settled", "disputed": "Rejected", "silent buyer": "Settled", "late seller": "Refunded", "given back": "Refunded",
        "used nothing": "Settled"}


class World(SCRIPT["Run"]):
    """Ends orders without looking after them, so that some stay open and some payments stay kept."""

    def __init__(self, rpc):
        super().__init__(rpc)
        self.ends, self.opened = {}, {}

    def pay(self, field, buyer="buyer", **changes):
        quote, number, signature = self.offer(field, **{"buyer": getattr(self, buyer).address} | changes)
        there = self.at(buyer, field)
        amount = quote.amount if isinstance(quote, Quote) else charge(quote, quote.maxInput, quote.maxOutput)
        there.approve(amount)
        there._send(self.paying(field, quote, signature) if buyer == "buyer" else there.escrow.functions.fund(tuple(quote.model_dump().values()), signature))
        return quote, number, amount

    def answer(self, field, quote, number, used=(97, 401), seen=350):
        seller = self.at("seller", field)
        if isinstance(quote, Quote):
            return seller.deliver(number, TERMS)
        said = Progress(orderId=number, inputUnits=used[0], outputUnits=min(seen, used[1]), textDigest=TERMS)
        more = (SignedProgress(progress=said, signature=sign(said, seller.deployment.escrow, self.buyer)),) if isinstance(quote, StagedQuote) else ()
        seller.deliver_use(number, TERMS, *used, *more)

    def order(self, field, way, **changes):
        quote, number, _ = self.pay(field, **changes)
        by_use, buyer, seller, stranger = KIND[field] != "fixed", *(self.at(who, field) for who in ("buyer", "seller", "stranger"))
        if ENDS[way] != "Refunded":
            self.answer(field, quote, number, (0, 0) if way == "used nothing" else (97, 401))
        if way in ("silent buyer", "late seller"):
            self.later(601)
        there = buyer.escrow.functions
        sender, call = {
            "settled": (buyer, there.confirm(number)), "used nothing": (buyer, there.confirm(number)),
            "silent buyer": (stranger, there.claim(number)), "late seller": (stranger, there.refund(number)),
            "given back": (seller, there.refund(number)),
            "disputed": (buyer, there.dispute(number, 97, 300) if by_use and KIND[field] != "staged" else there.reject(number)),
        }[way]
        sender._send(call)
        self.ends[number] = ENDS[way]
        return number


def compare(world, history, kept):
    """`kept`: what the contracts still have for the buyer now, order by order, as the test itself brought it about."""
    rows = history.collect().rows
    chain, me = world.chains["buyer"], world.buyer.address
    books = settlement.check(chain)
    assert books["agrees"], books["problems"]
    theirs = {o["order"]: o for o in books["orders"]}
    mine = {row["order"]: row for row in rows}
    assert len(mine) == len(rows) and set(mine) == world.ends.keys() | world.opened.keys()
    for number, row in mine.items():
        other = theirs[number]
        assert (row["way"], row["kind"]) == WAY[other["contract"]] and row["seller"] == world.seller.address
        assert (row["locked"], row["why"]) == (other["locked"], None)
        if number in world.opened:
            assert (row["state"], row["chain"]) == ("open", world.opened[number]) and other["state"] == "Funded"  # it does not look for answers
            assert {row[name] for name in ("back", "kept", "cost", "seller_net", "fee")} == {None}
            continue
        assert row["state"] == "settled" and row["chain"] == other["state"] == world.ends[number]
        there = kept.get(number, 0)
        assert row["kept"] == str(there) and int(row["back"]) == int(other["back_to_buyer"]) - there
        assert (row["seller_net"], row["fee"]) == (other["seller_net"], other["maintenance_fee"])
        assert int(row["cost"]) == int(other["locked"]) - int(other["back_to_buyer"])
    whole = sums(rows)
    got, opened = {name: int(value) for name, value in whole["settled"].items()}, int(whole["open"]["locked"])
    assert (whole["orders"], got["orders"], whole["open"]["orders"]) == (len(rows), len(world.ends), len(world.opened))
    assert got["kept"] == sum(kept.values()) and got["cost"] == got["seller_net"] + got["fee"]
    # Every coin that left the buyer was spent, is locked, or is kept for it. What it sold itself is no part of the bill.
    assert START - chain.balance(me) == got["cost"] + got["kept"] + opened - world.sold
    assert int(whole["market"]["fee"]) == got["fee"] and whole["direct"]["fee"] == "0"
    others = sum(int(theirs[n]["maintenance_fee"]) for n in theirs if n not in mine and "maintenance_fee" in theirs[n])
    due = sum(c.owed(world.maintenance) for c in chain.settlement_contracts() if c.fee_bps)
    assert chain.balance(world.maintenance) - world.fees_before == got["fee"] + others - due
    for way in FILTERS["way"]:
        for by in FILTERS["by"]:
            here = [n for n, o in theirs.items() if n in mine and way in ("all", WAY[o["contract"]][0])
                    and by in ("all", "fixed" if WAY[o["contract"]][1] == "fixed" else "by_use")]
            assert sorted(r["order"] for r in rows if fits(r, "all", way, by)) == sorted(here)
            assert int(sums(r for r in rows if fits(r, "settled", way, by))["settled"]["seller_net"]) == sum(
                int(theirs[n]["seller_net"]) for n in here if n in world.ends)
    return rows


@pytest.fixture
def world(rpc):
    world = World(rpc)
    world.sold, world.fees_before = 0, world.has()["maintenance"]
    return world


def test_every_contract_and_every_end(world, tmp_path):
    history = History(world.chains["buyer"], world.buyer.address, tmp_path)
    compare(world, history, {})  # nothing yet
    for field in KIND:
        for way in ENDS:
            if way != "used nothing" or KIND[field] != "fixed":
                world.order(field, way)
        if KIND[field] == "fixed":  # odd amounts, and a fee that is rounded down to nothing
            for amount in (1, 99, 100, 199, 201):
                for way in ("settled", "disputed"):
                    world.order(field, way, amount=amount)
        _, number, _ = world.pay(field)
        world.opened[number] = "Funded"
        quote, number, _ = world.pay(field)
        world.answer(field, quote, number)
        world.opened[number] = "Delivered"
    rows = compare(world, history, {})
    assert len(rows) == 7 * 7 + 4 + 3 * 10
    assert {(r["kind"], r["way"], r["chain"]) for r in rows} == {
        (kind, way, state) for way, kind in WAY.values() for state in ("Funded", "Delivered", "Settled", "Rejected", "Refunded")}
    assert compare(world, History(world.chains["buyer"], world.buyer.address, tmp_path), {}) == rows  # read anew, the same


def test_payments_that_failed_are_kept_and_come_back_later(world, tmp_path):
    """The coin refuses the buyer: what is due is neither back nor spent. Collected, it came back, and all of it at once."""
    history, me, kept = History(world.chains["buyer"], world.buyer.address, tmp_path), world.buyer.address, {}
    fields = ("escrow", "market", "metered_market", "staged")

    def blocked(way, field, **changes):
        quote, number, amount = world.pay(field, **changes)
        there = world.at("seller", field)
        if way == "Rejected":
            world.answer(field, quote, number)
        world.issuer_does("blacklist", me)
        if way == "Refunded":
            there._send(there.escrow.functions.refund(number))
        else:  # the buyer can still say no
            there = world.at("buyer", field)
            there._send(there.escrow.functions.reject(number) if KIND[field] != "metered" else there.escrow.functions.dispute(number, 97, 300))
        world.issuer_does("unBlacklist", me)
        world.ends[number] = way
        before = sum(value for n, value in kept.items() if n in where[field])
        where[field].add(number)
        kept[number] = there.owed(me) - before
        assert 0 < kept[number] <= amount

    where = {field: set() for field in fields}
    for field in fields:
        world.order(field, "settled")
        blocked("Refunded", field)
        blocked("Rejected", field)
    compare(world, history, kept)
    for field in fields[:3]:  # two orders at once in each contract; in the last one it stays
        world.at("stranger", field).collect(me)
        for number in where[field]:
            del kept[number]
        where[field].clear()
    assert len(kept) == 2
    compare(world, history, kept)
    blocked("Refunded", "market")  # after a collection the next one is kept again, and only that one
    compare(world, history, kept)
    world.issuer_does("blacklist", world.maintenance)  # a fee that did not arrive was paid by the buyer all the same
    world.order("market", "settled")
    world.issuer_does("unBlacklist", world.maintenance)
    rows = compare(world, history, kept)
    assert compare(world, History(world.chains["buyer"], me, tmp_path), kept) == rows


def test_what_others_bought_and_what_the_buyer_sold_is_no_part_of_the_bill(world, tmp_path):
    history, me = History(world.chains["buyer"], world.buyer.address, tmp_path), world.buyer.address
    devchain.faucet(world.rpc, world.deployment, world.stranger.address, START)
    world.order("market", "settled")
    for field in ("escrow", "market"):
        quote, number, amount = world.pay(field, buyer="stranger")  # from the same seller
        world.at("seller", field).deliver(number, TERMS)
        world.at("stranger", field).close("confirm", number)
    compare(world, history, {})

    # Now the buyer sells something in the market, and its pay is kept together with a refund that is due to it.
    chain, now = world.at("stranger", "market"), world.chains["buyer"].block_time()
    quote = Quote(buyer=world.stranger.address, seller=me, token=world.deployment.token, amount=5_000, termsHash=TERMS, expiresAt=now + 600,
                  deliveryWindow=600, reviewWindow=600, nonce="0x" + "77" * 32)
    number, signature = digest(quote, chain.deployment.escrow), sign(quote, chain.deployment.escrow, world.buyer)
    chain.approve(quote.amount)
    chain.fund(quote, signature)
    world.at("buyer", "market").deliver(number, TERMS)
    _, mine, amount = world.pay("market")
    world.issuer_does("blacklist", me)
    chain.close("confirm", number)
    seller = world.at("seller", "market")
    seller._send(seller.escrow.functions.refund(mine))
    world.issuer_does("unBlacklist", me)
    world.ends[mine] = "Refunded"
    assert chain.owed(me) == amount + 4_950
    compare(world, history, {mine: amount})
    chain.collect(me)
    world.sold = 4_950
    compare(world, history, {})


@pytest.mark.parametrize("field", ["market", "staged"])
def test_the_same_reader_follows_an_order_from_its_payment_to_its_end(world, tmp_path, field):
    history = History(world.chains["buyer"], world.buyer.address, tmp_path)
    quote, number, _ = world.pay(field)
    world.opened[number] = "Funded"
    compare(world, history, {})
    world.answer(field, quote, number)
    world.opened[number] = "Delivered"
    compare(world, history, {})
    world.at("buyer", field).close("reject", number)
    del world.opened[number]
    world.ends[number] = "Rejected"
    compare(world, history, {})


def test_pages_of_a_real_history_add_up_and_a_replaced_chain_leaves_nothing_behind(world, tmp_path):
    history, w3 = History(world.chains["buyer"], world.buyer.address, tmp_path), world.chains["buyer"].w3
    amounts = [1 + 7 * n for n in range(13)]
    for n, amount in enumerate(amounts):
        world.order(("escrow", "market")[n % 2], ("settled", "disputed", "given back")[n % 3], amount=amount)
    first = history.open(size=10)
    rest = history.open(size=10, page=2, snapshot=first["snapshot"])
    assert [len(first["orders"]), len(rest["orders"])] == [10, 3] and first["sums"]["all"] == first["sums"]["filter"] == rest["sums"]["all"]
    assert [r["locked"] for r in first["orders"] + rest["orders"]] == [str(a) for a in reversed(amounts)]  # the newest first
    for part in ("settled", "market", "direct"):
        for name, value in first["sums"]["all"][part].items():
            assert int(value) == int(first["sums"]["page"][part][name]) + int(rest["sums"]["page"][part][name]), (part, name)

    here, before = w3.provider.make_request("evm_snapshot", [])["result"], dict(world.ends)
    kept = {}
    _, number, amount = world.pay("market", amount=777)
    world.issuer_does("blacklist", world.buyer.address)
    seller = world.at("seller", "market")
    seller._send(seller.escrow.functions.refund(number))
    world.ends[number], kept[number] = "Refunded", amount
    compare(world, history, kept)
    assert w3.provider.make_request("evm_revert", [here])["result"] is True
    world.ends = before
    world.order("market", "settled", amount=555)  # other blocks with the same numbers
    world.order("staged_market", "disputed")
    rows = compare(world, history, {})
    assert "777" not in {row["locked"] for row in rows}
    assert history.open(size=10, page=2, snapshot=first["snapshot"])["orders"] == rest["orders"]  # that bill stays as it was
