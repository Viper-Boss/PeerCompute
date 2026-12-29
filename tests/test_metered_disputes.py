"""Rejected answers that were paid by use: appeal, answer and correction, what they do to the score, and never to the money."""

import json
import time

import httpx
import pytest
from metered_world import METERED, STEP, Writer, make_world
from test_api import KEY, Page, publish
from typer.testing import CliRunner

from peercompute import cli, comparison, devchain, disputes, nodes, review, upgrade
from peercompute import market as trading
from peercompute.api import Requests, Wish
from peercompute.chain import Chain, ChainError, Deployment
from peercompute.config import NodeConfig
from peercompute.disputes import DisputeError, Statement
from peercompute.fees import FeeIndex
from peercompute.local import load_or_create_key
from peercompute.protocol import NOWHERE, UNIT, StagedOffer, StagedQuote, Terms, digest, new_salt, sign
from peercompute.upgrade import UpgradeError
from peercompute.worldid import Trust

TEXT = "a private reason that nobody else may read"
PIECES = [f"{n}🙂你好。" for n in range(4)]  # 20 characters


@pytest.fixture
def court(rpc, tmp_path):
    w = make_world(rpc, tmp_path, devchain.deploy(rpc), backend=Writer(*PIECES), metered=STEP, staged=True)
    publish(w)
    w.buyer_ = w.buyer()
    w.people = {"buyer": (Chain(rpc, w.deployment, w.buyer_.chain.account).market(), tmp_path / "buyer"), "seller": (w.service.chain, tmp_path / "seller")}
    for name in ("carol", "dave", "eve"):
        key = load_or_create_key(tmp_path / name)
        devchain.faucet(rpc, w.deployment, key.address, 0)
        w.people[name] = Chain(rpc, w.deployment, key).market(), tmp_path / name
    w.trust = Trust(environment="test", reviewers=[w.people[n][0].account.address for n in ("carol", "dave")])
    w.chain = w.service.chain

    def ended(action="reject", prompt="hello"):
        stream = w.buyer_.run(w.buy(w.buyer_, prompt=prompt))
        w.buyer_.reject(stream) if action == "reject" else w.buyer_.chain.close(action, stream.order_id)
        return stream.order_id

    def enter(name, kind, order=None, text=TEXT, position=0, **more):
        chain, home = w.people[name]
        return disputes.submit(Chain(rpc, w.deployment, chain.account).market(), home, kind, order or w.order, text, position, **more)

    w.ended, w.enter = ended, enter
    w.view = lambda order=None: disputes.public_view(w.chain, order or w.order, w.trust)
    w.why = lambda trust=w.trust: review.review(w.chain, f"{w.seller}/chat", trust=trust)
    w.money = lambda: [w.chain.balance(a) for a in (w.buyer_.address, w.seller, w.deployment.maintenance, w.streams.escrow)]
    w.ended("confirm", "first")
    w.order = ended()
    w.start = w.money()
    yield w
    w.close()


def refused(action, *args, **options):
    with pytest.raises(DisputeError) as error:
        action(*args, **options)
    return error.value.code


def test_only_the_seller_appeals_and_the_buyer_answers(court):
    assert refused(court.enter, "eve", "appeal") == refused(court.enter, "buyer", "appeal") == "not_allowed"
    assert refused(court.enter, "buyer", "answer") == "no_appeal"
    assert court.enter("seller", "appeal")["entry"] == "appeal" and court.view()["status"] == "appealed"
    assert court.enter("seller", "appeal")["already"], "the same again is found"
    assert refused(court.enter, "seller", "appeal", text="other words") == "already_entered"
    court.enter("buyer", "answer")
    said = court.view()
    assert said["status"] == "answered" and said["fault"] == "never decided here" and said["money"] == "unchanged"
    assert said["use"] == {"reported": [5, 20], "confirmed": [5, 20], "counted_by_buyer": [5, 20], "score": said["use"]["score"]}
    assert TEXT not in json.dumps(said) and court.buyer_.address not in json.dumps(said)
    assert court.money() == court.start


def test_an_appeal_alone_changes_nothing_and_a_correction_counts_at_once(court):
    before = court.why()
    assert before["rejections"]["count"] == 1 and before["rejections"]["corrected"]["count"] == 0
    row = comparison.compare(court.chain)["rows"][0]
    assert (row["rejections"], row["corrected"], row["score"]) == (1, 0, before["score"]["now"])
    court.enter("seller", "appeal")
    assert court.why()["score"] == before["score"], "a claim of the seller is no correction"
    court.enter("buyer", "rejection-withdrawal")
    after = court.why()
    assert after["score"]["now"] > before["score"]["now"] and after["rejections"]["count"] == 0
    assert after["rejections"]["corrected"]["count"] == 1 and "rejection_corrected" in after["findings"]
    row = comparison.compare(court.chain)["rows"][0]
    assert (row["rejections"], row["corrected"], row["score"]) == (0, 1, after["score"]["now"])
    # The history stays: the order is rejected, every entry is there, and the score of before can still be computed.
    said = court.view()
    assert (said["order_state"], said["status"], [e["entry"] for e in said["entries"]]) == (
        "rejected", "rejection withdrawn", ["appeal", "rejection-withdrawal"])
    earlier = said["entries"][1]["event"]["block"] - 1
    entry = trading.find(trading.read_board(court.chain)[0], f"{court.seller}/chat")
    assert comparison.History(court.chain, earlier).score(entry) == before["score"]["now"]
    assert court.money() == court.start, "no entry moves money"


def test_a_review_counts_only_for_who_trusts_it_and_only_until_it_is_corrected(court):
    before = court.why()["score"]["now"]
    court.enter("seller", "appeal")
    court.enter("eve", "review", position=1)
    assert court.why()["score"]["now"] == before, "nobody trusts eve"
    court.enter("carol", "review", position=1)
    better = court.why()["score"]["now"]
    assert better > before and court.why(None)["score"]["now"] == before
    court.enter("dave", "review", position=2)
    assert court.view()["status"] == "reviewers disagree" and court.why()["score"]["now"] == before, "no proof, no correction"
    court.enter("dave", "review-correction", position=1)
    assert court.why()["score"]["now"] == better
    court.enter("dave", "review-correction", position=3)
    court.enter("carol", "review-correction", position=2)
    assert court.why()["score"]["now"] == before and court.why()["rejections"]["count"] == 1


def test_many_entries_about_one_order_count_once(court):
    second = court.ended()
    twice = court.why()
    assert twice["rejections"]["count"] == 2
    for name, kind, position in (("seller", "appeal", 0), ("buyer", "answer", 0), ("carol", "review", 2), ("dave", "review", 2)):
        court.enter(name, kind, position=position)
    assert court.why()["score"] == twice["score"] and court.why()["rejections"]["count"] == 2, "agreeing with it adds nothing"
    court.enter("buyer", "rejection-withdrawal")
    once = court.why()
    assert once["rejections"]["count"] == 1 and once["score"]["now"] > twice["score"]["now"]
    assert court.enter("buyer", "rejection-withdrawal")["already"] and court.why()["score"] == once["score"]
    court.enter("buyer", "rejection-withdrawal", second)
    assert court.why()["rejections"]["count"] == 0 and court.why()["rejections"]["corrected"]["count"] == 2


def test_texts_are_compared_and_nobody_is_judged(court):
    stream = court.buyer_.record(court.order)
    answer = stream.text, stream.end.output_salt
    assert court.streams.answer(court.order) == answer
    court.enter("seller", "appeal", output=answer)
    [kept] = (court.people["seller"][1] / "disputes").glob("*.json")
    said = disputes.examine(court.chain, court.order, [Statement.load(kept)])
    assert said["length_of_the_delivered_answer"] == "as reported" and said["findings"][0]["answer"] == "the delivered one"
    assert said["fault"] == "never decided here"
    without = Statement.load(kept).model_copy(update={"output": None, "output_salt": None})
    assert disputes.examine(court.chain, court.order, [without])["length_of_the_delivered_answer"] == "unknown"


def test_nothing_private_on_the_chain(court):
    stream = court.buyer_.record(court.order)
    court.enter("seller", "appeal", output=(stream.text, stream.end.output_salt))
    court.enter("buyer", "answer")
    court.enter("buyer", "rejection-withdrawal")
    w3 = court.chain.w3
    data = b"".join(bytes(t["input"]) for n in range(w3.eth.block_number + 1) for t in w3.eth.get_block(n, True)["transactions"])
    data += b"".join(bytes(e["data"]) for e in w3.eth.get_logs({"fromBlock": 0}))
    assert not any(words.encode() in data for words in (TEXT, "你好", "🙂", "hello"))


def test_orders_of_the_earlier_rule_have_no_register_and_no_score(court):
    before = court.why()["score"]
    old = court.buyer("buyer", staged=False)
    stream = old.run(old.buy(court.url, old.quote(court.url, court.seller, 5, 100, 10_000_000), "hello"))
    old.chain.dispute(stream.order_id, 0, 0)
    assert old.chain.order(stream.order_id).state == "Rejected"
    assert refused(court.enter, "seller", "appeal", stream.order_id) == "earlier_rule"
    assert court.why()["score"] == before and FeeIndex(court.chain).view()["books_agree"]


def test_fees_and_shares_agree_with_the_balances(court):
    court.ended("confirm", "third")
    view = FeeIndex(court.chain).view()
    assert view["books_agree"] and view["booked"] == view["balance"] == str(court.money()[2])
    assert {r["way"] for r in view["rows"]} == {"staged"} and sum(court.money()) == 5_000_000


# -- which hardware ----------------------------------------------------------------------------------
def node_order(court, buyer, node, end):
    """An order of one character that names this node, without a seller's program."""
    chain, now = Chain(court.rpc, court.deployment, court.chain.account).market().staged(), court.chain.now()
    terms = Terms(model="m", revision="r", weights_sha256="none", quantization="none", license="none", backend="simulated",
                  max_prompt_chars=10, max_output_tokens=10)
    quote = StagedQuote(buyer=buyer.address, seller=court.seller, token=court.deployment.token, unit=UNIT, inputPrice=1000, outputPrice=1000, maxInput=5,
                        maxOutput=5, step=5, patience=5, node=node, termsHash=terms.hash(), expiresAt=now + 60, deliveryWindow=60,
                        reviewWindow=60, nonce=new_salt())
    offer = StagedOffer(chain_id=31337, escrow=chain.deployment.escrow, terms=terms, quote=quote, signature=sign(quote, chain.deployment.escrow, chain.account))
    buyer.chain.approve(offer.cap)
    buyer.chain.fund_offer(offer)
    order = digest(quote, chain.deployment.escrow)
    chain.deliver_use(order, new_salt(), 1, 1)
    buyer.chain.close(end, order)
    return order


def test_a_node_answers_for_its_own_orders_only(court):
    bound = Chain(court.rpc, court.deployment, court.chain.account).node_market()
    card = NodeConfig(id="node-1", pool="rig-1", gpu="Example GPU", gpu_count=1, vram_gb=24, engine="llama.cpp", pool_concurrency=1)
    nodes.register(bound, court.config.model_copy(update={"node": card}))
    [node] = nodes.read_nodes(bound)
    mine = node_order(court, court.buyer_, node, "reject")
    foreign = node_order(court, court.buyer_, "0x" + "77" * 32, "reject")  # says so, but it is nobody's
    nowhere = node_order(court, court.buyer_, NOWHERE, "confirm")
    found = comparison.History(court.chain, court.chain.height())
    key = lambda order: order[2:]  # noqa: E731
    assert [t.state for t in found.trades[node]] == ["Rejected"]
    assert "0x" + "77" * 32 not in found.trades
    everything = [t.key for t in found.trades[court.seller]]
    assert len(everything) == 5 and all(any(key(o) in k for k in everything) for o in (mine, foreign, nowhere))
    assert len(found.without_node[court.seller]) == 4, "all but the one of the node"
    court.enter("buyer", "rejection-withdrawal", mine)
    found = comparison.History(court.chain, court.chain.height())
    assert found.trades[node] == [] and found.record(node)["corrected_rejections"] == 1


# -- the pages of both sides -------------------------------------------------------------------------
def test_page_of_the_buyer(court):
    court.advance(1)
    page = Page(court)
    try:
        [shown] = [o for o in page.said("GET", "streams")["orders"] if o["order"] == court.order]
        assert (shown["state"], shown["rule"], shown["confirmed"]["output"], shown["step"]) == ("Rejected", "staged", 20, 6)
        path = f"orders/{court.order}/dispute"
        assert page.said("GET", path)["status"] == "no appeal"
        court.enter("seller", "appeal")
        body = {"entry": "answer", "text": TEXT, "agreed": True, "with_answer": True}
        done = page.said("POST", path, body)
        assert done["status"] == "answered" and not done["already"] and TEXT not in json.dumps(done)
        [kept] = (court.tmp / "buyer" / "disputes").glob("*-answer.json")
        assert Statement.load(kept).output == "".join(PIECES)
        done = page.said("POST", path, {"entry": "rejection-withdrawal", "text": TEXT, "agreed": True})
        assert done["status"] == "rejection withdrawn" and done["use"]["confirmed"] == [5, 20]
        assert page.said("POST", path, {"entry": "answer", "text": "more", "agreed": True}, 409)["error"].startswith("dispute_")
    finally:
        page.hall.close()


def test_page_shows_the_earlier_rule_has_no_register(court):
    old = court.buyer("buyer", staged=False)
    stream = old.run(old.buy(court.url, old.quote(court.url, court.seller, 5, 100, 10_000_000), "hello"))
    page = Page(court)
    try:
        said = page.said("GET", f"orders/{stream.order_id}/dispute", status=409)
        assert said["error"] == "dispute_earlier_rule" and "旧的按量规则" in said["message"]
        [shown] = [o for o in page.said("GET", "streams")["orders"] if o["order"] == stream.order_id]
        assert shown["rule"] == "metered" and "confirmed" not in shown
    finally:
        page.hall.close()


def test_console_of_the_seller(court):
    from fastapi.testclient import TestClient
    from test_console import CONFIGS

    from peercompute.local import load_or_create_token
    from peercompute.owner import Owner
    from peercompute.provider import admin_app

    home = court.people["seller"][1]
    token = load_or_create_token(home)
    admin = TestClient(admin_app(court.service, token, Owner(court.service, CONFIGS / "provider.toml", home)),
                       base_url="http://127.0.0.1:8701", headers={"authorization": f"Bearer {token}"})
    [row] = admin.get("/owner/cases").json()["orders"]
    assert row["order"] == court.order and row["by_use"] == {"reported": 20, "confirmed": 20} and row["status"] == "no appeal"
    assert court.buyer_.address not in json.dumps(row)
    said = admin.post("/owner/appeal", json={"order": court.order, "entry": "appeal", "text": TEXT, "with_answer": True, "agreed": True})
    assert said.status_code == 200, said.text
    [kept] = (home / "disputes").glob("*.json")
    assert Statement.load(kept).output == "".join(PIECES) and TEXT not in said.text
    [row] = admin.get("/owner/cases").json()["orders"]
    assert row["status"] == "appealed"
    status = admin.get("/status").json()
    assert {o["state"] for o in status["staged"]["orders"]} <= {"done", "closed"} and "metered" in status


def test_commands(court, tmp_path):
    court.deployment.save(tmp_path / "deployment.json")
    (tmp_path / "words.txt").write_text(TEXT, encoding="utf-8")
    base = ["--rpc", court.rpc, "--deployment", str(tmp_path / "deployment.json")]
    for name, home in (("appeal", "seller"), ("answer", "buyer"), ("withdraw-rejection", "buyer")):
        done = CliRunner().invoke(cli.app, ["dispute", name, court.order, "--text-file", str(tmp_path / "words.txt"),
                                            "--home", str(court.people[home][1]), *base])
        assert done.exit_code == 0, done.exception
    done = CliRunner().invoke(cli.app, ["dispute", "show", court.order, *base])
    assert json.loads(done.output)["status"] == "rejection withdrawn" and TEXT not in done.output


# -- earlier programs --------------------------------------------------------------------------------
def test_no_way_back_with_an_open_order_confirmed_in_steps(court, tmp_path):
    path = tmp_path / "deployment.json"
    court.deployment.save(path)
    stream = court.buyer_.run(court.buy(court.buyer_, prompt="open"))
    court.close()
    homes = (court.people["seller"][1], court.chain), (tmp_path / "buyer", court.people["buyer"][0])
    for home, chain in homes:
        with pytest.raises(UpgradeError, match="does not know"):
            upgrade.rollback(home, chain, path, 5, tmp_path / "old.json")
    court.buyer_.chain.close("confirm", stream.order_id)
    for home, chain in homes:
        done = upgrade.rollback(home, chain, path, 5, tmp_path / f"{home.name}.json")
        assert done["unfinished"] == 0 and done["paid"] == 3
    old = Deployment.load(tmp_path / "seller.json")
    assert old.staged_market is None and old.metered_market and old.staged_disputes is None
    court.open()


def test_backup_and_rehearsal_know_both_kinds(court, tmp_path):
    path = tmp_path / "deployment.json"
    court.deployment.save(path)
    old = court.buyer("buyer", staged=False)
    old.run(old.buy(court.url, old.quote(court.url, court.seller, 5, 100, 10_000_000), "hello"))
    court.close()
    for home, chain in ((court.people["seller"][1], court.chain), (tmp_path / "buyer", court.people["buyer"][0])):
        made = upgrade.backup(home, chain, path)
        said = upgrade.rehearse(made)
        assert len(upgrade.check_backup(made)["account"]["orders"]) == 3, said
    court.open()


def test_a_key_is_not_free_for_an_earlier_program(court):
    """It knows neither the folder nor the contract, and must not take the key for one without an order."""
    home = court.tmp / "buyer"
    chain = court.people["buyer"][0]
    desk = Requests(chain, home, client=httpx.Client(trust_env=False))
    wish = Wish("again", max_spend=1_000_000, max_chars=50)

    def ask(desk):
        job = desk.begin("k", wish)
        stop = time.monotonic() + 20
        while not job.over:
            assert time.monotonic() < stop
            time.sleep(0.05)
        return job
    try:
        first = ask(desk)
        assert first.kind == "staged" and first.trouble is None
        [body] = desk._sql("SELECT body FROM requests")[0]
        assert body == "steps:" + wish.digest() != wish.digest(), "an earlier program compares this and refuses the key"
        assert ask(desk).order == first.order and court.backend.calls == 3
    finally:
        desk.close()


def test_steps_only(court):
    chain = court.people["buyer"][0]
    info = court.service.info
    court.service.info = lambda: {k: v for k, v in info().items() if k != "staged"} | {
        "capabilities": {k: v for k, v in info()["capabilities"].items() if k != "staged"}}
    desk = Requests(chain, court.tmp / "buyer", client=httpx.Client(trust_env=False))
    try:
        job = desk.begin("k", Wish("only", max_spend=1_000_000, max_chars=50, billing="metered", step=-1))
        stop = time.monotonic() + 20
        while not job.over and time.monotonic() < stop:
            time.sleep(0.05)
        assert job.trouble.code == "other_rule" and court.backend.calls == 2
    finally:
        desk.close()


def test_register_of_other_contracts_is_refused(court):
    from dataclasses import replace

    wrong = Chain(court.rpc, replace(court.deployment, staged_disputes=court.deployment.disputes), court.chain.account).market()
    with pytest.raises(DisputeError, match="other contracts"):
        disputes.Register(wrong, staged=True)
    with pytest.raises(ChainError, match="not that of PeerComputeStaged"):
        Chain(court.rpc, replace(court.deployment, staged_market=court.deployment.metered_market), court.chain.account).market().staged()
    assert METERED["output_price"] == STEP["output_price"] and KEY
