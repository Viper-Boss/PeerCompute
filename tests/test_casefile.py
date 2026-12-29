"""One order as both sides see it when they disagree: what can be proven and what not, how long, and how much is at stake."""

import json

import pytest
from conftest import START
from metered_world import METERED, STEP, Writer
from test_api import Page
from test_seller_shield import ask, fixed_world
from test_staged import SIZE, price, silent, world  # noqa: F401  (a fixture)

from peercompute import casefile, devchain, disputes
from peercompute.casefile import Held, Proof, check, evidence, examine_proof, of_purchase, of_seller, of_stream, running, view
from peercompute.chain import Chain, ChainError
from peercompute.disputes import DisputeError
from peercompute.local import load_or_create_key
from peercompute.protocol import Progress, new_salt, salted_digest, sign, units
from peercompute.worldid import Trust

PRIVATE = "a private reason that nobody else may read"


@pytest.fixture
def court(request):
    """Both sides of one market, and somebody who is neither."""
    make = request.getfixturevalue("world")

    def new(**more):
        w = make(**more)
        w.chain, w.home = w.service.chain, w.tmp / "seller"
        w.b = w.buyer()
        w.bchain = Chain(w.rpc, w.deployment, w.b.chain.account).market()
        key = load_or_create_key(w.tmp / "eve")
        devchain.faucet(w.rpc, w.deployment, key.address, 0)
        w.eve = Chain(w.rpc, w.deployment, key).market()
        w.of = lambda order: of_stream(w.b.record(order))
        w.sees = lambda order, **m: view(w.bchain, order, "buyer", w.b.address, w.of(order), w.tmp / "buyer", **m)
        w.sold = lambda order: view(w.chain, order, "seller", w.seller, of_seller(w.service, order), w.home)
        w.money = lambda: [w.chain.balance(a) for a in (w.b.address, w.seller, w.deployment.maintenance, w.streams.escrow)]
        return w
    return new


def codes(said, kind=None):
    return {f["code"] for f in said["findings"] if kind in (None, f["kind"])}


def happened(said):
    return [(e["what"], e["by"]) for e in said["timeline"]]


def shares(said):
    return {k: said["final"][k] for k in ("back", "seller_net", "fee")}


# -- the same for both sides ----------------------------------------------------------------------------
def test_both_sides_see_the_same_order(court):
    w = court()
    stream = w.b.run(w.buy(w.b))
    mine, theirs = w.sees(stream.order_id), w.sold(stream.order_id)
    for clock in mine["clocks"] + theirs["clocks"]:
        assert 0 < clock.pop("left") <= 60  # the chain can add a block between the two looks
    for part in ("state", "kind", "amount", "timeline", "clocks", "ways", "stakes", "final", "question"):
        assert mine[part] == theirs[part], part
    assert (mine["side"], theirs["side"]) == ("buyer", "seller") and mine["simulated"] and mine["fault"] == "never decided here"
    assert happened(mine) == [("paid", "buyer"), ("delivered", "seller"), ("counted", "seller"), ("confirmed", "buyer")]
    assert codes(mine) == codes(theirs) == {"as_delivered", "received"} and mine["question"] == "none"
    [clock] = mine["clocks"]
    assert (clock["step"], clock["over"], clock["then"]) == ("review", False, "claim")
    said = json.dumps([mine, theirs], ensure_ascii=False)
    assert "你好" not in said and "hello" not in said, "neither the question nor the answer"
    with pytest.raises(DisputeError):  # an address that is no side of it
        view(w.eve, stream.order_id, "buyer", w.eve.account.address)
    with pytest.raises(DisputeError):
        view(w.chain, stream.order_id, "buyer", w.seller)


# -- the worst for each ------------------------------------------------------------------------------------
@pytest.mark.parametrize("after, end", [(0, "rejected"), (2, "rejected"), (2, "buyer_silent")])
def test_what_was_said_to_be_at_stake_is_what_happens(court, after, end):
    w = court(metered={**STEP, "confirm_wait": 1})
    silent(w.b, after)
    stream = w.b.run(w.buy(w.b))
    before = w.sees(stream.order_id)["stakes"]
    due, whole = price(stream, after * SIZE) if after else 0, price(stream, after * SIZE + SIZE)
    least = due + (whole - due) // 2
    assert before["buyer"] == {"objecting": str(least), "silent": str(whole)} and not before["may_grow"]
    assert before["seller"] == {"rejected": str(whole - least), "buyer_silent": "0", "not_delivered_in_time": None}
    if end == "rejected":
        w.b.reject(stream)
    else:
        w.advance(65)
        assert w.sees(stream.order_id)["clocks"][0]["over"] and "no_objection" in codes(w.sees(stream.order_id))
        w.streams.sweep(w.chain.block_time())
    after = w.sees(stream.order_id)
    assert shares(after) == before["if"][end] and after["final"]["adds_up"] and after["stakes"] is None
    back, net, fee = (int(shares(after)[k]) for k in ("back", "seller_net", "fee"))
    assert w.money() == [START - int(after["amount"]) + back, net, fee, 0] and back + net + fee == int(after["amount"])


def test_what_is_at_stake_while_the_answer_is_written(court):
    """As it stands: the seller can have one more step than was signed for, and gets nothing if it does not deliver."""
    w = court()
    stream = w.buy(w.b)
    quote = stream.offer.quote
    said = w.sees(stream.order_id)["stakes"]
    first = price(stream, SIZE, quote.maxInput)
    assert said["buyer"] == {"objecting": str(first // 2), "silent": str(first)} and said["may_grow"]
    assert said["if"]["not_delivered"] == {"back": str(stream.offer.cap), "seller_net": "0", "fee": "0"}
    assert said["seller"]["not_delivered_in_time"] == str(first)
    found = w.b.chain.order(stream.order_id)
    prices = casefile._look(w.bchain, stream.order_id, w.chain.height())[2]
    later = casefile._stakes(found, prices, 12)
    assert later["buyer"]["silent"] == str(price(stream, 18, quote.maxInput)) and int(later["buyer"]["objecting"]) > price(stream, 12, quote.maxInput)
    assert not casefile._stakes(found, prices, quote.maxOutput)["may_grow"]
    unknown = casefile._stakes(found, prices, None)  # without a record it is the whole of it
    assert unknown["buyer"] == {"objecting": str(stream.offer.cap // 2), "silent": str(stream.offer.cap)}


# -- time runs out ---------------------------------------------------------------------------------------------
def test_not_delivered_in_time_is_a_breach_that_the_chain_shows(court):
    w = court()
    stream = w.buy(w.b)
    assert w.sees(stream.order_id)["findings"] == [] and w.sees(stream.order_id)["clocks"][0]["step"] == "delivery"
    assert [(x["who"], x["do"], x["open"]) for x in w.sees(stream.order_id)["ways"]] == [("seller", "refund", True), ("anyone", "refund", False)]
    w.advance(65)
    for said in (w.sees(stream.order_id), w.sold(stream.order_id)):
        assert codes(said, "breach") == {"late"} and said["question"] == "checkable breach"
        assert said["clocks"][0]["over"] and said["ways"][1]["open"]
    w.b.chain.close("refund", stream.order_id)
    said = w.sold(stream.order_id)
    assert codes(said, "breach") == {"late"} and said["final"]["by"] == "buyer" and w.money() == [START, 0, 0, 0]


def test_money_given_back_in_time_is_no_breach(court):
    w = court()
    stream = w.buy(w.b)
    w.streams.chain.close("refund", stream.order_id)
    said = w.sees(stream.order_id)
    assert codes(said) == {"gave_back"} and said["question"] == "none" and said["final"]["by"] == "seller"
    w.advance(100)
    assert codes(w.sees(stream.order_id), "breach") == set(), "the time after the end does not count"


@pytest.mark.parametrize("delivered", [False, True])
def test_both_sides_silent(court, delivered):
    """Nobody gets the money of the other. Whoever wakes the contract, it pays by its rule and not to who called it."""
    w = court()
    stream = w.buy(w.b)
    if delivered:
        w.b.run(stream)
    due = price(stream, 40) if delivered else 0
    w.advance(200)
    held = w.money()
    contract = w.eve.staged()
    contract.close("claim" if delivered else "refund", stream.order_id)
    said = w.sees(stream.order_id)
    assert said["final"]["by"] == "somebody else" and said["final"]["adds_up"] and w.chain.balance(w.eve.account.address) == 0
    assert w.money() == [held[0] + held[3] - due, due - due // 100, due // 100, 0]


# -- nobody else can move money --------------------------------------------------------------------------------------
def test_nobody_but_the_two_sides_can_move_money_and_only_by_the_rules(court):
    """No market, fee address or reviewer. Every function of the contracts that changes anything is tried."""
    w = court()
    known = {"fund", "fundBound", "deliver", "confirm", "claim", "dispute", "reject", "refund",
             "withdraw"}  # pays whoever a failed payment belongs to, never anybody else: contracts/test/Payouts.t.sol
    for contract in [*w.chain.contracts(), *w.chain.by_use()]:
        changing = {f["name"] for f in contract.escrow.abi if f["type"] == "function" and f["stateMutability"] not in ("view", "pure")}
        assert changing <= known, changing - known
    read = w.b.run(w.buy(w.b, prompt="other"))
    paid = w.buy(w.b)
    before, contract, word = w.money(), w.eve.staged(), "0x" + "11" * 32
    for order in (paid.order_id, read.order_id):
        for call in (lambda o=order: contract.close("confirm", o), lambda o=order: contract.close("reject", o), lambda o=order: contract.close("claim", o),
                     lambda o=order: contract.close("refund", o), lambda o=order: contract.dispute(o, 0, 0),
                     lambda o=order: contract.deliver_use(o, word, 1, 1)):
            with pytest.raises(ChainError):
                call()
        with pytest.raises(ChainError):
            w.streams.chain.close("claim", order)  # nor the seller before its time
    assert w.money() == before
    # Entries in the register pay nobody, whatever they say.
    w.b.reject(read)
    before = w.money()
    enter(w, "seller", "appeal", read.order_id)
    disputes.submit(w.eve, w.tmp / "eve", "review", read.order_id, PRIVATE, 1)
    trust = Trust(environment="test", reviewers=[w.eve.account.address])
    said = w.sees(read.order_id, trust=trust)
    assert said["status"] == "against the rejection" and said["timeline"][-1]["by"] == "trusted reviewer" and w.money() == before
    assert w.sees(read.order_id)["status"] == "appealed" and w.sees(read.order_id)["timeline"][-1]["by"] == "unknown reviewer"


def enter(w, side, kind, order, **more):
    chain, home = (w.chain, w.home) if side == "seller" else (w.bchain, w.tmp / "buyer")
    return disputes.submit(chain, home, kind, order, PRIVATE, **more)


# -- provable, or a matter of taste --------------------------------------------------------------------------------
def test_a_rejection_alone_is_a_matter_of_quality(court):
    w = court()
    stream = w.b.run(w.buy(w.b))
    w.b.reject(stream)
    said = w.sees(stream.order_id)
    assert said["question"] == "quality" and codes(said, "breach") == set() and said["findings"][0]["kind"] == "fact"
    assert next(f for f in said["findings"] if f["code"] == "received")["characters"] == 40
    assert said["clocks"][0]["step"] == "appeal" and said["clocks"][0]["left"] > 6 * 86400
    enter(w, "buyer", "rejection-withdrawal", stream.order_id)
    said = w.sold(stream.order_id)
    assert said["question"] == "corrected" and said["clocks"] == [] and not any(x["open"] and x["do"] == "appeal" for x in said["ways"])


def test_seller_who_counts_too_much_is_caught_by_the_text(court, monkeypatch):
    w = court()
    sent = w.streams.chain.deliver_use
    monkeypatch.setattr(w.streams.chain, "deliver_use", lambda o, d, i, out, said: sent(o, d, i, out + 3, said))
    stream = w.b.run(w.buy(w.b))
    said = w.sees(stream.order_id)
    assert codes(said, "breach") == {"counted_too_much", "other_count_signed"} and said["question"] == "checkable breach"
    assert next(f for f in said["findings"] if f["code"] == "counted_too_much")["characters"] == 3
    # Somebody else comes to the same from the files alone. Without the answer the two signatures are left.
    w.b.reject(stream)
    for whole, proven in ((True, {"counted_too_much", "other_count_signed"}), (False, {"other_count_signed"})):
        files = evidence(w.bchain, stream.order_id, w.of(stream.order_id), w.tmp / "buyer", whole)["files"]
        assert ("你好" in json.dumps(files, ensure_ascii=False)) == whole and "hello" not in json.dumps(files)
        assert codes(check(w.eve, stream.order_id, files), "breach") == proven


def test_seller_who_signs_another_answer_than_it_delivered(court):
    w = court()
    stream = w.b.run(w.buy(w.b))
    account, other = w.chain.account, "something else"
    salt = new_salt()
    said = stream.end.receipt.model_copy(update={"outputDigest": salted_digest(salt, other), "outputUnits": units(other)})
    proof = Proof(order=stream.order_id, escrow=w.streams.escrow, use=said, signature=sign(said, w.streams.escrow, account), output=other, output_salt=salt)
    seen = view(w.bchain, stream.order_id, "buyer", w.b.address, Held(w.streams.escrow, [proof], answer=True))
    assert codes(seen, "breach") == {"other_answer_signed"} and seen["question"] == "checkable breach"


def test_an_empty_answer_is_a_fact_and_silence_of_the_seller_only_a_claim(court):
    w = court(backend=Writer("   ", " "))
    stream = w.b.run(w.buy(w.b))
    assert "empty" in codes(w.sees(stream.order_id), "fact") and w.sees(stream.order_id)["question"] == "none"
    said = view(w.bchain, stream.order_id, "buyer", w.b.address, Held(w.streams.escrow))
    assert "nothing_arrived" in codes(said, "claim") and codes(said, "breach") == set()


# -- evidence that is none -----------------------------------------------------------------------------------------------
def test_false_evidence_proves_nothing(court):
    w = court()
    mine, other = (w.b.run(w.buy(w.b, prompt=p)) for p in ("hello", "other"))
    w.b.reject(mine)
    w.b.reject(other)
    enter(w, "seller", "appeal", mine.order_id)
    enter(w, "seller", "appeal", other.order_id)
    files = lambda order: evidence(w.chain, order, of_seller(w.service, order), w.home, True)["files"]  # noqa: E731
    receipt, confirmed, appeal = files(mine.order_id)
    good = check(w.eve, mine.order_id, [receipt, confirmed, appeal])
    assert [(f["file"], f["by"], f["fits"]) for f in good["files"]] == [("receipt", "seller", True), ("confirmation", "buyer", True), ("appeal", "seller", True)]
    assert codes(good) == {"as_delivered", "received"} and good["files"][2]["text"] == PRIVATE

    def why(*shown):
        said = check(w.eve, mine.order_id, list(shown))
        assert not any(f["fits"] or f["by"] or f["text"] for f in said["files"][-1:]), said
        return said["files"][-1]["why"]

    foreign = files(other.order_id)
    assert [why(f) for f in foreign] == ["other_order"] * 3
    # Relabelled as belonging to this order, and as of another contract.
    assert [why({**f, "order": mine.order_id}) for f in foreign] == ["other_order", "other_order", "not_entered"]
    assert why({**receipt, "escrow": w.deployment.staged}) == why({**appeal, "escrow": w.deployment.staged}) == "other_contract"
    # Changed after signing, or signed by the wrong side.
    assert why({**receipt, "use": {**receipt["use"], "outputUnits": 9}}) == "bad_signature"
    assert why({**confirmed, "progress": {**confirmed["progress"], "outputUnits": 12}}) == "bad_signature"
    said = Progress.model_validate(confirmed["progress"])
    assert why({**confirmed, "signature": sign(said, w.streams.escrow, w.chain.account)}) == "bad_signature"
    assert why({**receipt, "output": "better words"}) == "other_text"
    assert why({k: v for k, v in receipt.items() if k != "output_salt"}) == "other_text"
    assert why({**appeal, "text": "other words"}) == why({**appeal, "by": w.b.address}) == "not_entered"
    assert why({**appeal, "output": "better words"}) == "not_entered"
    assert why({"what": "ever"}) == why({**receipt, "progress": confirmed["progress"]}) == "unreadable"
    # Shown again, it does not count twice.
    twice = check(w.eve, mine.order_id, [receipt, receipt])
    assert twice["files"][1]["why"] == "same_again" and len(twice["findings"]) == 1


def test_a_receipt_before_the_delivery_is_no_breach(court):
    w = court()
    other = w.b.run(w.buy(w.b, prompt="other"))
    stream = w.buy(w.b)
    end = other.end.receipt.model_copy(update={"orderId": stream.order_id})
    proof = Proof(order=stream.order_id, escrow=w.streams.escrow, use=end, signature=sign(end, w.streams.escrow, w.chain.account))
    why, seen = examine_proof(proof, stream.order_id, w.streams.escrow, w.b.chain.order(stream.order_id))
    assert why is None and [f["code"] for f in seen] == ["not_on_the_chain_yet"]


# -- objections and corrections ----------------------------------------------------------------------------------------------
def test_words_stay_here_and_an_entry_after_the_deadline_is_refused(court):
    w = court()
    stream = w.b.run(w.buy(w.b))
    w.b.reject(stream)
    before = w.money()
    enter(w, "seller", "appeal", stream.order_id)
    mine, theirs = w.sold(stream.order_id), w.sees(stream.order_id)
    assert mine["timeline"][-1]["text"] == PRIVATE and PRIVATE not in json.dumps(theirs), "each side sees its own words only"
    assert theirs["clocks"][0]["step"] == "statements" and any(x["do"] == "answer" and x["open"] for x in theirs["ways"])
    [kept] = (w.home / "disputes").glob("*.json")
    kept.write_text(kept.read_text(encoding="utf-8").replace("private", "changed"), encoding="utf-8")
    said = w.sold(stream.order_id)["timeline"][-1]
    assert said["text"] is None and said["text_missing"], "words that were changed later are not shown as the entered ones"
    w.advance(8 * 86400)
    with pytest.raises(DisputeError) as refused:
        enter(w, "buyer", "answer", stream.order_id)
    assert refused.value.code == "too_late"
    said = w.sees(stream.order_id)
    assert said["status"] == "no review in time" and said["clocks"][0]["over"] and said["question"] == "quality"
    assert not any(x["open"] for x in said["ways"] if x["do"] == "answer") and any(x["open"] for x in said["ways"] if x["do"] == "rejection-withdrawal")
    assert w.money() == before
    w3 = w.chain.w3
    data = b"".join(bytes(t["input"]) for k in range(w3.eth.block_number + 1) for t in w3.eth.get_block(k, True)["transactions"])
    data += b"".join(bytes(e["data"]) for e in w3.eth.get_logs({"fromBlock": 0}))
    assert not any(words.encode() in data for words in (PRIVATE, "你好", "🙂", "hello"))


def test_no_appeal_after_the_time_for_it(court):
    w = court()
    stream = w.b.run(w.buy(w.b))
    w.b.reject(stream)
    w.advance(7 * 86400 + 120)
    said = w.sold(stream.order_id)
    assert said["clocks"][0]["over"] and not next(x for x in said["ways"] if x["do"] == "appeal")["open"]
    with pytest.raises(ChainError, match="TooLate"):
        enter(w, "seller", "appeal", stream.order_id)


# -- a payment that the chain took back ------------------------------------------------------------------------------------------
def test_missing_payment_is_shown_to_both(court):
    w = court()
    offer = w.b.quote(w.url, w.seller, 5, 100, 10_000_000)
    before = ask(w.b.chain, "evm_snapshot")
    stream = w.b.buy(w.url, offer, "hello")
    assert [(o["order"], o["state"]) for o in running(w.chain, w.seller)] == [(stream.order_id, "Funded")]
    ask(w.b.chain, "evm_revert", before)
    for said in (w.sees(stream.order_id), w.sold(stream.order_id)):
        assert (said["state"], codes(said), said["timeline"], said["ways"]) == ("missing", {"payment_missing"}, [], [])
    assert running(w.chain, w.seller) == []
    assert running(w.chain, w.seller, {stream.order_id})[0]["state"] == "missing"
    with pytest.raises(DisputeError):
        view(w.chain, "0x" + "12" * 32, "seller", w.seller, None)


# -- the other ways to sell ----------------------------------------------------------------------------------------------------------
def test_fixed_price(rpc, tmp_path):
    w = fixed_world(rpc, tmp_path)
    purchase = w.buy()
    look = lambda side: view(w.chain, purchase.order_id, side, w.buyer_address if side == "buyer" else w.seller,  # noqa: E731
                             of_purchase(w.buyer.load(purchase.order_id)) if side == "buyer" else of_seller(w.provider, purchase.order_id))
    amount = purchase.offer.quote.amount
    assert look("buyer")["stakes"]["buyer"] == {"objecting": str(amount // 2), "silent": str(amount)}
    assert w.buyer.collect(purchase).ok
    before = look("seller")
    assert before["kind"] == "fixed" and codes(before) == codes(look("buyer")) == {"as_delivered"}
    w.buyer.close("reject", purchase.order_id)
    after = look("seller")
    assert shares(after) == before["stakes"]["if"]["rejected"] and after["question"] == "quality" and after["final"]["adds_up"]
    assert w.balances() == (START - amount + int(after["final"]["back"]), int(after["final"]["seller_net"]), 0)


def test_the_earlier_rule_by_use(court):
    w = court(staged=False, metered=METERED)
    stream = w.b.run(w.buy(w.b))
    said = w.sees(stream.order_id)
    assert said["kind"] == "metered" and next(f for f in said["findings"] if f["code"] == "only_the_sellers_count")["characters"] == 40
    assert said["stakes"]["buyer"]["objecting"] == str(price(stream, 40) // 2)
    w.b.reject(stream)
    said = w.sold(stream.order_id)
    assert said["register"] is False and said["status"] is None and said["clocks"] == [] and shares(said)["fee"] == str(price(stream, 40) // 2 // 100)


# -- the pages -----------------------------------------------------------------------------------------------------------------------------
def test_pages_of_both_sides(court):
    from fastapi.testclient import TestClient
    from test_console import CONFIGS
    from test_console import KEY as CONSOLE_KEY
    from test_console import PORT

    from peercompute import webui
    from peercompute.console import Console, console_app
    from peercompute.local import load_or_create_token
    from peercompute.owner import Owner
    from peercompute.provider import admin_app

    w = court()
    stream = w.b.run(w.buy(w.b, prompt="other"))
    w.b.reject(stream)
    waiting = w.buy(w.b)
    admin = admin_app(w.service, load_or_create_token(w.home), Owner(w.service, CONFIGS / "provider.toml", w.home))
    console = Console(w.home, 8701, client=TestClient(admin, base_url="http://127.0.0.1:8701"))
    http = TestClient(webui.protect(console_app(console), PORT, CONSOLE_KEY)[0], base_url=f"http://127.0.0.1:{PORT}", headers={webui.KEY_HEADER: CONSOLE_KEY})
    body = {"order": stream.order_id}
    theirs = http.post("/api/case", json=body)
    assert theirs.status_code == 200 and theirs.json()["side"] == "seller" and theirs.json()["question"] == "quality"
    assert [(o["order"], o["state"]) for o in http.get("/api/cases").json()["running"]] == [(waiting.order_id, "Funded")]
    files = http.post("/api/case-evidence", json={**body, "with_answer": False}).json()["files"]
    assert len(files) == 2 and not any("output" in f for f in files)
    assert http.post("/api/case", json={"order": "0x" + "12" * 32}).json()["error"] == "dispute_no_order"
    assert TestClient(admin, base_url="http://127.0.0.1:8701").post("/owner/case", json=body).status_code == 401
    page = Page(w)
    try:
        path = f"orders/{stream.order_id}/case"
        assert page.said("GET", path)["timeline"] == theirs.json()["timeline"]
        said = page.said("POST", path + "/check", {"files": files})
        assert [f["fits"] for f in said["files"]] == [True, True] and codes(said) == {"as_delivered", "received"}
        page.said("POST", path + "/check", {"files": []}, 422)
        assert "output" in page.said("POST", path + "/evidence", {"with_answer": True})["files"][0]
        assert http.post("/api/case-check", json={**body, "files": files}).json()["findings"] == said["findings"]
        assert page.http.get("/static/case.js").status_code == http.get("/static/case.js").status_code == 200
    finally:
        page.hall.close()
