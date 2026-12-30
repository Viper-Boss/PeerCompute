"""Everything rebuilt from the chain: nothing twice, nothing missing, and no figure if something is. Invented texts only."""

import contextlib
import json
import re
import sqlite3
from collections import Counter

import pytest
from eth_utils import keccak
from fastapi.testclient import TestClient
from rebuild_check import WAYS, Forgetful, Street
from test_disputes import court  # noqa: F401
from test_market import fair  # noqa: F401
from test_worldid import town  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, disputes, rebuild, webui
from peercompute.chain import load_artifact
from peercompute.fees import FeeIndex, Incomplete
from peercompute.hall import Hall, hall_app
from peercompute.rebuild import MONDAY, WEEK, Order, Rebuild, look_for, private_texts, weeks
from peercompute.streaming import SCHEMA


@pytest.fixture
def street(rpc):
    return Street(rpc, buyers=2, sellers=2)


def logs(street):
    return street.w3.eth.get_logs({"fromBlock": 0, "toBlock": "latest"})


def is_(log):
    return lambda one: (one["blockNumber"], one["logIndex"]) == (log["blockNumber"], log["logIndex"])


# -- complete ---------------------------------------------------------------------------------------
def test_every_contract_and_every_end(street):
    index = Rebuild(street.chain)
    made = street.one_of_each()
    found = index.result()
    assert found == {**Rebuild(street.chain).result(), "rollbacks_seen": 0}, "following along and starting anew give the same"
    orders = {o["order"]: o for o in found["orders"]}
    assert len(orders) == len(made) + 2 == 27 and {o["way"] for o in orders.values()} >= {"market", "direct", "staged"}
    for order in made:
        real, said = order["contract"].order(order["id"]), orders[order["id"]]
        assert (said["state"], said["buyer"], said["seller"], said["amount"]) == (real.state, real.buyer, real.seller, real.amount)
        assert said["back"] + said["seller_net"] + said["fee"] == said["amount"]
        assert (said["used"] is None) == (order["way"] in WAYS[:3] or real.state == "Refunded")
        assert not said["fee"] or "direct" not in said["way"]
    fees = sum(o["fee"] for o in orders.values())
    assert fees == street.chain.balance(street.chain.maintenance) == int(FeeIndex(street.chain).view()["booked"]) > 0
    # The entries are the ones that the register itself gives, including a correction without an appeal.
    cases = disputes.all_cases(street.chain, found["block"])
    assert sorted((e["order"], e["kind"], e["by"], e["digest"], e["position"], e["at"]) for e in found["entries"]) == sorted(
        (n, e.kind, e.by, e.digest, e.position, e.at) for n, c in cases.items() for e in c.entries)
    assert Counter(e["kind"] for e in found["entries"]) == {
        "appeal": 3, "answer": 2, "review": 2, "review-correction": 2, "rejection-withdrawal": 2, "appeal-withdrawal": 1}


def test_an_empty_chain(street):
    found = Rebuild(street.chain).result()
    assert found["complete"] and found["orders"] == found["entries"] == found["weeks"]["rows"] == []


def test_only_new_blocks_are_read(street, monkeypatch):
    spans, read = [], rebuild.headers
    monkeypatch.setattr(rebuild, "headers", lambda chain, *span: spans.append(span) or read(chain, *span))
    index = Rebuild(street.chain)
    head = index.result()["block"]
    index.result()
    street.trade()
    later = index.result()["block"]
    assert spans == [(0, head), (head + 1, later)]


# -- repeated, left out, replaced -------------------------------------------------------------------
def test_events_three_times_and_in_any_order(street, monkeypatch):
    street.one_of_each()
    expected, eth, read = Rebuild(street.chain).result(), street.w3.eth, street.w3.eth.get_logs
    monkeypatch.setattr(eth, "get_logs", lambda wanted: [log for log in reversed(read(wanted)) for _ in range(3)], raising=False)
    assert Rebuild(street.chain).result() == expected


@pytest.mark.parametrize("lost", ["Funded", "Closed", "FeePaid", "Transfer", "Used", "Confirmed", "Bound", "Appealed", "RejectionWithdrawn", "one order", "all"])
def test_what_a_list_leaves_out_is_found_in_the_receipts(street, lost):
    street.one_of_each()
    expected = Rebuild(street.chain).result()
    if lost == "all":
        lose = lambda log: True  # noqa: E731
    elif lost == "one order":  # paid, delivered and closed directly: no balance shows that it is missing
        number = next(o["order"] for o in expected["orders"] if o["way"] == "direct" and o["state"] == "Settled")
        txs = {log["transactionHash"] for log in logs(street) if number[2:] in b"".join(log["topics"]).hex()}
        assert len(txs) == 3
        lose = lambda log: log["transactionHash"] in txs  # noqa: E731
    else:
        events = {bytes(topic) for (_, topic), e in Rebuild(street.chain)._events_of.items() if e.event_name == lost}
        lose = is_(next(log for log in reversed(logs(street)) if bytes(log["topics"][0]) in events))
    index = Rebuild(street.chain)
    with Forgetful(street, lose):
        found = index.result()
    assert found["blocks_read_again"] >= (3 if lost == "one order" else 1)
    assert {**found, "blocks_read_again": 0} == expected
    if lost not in ("Closed", "one order"):  # one is enough for the slower half
        return
    with Forgetful(street, lose, also_receipts=True):
        with pytest.raises(Incomplete, match="leaves out"):
            Rebuild(street.chain).result()
        assert Rebuild(street.chain).repaired == 0
    assert index.result()["digest"] == expected["digest"]


def test_a_gift_to_a_contract_is_no_lost_order(street):
    street.trade()
    street.send(street.buyers[0], street.chain.token.functions.transfer(street.deployment.market, 5))
    found = Rebuild(street.chain).result()
    assert len(found["orders"]) == 1 and found["blocks_read_again"] == 0


def test_events_missed_while_away_are_caught_up(street):
    index = Rebuild(street.chain)
    index.result()
    with Forgetful(street, lambda _: True, also_receipts=True):
        order = street.trade("reject")
        street.say("seller", "appeal", order)
        with pytest.raises(Incomplete):
            index.result()
    found = index.result()
    assert found == Rebuild(street.chain).result() and [len(found[k]) for k in ("orders", "entries")] == [1, 1]


def test_two_alike_transfers_in_one_block(street):
    """The filter of the block is the same without the second one, so only the books can tell."""
    buyer, seller = street.buyers[0], street.sellers[0]
    pair = [street.deliver(street.paid(buyer=buyer, seller=seller)) for _ in range(2)]
    street.rpc("anvil_setAutomine", False)
    for order in pair:
        street.send(buyer, order["contract"].escrow.functions.confirm(order["id"]), mine=False)
    street.rpc("evm_mine")
    street.rpc("anvil_setAutomine", True)
    block = street.w3.eth.block_number
    last = street.w3.eth.get_logs({"fromBlock": block, "toBlock": block})
    assert len({log["transactionHash"] for log in last}) == 2
    expected = Rebuild(street.chain).result()
    with Forgetful(street, is_(last[-1])):
        header = rebuild.headers(street.chain, block, block)[0]
        assert rebuild._fits(header, last[:-1]) is not None, "not visible in the block itself"
        found = Rebuild(street.chain).result()
    assert found["blocks_read_again"] == 1 and found["digest"] == expected["digest"]


@pytest.mark.parametrize("lost, words", [("Closed", "knows more about order"), ("Delivered", "do not follow"), ("Funded", "without an order"),
                                         ("Answered", "register knows more"), ("ReviewCorrected", "register knows more"),
                                         ("RejectionWithdrawn", "register knows more"), ("Transfer", "transfers from or to")])
def test_the_contracts_are_asked_as_well(street, monkeypatch, lost, words):
    """Even if the events seem to fit their block."""
    street.one_of_each()

    def trusting(self, block, found):
        if self._from_receipts:
            found = [log for r in street.w3.eth.get_block_receipts(int(block["number"], 16)) for log in r["logs"]]
        return found

    monkeypatch.setattr(Rebuild, "_whole", trusting)
    events = {bytes(topic) for (_, topic), e in Rebuild(street.chain)._events_of.items() if e.event_name == lost}
    names = street.deployment
    contracts = {names.token} if lost == "Transfer" else {names.escrow, names.market, names.disputes}
    lose = is_([log for log in logs(street) if bytes(log["topics"][0]) in events and log["address"] in contracts][-1])
    with Forgetful(street, lose, also_receipts=True), pytest.raises(Incomplete, match=words):
        Rebuild(street.chain).result()


@pytest.mark.parametrize("span", [1, 7])
def test_read_in_pieces(street, monkeypatch, span):
    street.one_of_each()
    expected = Rebuild(street.chain).result()
    monkeypatch.setattr(rebuild, "SPAN", span)
    assert Rebuild(street.chain).result() == expected


def test_a_chain_that_moves_on_is_not_taken_for_a_gap(street, monkeypatch):
    """What the contracts say is newer than the events then. That is busy, not incomplete."""
    street.trade()
    index, compare, left = Rebuild(street.chain), Rebuild._compare, [4]

    def late(self, orders, cases):
        if left[0]:
            left[0] -= 1
            street.paid()
        compare(self, orders, cases)

    monkeypatch.setattr(Rebuild, "_compare", late)
    found = index.result()
    assert found["blocks_read_again"] == 0 and len(found["orders"]) == 5 and left == [0]


def test_blocks_that_were_replaced(street):
    index = Rebuild(street.chain)
    kept = street.trade("reject", way="staged")
    street.say("seller", "appeal", kept)
    before = index.result()
    mark = street.rpc("evm_snapshot")
    street.say("buyer", "rejection-withdrawal", kept)
    street.trade()
    gone = index.result()
    assert len(gone["orders"]) == 2 and len(gone["entries"]) == 2
    street.rpc("evm_revert", mark)
    assert index.result() == {**before, "rollbacks_seen": 1}, "a shorter chain: nothing of it is left"
    for longer in (False, True):
        mark = street.rpc("evm_snapshot")
        street.trade("confirm", way="node")
        old = index.result()
        street.rpc("evm_revert", mark)
        street.trade("refund", way="node")
        if longer:
            street.rpc("anvil_mine", hex(8))
        found, fresh = index.result(), Rebuild(street.chain).result()
        assert found["digest"] == fresh["digest"] != old["digest"] and found["weeks"] == fresh["weeks"]
    assert index.rollbacks >= 3


def test_a_chain_that_changes_while_it_is_read(street, monkeypatch):
    street.trade()
    expected, read, left = Rebuild(street.chain).result(), rebuild.headers, [2]

    def moving(chain, first, last):
        found = read(chain, first, last)
        if left[0]:
            left[0] -= 1
            mark = street.rpc("evm_snapshot")
            street.rpc("evm_mine")
            street.rpc("evm_revert", mark)
            found[-1] = {**found[-1], "hash": "0x" + "00" * 32}
        return found

    monkeypatch.setattr(rebuild, "headers", moving)
    assert Rebuild(street.chain).result()["digest"] == expected["digest"] and left == [0]


# -- figures for a week -----------------------------------------------------------------------------
NOW = MONDAY + 100 * WEEK


def order(n, buyers=10, sellers=5, week=98, state="Settled", gross=100_000, way="market"):
    return Order(way, "0x", f"buyer {n % buyers}", f"seller {n % sellers}", gross, 0, state, gross=0 if state == "Refunded" else gross,
                 fee=gross // 100, closed_at=MONDAY + week * WEEK + n)


def figures(orders, cases=None, now=NOW):
    return weeks({str(n): o for n, o in enumerate(orders)}, cases or {}, now)["rows"]


def test_enough_orders_and_parties_are_needed():
    good = [order(n) for n in range(20)]
    row = figures(good)[0]
    assert row == {"week": MONDAY + 98 * WEEK, "side": "market", "withheld": False, "orders": 20, "volume": "2000000", "fees": "20000",
                   "rejected": None, "refunded": None, "appeals": None, "corrected": None}
    for few in (good[:19], [order(n, buyers=9) for n in range(20)], [order(n, sellers=4) for n in range(20)],
                [*good, order(0, gross=2_000_001)], [order(n, state="Refunded") for n in range(30)]):
        assert figures(few)[0] == {"week": MONDAY + 98 * WEEK, "side": "market", "withheld": True}
    assert not figures([*good, order(0, gross=1_000_000)])[0]["withheld"]


def test_no_small_group_shows_in_the_difference_of_two_numbers():
    good, eight = [order(n) for n in range(20)], [order(n, state="Rejected") for n in range(8)]
    orders = [*good, *eight]  # numbered as `figures` does
    cases = {str(n): disputes.Case(str(n), 0, [disputes.Entry(kind, "0x", "0x", 0, 1, 1, orders[n].closed_at) for kind in kinds])
             for n, kinds in ((n, ("appeal", "rejection-withdrawal")[:1 if n == 20 else 2]) for n in range(20, 27))}
    row = figures(orders, cases)[0]
    assert [row[k] for k in ("orders", "rejected", "appeals", "corrected")] == [25, 5, 5, 5], "really 28, 8, 7 and 6"
    assert figures([*good, *(order(n, state="Rejected") for n in range(3))])[0]["orders"] == 20
    nearly_all = [order(n, state="Rejected" if n else "Settled") for n in range(20)]
    assert figures(nearly_all)[0]["rejected"] is None
    assert figures([*good, order(20, gross=30_000)])[0] == figures(good)[0], "one order more is not to be seen"


def test_market_and_direct_orders_are_never_added_up():
    rows = figures([order(n) for n in range(20)] + [order(n, way="direct staged") for n in range(19)])
    assert [(r["side"], r["withheld"]) for r in rows[:2]] == [("market", False), ("direct", True)] and rows[0]["orders"] == 20
    assert set(weeks({}, {}, NOW)) == {"from", "rows", "needed", "amounts", "counts"}, "no total from which a withheld week could be worked out"


def test_an_unfinished_week_is_not_shown_and_a_finished_one_stays():
    orders = [order(n, week=99) for n in range(20)]
    assert figures(orders, now=NOW - 1) == []
    before = figures(orders)
    assert [r["withheld"] for r in before] == [False, True]
    cases = {str(n): disputes.Case(str(n), 0, [disputes.Entry("rejection-withdrawal", "0x", "0x", 0, 1, 1, NOW + 5)]) for n in range(6)}
    later = figures([*orders, *(order(n, week=100) for n in range(20))], cases, NOW + 2 * WEEK)
    assert later[:2] == before and len(later) == 6 and later[2]["corrected"] == 5, "a later entry counts in its own week"


def test_small_counts_are_named_as_such():
    good, five = [order(n) for n in range(20)], [order(n, state="Rejected") for n in range(5)]
    assert figures([*good, *five[:4]])[0]["rejected"] is None
    assert figures([*good, *five])[0]["rejected"] == 5
    assert figures([*good, *(order(n, buyers=2, state="Rejected") for n in range(5))])[0]["rejected"] is None


def test_amounts_are_rounded():
    assert [rebuild.rounded(n) for n in (0, 7, 99, 104, 105, 4_250_000, 999_999)] == [0, 7, 99, 100, 110, 4_300_000, 1_000_000]


# -- nothing private ----------------------------------------------------------------------------------
def test_events_have_no_room_for_a_text():
    """Except for the notice board and the declarations of nodes, which are meant to be read."""
    room = {}
    for name in ("PeerComputeEscrow", "PeerComputeMarket", "PeerComputeNodeMarket", "PeerComputeMetered", "PeerComputeStaged",
                 "PeerComputeDisputes", "PeerComputeAttestations", "PeerComputeListings", "PeerComputeNodes"):
        for item in load_artifact(name)["abi"]:
            if item["type"] == "event" or item["type"] == "function" and item["stateMutability"] == "nonpayable":
                for field in item["inputs"]:
                    if not re.fullmatch(r"address|bool|u?int\d+|bytes\d+|tuple", field["type"]):
                        room[name, item["name"]] = field["name"]
    assert {k for k, v in room.items() if "ignature" not in v} == {
        ("PeerComputeListings", "Listed"), ("PeerComputeListings", "publish"), ("PeerComputeNodes", "Configured"), ("PeerComputeNodes", "configure")}


def test_questions_answers_and_statements_stay_off_the_chain(court):  # noqa: F811
    court.enter("alice", "appeal")
    court.enter("buyer", "answer")
    texts = private_texts(court.home) + private_texts(court.alice.home)
    assert len(texts) >= 4 and any("hello" in t for t in texts)
    found = look_for(court.chain, texts)
    assert found["found"] == [] and found["transactions_searched"] > 10
    public = json.dumps(Rebuild(court.chain).view()["rebuild"], ensure_ascii=False)
    for secret in (*texts, court.address, court.alice.address, court.order):
        assert len(secret) < 6 or secret not in public


@pytest.mark.parametrize("wrote", [lambda t: t.encode(), lambda t: json.dumps({"q": t}).encode(), lambda t: keccak(t.encode())])
def test_a_text_that_did_get_out_is_found_but_not_repeated(street, wrote):
    secret = "编造的秘密问题"
    sent = street.w3.eth.send_transaction({"from": street.buyers[0].address, "to": street.sellers[0].address, "data": b"\1\2" + wrote(secret)})
    street.w3.eth.wait_for_transaction_receipt(sent)
    found = look_for(street.chain, ["something else", secret, "短"])
    assert [f["tx"] for f in found["found"]] == ["0x" + bytes(sent).hex()] and found["too_short_to_find"] == 1
    assert secret not in json.dumps(found, ensure_ascii=False) and look_for(street.chain, ["something else"])["found"] == []


def test_a_proof_of_identity_stays_off_the_chain(town):  # noqa: F811
    sent = town.submission(town.dear)
    town.verifier.submit(sent)
    assert town.status(town.dear) == "certified"
    [item] = sent.result["responses"]
    proof = item["proof"] if isinstance(item["proof"], list) else [item["proof"]]
    private = [str(p) for p in (*proof, item["nullifier"], item["signal_hash"], "person one")]
    raw = b"".join(bytes(tx["input"]) for n in range(town.chain.height() + 1)
                   for tx in town.chain.w3.eth.get_block(n, full_transactions=True)["transactions"])
    assert not look_for(town.chain, private)["found"]
    assert not [p for p in private if p.startswith("0x") and bytes.fromhex(p[2:].zfill(len(p) - 2 + len(p) % 2)) in raw]


def test_the_answers_a_seller_keeps_are_looked_for_too(tmp_path):
    from peercompute.store import Store

    Store(tmp_path / "orders.sqlite").close()
    db = sqlite3.connect(tmp_path / "orders.sqlite")
    db.execute("INSERT INTO orders (id, offer, forget_after, delivery) VALUES ('0x1', '{}', 1, ?)", (json.dumps({"output": "编造的回答"}),))
    db.commit()
    db.close()
    assert private_texts(tmp_path) == ["编造的回答"]


@pytest.mark.parametrize("table", ["streams", "staged"])
def test_answers_paid_by_use_are_looked_for_as_well(tmp_path, table):
    with contextlib.closing(sqlite3.connect(tmp_path / "orders.sqlite")) as db:
        db.execute("CREATE TABLE orders (delivery TEXT)")
        db.execute(SCHEMA.format(table=table))
        for id_, output in (("a", "按量的编造回答"), ("b", None)):
            db.execute(f"INSERT INTO {table} (id, asked, buyer, offer, made_at, pay_by, output) VALUES (?, ?, 'x', 'x', 1, 1, ?)", (id_, id_, output))
        db.commit()
    assert private_texts(tmp_path) == ["按量的编造回答"]


def test_a_folder_without_records_is_no_clean_result(tmp_path):
    with pytest.raises(rebuild.ChainError, match="no records"):
        private_texts(tmp_path)


def test_an_unreadable_record_is_not_passed_over(tmp_path):
    (tmp_path / "orders").mkdir()
    (tmp_path / "orders" / "x.json").write_text("{", encoding="utf-8")
    with pytest.raises(rebuild.ChainError, match="cannot be read"):
        private_texts(tmp_path)


# -- for people ---------------------------------------------------------------------------------------
def test_command(court, tmp_path):  # noqa: F811
    path, details = tmp_path / "deployment.json", tmp_path / "all.json"
    court.deployment.save(path)
    args = ["market", "rebuild", "--rpc", court.rpc, "--deployment", str(path)]
    ran = CliRunner().invoke(cli.app, [*args, "--private", str(court.home), "--details", str(details)])
    assert ran.exit_code == 0, ran.output
    said, kept = json.loads(ran.stdout), json.loads(details.read_text(encoding="utf-8"))
    assert said["complete"] and said["private_texts"]["found"] == [] and said["private_texts"]["texts"] > 0
    assert court.order not in ran.stdout and court.address not in ran.stdout, "single orders are only in the file"
    assert [o["order"] for o in kept["orders"]] == [court.order] and kept["digest"] == said["digest"]
    court.chain.w3.eth.send_transaction({"from": court.chain.w3.eth.accounts[0], "to": court.address,
                                         "data": max(private_texts(court.home), key=len).encode()})
    assert CliRunner().invoke(cli.app, [*args, "--private", str(court.home)]).exit_code == 1


def test_page_of_the_fees(fair, monkeypatch):  # noqa: F811
    fair.alice.publish()
    fair.buyer.close("confirm", fair_order(fair))
    hall = Hall(fair.chain, fair.home, client=fair.router)
    page = TestClient(webui.protect(hall_app(hall), 8811, "the key")[0], base_url="http://127.0.0.1:8811", headers={webui.KEY_HEADER: "the key"})
    answer = page.get("/api/fees")
    assert answer.status_code == 200, answer.text
    said = answer.json()
    assert said["rebuild"]["complete"] and said["books_agree"]
    assert "entries" not in said["rebuild"] and fair.address not in json.dumps(said)
    old = FeeIndex(fair.chain).view()
    assert {k: said[k] for k in ("booked", "rows", "orders", "balance")} == {k: old[k] for k in ("booked", "rows", "orders", "balance")}
    monkeypatch.setattr(rebuild, "_fits", lambda *_: None)
    fair.chain.w3.provider.make_request("evm_mine", [])
    answer = page.get("/api/fees")
    assert answer.status_code == 200, answer.text
    said = answer.json()
    assert said["rebuild"] == {"complete": False} and said["booked"] == old["booked"]
    hall.close()


def fair_order(fair):  # noqa: F811
    [entry] = [e for e in fair.board()[0] if e.seller == fair.alice.address]
    bought = fair.buy(entry)
    assert fair.buyer.collect(bought, wait=20).ok
    return bought.order_id
