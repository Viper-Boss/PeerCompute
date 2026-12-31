"""The whole bill of a buyer: every order once, on the same page as long as it is turned, and nothing unknown as a zero."""

import json
import re
import secrets
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from conftest import CONFIG
from fastapi.testclient import TestClient
from test_settlement import issuer
from test_usdc import Offered, contract_of

from peercompute import devchain, history, settlement, webui
from peercompute.bill import WRONG
from peercompute.buyer import Purchase
from peercompute.chain import Chain, ChainError
from peercompute.hall import Hall, hall_app
from peercompute.history import History
from peercompute.local import load_or_create_key, write_private
from peercompute.metered import StagedStream, Stream
from peercompute.protocol import InferenceRequest, MeteredOffer, Offer, Progress, Quote, SignedInference, SignedStream, StagedOffer, StreamRequest, Terms, sign
from peercompute.webui import Problem

SECRET, NONE, SIGNED = "a very private question", "0x" + 64 * "0", "0x" + 65 * "11"
TERMS = Terms.model_validate(CONFIG["terms"])
FOLDER = {"metered": "streams", "metered_market": "streams", "staged": "staged", "staged_market": "staged"}
CAP = (1000 * 97 + 2469 * 462) // 1000  # of the quotes by use in test_usdc


class Past:
    """Makes a long history fast: transactions of accounts that the test chain signs for itself, and records as the programs write them."""

    def __init__(self, rpc, home, deployment=None):
        self.rpc, self.home = rpc, home / "buyer"
        self.deployment = deployment or devchain.deploy(rpc)
        self.key, self.seller = load_or_create_key(self.home), load_or_create_key(home / "seller")
        self.chain = Chain(rpc, self.deployment, self.key).market()
        for key in (self.key, self.seller):
            devchain.faucet(rpc, self.deployment, key.address, 10**24 if key is self.key else 0)
            self.ask("anvil_impersonateAccount", key.address)
            self.ask("anvil_setBalance", key.address, hex(10**24))
        for contract in self.chain.settlement_contracts():
            self.send(self.key, contract.token.functions.approve(contract.deployment.escrow, 2**255))
        self.address = self.key.address
        self.history = History(self.chain, self.address, self.home)

    def ask(self, method, *values):
        said = self.chain.w3.provider.make_request(method, list(values))
        assert "error" not in said, said
        return said["result"]

    def send(self, key, call):
        tx = self.ask("eth_sendTransaction", {"from": key.address, "to": call.address, "data": call._encode_transaction_data(), "gas": hex(900_000)})
        assert self.chain.w3.eth.wait_for_transaction_receipt(tx, poll_latency=0.002)["status"] == 1, call.fn_name

    def offered(self, field="market", **changes):
        return Offered(contract_of(self.chain, field), field, changes.pop("buyer", self.address), changes.pop("seller", self.seller), **changes)

    def fund(self, field, offer):
        self.send(self.key, contract_of(self.chain, field).funding(offer))

    def end(self, field, offer, end, use=(50, 90)):
        """end: the calls after the payment, for example "deliver confirm"."""
        there = contract_of(self.chain, field).escrow.functions
        for what in end.split():
            if what == "deliver":
                more = () if field not in FOLDER else (*use, *([(0, 0, NONE), "0x"] if FOLDER[field] == "staged" else []))
                self.send(self.seller, there.deliver(offer.id, "0x" + "22" * 32, *more))
            else:
                self.send(self.seller if what == "refund" else self.key, there[what](offer.id))

    def order(self, field="market", end="deliver confirm", use=(50, 90), record=True, **changes):
        offer = self.offered(field, **changes)
        if record:
            self.write(field, offer)
        self.fund(field, offer)
        self.end(field, offer, end, use)
        return offer.id

    def write(self, field, offer, folder=None, sent=True, seen=None, model="tiny", change=None, **more):
        """The record of an order. change: what to do with its fields before it is written."""
        escrow, terms = contract_of(self.chain, field).deployment.escrow, TERMS.model_copy(update={"model": model})
        said = {"protocol": "x", "chain_id": 31337, "escrow": escrow, "terms": terms, "quote": offer.quote, "signature": offer.signature}
        if isinstance(offer.quote, Quote):
            request = InferenceRequest(orderId=offer.id, promptDigest=NONE, maxTokens=1, temperatureMilli=0, seed=0)
            made = Purchase("http://127.0.0.1:1", Offer(**said), SignedInference(request=request, prompt=SECRET, prompt_salt=NONE, signature=SIGNED),
                            fund_tx=seen, payment_sent=sent)
        else:
            staged = FOLDER[field] == "staged"
            request = StreamRequest(orderId=offer.id, promptDigest=NONE, temperatureMilli=0, seed=0)
            del said["protocol"]
            made = (StagedStream if staged else Stream)(
                "http://127.0.0.1:1", (StagedOffer if staged else MeteredOffer)(**said),
                SignedStream(request=request, prompt=SECRET, prompt_salt=NONE, signature=SIGNED), payment_sent=sent, fund_tx=seen, **more)
        fields = json.loads(made.to_json())
        path = self.home / (folder or FOLDER.get(field, "orders")) / f"{offer.id}.json"
        write_private(path, json.dumps(change(fields) if change else fields))
        return path

    def later(self, seconds):
        self.ask("evm_increaseTime", seconds)
        self.ask("evm_mine")

    def rows(self):
        return self.history.collect().rows

    def row(self, order_id):
        [found] = [r for r in self.rows() if r["order"] == order_id]
        return found


@pytest.fixture
def past(rpc, tmp_path):
    return Past(rpc, tmp_path)


def turned(opened, **wanted):
    """Every page of one bill, one after the other."""
    first = opened(**wanted)
    pages = [first] + [opened(**wanted, page=n, snapshot=first["snapshot"]) for n in range(2, first["page"]["pages"] + 1)]
    assert [p["page"]["number"] for p in pages] == list(range(1, len(pages) + 1))
    return pages


def ids(pages):
    return [r["order"] for p in pages for r in p["orders"]]


def test_more_than_the_lists_of_the_hall_show(past):
    """Nothing, one, 50 and 51 by use, 100 and 101 fixed, and all 152 of them, compared with the coins that moved."""
    see = past.history.open
    empty = see()
    assert empty["orders"] == [] and empty["page"] == {"number": 1, "pages": 1, "size": 25, "from": 0, "to": 0}
    assert empty["sums"]["all"]["orders"] == 0 and empty["address"] == past.address
    ends, made = ("deliver confirm", "deliver reject", "refund"), []
    for n in range(101):
        if n == 1:
            one = see()
            assert (one["page"]["from"], one["page"]["to"], ids([one])) == (1, 1, made)
        if n == 100:
            full = turned(see, by="fixed", size=100)
            assert len(full) == 1 and ids(full) == made[::-1] and full[0]["page"]["to"] == 100
        made.append(past.order(("market", "escrow")[n % 2], ends[n % 3], amount=1001 + n))
    for n in range(51):
        if n == 50:
            half = turned(see, by="by_use", size=50)
            assert len(half) == 1 and len(half[0]["orders"]) == 50
        made.append(past.order(tuple(FOLDER)[n % 4], ("deliver confirm", "refund")[n % 5 == 0], use=(n, 2 * n)))
    pages = turned(see, size=50)
    assert ids(pages) == made[::-1], "newest first, each of them once"
    assert [(p["page"]["from"], p["page"]["to"], len(p["orders"])) for p in pages] == [(1, 50, 50), (51, 100, 50), (101, 150, 50), (151, 152, 2)]
    for wanted, count, last in (({"by": "by_use", "size": 50}, 51, 1), ({"by": "fixed", "size": 100}, 101, 1), ({"way": "direct", "size": 10}, 76, 6)):
        some = turned(see, **wanted)
        assert len(set(ids(some))) == len(ids(some)) == count and len(some[-1]["orders"]) == last, wanted
        assert some[0]["sums"]["filter"]["orders"] == count and some[0]["sums"]["all"] == pages[0]["sums"]["all"]
        assert sum(int(p["sums"]["page"]["settled"]["cost"]) for p in some) == int(some[0]["sums"]["filter"]["settled"]["cost"])
    moved = {o["order"]: o for o in settlement.check(past.chain)["orders"]}
    for row in (r for p in pages for r in p["orders"]):
        there = moved.pop(row["order"])
        assert (row["state"], row["record"], row["model"], row["why"], row["at_most"], row["at_is"]) == ("settled", "kept", "tiny", None, None, "paid")
        assert (row["chain"], row["locked"], row["back"], row["kept"], row["seller_net"], row["fee"]) == (
            there["state"], there["locked"], there["back_to_buyer"], "0", there["seller_net"], there["maintenance_fee"])
        assert row["way"] == ("market" if "market" in there["contract"] else "direct") and (row["way"] == "market" or row["fee"] == "0")
        assert row["seller"] == past.seller.address
    assert not moved
    all_ = pages[0]["sums"]["all"]
    assert 10**24 - past.chain.balance(past.address) == int(all_["settled"]["cost"]) == int(all_["settled"]["seller_net"]) + int(all_["settled"]["fee"])
    assert past.chain.balance(past.seller.address) == int(all_["settled"]["seller_net"])
    assert past.chain.balance(past.deployment.maintenance) == int(all_["market"]["fee"]) == int(all_["settled"]["fee"]) and all_["direct"]["fee"] == "0"
    assert see(page=99)["page"]["number"] == 7 and see(page=99)["page"]["to"] == 152, "past the end is the last page"


def test_an_odd_amount_is_split_as_the_contract_does(past):
    rejected, direct = past.order(end="deliver reject", amount=250_001), past.order("escrow", "deliver reject", amount=3)
    row = past.row(rejected)
    assert [row[k] for k in ("locked", "back", "kept", "cost", "seller_net", "fee", "chain")] == ["250001", "125001", "0", "125000", "123750", "1250", "Rejected"]
    assert [past.row(direct)[k] for k in ("back", "cost", "seller_net", "fee")] == ["2", "1", "1", "0"]


def test_use_and_open_orders(past):
    used, waiting, there = past.order("staged_market"), past.order("metered", ""), past.order("escrow", "deliver", amount=700)
    row, cost = past.row(used), (1000 * 50 + 2469 * 90) // 1000
    assert (row["kind"], row["locked"], row["cost"], row["back"], row["fee"]) == ("staged", str(CAP), str(cost), str(CAP - cost), str(cost // 100))
    for order, chain, locked in ((waiting, "Funded", CAP), (there, "Delivered", 700)):
        row = past.row(order)
        assert (row["state"], row["chain"], row["locked"]) == ("open", chain, str(locked))
        assert {row[k] for k in ("back", "kept", "cost", "seller_net", "fee", "at_most", "why")} == {None}
    all_ = past.history.open()["sums"]["all"]
    assert all_["open"] == {"orders": 2, "locked": str(CAP + 700)} and all_["settled"]["cost"] == str(cost)


def test_amounts_that_a_browser_would_round(rpc, tmp_path, monkeypatch):
    monkeypatch.setattr(devchain, "MAX_ORDER", 2**70)
    past, big = Past(rpc, tmp_path), 2**60 + 1
    past.order(amount=big)
    past.order(end="deliver reject", amount=big)
    with client(past) as (http, _):
        said = http.get("/api/bill").json()
    cost, fee = big + big // 2, big // 100 + big // 2 // 100
    assert said["sums"]["all"]["settled"] | {"orders": 2} == {
        "orders": 2, "locked": str(2 * big), "back": str(big - big // 2), "kept": "0", "cost": str(cost), "seller_net": str(cost - fee), "fee": str(fee)}


# -- while the pages are turned ------------------------------------------------------------------------
def test_new_orders_move_nothing_in_an_open_bill(past):
    made = [past.order("escrow", "", amount=100 + n) for n in range(21)]
    offer = past.offered()
    past.write("market", offer)
    first = past.history.open(size=10)
    assert first["orders"][0]["order"] == offer.id and (first["orders"][0]["state"], first["orders"][0]["why"]) == ("unknown", "maybe_paid")
    past.fund("market", offer)  # it was under way
    new = [past.order("escrow", "", amount=5) for _ in range(3)]
    rest = [past.history.open(size=10, page=n, snapshot=first["snapshot"]) for n in (2, 3)]
    assert ids([first, *rest]) == [offer.id, *made[::-1]]
    assert all(p["sums"]["all"] == first["sums"]["all"] and p["block"] == first["block"] for p in rest)
    again = turned(past.history.open, size=10)
    assert ids(again) == [*new[::-1], offer.id, *made[::-1]] and again[0]["orders"][3]["state"] == "open"
    for _ in range(history.SNAPSHOTS):
        past.history.open()
    with pytest.raises(Problem) as gone:
        past.history.open(size=10, page=2, snapshot=first["snapshot"])
    assert (gone.value.code, gone.value.status) == ("snapshot_over", 410) and len(past.history._snapshots) == history.SNAPSHOTS


def test_replaced_blocks_are_read_again(past):
    kept = past.order(amount=1000)
    changed = past.order(end="deliver", amount=2000)
    assert past.row(changed)["state"] == "open"
    mark = past.ask("evm_snapshot")
    there = contract_of(past.chain, "market").escrow.functions
    past.send(past.key, there.confirm(changed))
    gone = past.order(amount=3000)
    assert [r["state"] for r in past.rows()] == ["settled"] * 3
    assert past.ask("evm_revert", mark)
    past.send(past.key, there.reject(changed))
    past.later(1)
    rows = {r["order"]: r for r in past.rows()}
    assert past.history.rollbacks == 1 and (rows[changed]["chain"], rows[changed]["cost"]) == ("Rejected", "1000") and rows[kept]["cost"] == "1000"
    assert (rows[gone]["state"], rows[gone]["why"], rows[gone]["at_most"]) == ("unknown", "maybe_paid", "3000"), "it may come back, and is no zero"
    assert rows.keys() == {kept, changed, gone} and past.rows() == History(past.chain, past.address, past.home).collect().rows


def test_who_pays_while_the_bill_is_read_has_lost_no_record(past, monkeypatch):
    """The record is there before the payment. So the events have to be read before the folder."""
    past.order(amount=10)
    real, made = History._records, []

    def records(self):
        found = real(self)
        if not made:  # right after the folder was read
            made.append(past.order("escrow", "", amount=20))
        return found

    monkeypatch.setattr(History, "_records", records)
    row = next(r for r in past.rows() if r["order"] == made[0])
    assert (row["record"], row["state"]) == ("kept", "open")


# -- what the folder says ------------------------------------------------------------------------------
def test_unpaid_is_only_what_is_certain(past, monkeypatch):
    short, long_ = past.offered(amount=10), past.offered(amount=20)
    never, before = past.offered("metered_market"), past.offered("escrow", amount=30)
    past.write("market", short)
    past.write("market", long_, seen="0x" + "33" * 32)
    past.write("metered_market", never, sent=False)
    past.write("escrow", before, change=lambda f: {k: v for k, v in f.items() if k not in ("payment_sent", "delivery_ok")})  # of an earlier version

    def seen():
        return {r["order"]: (r["state"], r["why"], r["chain"], r["cost"], r["at_most"]) for r in past.rows()}

    at_first = seen()
    assert at_first == {short.id: ("unknown", "maybe_paid", "None", None, "10"), long_.id: ("unknown", "not_on_the_chain", "None", None, "20"),
                        never.id: ("unpaid", None, "None", "0", None), before.id: ("unknown", "maybe_paid", "None", None, "30")}
    row = past.row(short.id)
    assert (row["at"], row["at_is"], row["record"], row["way"], row["model"]) == (short.quote.expiresAt, "quote_until", "kept", "market", "tiny")
    with monkeypatch.context() as change:
        change.setattr(type(past.chain), "sending", lambda self: True)
        assert seen()[never.id] == ("unknown", "maybe_paid", "None", None, str(CAP)), "something of this wallet is under way"
    all_ = past.history.open()["sums"]["all"]
    assert all_["unknown"] == {"orders": 3, "at_most": "60", "without_amount": 0} and all_["unpaid"] == {"orders": 1} and all_["settled"]["cost"] == "0"
    past.later(70)
    assert seen() == at_first | {short.id: ("unpaid", None, "None", "0", None), before.id: ("unpaid", None, "None", "0", None)}


def test_lost_damaged_older_and_doubled_records(past):
    lost, broken = past.order(record=False, amount=1000), past.order(amount=2000)
    whole = (past.home / "orders" / f"{broken}.json").read_text("utf-8")
    write_private(past.home / "orders" / f"{broken}.json", "{")
    past.write("escrow", earlier := past.offered("escrow", amount=3000), change=lambda f: {k: v for k, v in f.items() if k != "payment_sent"})
    past.write("escrow", behind := past.offered("escrow", amount=4000), sent=False)
    twice = past.offered(amount=5000)
    past.write("market", twice)
    path = past.write("market", twice, folder="streams")
    for field, offer in (("escrow", earlier), ("escrow", behind), ("market", twice)):
        past.fund(field, offer)
        past.end(field, offer, "deliver confirm")
    altered = past.offered(amount=6000)
    past.write("market", altered, change=lambda f: f | {"offer": f["offer"] | {"quote": f["offer"]["quote"] | {"amount": 1}}})
    past.fund("market", altered)
    rows = {r["order"]: r for r in past.rows()}
    assert {i: (r["state"], r["locked"], r["record"], r["model"]) for i, r in rows.items()} == {
        lost: ("settled", "1000", "missing", None), broken: ("settled", "2000", "unreadable", None), earlier.id: ("settled", "3000", "kept", "tiny"),
        behind.id: ("settled", "4000", "older", "tiny"), twice.id: ("settled", "5000", "differs", "tiny"), altered.id: ("open", "6000", "unreadable", None)}
    gaps = past.history.open(state="gaps")
    assert set(ids([gaps])) == {lost, broken, twice.id, altered.id} and gaps["sums"]["filter"]["gaps"] == gaps["sums"]["all"]["gaps"] == 4
    assert gaps["sums"]["all"]["settled"]["cost"] == "15000", "what the contract says is certain, whatever became of the record"
    path.unlink()
    write_private(past.home / "orders" / f"{broken}.json", whole)
    assert past.row(broken)["record"] == "kept", "a file that has changed is read again"
    past.write("market", past.offered(), folder="staged").unlink()  # comes and goes
    assert past.row(twice.id)["record"] == "kept"


def test_a_record_that_is_behind_a_confirmation(past):
    """The seller holds a confirmation of 40 characters. One record knows it, one is from before, and one says itself that it does not know."""
    there, made = past.chain.staged(), []
    for more in ({"confirmed": 40, "signed": 40}, {"confirmed": 0}, {"confirmed": 0, "forgot": True}):
        offer = past.offered("staged_market")
        past.write("staged_market", offer, **more)
        past.fund("staged_market", offer)
        said = Progress(orderId=offer.id, inputUnits=50, outputUnits=40, textDigest=NONE)
        past.send(past.seller, there.escrow.functions.deliver(
            offer.id, "0x" + "22" * 32, 50, 90, (50, 40, NONE), sign(said, there.deployment.escrow, past.key)))
        made.append(offer.id)
    assert [past.row(i)["record"] for i in made] == ["kept", "older", "kept"]


def test_records_that_no_contract_knows(past):
    broken, twice = "0x" + "ab" * 32, past.offered(amount=7)
    write_private(past.home / "streams" / f"{broken}.json", "[]")
    write_private(past.home / "staged" / f"{twice.id}.json", "[]")
    past.write("market", twice)
    copied = "0x" + "cd" * 32  # a record under the name of another order
    write_private(past.home / "orders" / f"{copied}.json", (past.home / "orders" / f"{twice.id}.json").read_text("utf-8"))
    (past.home / "orders" / ("0x" + "ef" * 32 + ".json")).mkdir()  # no file at all
    foreign = Offered(contract_of(past.chain, "market"), "market", past.address, past.seller, amount=9)
    past.write("escrow", foreign)  # signed for another contract than its record says
    cheaper = past.offered("metered")  # the name fits the question, but not the quote
    past.write("metered", cheaper, change=lambda f: f | {"offer": f["offer"] | {"quote": f["offer"]["quote"] | {"outputPrice": 1}}})
    past.later(4000)
    rows = {r["order"]: r for r in past.rows()}
    assert {i: (r["state"], r["why"], r["record"], r["at_most"]) for i, r in rows.items()} == {
        broken: ("unknown", "unreadable", "unreadable", None), copied: ("unknown", "unreadable", "unreadable", None),
        "0x" + "ef" * 32: ("unknown", "unreadable", "unreadable", None), foreign.id: ("unknown", "unreadable", "unreadable", None),
        cheaper.id: ("unknown", "unreadable", "unreadable", None),
        twice.id: ("unknown", "listed_twice", "differs", "7")}
    assert past.rows()[0]["order"] == twice.id and past.rows()[-1]["at"] is None, "what has no time comes last"
    all_ = past.history.open()["sums"]["all"]
    assert all_["unknown"] == {"orders": 6, "at_most": "7", "without_amount": 5} and all_["unpaid"]["orders"] == 0


@pytest.mark.parametrize("field", ["market", "staged_market"])
def test_a_file_that_the_system_does_not_give_out_hides_nothing_else(past, monkeypatch, field):
    """Windows is asked for it for seconds, and meanwhile the chain goes on. That happened once per look, so no look was ever over."""
    good, held = past.order(amount=700), past.order(field)
    asked, read = [], history._note

    def slow(home, kind, order_id):
        if order_id != held:
            return read(home, kind, order_id)
        asked.append(kind)
        past.ask("evm_mine")
        try:
            raise PermissionError("another program has it")
        except PermissionError:
            raise history.UnusableRecord(order_id) from None

    monkeypatch.setattr(history, "_note", slow)
    rows = {r["order"]: r for r in past.rows()}
    assert (rows[good]["state"], rows[held]["state"], rows[held]["record"], len(asked)) == ("settled", "settled", "unreadable", 1)
    past.rows()
    assert len(asked) == 2, "the next bill tries again"
    monkeypatch.setattr(history, "_note", read)
    assert past.row(held)["record"] == "kept"


def test_a_contract_that_the_deployment_does_not_name(rpc, tmp_path):
    old = Past(rpc, tmp_path)
    offer = old.offered("staged_market")
    old.write("staged_market", offer)
    now = History(Chain(rpc, replace(old.deployment, staged=None, staged_market=None, staged_disputes=None), old.key).market(), old.address, old.home)
    [row] = now.collect().rows
    assert (row["state"], row["why"], row["chain"], row["way"], row["at_most"]) == ("unknown", "other_contract", None, None, str(CAP))


def test_orders_of_another_wallet_in_the_same_folder(past):
    own, other = past.order(amount=100), load_or_create_key(past.home.parent / "other")
    devchain.faucet(past.rpc, past.deployment, other.address, 5000)
    theirs = [past.offered(buyer=other.address, amount=a) for a in (1, 2, 3)]
    chain = Chain(past.rpc, past.deployment, other).market()
    for offer in theirs[:2]:
        past.write("market", offer)
        chain.approve(offer.quote.amount)
        chain.fund(offer.quote, offer.signature)
    write_private(past.home / "orders" / f"{theirs[1].id}.json", "{")  # only the chain says whose this one is
    past.write("market", theirs[2])
    said = past.history.open()
    assert ids([said]) == [own] and said["other_wallets"] == 3 and said["sums"]["all"]["settled"]["locked"] == "100"


# -- payments that a contract still keeps --------------------------------------------------------------
def test_what_could_not_be_paid_back_is_named_until_it_is_collected(past):
    first, second = past.order(end="deliver", amount=1001), past.order(end="", amount=500)
    sold = Offered(past.chain, "market", past.seller.address, past.key, amount=300)  # this buyer has sold something, too
    devchain.faucet(past.rpc, past.deployment, past.seller.address, 300)
    past.send(past.seller, past.chain.token.functions.approve(past.deployment.market, 300))
    there = past.chain.escrow.functions
    past.send(past.seller, past.chain.funding(sold))
    past.send(past.key, there.deliver(sold.id, "0x" + "22" * 32))
    issuer(past.chain, "blacklist", past.address)
    past.send(past.key, there.reject(first))
    past.send(past.seller, there.refund(second))
    past.send(past.seller, there.confirm(sold.id))
    parts = ("locked", "back", "kept", "cost", "seller_net", "fee", "state")
    assert [past.row(first)[k] for k in parts] == ["1001", "0", "501", "500", "495", "5", "settled"]
    assert [past.row(second)[k] for k in parts] == ["500", "0", "500", "0", "0", "0", "settled"]
    assert past.chain.owed(past.address) == 501 + 500 + 297 and past.history.open()["sums"]["all"]["settled"]["kept"] == "1001"
    issuer(past.chain, "unBlacklist", past.address)
    settlement.collect(past.chain)
    assert [past.row(first)[k] for k in parts] == ["1001", "501", "0", "500", "495", "5", "settled"] and len(past.rows()) == 2
    assert past.row(second)["back"] == "500" and past.rows() == History(past.chain, past.address, past.home).collect().rows


# -- a chain that contradicts itself, is silent or was exchanged ----------------------------------------
def test_events_that_contradict_the_rules_are_no_amounts(past, monkeypatch):
    order, other = past.order(amount=1000), past.order(amount=50)
    real = History._read

    def tampered(change):
        monkeypatch.setattr(History, "_read", lambda self, first, last: change(real(self, first, last)))
        return History(past.chain, past.address, past.home)

    def without(kind):
        return lambda events: [e for e in events if (e.kind, e.args["orderId"]) != (kind, order)]

    def again(kind):
        return lambda events: events + [replace(e, index=e.index + 90) for e in events if (e.kind, e.args["orderId"]) == (kind, order)]

    for change in (without("FeePaid"), without("Delivered"), again("Closed"), again("FeePaid"), again("Funded")):
        found = tampered(change)
        [row] = [r for r in found.collect().rows if r["order"] == order]
        assert (row["state"], row["why"], row["cost"]) == ("unknown", WRONG, None) and int(row["at_most"]) >= 1000
        assert found.collect().all["settled"]["cost"] == "50"
    twice = tampered(lambda events: events + events[::-1])
    assert twice.collect().rows == past.rows() and twice.collect().all["settled"]["cost"] == "1050", "the same event is one event"
    with pytest.raises(Problem) as half:
        tampered(without("Funded")).collect()
    assert (half.value.status, half.value.code) == (503, "incomplete")
    assert other in {r["order"] for r in twice.collect().rows}


def test_no_half_bill_without_a_chain(past, monkeypatch):
    past.order(amount=1000)
    kept = past.history.open()

    def trouble(error):
        def fail(*_):
            raise error
        monkeypatch.setattr(type(past.chain), "height", fail)
        with pytest.raises(Problem) as said:
            past.history.collect()
        return said.value.status, said.value.code

    with monkeypatch.context():
        assert trouble(ConnectionError("http://secret@node")) == (503, "unreachable") and trouble(ChainError("x")) == (503, "chain")
    monkeypatch.undo()
    with monkeypatch.context() as change:
        change.setattr(type(past.chain), "_origin", lambda self: b"another")
        with pytest.raises(Problem) as other:
            past.history.collect()
        assert (other.value.status, other.value.code) == (503, "other_chain")
    assert past.history.open(snapshot=kept["snapshot"])["orders"] == kept["orders"] and past.history.open()["orders"] == kept["orders"]


def test_a_silent_chain_does_not_hold_up_everybody(past, monkeypatch):
    kept, reading, go = past.history.open(), threading.Event(), threading.Event()
    monkeypatch.setattr(history, "PATIENCE", 0.2)
    real = History._sync

    def slow(self):
        reading.set()
        assert go.wait(20)
        return real(self)

    monkeypatch.setattr(History, "_sync", slow)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(past.history.open)
        assert reading.wait(20)
        try:
            with pytest.raises(Problem) as busy:
                past.history.open()
            assert (busy.value.status, busy.value.code) == (503, "busy")
            assert past.history.open(snapshot=kept["snapshot"])["snapshot"] == kept["snapshot"], "a bill that is there can be read on"
        finally:
            go.set()
        assert first.result(20)["orders"] == []


def test_many_at_once_get_the_same(past):
    made = [past.order("escrow", amount=n + 1) for n in range(12)]
    with ThreadPoolExecutor(8) as pool:
        bills = list(pool.map(lambda _: past.history.open(), range(8)))
    assert all(ids([b]) == made[::-1] for b in bills) and len({b["snapshot"] for b in bills}) == 8


# -- the page's request ----------------------------------------------------------------------------------
class client:
    def __init__(self, past):
        self.hall = Hall(past.chain, past.home)
        self.http = TestClient(webui.protect(hall_app(self.hall), 8811, "k")[0], base_url="http://127.0.0.1:8811", headers={webui.KEY_HEADER: "k"})

    def __enter__(self):
        return self.http, self.hall

    def __exit__(self, *_):
        self.hall.close()


def test_the_request_only_reads(past):
    past.order(amount=1000)
    past.order("staged")
    past.write("market", past.offered(amount=5))
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in past.home.rglob("*") if p.is_file()}
    count = past.chain.w3.eth.get_transaction_count(past.address)
    with client(past) as (http, _):
        files |= {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in past.home.rglob("*") if p.is_file()}  # those of the hall itself
        answer = http.get("/api/bill", params={"state": "settled", "by": "by_use", "size": 10})
        said = answer.json()
        assert answer.status_code == 200 and said["filter"] == {"state": "settled", "way": "all", "by": "by_use"} and len(said["orders"]) == 1
        assert said["sums"]["filter"]["orders"] == 1 and said["sums"]["all"]["orders"] == 3
        assert http.get("/api/bill", params={"snapshot": said["snapshot"], "page": 9}).json()["page"]["number"] == 1
        assert SECRET not in answer.text and past.key.key.hex() not in answer.text and "tiny" in answer.text
        numbers = Counter(type(v) for row in said["orders"] for k, v in row.items() if k in (*history.AMOUNTS, "at_most"))
        assert numbers == {str: 6, type(None): 1}
        for wrong in ({"size": 9}, {"size": 101}, {"page": 0}, {"page": "x"}, {"state": "paid"}, {"way": "x"}, {"by": "metered"}, {"snapshot": "x" * 65}):
            assert http.get("/api/bill", params=wrong).status_code == 422, wrong
        gone = http.get("/api/bill", params={"snapshot": secrets.token_urlsafe(12)})
        assert gone.status_code == 410 and gone.json()["error"] == "snapshot_over" and re.search("重新载入", gone.json()["message"])
        assert http.get("/api/bill", headers={webui.KEY_HEADER: "x"}).status_code == 401 and http.post("/api/bill").status_code == 405
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in past.home.rglob("*") if p.is_file()} == files
    assert past.chain.w3.eth.get_transaction_count(past.address) == count
