"""Appeals: who may enter what, once, in time; nothing is lost in a crash; and never a word about money or fault."""

import json
from dataclasses import replace

import pytest
from conftest import PRICE
from test_hall import KEY, SECRET, Page
from test_market import NET, fair  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, devchain, disputes, review
from peercompute import market as trading
from peercompute.chain import Chain, ChainError
from peercompute.disputes import DisputeError, Register, Statement
from peercompute.local import load_or_create_key
from peercompute.protocol import new_salt
from peercompute.worldid import Trust

TEXT = "a private reason that nobody else may read"


@pytest.fixture
def court(fair):  # noqa: F811
    """A rejected order between the buyer and alice, two reviewers and a stranger."""
    fair.alice.publish()
    fair.people = {"buyer": (fair.chain, fair.home), "alice": (fair.alice.chain, fair.alice.home)}
    for name in ("carol", "dave", "eve"):
        home = fair.tmp / name
        key = load_or_create_key(home)
        devchain.faucet(fair.rpc, fair.deployment, key.address, 0)
        fair.people[name] = Chain(fair.rpc, fair.deployment, key).market(), home
    fair.trust = Trust(environment="test", reviewers=[fair.people[n][0].account.address for n in ("carol", "dave")])

    def rejected():
        [entry] = [e for e in fair.board()[0] if e.seller == fair.alice.address]
        order = fair.buy(entry).order_id
        fair.buyer.collect(fair.buyer.load(order))
        fair.buyer.close("reject", order)
        return order

    def enter(name, kind, order=None, text=TEXT, position=0, **options):
        chain, home = fair.people[name]
        return disputes.submit(chain, home, kind, order or fair.order, text, position, **options)

    fair.rejected, fair.enter = rejected, enter
    fair.view = lambda order=None, trust=fair.trust: disputes.public_view(fair.chain, order or fair.order, trust)
    fair.why = lambda trust=fair.trust: review.review(fair.chain, f"{fair.alice.address}/chat", trust=trust)
    fair.order, fair.more_orders = rejected(), False
    fair.start = fair.balances(), fair.chain.order(fair.order), fair.why()["score"]
    yield fair
    # Whatever happened: no money moved and the order is as it was.
    assert fair.chain.order(fair.order) == fair.start[1]
    assert fair.more_orders or fair.balances() == fair.start[0]


def code(action, *args, **options):
    with pytest.raises(DisputeError) as error:
        action(*args, **options)
    return error.value.code


def kinds(view):
    return [e["entry"] for e in view["entries"]]


# -- one case ---------------------------------------------------------------------------------------
def test_rejection_appeal_review_and_correction_are_told_apart(court):
    assert court.view()["status"] == "no appeal"
    assert [e["event"] for e in court.view()["original_events"]] == ["paid", "delivered", "rejected"]
    said = court.enter("alice", "appeal")
    assert (said["entry"], said["already"]) == ("appeal", False) and court.view()["status"] == "appealed"
    court.enter("buyer", "answer")
    assert court.view()["status"] == "answered"
    court.enter("carol", "review", position=2)
    assert court.view()["status"] == "for the rejection" and not court.view()["second_count_leaves_it_out"]
    court.enter("carol", "review-correction", position=1)
    view = court.view()
    assert view["status"] == "against the rejection" and view["second_count_leaves_it_out"]
    assert kinds(view) == ["appeal", "answer", "review", "review-correction"]
    assert [e["position"] for e in view["entries"]] == [None, None, "for the rejection", "against the rejection"]
    assert view["order_state"] == "rejected" and view["money"] == "unchanged" and "never" in view["fault"]


def test_the_chain_and_the_view_hold_no_words_and_no_addresses(court):
    court.enter("alice", "appeal")
    court.enter("buyer", "answer", output=("an answer", new_salt()))
    text = json.dumps(court.view())
    parties = [c.account.address for c, _ in court.people.values()]
    assert TEXT not in text and "an answer" not in text and not any(p.lower() in text.lower() for p in parties)
    eth = court.chain.w3.eth
    inputs = b"".join(bytes(tx["input"]) for n in range(eth.block_number + 1) for tx in eth.get_block(n, True)["transactions"])
    assert TEXT.encode() not in inputs and b"an answer" not in inputs
    [kept] = (court.alice.home / "disputes").glob("*.json")
    assert Statement.load(kept).text == TEXT
    assert Statement.load(kept).digest() == court.view()["entries"][0]["digest"]


def test_nobody_enters_for_somebody_else(court):
    for name in ("buyer", "eve"):
        assert code(court.enter, name, "appeal") == "not_allowed"
    assert code(court.enter, "carol", "review", position=1) == "no_appeal"
    assert code(court.enter, "buyer", "answer") == "no_appeal"
    court.enter("alice", "appeal")
    assert code(court.enter, "alice", "answer") == code(court.enter, "eve", "answer") == "not_allowed"
    for party in ("alice", "buyer"):
        assert code(court.enter, party, "review", position=1) == "not_allowed"
    assert code(court.enter, "eve", "rejection-withdrawal") == code(court.enter, "alice", "rejection-withdrawal") == "not_allowed"
    assert code(court.enter, "buyer", "appeal-withdrawal") == "not_allowed"
    assert code(court.enter, "eve", "review-correction", position=1) == "no_review"
    assert kinds(court.view()) == ["appeal"]
    assert not (court.people["eve"][1] / "disputes").exists()


def test_the_contract_refuses_a_stranger_whose_program_does_not_check(court, monkeypatch):
    monkeypatch.setattr(disputes, "_check", lambda *_: None)
    monkeypatch.setattr(disputes, "_find", lambda *_, **__: None)
    for name, kind, position in (("eve", "appeal", 0), ("eve", "rejection-withdrawal", 0), ("alice", "rejection-withdrawal", 0)):
        with pytest.raises(ChainError, match="NotAllowed"):
            court.enter(name, kind, position=position)
    assert kinds(court.view()) == []


@pytest.mark.parametrize("state", ["Delivered", "Settled"])
def test_only_a_rejected_order(court, state):
    court.more_orders = True
    [entry] = [e for e in court.board()[0] if e.seller == court.alice.address]
    order = court.buy(entry).order_id
    court.buyer.collect(court.buyer.load(order))
    if state == "Settled":
        court.buyer.close("confirm", order)
    assert code(court.enter, "alice", "appeal", order) == code(court.enter, "buyer", "rejection-withdrawal", order) == "not_rejected"
    assert court.view(order)["status"] == "not rejected"
    assert code(court.enter, "alice", "appeal", "0x" + 64 * "7") == "no_order"


def test_direct_orders_have_the_same_register(court):
    service = court.alice.service
    assert {c.deployment.escrow for c in court.chain.contracts()} == {
        court.deployment.escrow, court.deployment.market, court.deployment.node_market}
    known = Register(court.chain).contract.functions.isEscrow
    assert all(known(c.deployment.escrow).call() for c in court.chain.contracts()) and not known(court.address).call()
    assert service.address == court.alice.address


# -- repeated, lost and interrupted ------------------------------------------------------------------
def test_the_same_again_is_found_and_other_words_are_refused(court):
    first = court.enter("alice", "appeal")
    again = court.enter("alice", "appeal", text=f"  {TEXT}\n")
    assert again["already"] and again["digest"] == first["digest"]
    assert code(court.enter, "alice", "appeal", text="something else") == "already_entered"
    [kept] = (court.alice.home / "disputes").glob("*.json")
    assert Statement.load(kept).text == TEXT
    kept.unlink()  # without the text there is no telling whether it is the same
    assert code(court.enter, "alice", "appeal") == "already_entered"
    court.enter("carol", "review", position=1)
    assert court.enter("carol", "review", position=1)["already"]
    assert code(court.enter, "carol", "review", position=2) == "already_entered"
    assert kinds(court.view()) == ["appeal", "review"]


def test_corrections_can_follow_each_other_and_nothing_is_overwritten(court):
    court.enter("alice", "appeal")
    court.enter("carol", "review", position=1)
    assert code(court.enter, "carol", "review-correction", position=1) == "no_change"
    for position in (2, 1, 0, 3):
        assert not court.enter("carol", "review-correction", position=position)["already"]
        assert court.enter("carol", "review-correction", position=position)["already"]
    assert court.view()["status"] == "unclear"
    assert len(list((court.people["carol"][1] / "disputes").glob("*.json"))) == 5
    assert [e["position"] for e in court.view()["entries"][1:]] == [
        "against the rejection", "for the rejection", "against the rejection", "taken back", "unclear"]


def test_a_crash_before_sending_uses_the_kept_words(court, monkeypatch):
    def power_cut(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr(Register, "send", power_cut)
    with pytest.raises(KeyboardInterrupt):
        court.enter("alice", "appeal")
    [kept] = (court.alice.home / "disputes").glob("*.json")
    salt = Statement.load(kept).salt
    monkeypatch.undo()
    assert kinds(court.view()) == [] and not court.enter("alice", "appeal")["already"]
    assert Statement.load(kept).salt == salt and kinds(court.view()) == ["appeal"]


def test_a_lost_answer_is_not_a_lost_entry(court, monkeypatch):
    real = Register.send

    def lost(self, said):
        real(self, said)
        raise ConnectionError("the answer got lost")

    monkeypatch.setattr(Register, "send", lost)
    assert court.enter("alice", "appeal")["entry"] == "appeal"
    monkeypatch.undo()
    assert court.enter("alice", "appeal")["already"] and kinds(court.view()) == ["appeal"]


def test_nothing_is_sent_while_a_transaction_is_under_way(court, monkeypatch):
    monkeypatch.setattr(type(court.alice.chain), "sending", lambda self: True)
    assert code(court.enter, "alice", "appeal") == "in_progress"
    assert not (court.alice.home / "disputes").exists()


def test_a_damaged_file_is_left_alone(court):
    court.enter("alice", "appeal")
    [kept] = (court.alice.home / "disputes").glob("*.json")
    kept.write_text("{", encoding="utf-8")
    assert code(court.enter, "alice", "appeal") == "bad_file" and kept.read_text(encoding="utf-8") == "{"


@pytest.mark.parametrize("text, position, kind, expected", [
    ("", 0, "appeal", "bad_text"), ("  \n", 0, "appeal", "bad_text"), ("x" * 4001, 0, "appeal", "bad_text"),
    (TEXT, 1, "appeal", "bad_position"), (TEXT, 0, "review", "bad_position"), (TEXT, 4, "review-correction", "bad_position")])
def test_bad_input(court, text, position, kind, expected):
    assert code(court.enter, "alice", kind, text=text, position=position) == expected


# -- time -------------------------------------------------------------------------------------------
def test_too_late(court):
    court.enter("alice", "appeal")
    court.advance(7 * 86400 + 5)
    assert code(court.enter, "buyer", "answer") == code(court.enter, "carol", "review", position=1) == "too_late"
    view = court.view()
    assert view["status"] == "no review in time" and not view["second_count_leaves_it_out"]


def test_an_appeal_has_a_deadline_and_a_mistake_has_none(court):
    court.advance(8 * 86400)
    with pytest.raises(ChainError, match="TooLate"):
        court.enter("alice", "appeal")
    court.enter("buyer", "rejection-withdrawal")
    assert court.view()["status"] == "rejection withdrawn" and court.view()["second_count_leaves_it_out"]


def test_a_closed_case(court):
    court.enter("alice", "appeal")
    court.enter("carol", "review", position=1)
    court.enter("alice", "appeal-withdrawal")
    assert court.view()["status"] == "appeal withdrawn" and not court.view()["second_count_leaves_it_out"]
    assert code(court.enter, "dave", "review", position=1) == code(court.enter, "buyer", "answer") == "case_closed"
    court.enter("buyer", "rejection-withdrawal")
    assert court.view()["status"] == "rejection withdrawn"
    assert court.enter("buyer", "rejection-withdrawal")["already"]


# -- contradictions ---------------------------------------------------------------------------------
def test_reviews_that_contradict_each_other_count_for_nobody(court):
    court.enter("alice", "appeal")
    court.enter("carol", "review", position=1)
    assert court.view()["status"] == "against the rejection"
    court.enter("dave", "review", position=2)
    assert court.view()["status"] == "reviewers disagree" and not court.view()["second_count_leaves_it_out"]
    court.enter("dave", "review-correction", position=3)
    assert court.view()["status"] == "against the rejection"
    court.enter("carol", "review-correction", position=0)
    assert court.view()["status"] == "unclear"


def test_only_reviewers_the_reader_named_count(court):
    court.enter("alice", "appeal")
    court.enter("eve", "review", position=1)
    for trust in (court.trust, None):
        view = court.view(trust=trust)
        assert view["status"] == "appealed" and view["reviews_not_counted"] == 1 and view["entries"][1]["by"] == "unknown reviewer"
    assert court.why()["rejections"]["disputes"]["left_out"] == 0


def test_texts_are_compared_with_the_chain_not_judged(court):
    purchase = court.buyer.load(court.order)
    real = purchase.delivery.output, purchase.delivery.output_salt
    court.enter("alice", "appeal", output=("another answer", new_salt()))
    court.enter("buyer", "answer", output=real)
    [a], [b] = ([Statement.load(p) for p in (court.people[n][1] / "disputes").glob("*.json")] for n in ("alice", "buyer"))
    found = disputes.examine(court.chain, court.order, [a, b, b])
    assert [(f["by"], f["answer"]) for f in found["findings"]] == [("seller", "not the delivered one"), ("buyer", "the delivered one")]
    assert found["answers"] == "contradictory" and not found["enough"] and "never" in found["fault"]
    fine = disputes.examine(court.chain, court.order, [b])
    assert fine["answers"] == "the same" and fine["entries_without_a_text"] == 1 and not fine["enough"]
    for changed in ({"text": "other words"}, {"order": "0x" + 64 * "1"}, {"by": court.people["eve"][0].account.address},
                    {"escrow": court.deployment.escrow}, {"kind": "answer"}, {"salt": new_salt()}):
        other = disputes.examine(court.chain, court.order, [a.model_copy(update=changed)])
        assert other["findings"][0]["text"] == "not what was entered on the chain" and not other["enough"]
    assert disputes.examine(court.chain, court.order, []) == {**fine, "findings": [], "answers": "none shown", "entries_without_a_text": 2}


# -- the second count -------------------------------------------------------------------------------
def test_an_appeal_changes_no_score_and_a_correction_only_the_second_count(court):
    before = court.start[2]
    first = court.why()["rejections"]
    assert first["disputes"] == {"states": {"no appeal": 1}, "left_out": 0, "score_of_second_count": first["score_with_them"],
                                 "effect_on_score": "none", "fault": "never decided here"}
    court.enter("alice", "appeal")
    said = court.why()
    assert said["rejections"]["disputes"]["left_out"] == 0 and said["score"] == before
    court.enter("carol", "review", position=1)
    said = court.why()
    assert said["rejections"]["disputes"]["left_out"] == 1 and said["rejections"]["count"] == 1
    assert said["rejections"]["disputes"]["score_of_second_count"] == said["rejections"]["score_if_not_counted"] > said["rejections"]["score_with_them"]
    assert said["score"] == before and court.why(None)["rejections"]["disputes"]["left_out"] == 0
    court.enter("carol", "review-correction", position=2)
    assert court.why()["rejections"]["disputes"]["left_out"] == 0


def test_every_block_can_be_read_again(court):
    court.enter("alice", "appeal")
    block = court.chain.height()
    then = court.view()
    court.enter("carol", "review", position=1)
    old = disputes.public_view(court.chain, court.order, court.trust, block)
    assert {**old, "block": 0, "as_of": 0} == {**then, "block": 0, "as_of": 0} and court.view()["status"] != old["status"]
    fresh = Chain(court.rpc, court.deployment).market()  # another program, without any record
    assert disputes.public_view(fresh, court.order, court.trust, block) == old


# -- earlier deployments ----------------------------------------------------------------------------
def test_an_earlier_deployment_file_works_without_a_register(court, tmp_path):
    path = tmp_path / "old.json"
    court.deployment.save(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["disputes"]
    path.write_text(json.dumps(data), encoding="utf-8")
    old = Chain(court.rpc, type(court.deployment).load(path), court.chain.account).market()
    assert review.review(old, f"{court.alice.address}/chat")["rejections"]["disputes"] is None
    assert code(disputes.submit, old, court.home, "answer", court.order, TEXT) == "no_register"
    assert trading.read_board(old)[0]
    wrong = Chain(court.rpc, replace(court.deployment, disputes=court.deployment.listings), court.chain.account).market()
    with pytest.raises(Exception):  # noqa: B017 whatever a contract without this function answers
        Register(wrong)


def test_a_register_of_other_contracts_is_refused(court):
    other = devchain.deploy(court.rpc)
    mixed = Chain(court.rpc, replace(court.deployment, disputes=other.disputes), court.chain.account).market()
    assert code(Register, mixed) == "no_register"


# -- pages and commands -----------------------------------------------------------------------------
def test_buyers_page(court):
    page = Page(court)
    try:
        path = f"orders/{court.order}/dispute"
        assert page.get(path)["status"] == "no appeal"
        body = {"entry": "answer", "text": TEXT, "agreed": True}
        refused = page.post(path, body, 409)
        assert refused["error"] == "dispute_no_appeal" and "没有" in refused["message"]
        court.enter("alice", "appeal")
        page.post(path, {**body, "agreed": False}, 422)
        page.post(path, {**body, "entry": "review"}, 422)
        page.post(path, {**body, "entry": "appeal"}, 422)
        done = page.post(path, {**body, "with_answer": True})
        assert not done["already"] and done["status"] == "answered" and TEXT not in json.dumps(done)
        assert page.post(path, body)["already"]
        done = page.post(path, {**body, "entry": "rejection-withdrawal"})
        assert done["status"] == "rejection withdrawn" and page.get("orders/" + court.order)["state"] == "Rejected"
        [kept] = (court.home / "disputes").glob("*-answer.json")
        assert Statement.load(kept).output == court.buyer.load(court.order).delivery.output
        assert page.post("checks", {"seed": 3})["simulated"] and court.why()["score"] == court.start[2]
        page.post("checks", {"seed": -1}, 422)
        assert page.http.get(f"/api/{path}", headers={"x-peercompute-key": KEY + "x"}).status_code == 401
    finally:
        page.hall.close()


def test_sellers_console(court):
    from fastapi.testclient import TestClient
    from test_console import CONFIGS
    from test_console import KEY as CONSOLE_KEY
    from test_console import PORT

    from peercompute import webui
    from peercompute.console import Console, console_app
    from peercompute.local import load_or_create_token
    from peercompute.owner import Owner
    from peercompute.provider import admin_app

    admin = admin_app(court.alice.service, load_or_create_token(court.alice.home),
                      Owner(court.alice.service, CONFIGS / "provider.toml", court.alice.home))
    console = Console(court.alice.home, 8701, client=TestClient(admin, base_url="http://127.0.0.1:8701"))
    http = TestClient(webui.protect(console_app(console), PORT, CONSOLE_KEY)[0], base_url=f"http://127.0.0.1:{PORT}",
                      headers={webui.KEY_HEADER: CONSOLE_KEY})
    [row] = http.get("/api/cases").json()["orders"]
    assert (row["order"], row["status"], row["amount"]) == (court.order, "no appeal", str(PRICE))
    assert court.address not in json.dumps(row)
    body = {"order": court.order, "entry": "appeal", "text": TEXT, "with_answer": True, "agreed": True}
    assert http.post("/api/appeal", json={**body, "agreed": False}).status_code == 422
    said = http.post("/api/appeal", json=body)
    assert said.status_code == 200 and not said.json()["already"] and TEXT not in said.text
    again = http.post("/api/appeal", json={**body, "text": "other words"})
    assert again.status_code == 409 and again.json()["error"] == "dispute_already_entered" and "不能改写" in again.json()["message"]
    [row] = http.get("/api/cases").json()["orders"]
    assert row["status"] == "appealed" and [e["entry"] for e in row["entries"]] == ["appeal"]
    [kept] = (court.alice.home / "disputes").glob("*.json")
    assert disputes.examine(court.chain, court.order, [Statement.load(kept)])["findings"][0]["answer"] == "the delivered one"
    assert TestClient(admin, base_url="http://127.0.0.1:8701").get("/owner/cases").status_code == 401


def test_commands(court, tmp_path):
    court.deployment.save(tmp_path / "deployment.json")
    (tmp_path / "words.txt").write_text(TEXT, encoding="utf-8")
    (tmp_path / "trust.toml").write_text(f'environment = "test"\nreviewers = ["{court.trust.reviewers[0]}"]\n', encoding="utf-8")
    base = ["--rpc", court.rpc, "--deployment", str(tmp_path / "deployment.json")]

    def run(name, *parts, home="buyer"):
        words = ["--text-file", str(tmp_path / "words.txt")] if name not in ("show", "examine") else []
        homes = ["--home", str(court.people[home][1])] if words else []
        done = CliRunner().invoke(cli.app, ["dispute", name, *map(str, parts), *words, *homes, *base])
        assert done.exit_code == 0, done.exception
        return json.loads(done.output)

    run("appeal", court.order, home="alice")
    run("answer", court.order, "--with-answer")
    run("review", court.order, "--position", 2, home="carol")
    run("correct", court.order, "--position", 1, home="carol")
    said = run("show", court.order, "--verifiers", tmp_path / "trust.toml")
    assert said["status"] == "against the rejection" and TEXT not in json.dumps(said)
    [kept] = (court.home / "disputes").glob("*-answer.json")
    assert run("examine", court.order, kept)["findings"][0]["answer"] == "the delivered one"
    run("withdraw-appeal", court.order, home="alice")
    assert run("withdraw-rejection", court.order)["entry"] == "rejection-withdrawal"
    address = CliRunner().invoke(cli.app, ["dispute", "address", "--home", str(court.people["carol"][1])])
    assert address.output.strip() == court.trust.reviewers[0]


def test_the_fee_is_what_it_was(court):
    """Half of the price goes to the seller, less 1 % of it, whatever is entered afterwards."""
    court.enter("alice", "appeal")
    court.enter("carol", "review", position=1)
    court.enter("buyer", "rejection-withdrawal")
    assert NET == PRICE - PRICE // 100
    assert court.chain.balance(court.alice.address) == PRICE // 2 - PRICE // 2 // 100
    assert court.chain.balance(court.chain.maintenance) == PRICE // 2 // 100
    assert SECRET not in json.dumps(court.view())


def test_the_digest_covers_everything_that_is_said():
    said = Statement(order="0x" + 64 * "1", escrow="0x" + 40 * "0", by="0x" + 40 * "0", kind="review", position=1, text=TEXT,
                     salt="0x" + 64 * "2")
    other = {"order": "0x" + 64 * "3", "escrow": "0x" + 39 * "0" + "1", "by": "0x" + 39 * "0" + "1", "kind": "review-correction",
             "position": 2, "text": "x", "output": "y", "output_salt": "0x" + 64 * "4", "salt": "0x" + 64 * "5"}
    assert len({said.digest(), *(said.model_copy(update={k: v}).digest() for k, v in other.items())}) == 1 + len(other)


def test_no_answer_to_add(court):
    page = Page(court)
    try:
        court.enter("alice", "appeal")
        path = next((court.home / "orders").glob("*.json"))
        data = json.loads(path.read_text(encoding="utf-8"))
        data["delivery"]["output"] += " changed"
        path.write_text(json.dumps(data), encoding="utf-8")
        body = {"entry": "answer", "text": TEXT, "agreed": True, "with_answer": True}
        assert page.post(f"orders/{court.order}/dispute", body, 409)["error"] == "no_answer"
        assert kinds(court.view()) == ["appeal"]
    finally:
        page.hall.close()
