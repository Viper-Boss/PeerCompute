"""Where the money of one order is, for the page: what is not certain, old and damaged records, a chain that is silent or lost, and
that looking has no effect. The sums themselves against other accounts: test_statement_against_books.py."""

import json

import pytest
from test_history import CAP, SECRET, Past, client
from test_offline import House

from peercompute import payment, statement
from peercompute.chain import ChainError
from peercompute.hall import Job
from peercompute.local import load_or_create_key, write_private
from peercompute.statement import AMOUNTS, CHECKS, Statements

MONEY = ("locked", "back", "seller_net", "fee", "in_escrow")
NOBODY = "0x" + "ab" * 32


@pytest.fixture
def past(rpc, tmp_path):
    return Past(rpc, tmp_path)


@pytest.fixture
def house(rpc, tmp_path):
    one = House(rpc, tmp_path)
    yield one
    one.stop()
    one.line.close()


def of(past, order, about=lambda: None):
    return Statements(past.chain, past.history, past.home).of(order, about)


def money(said):
    return [said["amounts"][name] for name in MONEY]


def nothing_is_said(said, *verdicts):
    """No amount at all, and above all no zero."""
    assert said["verdict"] in verdicts and money(said) == [None] * 5 and said["waiting"] is said["gross"] is None, said
    return said


def test_the_whole_statement_of_one_order(past):
    past.later(1)
    order = past.order(end="deliver reject", amount=250_001)
    said = of(past, order)
    assert said.keys() == statement.blank(order, "unknown").keys()
    assert (said["verdict"], said["why"], said["live"], said["state"], said["chain"], said["way"], said["fee_bps"]) == ("agrees", None, True, "settled", "Rejected", "market", 100)
    assert money(said) == ["250001", "125001", "123750", "1250", "0"] and said["gross"] == "125000" and said["at_most"] is None
    assert said["waiting"] == {"buyer": "0", "seller": "0", "maintenance": "0"} and said["checks"] == [{"name": n, "ok": True} for n in CHECKS]
    assert int(said["amounts"]["authorised"]) - int(said["amounts"]["allowance_left"]) == 250_001, "the allowance is no part of the sum"
    told = [(e["event"], e["from"], e["to"], e["parts"]) for e in said["events"]]
    assert told[0][0] == "Approval" and ("Funded", None, None, [["locked", "250001"]]) in told[1:3] and ("Transfer", "buyer", "escrow", [["moved", "250001"]]) in told[1:3]
    assert ("Closed", None, None, [["to_buyer", "125001"], ["to_seller", "123750"]]) in told[4:]
    assert [t for t in told[4:] if t[0] == "Transfer"] == [("Transfer", "escrow", who, [["moved", n]]) for who, n in (("buyer", "125001"), ("seller", "123750"), ("maintenance", "1250"))]
    assert said["block"] >= max(e["block"] for e in said["events"]) and [e["block"] for e in said["events"]] == sorted(e["block"] for e in said["events"])
    assert SECRET not in json.dumps(said)


def test_what_is_open_has_no_share_yet(past):
    for field, end, locked in (("market", "", 700), ("escrow", "deliver", 700), ("staged_market", "", CAP)):
        said = of(past, past.order(field, end, **({} if "staged" in field else {"amount": 700})))
        assert said["verdict"] == "open" and money(said) == [str(locked), None, None, None, str(locked)] and said["waiting"] is None


def test_timeout_gives_everything_back_and_takes_no_fee(past):
    order = past.offered(amount=101)
    past.write("market", order)
    past.fund("market", order)
    past.later(4000)
    assert of(past, order.id)["verdict"] == "open", "late, but nobody has asked for it: the money is still in the contract"
    past.end("market", order, "refund")
    said = of(past, order.id)
    assert said["verdict"] == "agrees" and money(said) == ["101", "101", "0", "0", "0"] and said["gross"] == "0"


def test_what_nobody_can_know_is_no_zero(past, monkeypatch):
    maybe, gone, never = past.offered(amount=10), past.offered(amount=20), past.offered("metered_market")
    past.write("market", maybe)
    past.write("market", gone, seen="0x" + "33" * 32)
    past.write("metered_market", never, sent=False)
    broken = "0x" + "cd" * 32
    write_private(past.home / "orders" / f"{broken}.json", "{")
    for order, why, most in ((maybe.id, "maybe_paid", "10"), (gone.id, "not_on_the_chain", "20"), (broken, "unreadable", None)):
        said = nothing_is_said(of(past, order), "unknown")
        assert (said["why"], said["at_most"], said["checks"], said["events"]) == (why, most, [], [])
    said = of(past, never.id)
    assert (said["verdict"], said["state"]) == ("unpaid", "unpaid") and money(said) == ["0"] * 5
    past.later(4000)
    assert of(past, maybe.id)["verdict"] == "unpaid", "the quote is over, so it can never be paid"
    assert of(past, NOBODY) is None


def test_an_allowance_is_named_and_is_no_payment(past):
    contract, order = past.chain, past.offered(amount=900)
    past.send(past.key, contract.token.functions.approve(contract.deployment.escrow, 900))
    payment.note(past.home, contract, order.id, 900)
    past.write("market", order, sent=False)
    said = of(past, order.id)
    assert said["verdict"] == "unpaid" and money(said) == ["0"] * 5
    assert (said["amounts"]["authorised"], said["amounts"]["allowance_left"]) == ("900", "900")
    past.fund("market", order)
    said = of(past, order.id)
    assert (said["verdict"], said["amounts"]["authorised"], said["amounts"]["allowance_left"]) == ("open", "900", "0")
    past.send(past.key, contract.token.functions.approve(contract.deployment.escrow, 5000))  # a later one is not that of this order
    assert (of(past, order.id)["amounts"]["authorised"], of(past, order.id)["amounts"]["allowance_left"]) == ("900", "5000")


def test_an_order_whose_record_was_removed(past):
    """That is done only if it is certain that nothing was paid, see BuyerService.fund. While it is being paid, nothing is certain."""
    about = {"seller": past.seller.address, "model": "tiny", "amount": "700", "way": "market"}
    said = of(past, NOBODY, lambda: ("failed", about))
    assert said["verdict"] == "unpaid" and money(said) == ["0"] * 5 and said["amounts"]["allowance_left"] is None and said["model"] == "tiny"
    said = nothing_is_said(of(past, NOBODY, lambda: ("paying", about)), "unknown")
    assert (said["why"], said["at_most"]) == ("under_way", "700")


def test_old_lost_and_damaged_records_change_no_sum(past):
    lost, broken = past.order(record=False, amount=1000), past.order(amount=2000)
    write_private(past.home / "orders" / f"{broken}.json", "{")
    past.write("escrow", early := past.offered("escrow", amount=3000),  # of an earlier version, without these fields
               change=lambda f: {k: v for k, v in f.items() if k not in ("payment_sent", "delivery_ok", "instead_of")})
    past.fund("escrow", early)
    past.end("escrow", early, "deliver confirm")
    for order, record, sums in ((lost, "missing", ["1000", "0", "990", "10", "0"]), (broken, "unreadable", ["2000", "0", "1980", "20", "0"]),
                                (early.id, "kept", ["3000", "0", "3000", "0", "0"])):
        said = of(past, order)
        assert (said["verdict"], said["record"], money(said)) == ("agrees", record, sums)


def test_a_silent_chain(past, monkeypatch):
    order, unpaid = past.order(amount=1000), past.offered(amount=20)
    past.write("market", unpaid, sent=False)
    known = Statements(past.chain, past.history, past.home)
    for error, why in ((ConnectionError("http://secret@node"), "unreachable"), (ChainError("x"), "not_read")):
        with monkeypatch.context() as change:
            def fail(*_, error=error):
                raise error
            change.setattr(type(past.chain), "height", fail)
            for number, most in ((order, "1000"), (unpaid.id, "20"), (NOBODY, None)):
                said = nothing_is_said(known.of(number), "unknown")
                assert (said["why"], said["at_most"], said["amounts"]["allowance_left"]) == (why, most, None) and "secret" not in json.dumps(said)
    with monkeypatch.context() as change:  # it falls silent only after the bill was read
        change.setattr(statement, "read", fail)
        nothing_is_said(known.of(order), "unknown")
    assert known.of(order)["verdict"] == "agrees"


def test_blocks_that_are_replaced_while_they_are_read(past, monkeypatch):
    order, real, asked = past.order(amount=1000), statement.read, []

    def once(*args):
        facts = real(*args)
        if not asked.append(1) and len(asked) == 1:
            facts.moves.clear()  # as from a chain that was just replaced
        return facts

    monkeypatch.setattr(statement, "read", once)
    assert of(past, order)["verdict"] == "agrees" and len(asked) == 2, "a contradiction counts only if it stays"
    monkeypatch.setattr(statement, "read", lambda *args: (facts := real(*args)).moves.clear() or facts)
    said = nothing_is_said(of(past, order), "differs")
    assert said["why"] == "contradiction" and said["at_most"] == "1000" and {"name": "paid_in", "ok": False} in said["checks"] and said["events"]


def test_a_payment_that_the_node_leaves_out_is_not_called_unpaid(past, monkeypatch):
    """The quote is over and there is no event. Whoever is told that nothing was paid may order again."""
    order, lost = past.order(amount=700), past.order("staged_market", "", record=False)
    past.later(4000)
    past.history._events.clear()
    monkeypatch.setattr(type(past.history), "_read", lambda *_: [])
    for number, most in ((order, "700"), (lost, str(CAP))):
        said = nothing_is_said(of(past, number, lambda: ("failed", {"seller": "0x", "model": "tiny", "amount": "700"})), "differs")
        assert (said["state"], said["why"], said["at_most"]) == ("unknown", "contradiction", most)


def test_the_request_only_reads(past):
    order, open_ = past.order(amount=1000), past.order("staged", "")
    another = load_or_create_key(past.home.parent / "another")
    stranger = past.offered(buyer=another.address)
    past.write("market", stranger)
    count = past.chain.w3.eth.get_transaction_count(past.address)
    with client(past) as (http, hall):
        files = {p: p.read_bytes() for p in past.home.rglob("*") if p.is_file()}
        answer = http.get(f"/api/orders/{order}/money")
        assert answer.status_code == 200 and answer.json()["verdict"] == "agrees" and SECRET not in answer.text and past.key.key.hex() not in answer.text
        assert {type(v) for v in answer.json()["amounts"].values()} == {str}, "a browser would round a number"
        assert http.get(f"/api/orders/{open_}/money").json()["verdict"] == "open"
        for nobody in (NOBODY, stranger.id):
            assert (gone := http.get(f"/api/orders/{nobody}/money")).status_code == 404 and gone.json()["error"] == "no_record"
        assert http.get("/api/orders/0x12/money").status_code == 422 and http.post(f"/api/orders/{order}/money", json={}).status_code in (405, 422)
        hall.jobs[NOBODY] = Job("failed", about={"seller": past.seller.address, "model": "tiny", "amount": "7", "way": "market"})
        assert http.get(f"/api/orders/{NOBODY}/money").json()["verdict"] == "unpaid"
        assert {p: p.read_bytes() for p in past.home.rglob("*") if p.is_file()} == files
    assert past.chain.w3.eth.get_transaction_count(past.address) == count


def test_offline_everything_is_to_be_verified_and_connecting_pays_nothing(house):
    past = house.past
    over, open_ = past.order(end="deliver reject", amount=1001), past.order("staged_market", "")
    ended = past.offered(expiresAt=past.chain.block_time() + 1)
    past.write("market", ended, sent=False)
    past.later(5)
    house.start()
    online = {i: house.get(f"orders/{i}/money") for i in (over, open_, ended.id)}
    assert [s["verdict"] for s in online.values()] == ["agrees", "open", "unpaid"]
    house.line.cut()  # the hall is still there, the chain is not
    for order, most in ((over, "1001"), (open_, str(CAP))):
        said = nothing_is_said(house.get(f"orders/{order}/money"), "unknown")
        assert (said["why"], said["at_most"]) == ("unreachable", most)
    house.stop()
    unseen = past.offered(amount=77)
    past.write("market", unseen)
    house.start()
    kept = {i: house.get(f"orders/{i}/money") for i in (over, open_, ended.id, unseen.id)}
    assert {(s["verdict"], s["live"], tuple(s["checks"]), tuple(s["events"])) for s in kept.values()} == {("unverified", False, (), ())}
    assert money(kept[over]) == ["1001", "501", "495", "5", None], "the kept bill does not say whether everybody got it"
    assert money(kept[open_]) == [str(CAP), None, None, None, str(CAP)] and kept[over]["as_of"] <= house.get("link")["cache"]["saved_at"] + 10_000
    for order, state in ((ended.id, "unpaid"), (unseen.id, "unknown")):
        assert nothing_is_said(kept[order], "unverified")["state"] == state
    assert kept[unseen.id]["at_most"] == "77" and all(s["amounts"][n] is None for s in kept.values() for n in AMOUNTS[:2])
    assert house.get(f"orders/{NOBODY}/money", 404)["error"] == "no_record"
    count = house.sent()
    house.line.mend()
    assert house.get(f"orders/{over}/money")["verdict"] == "unverified", "nothing connects by itself"
    assert house.check()["state"] == "online"
    again = {i: house.get(f"orders/{i}/money") for i in (over, open_, ended.id)}
    assert {i: (s["verdict"], s["amounts"]) for i, s in again.items()} == {i: (s["verdict"], s["amounts"]) for i, s in online.items()}
    assert house.get(f"orders/{unseen.id}/money")["verdict"] == "unknown" and house.sent() == count
