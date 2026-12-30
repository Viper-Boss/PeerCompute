"""Orders paid by use between this program and the separate ones for Node, in both directions, with everything that gets lost."""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import START
from metered_world import METERED, STEP, Cutting, Writer, make_world
from node_world import HERE, Line, begin, kill, node
from test_staged import PIECES, TEXT, until

from peercompute import devchain
from peercompute import market as trading
from peercompute.api import Requests, Wish
from peercompute.chain import Chain, ChainError
from peercompute.local import load_or_create_key, read_private
from peercompute.metered import MeteredBuyer, StagedBuyer
from peercompute.protocol import Progress, SignedProgress, SignedQuoteRequest, SignedStream, StreamRead, fee_on, salted_digest, sign

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
COST = (100_000 * 5 + 400_000 * len(TEXT)) // 1000  # of "hello" and the whole answer


def ways(chain):
    return [c for c in (*chain.contracts(), *chain.by_use())]


def paid(chain) -> int:
    """How many payments there were at all, by any rule."""
    return sum(len(c.escrow.events.Funded.get_logs(from_block=0)) for c in ways(chain))


# -- a buyer for Node, and this program sells --------------------------------------------------------
@pytest.fixture
def shop(rpc, tmp_path):
    """The seller of this program, and one folder for the separate buyer."""
    made, lines = [], []

    def new(**more):
        more = {"backend": Writer(*PIECES), "metered": STEP, "staged": True, "market": True, **more}
        w = make_world(rpc, tmp_path, devchain.deploy(rpc), **more)
        made.append(w)
        w.deployment.save(tmp_path / "node-deployment.json")
        w.line, w.chain_line = Line(w.url), Line(rpc)
        lines.extend((w.line, w.chain_line))
        w.options = {"rpc": w.chain_line.url, "key": str(tmp_path / "node-key"), "deployment": str(tmp_path / "node-deployment.json"),
                     "record": str(tmp_path / "order.json")}
        w.node = node("buyer.mjs", "buy", w.options | {"address": True})[1]["address"]
        devchain.faucet(rpc, w.deployment, w.node, START)
        w.node = Chain(rpc, w.deployment).w3.to_checksum_address(w.node)
        w.wish = {"way": "market" if more["market"] else "direct", "url": w.line.url, "seller": w.seller, "prompt": "hello", "maxOutput": 100, "maxSpend": 50_000}

        def ask(command="buy", code=0, **changes):
            got, said, trouble = node("buyer.mjs", command, w.options | (w.wish if command == "buy" else {}) | changes)
            assert got == code, trouble
            return trouble if code else said

        w.ask = ask
        w.begin = lambda **changes: begin("buyer.mjs", "buy", w.options | w.wish | changes)
        w.record = lambda: json.loads(read_private(tmp_path / "order.json"))
        w.act = lambda action, code=0, **changes: ask("act", code, action=action, **changes)
        w.chain = Chain(rpc, w.deployment)
        return w

    yield new
    for w in made:
        w.close()
    for line in lines:
        line.close()


def books(w, held=0):
    """What the buyer paid is what the seller, the maintenance address and the contracts got. Nothing else exists."""
    parts = [w.chain.balance(a) for a in (w.node, w.seller, w.deployment.maintenance)] + [sum(w.chain.balance(c.deployment.escrow) for c in ways(w.chain))]
    assert parts[3] == held and sum(parts) == START, parts
    return parts


@pytest.mark.parametrize("market", [True, False])
def test_node_buys_and_confirms(shop, market):
    w = shop(market=market)
    said = w.ask(end="confirm")
    fee = fee_on(COST, 100) if market else 0
    assert (said["rule"], said["state"], said["output"], said["problems"]) == ("staged", "Settled", TEXT, [])
    assert said["counted"] == said["reported"] == said["confirmed"] == [5, 40] and said["step"] == 6
    assert (said["cost"], said["fee"], said["back"]) == (str(COST), str(fee), str(40_500 - COST))
    assert books(w) == [START - COST, COST - fee, fee, 0] and w.backend.calls == paid(w.chain) == 1


def test_node_reads_on_when_nearly_everything_gets_lost(shop):
    """The first start, the answers to confirmations and one connection after the other. Still one payment and one run."""
    w = shop()
    w.line.faults = [("/start", "answer"), ("/read", 1), ("/confirm", "request"), ("/read", 2), ("/confirm", "answer"), ("/read", 0), ("/read", 3)]
    said = w.ask(end="confirm")
    assert (said["state"], said["output"], said["confirmed"]) == ("Settled", TEXT, [5, 40]) and said["reconnects"] >= 4 and not w.line.faults
    assert w.backend.calls == paid(w.chain) == 1
    assert books(w)[0] == START - COST


def test_node_repeats_a_request(shop):
    w = shop()
    first = w.ask()
    assert first["state"] == "Delivered" and not first["again"]
    for _ in range(2):
        again = w.ask()
        assert again["again"] and (again["order"], again["output"]) == (first["order"], TEXT)
    assert w.act("confirm")["already"] is False and w.act("confirm")["already"] is True and w.ask(end="confirm")["state"] == "Settled"
    assert "another request" in w.ask(code=1, prompt="hallo") and "another request" in w.ask(code=1, rules=["staged", "metered"])
    assert w.backend.calls == paid(w.chain) == 1 and books(w)[0] == START - COST
    assert len([p for p in w.line.seen if p.endswith("/quotes")]) == 1


def test_node_whose_payment_gets_no_answer(shop):
    """The chain has the money, the program was told nothing. The next run finds it and pays nothing more."""
    w = shop()
    w.chain_line.faults = [("eth_sendRawTransaction", 9), ("eth_sendRawTransaction", "answer")]  # 9: more chunks than there are, so all is well
    w.ask(code=1)
    assert paid(w.chain) == 1 and w.record()["paying"] and not w.record()["started"]
    said = w.ask(end="confirm")
    assert (said["again"], said["state"], said["output"]) == (True, "Settled", TEXT) and w.backend.calls == paid(w.chain) == 1
    assert books(w)[0] == START - COST


@pytest.mark.parametrize("where", ["paying", "starting", "reading"])
def test_node_killed_and_started_again(shop, where):
    w = shop()
    if where == "reading":
        w.backend.gate_at = 4
        process = w.begin(end="confirm")
        until(lambda: Path(w.options["record"]).exists() and len(w.record()["output"]) >= 15)
    else:
        line = w.line if where == "starting" else w.chain_line
        # The first transaction is the approval.
        line.faults = [("/start", "hold")] if where == "starting" else [("eth_sendRawTransaction", 9), ("eth_sendRawTransaction", "hold")]
        process = w.begin(end="confirm")
        until(line.held.is_set)
        assert paid(w.chain) == 1
    kill(process)
    w.chain_line.release.set()
    w.line.release.set()
    w.backend.go.set()
    said = w.ask(end="confirm")
    assert (said["again"], said["state"], said["output"], said["confirmed"]) == (True, "Settled", TEXT, [5, 40])
    assert w.backend.calls == paid(w.chain) == 1 and books(w)[0] == START - COST


def test_node_with_a_quote_that_ran_out_asks_again(shop):
    w = shop()
    w.chain_line.faults = [("eth_sendRawTransaction", "request")]  # not even the approval
    w.ask(code=1)
    old = w.record()["id"]
    w.advance(65)
    w.streams.store._run("UPDATE staged SET pay_by=0")
    w.streams._free(old)  # the seller's own clock did not move on
    said = w.ask(end="confirm")
    assert said["order"] != old and not said["again"] and said["state"] == "Settled" and w.backend.calls == paid(w.chain) == 1
    assert books(w)[0] == START - COST


def test_only_one_program_works_on_a_record(shop):
    w = shop()
    w.backend.gate_at = 4
    process = w.begin()
    until(lambda: Path(w.options["record"]).exists() and w.record()["output"])
    assert "another program" in w.ask(code=1) and w.act("view")["state"] == "Funded"
    w.backend.go.set()
    process.communicate(timeout=60)
    assert process.returncode == 0 and w.backend.calls == paid(w.chain) == 1


@pytest.mark.parametrize("end", ["confirm", "reject"])
def test_node_stops_in_the_middle(shop, end):
    w = shop()
    said = w.ask(stopAfter=12, end=end)
    count = said["counted"][1]
    assert 12 <= count <= 18 and said["output"] == TEXT[:count] and said["finish"] == "stopped"
    whole, sure = ((500_000 + 400_000 * n) // 1000 for n in (count, said["confirmed"][1]))
    assert int(said["cost"]) == (whole if end == "confirm" else sure + (whole - sure) // 2)
    assert books(w)[0] == START - int(said["cost"]) and w.backend.calls == 1


@pytest.mark.parametrize("counted", [None, [5, 12]])
def test_node_objects_to_a_count(shop, monkeypatch, counted):
    """A seller who reports a step more than it wrote. A smaller count than was confirmed gains the buyer nothing."""
    w = shop()
    sent = w.streams.chain.deliver_use
    monkeypatch.setattr(w.streams.chain, "deliver_use", lambda order, output, a, b, said: sent(order, output, a, b + 6, said))
    said = w.ask(end="confirm")
    assert said["state"] == "Delivered" and said["count_differs"] and said["problems"] == ["the contract knows another count"], "never confirmed by itself"
    done = w.act("dispute", counted=counted)
    assert (done["state"], int(done["cost"])) == ("Rejected", COST + 400_000 * 6 // 1000 // 2)
    assert w.act("dispute")["already"] and books(w)[0] == START - int(done["cost"])


def test_node_accepts_no_larger_count_by_itself(shop, monkeypatch):
    """Receipt and contract agree with each other here. Only the buyer's own count says that there was less."""
    from peercompute import streaming

    w, made = shop(), streaming.UsageReceipt
    monkeypatch.setattr(streaming, "UsageReceipt", lambda **said: made(**said | {"outputUnits": said["outputUnits"] + 6}))
    said = w.ask(end="confirm")
    assert (said["state"], said["count_differs"], said["problems"]) == ("Delivered", True, [])
    assert (said["counted"], said["reported"]) == ([5, 40], [5, 46]) and books(w, held=40_500)[0] == START - 40_500
    done = w.act("dispute")
    assert (done["state"], int(done["cost"])) == ("Rejected", COST + 1200) and books(w)[0] == START - COST - 1200


def test_node_cannot_object_to_its_own_count(shop):
    w = shop()
    w.ask()
    assert "nothing to dispute" in w.act("dispute", 1) and "still has time" not in w.act("refund", 1)
    done = w.act("reject")
    assert (done["state"], done["cost"]) == ("Rejected", str(COST)), "all of it was confirmed"
    assert "cannot be done now" in w.act("confirm", 1) and books(w)[0] == START - COST


def test_node_gets_everything_back_if_the_seller_breaks_down(shop):
    w = shop()
    w.backend.fail_at = 3
    said = w.ask()
    assert (said["trouble"], said["state"], said["cost"], said["back"]) == ("inference_failed", "Refunded", "0", "40500")
    assert w.ask()["state"] == "Refunded" and books(w) == [START, 0, 0, 0] and w.backend.calls == paid(w.chain) == 1


def test_node_takes_its_money_back_after_the_deadline(shop):
    w = shop()
    w.line.faults = [("/start", "request")] * 99
    w.ask(code=1, seconds=1)
    assert paid(w.chain) == 1 and "still has time" in w.act("refund", 1)
    w.advance(65)
    assert w.act("refund")["back"] == "40500" and w.act("refund")["already"] and books(w) == [START, 0, 0, 0]


# -- which rule --------------------------------------------------------------------------------------
def test_node_never_takes_a_weaker_rule_without_a_word(shop):
    w = shop(metered=METERED, staged=False)
    info = w.service.info
    w.service.info = lambda: {k: v for k, v in info().items() if k not in ("staged", "capabilities")}  # as the version before said it
    said = w.ask(code=1)
    assert "agreed to (staged)" in said and "it sells: metered, fixed" in said and w.line.seen == ["/v0/info"], "nothing was even asked for"
    assert paid(w.chain) == 0 and not Path(w.options["record"]).exists()
    said = w.ask(rules=["staged", "metered"], end="reject")
    assert (said["rule"], said["state"], int(said["cost"])) == ("metered", "Rejected", COST // 2) and books(w)[0] == START - COST // 2


def test_node_and_a_seller_with_a_fixed_price_only(shop):
    w = shop(metered=None, staged=False)
    assert "it sells: fixed" in w.ask(code=1, rules=["staged", "metered"]) and paid(w.chain) == 0
    said = w.ask(rules=["staged", "metered", "fixed"], maxTokens=8, maxSpend=250_001, end="confirm")
    assert (said["rule"], said["state"], said["cost"]) == ("fixed", "Settled", "250001") and books(w)[0] == START - 250_001
    assert w.ask(rules=["staged", "metered", "fixed"], maxTokens=8, maxSpend=250_001)["again"] and paid(w.chain) == 1


@pytest.mark.parametrize("change, problem", [
    (lambda i: i | {"capabilities": i["capabilities"] | {"staged": [2]}}, "no common version of staged"),
    (lambda i: i | {"capabilities": {k: v for k, v in i["capabilities"].items() if k != "staged"}}, "contradict"),
    (lambda i: {k: v for k, v in i.items() if k != "staged"}, "contradict"),
    (lambda i: i | {"protocol": "peercompute/9"}, "another protocol"),
    (lambda i: i | {"staged": i["staged"] | {"step": 5}}, "larger step")])
def test_node_stops_at_what_it_does_not_understand(shop, change, problem):
    """Although it agreed to every rule: a version that nobody shares is no reason to take the next best."""
    w = shop()
    info = w.service.info
    w.service.info = lambda: change(info())
    assert problem in w.ask(code=1, rules=["staged", "metered", "fixed"], maxTokens=8) and paid(w.chain) == 0 and books(w)[0] == START


@pytest.mark.parametrize("metered", [True, False])
def test_node_finishes_orders_of_its_earlier_program(shop, tmp_path, metered):
    """Made by `trade` of client.mjs, which knows neither records nor steps, and decided by the new one."""
    w = shop()
    evidence = tmp_path / "evidence.json"
    old = {**w.options, **w.wish, "metered": metered, "maxTokens": 8, "maxSpend": 250_001, "end": "none", "save": str(evidence)}
    code, said, trouble = node("client.mjs", "trade", old)
    assert (code, said.get("state")) == (0, "Delivered"), trouble
    done = w.act("reject", record=str(evidence))
    price = COST if metered else 250_001
    assert (done["rule"], done["state"], int(done["cost"])) == ("metered" if metered else "fixed", "Rejected", price // 2)
    assert w.act("reject", record=str(evidence))["already"] and books(w)[0] == START - price // 2


def test_trade_asks_how_to_end_before_it_pays(shop):
    """Nothing said means: only show the answer, as `buy` does."""
    w = shop()
    options = {k: v for k, v in {**w.options, **w.wish, "metered": True}.items() if k != "record"}
    code, _, trouble = node("client.mjs", "trade", options | {"end": "refund"})
    assert code == 1 and "end: " in trouble and paid(w.chain) == 0
    code, said, trouble = node("client.mjs", "trade", options)
    assert (code, said.get("state")) == (0, "Delivered"), trouble
    assert paid(w.chain) == 1


# -- a seller for Node, and this program buys --------------------------------------------------------
@pytest.fixture
def stall(rpc, tmp_path):
    """The separate seller as a program of its own, and buyers of this one."""
    made = []

    def new(market=True, metered=False, **more):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        w = SimpleNamespace(deployment=devchain.deploy(rpc), process=None, tmp=tmp_path, url=f"http://127.0.0.1:{port}", line=Line(rpc))
        made.append(w)
        w.deployment.save(tmp_path / "node-deployment.json")
        w.config = {"rpc": w.line.url, "key": str(tmp_path / "node-key"), "deployment": str(tmp_path / "node-deployment.json"), "home": str(tmp_path / "sold"),
                    "way": "market" if market else "direct", "port": port, "rules": ["staged"], "input_price": 100_000, "output_price": 400_000, "step": 6,
                    "patience": 3, "max_input": 100, "max_output": 1000, "delivery_window": 60, "review_window": 60, "quote_ttl": 60, "slots": 2,
                    "pieces": PIECES, "piece_ms": 10, "requests_per_minute": 5000, **more}
        w.seller = node("seller.mjs", "address", w.config)[1]["address"]
        devchain.faucet(rpc, w.deployment, w.seller, 0)
        w.chain = Chain(rpc, w.deployment)

        def start(**changes):
            w.config |= changes
            file = tmp_path / "seller.json"
            file.write_text(json.dumps(w.config), encoding="utf-8")
            w.process = subprocess.Popen(["node", str(HERE / "seller.mjs"), "serve", str(file)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
            assert "selling" in w.process.stdout.readline() + w.process.stdout.readline()

        def crash():
            kill(w.process)
            w.process = None

        def buyer(name="buyer", cuts=(), lose=(), metered=metered):
            account = load_or_create_key(tmp_path / name)
            if not w.chain.balance(account.address):
                devchain.faucet(rpc, w.deployment, account.address, START)
            chain = Chain(rpc, w.deployment, account)
            way, client = chain.market() if market else chain, httpx.Client(transport=Cutting(cuts, lose))
            return MeteredBuyer(way.metered(), tmp_path / name, client) if metered else StagedBuyer(way.staged(), tmp_path / name, client)

        def buy(buyer, prompt="hello", most=100):
            return buyer.buy(w.url, buyer.quote(w.url, w.seller, len(prompt), most, 10_000_000), prompt)

        def books(buyer, held=0):
            parts = [w.chain.balance(a) for a in (buyer.address, w.seller, w.deployment.maintenance)] + [sum(w.chain.balance(c.deployment.escrow) for c in ways(w.chain))]
            assert parts[3] == held and sum(parts) == START, parts
            return parts

        def advance(seconds):
            w.chain.w3.provider.make_request("evm_increaseTime", [seconds])
            w.chain.w3.provider.make_request("evm_mine", [])

        w.start, w.crash, w.buyer, w.buy, w.books, w.advance = start, crash, buyer, buy, books, advance
        w.sold = lambda order: json.loads(read_private(tmp_path / "sold" / f"{order}.json"))
        start()
        return w

    yield new
    for w in made:
        if w.process:
            kill(w.process)
        w.line.close()


@pytest.mark.parametrize("market", [True, False])
def test_node_sells_and_is_confirmed(stall, market):
    w = stall(market)
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    said = buyer.view(stream)
    assert (stream.text, stream.problems, stream.confirmed) == (TEXT, [], 40) and said["confirmed"]["output"] == 40 and said["simulated"]
    buyer.chain.close("confirm", stream.order_id)
    fee = fee_on(COST, 100) if market else 0
    assert w.books(buyer) == [START - COST, COST - fee, fee, 0]
    until(lambda: w.sold(stream.order_id)["state"] == "closed")
    assert "hello" not in json.dumps(w.sold(stream.order_id)), "the question is not kept"


def test_node_sells_over_lost_connections(stall):
    w = stall()
    buyer = w.buyer(cuts=[1, 2, 0, 3], lose=["request", "answer", None, "answer"])
    stream = buyer.run(w.buy(buyer))
    assert (stream.text, stream.problems, stream.confirmed) == (TEXT, [], 40) and stream.reconnects >= 4
    assert w.sold(stream.order_id)["runs"] == 1 and buyer.run(stream).text == TEXT
    buyer.chain.close("confirm", stream.order_id)
    assert w.books(buyer)[0] == START - COST and paid(w.chain) == 1


def test_repeated_requests_reach_node_once(stall):
    """Quote, start, confirmation and stop, each several times, and none of somebody else."""
    w = stall(patience=15)  # longer than all of this takes on a slow computer; after that the order would be over
    buyer = w.buyer()
    stranger = w.buyer("stranger").chain.account  # created before the stream starts so faucet txs cannot eat patience
    buyer._received = lambda *a, **k: None  # by hand below
    asked = buyer.quote(w.url, w.seller, 5, 100, 50_000)
    stream = buyer.buy(w.url, asked, "hello")
    assert buyer.buy(w.url, asked, "hello").order_id == stream.order_id and paid(w.chain) == 1
    with httpx.Client(trust_env=False) as http:
        call = lambda path, body: http.post(w.url + "/v0/staged/" + path, json=body)  # noqa: E731
        start = stream.sent.model_dump()
        assert {call("start", start).json()["state"] for _ in range(3)} == {"running"}
        other = SignedStream(request=stream.sent.request.model_copy(update={"seed": 1}), prompt="hello", prompt_salt=stream.sent.prompt_salt, signature="0x" + "11" * 65)
        other = other.model_copy(update={"signature": sign(other.request, buyer.escrow, buyer.chain.account)})
        assert call("start", other.model_dump()).json()["error"] == "order_used"

        def said(length, text=None, who=buyer.chain.account, question=5):
            progress = Progress(orderId=stream.order_id, inputUnits=question, outputUnits=length,
                                textDigest=salted_digest(stream.sent.prompt_salt, TEXT[:length] if text is None else text))
            return call("confirm", SignedProgress(progress=progress, signature=sign(progress, buyer.escrow, who)).model_dump()).json()

        def wait_for_prompt(expected):
            read = StreamRead(orderId=stream.order_id, offset=0, issuedAt=int(time.time()))
            body = {"request": read.model_dump(), "signature": sign(read, buyer.escrow, buyer.chain.account)}
            with http.stream("POST", w.url + "/v0/staged/read", json=body, timeout=15) as response:
                assert response.status_code == 200
                for line in response.iter_lines():
                    if line and json.loads(line).get("confirm") == expected:
                        return
            raise AssertionError(f"did not receive confirm prompt for {expected}")

        until(lambda: said(4).get("confirmed") == 4)
        assert said(4) == {"confirmed": 4, "over": False} and until(lambda: said(9).get("confirmed") == 9)
        wait_for_prompt(15)
        assert said(4) == {"confirmed": 9, "over": False}, "an older one takes nothing back"
        assert said(10, who=stranger)["error"] == "bad_signature" and said(10, "0123456789")["error"] == said(10, question=6)["error"] == "other_text"
        assert said(500, "x" * 500)["error"] == "other_text"
        assert said(4) == {"confirmed": 9, "over": False}
        assert w.sold(stream.order_id)["state"] == "running"
        assert w.sold(stream.order_id)["progress"]["progress"]["outputUnits"] == 9
        stops = [buyer.stop(stream)["state"] for _ in range(2)]
        assert stops[0] == "running" and stops[1] in ("running", "done")
        del buyer._received
        done = buyer.run(stream)
        assert done.problems == [] and done.end.receipt.finish == 2 and len(done.text) <= 15 and w.sold(stream.order_id)["runs"] == 1
        final_confirmed = done.confirmed
        assert final_confirmed == len(done.text)
        assert w.sold(stream.order_id)["progress"]["progress"]["outputUnits"] == final_confirmed
        assert buyer.chain.order(stream.order_id).confirmed_output == final_confirmed
        assert said(12) == {"confirmed": final_confirmed, "over": True}
        assert said(500, "x" * 500) == {"confirmed": final_confirmed, "over": True}
        assert said(10, who=stranger)["error"] == "bad_signature"
        assert w.sold(stream.order_id)["runs"] == 1
        assert w.sold(stream.order_id)["progress"]["progress"]["outputUnits"] == final_confirmed
        assert buyer.chain.order(stream.order_id).confirmed_output == final_confirmed
    buyer.chain.close("confirm", stream.order_id)
    assert w.books(buyer)[0] == START - (500_000 + 400_000 * len(done.text)) // 1000


def test_node_gives_one_slot_to_one_buyer(stall):
    w = stall(slots=1)
    buyers = [w.buyer(f"buyer{n}") for n in range(4)]

    def ask(buyer):
        try:
            return buyer.quote(w.url, w.seller, 5, 100, 50_000)
        except Exception as error:
            return error.code
    with ThreadPoolExecutor(4) as pool:
        said = list(pool.map(ask, buyers))
    assert sorted(map(str, said)).count("busy") == 3
    [(winner, offer)] = [(b, s) for b, s in zip(buyers, said, strict=True) if s != "busy"]
    asked = SimpleNamespace(maxInput=5, maxOutput=100)
    with pytest.raises(Exception, match="too_many_reservations"):
        winner.quote(w.url, w.seller, asked.maxInput, asked.maxOutput, 50_000)
    assert winner.run(winner.buy(w.url, offer, "hello")).text == TEXT


def test_the_same_signed_request_gets_the_same_quote(stall, monkeypatch):
    w = stall()
    buyer, bodies = w.buyer(), []
    call = buyer._base._call
    monkeypatch.setattr(buyer._base, "_call", lambda *a, **k: (bodies.append(a[2]), call(*a, **k))[1])
    offer = buyer.quote(w.url, w.seller, 5, 100, 50_000).model_dump(exclude_none=True)
    SignedQuoteRequest.model_validate(bodies[0])
    send = lambda body: httpx.post(w.url + "/v0/staged/quotes", json=body, trust_env=False).json()  # noqa: E731
    assert send(bodies[0]) == offer
    # Also if all of them arrive before the first is answered.
    other, bodies[:] = w.buyer("other"), []
    monkeypatch.setattr(other._base, "_call", lambda *a, **k: (bodies.append(a[2]), 1 / 0))
    with pytest.raises(ZeroDivisionError):
        other.quote(w.url, w.seller, 5, 100, 50_000)
    with ThreadPoolExecutor(6) as pool:
        said = list(pool.map(send, bodies * 6))
    assert "quote" in said[0] and all(s == said[0] for s in said) and len(list((w.tmp / "sold").glob("*.json"))) == 2


def test_node_seller_refuses_what_does_not_fit(stall):
    """Nothing here is worth a place, and none of it stops the seller."""
    w = stall(requests_per_minute=30)
    buyer = w.buyer()
    stream = w.buy(buyer)
    call = lambda path, **how: (lambda a: (a.status_code, a.json().get("error")))(httpx.post(w.url + path, trust_env=False, **how))  # noqa: E731
    assert call("/v0/staged/quotes", content=b"{") == call("/v0/staged/start", json=[]) == (422, "malformed")
    assert call("/v0/fixed/quotes", json={}) == call("/v0/metered/confirm", json={}) == call("/v0/staged/order", json={}) == (404, "not_found")
    assert call("/v0/staged/start", content=b" " * 200_001) == (413, "too_large")
    body = stream.sent.model_dump()
    assert call("/v0/staged/start", json=body | {"prompt": "hallo"}) == (400, "bad_prompt")
    assert call("/v0/staged/start", json=body | {"signature": "0x" + "00" * 65}) == (401, "bad_signature")
    old = StreamRead(orderId=stream.order_id, offset=0, issuedAt=int(time.time()) - 200)
    assert call("/v0/staged/read", json={"request": old.model_dump(), "signature": sign(old, buyer.escrow, buyer.chain.account)}) == (401, "stale")
    unknown = old.model_copy(update={"orderId": "0x" + "77" * 32})
    assert call("/v0/staged/read", json={"request": unknown.model_dump(), "signature": body["signature"]}) == (404, "unknown_order")
    assert buyer.run(stream).problems == []
    until(lambda: call("/v0/staged/start", json=body) == (429, "rate_limited"))


def test_node_seller_killed_while_it_writes(stall):
    """Refunded once at the next start, and never run again."""
    w = stall(patience=20)
    buyer = w.buyer()
    buyer._received = lambda *a, **k: None  # so that it has to wait in the middle
    stream = w.buy(buyer)
    buyer._start(stream)
    until(lambda: w.sold(stream.order_id)["state"] == "running")
    w.crash()
    w.start()
    until(lambda: buyer.chain.order(stream.order_id).state == "Refunded")
    with pytest.raises(Exception, match="inference_failed"):
        buyer.run(stream)
    assert w.sold(stream.order_id)["runs"] == 1 and w.books(buyer) == [START, 0, 0, 0]


def test_node_seller_killed_before_it_heard_of_its_delivery(stall):
    """The transaction is on the chain, its answer is not. After the restart nothing is delivered or run again."""
    w = stall()
    buyer = w.buyer()
    w.line.faults = [("eth_sendRawTransaction", "hold")]
    stream = w.buy(buyer)
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(buyer.run, stream)
        until(w.line.held.is_set)
        w.crash()
        w.start()
        done = reading.result(60)
    assert (done.text, done.problems, done.confirmed) == (TEXT, [], 40)
    order = buyer.chain.order(stream.order_id)
    assert (order.state, order.confirmed_output) == ("Delivered", 40) and w.sold(stream.order_id)["runs"] == 1
    assert len(buyer.chain.escrow.events.Delivered.get_logs(from_block=0)) == 1
    buyer.chain.close("confirm", stream.order_id)
    assert w.books(buyer)[0] == START - COST


@pytest.mark.parametrize("after", [0, 2])
def test_node_loses_no_more_than_a_step_to_a_silent_buyer(stall, after):
    w = stall(patience=1)
    buyer, left = w.buyer(), [after]
    confirm = buyer._received

    def some(stream, asked=False):
        if asked and left[0] > 0:
            left[0] -= 1
            confirm(stream, True)
    buyer._received = some
    stream = buyer.run(w.buy(buyer))
    order = buyer.chain.order(stream.order_id)
    assert stream.problems == [] and stream.end.receipt.finish == 3 and order.output_units - order.confirmed_output == 6
    buyer.reject(stream)
    whole, sure = (500_000 + 400_000 * order.output_units) // 1000, (500_000 + 400_000 * order.confirmed_output) // 1000 if after else 0
    assert w.books(buyer)[0] == START - (sure + (whole - sure) // 2)


def refunded_once(w, buyer, order, sent=1):
    """In the end all of it is back with the buyer, by one transaction, and further rounds of the seller add none.
    sent: how many refunds this seller sent for all orders."""
    until(lambda: buyer.chain.order(order).state == "Refunded" and w.sold(order)["state"] == "refunded")
    paid, first = buyer.chain.order(order).amount, buyer.chain.w3.eth.get_transaction_count(w.seller)
    time.sleep(1.2)  # more than two rounds
    with pytest.raises(ChainError):  # the contract itself gives nothing back a second time, whoever asks
        buyer.chain.close("refund", order)
    closed = [e for e in buyer.chain.escrow.events.Closed.get_logs(from_block=0) if "0x" + bytes(e.args.orderId).hex() == order]
    assert [(e.args.toBuyer, e.args.toSeller) for e in closed] == [(paid, 0)]
    assert buyer.chain.w3.eth.get_transaction_count(w.seller) == first == sent, "one transaction for each refund"
    back = [t for t in buyer.chain.token.events.Transfer.get_logs(from_block=0) if t.args["from"] == buyer.chain.deployment.escrow]
    assert len(back) == sent and w.books(buyer) == [START, 0, 0, 0]


def test_node_stopped_before_the_start_and_failing(stall):
    w = stall(fail_at=3)
    buyer = w.buyer()
    stream = w.buy(buyer)
    # "cancelled" if its own round has this order in hand at this very moment. The money comes back either way.
    assert buyer.stop(stream)["state"] in ("refunded", "cancelled")
    refunded_once(w, buyer, stream.order_id)
    assert buyer.stop(stream)["state"] == "refunded"  # asked again, it says so and sends nothing
    second = w.buy(buyer, "again")
    with pytest.raises(Exception, match="inference_failed"):
        buyer.run(second)
    refunded_once(w, buyer, second.order_id, sent=2)
    refunded_once(w, buyer, stream.order_id, sent=2)
    assert w.sold(second.order_id)["runs"] == 1


def test_silence_pays_node_once(stall):
    w = stall()
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    w.advance(65)
    until(lambda: buyer.chain.order(stream.order_id).state == "Settled")
    until(lambda: w.sold(stream.order_id)["state"] == "closed")
    assert w.books(buyer)[0] == START - COST and len(buyer.chain.escrow.events.Closed.get_logs(from_block=0)) == 1


def test_node_finishes_what_it_no_longer_sells(stall):
    """An order by the earlier rule and one in steps, paid before the owner sold nothing any more."""
    w = stall(rules=["staged", "metered"])
    old, new = w.buyer("old", metered=True), w.buyer("new")
    streams = [w.buy(old), w.buy(new)]
    w.crash()
    w.start(rules=[])
    for buyer, stream in zip((old, new), streams, strict=True):
        assert buyer.run(stream).problems == [] and stream.text == TEXT
        with pytest.raises(Exception, match="not_metered"):
            buyer.quote(w.url, w.seller, 5, 100, 50_000)
        assert buyer.tariff(w.url) is None
    old.dispute(streams[0], (5, 20))
    new.reject(streams[1])
    half = (500_000 + 400_000 * 20) // 1000
    assert START - w.chain.balance(old.address) == half + (COST - half) // 2 and START - w.chain.balance(new.address) == COST


def test_the_local_address_buys_from_node(stall, rpc):
    """Found on the board of the market, chosen by the ordinary rules, and paid by use in steps."""
    w = stall(listing="node-made")
    account = load_or_create_key(w.tmp / "buyer")
    devchain.faucet(rpc, w.deployment, account.address, START)
    chain = Chain(rpc, w.deployment, account).market()
    [entry] = trading.read_board(chain)[0]
    assert (entry.state, entry.listing.name, entry.seller) == ("active", "node-made", w.seller)
    desk = Requests(chain, w.tmp / "buyer", client=httpx.Client(trust_env=False))
    try:
        for key, billing in (("a", "fixed"), ("b", "metered")):
            job = desk.begin(key, Wish("hello", max_spend=10**6 if billing == "fixed" else 50_000, billing=billing, step=-1))
            job.done.wait(60)
            if billing == "fixed":
                assert job.trouble and paid(w.chain) == 0
        assert (job.text, job.trouble, job.kind) == (TEXT, None, "staged")
        assert desk.act(job.order, "confirm")["state"] == "Settled"
    finally:
        desk.close()
    assert w.books(SimpleNamespace(address=account.address)) == [START - COST, COST - COST // 100, COST // 100, 0]


def test_both_sides_for_node(stall, tmp_path, rpc):
    w = stall()
    options = {"rpc": rpc, "key": str(tmp_path / "other-key"), "deployment": w.config["deployment"], "record": str(tmp_path / "order.json")}
    address = node("buyer.mjs", "buy", options | {"address": True})[1]["address"]
    devchain.faucet(rpc, w.deployment, address, START)
    code, said, trouble = node("buyer.mjs", "buy", options | {"way": "market", "url": w.url, "seller": w.seller, "prompt": "hello", "maxOutput": 100,
                                                              "maxSpend": 50_000, "end": "confirm"})
    assert (code, said.get("state"), said.get("output"), said.get("confirmed")) == (0, "Settled", TEXT, [5, 40]), trouble
    assert w.books(SimpleNamespace(address=w.chain.w3.to_checksum_address(address)))[0] == START - COST


# -- the real programs of earlier versions -----------------------------------------------------------
BEFORE = "ca8bd23"  # paid by use, but no steps
OLD_BUYER = """
import sys
from pathlib import Path
import httpx
from peercompute.chain import Chain, Deployment
from peercompute.local import load_or_create_key
from peercompute.metered import MeteredBuyer
rpc, home, deployment, url, seller = sys.argv[1:]
chain = Chain(rpc, Deployment.load(Path(deployment)), load_or_create_key(Path(home))).market()
buyer = MeteredBuyer(chain.metered(), Path(home), httpx.Client(trust_env=False))
if buyer.tariff(url) is None:
    print("sells nothing by use")
    raise SystemExit
stream = buyer.run(buyer.buy(url, buyer.quote(url, seller, 5, 100, 50_000), "hello"))
buyer.chain.close("confirm", stream.order_id)
print(len(stream.text), stream.problems)
"""
OLD_SELLER = """
import sys, time
from pathlib import Path
sys.path[:0] = sys.argv[1:2]
import metered_world
from peercompute.chain import Deployment
rpc, home, deployment = sys.argv[2:]
w = metered_world.make_world(rpc, Path(home), Deployment.load(Path(deployment)), backend=metered_world.Writer("0123456789", "abcdefghij"))
print(w.url, w.seller, flush=True)
sys.stdin.read()
w.close()
"""


@pytest.fixture
def before(tmp_path):
    """The source of the version before, and the separate client as it was then."""
    folder = tmp_path / "before"
    folder.mkdir()
    made = subprocess.run(["git", "archive", "--format=zip", "-o", str(folder / "all.zip"), BEFORE, "src", "tests", "interop"], cwd=SCRIPTS.parent, capture_output=True)
    if made.returncode:
        pytest.fail("the earlier version is not in this copy of the repository")
    shutil.unpack_archive(folder / "all.zip", folder)
    return folder


def earlier(before, script, *parts, **more):
    env = {**os.environ, "PYTHONPATH": str(before / "src"), "PYTHONUTF8": "1"}
    return subprocess.Popen([sys.executable, "-c", script, *map(str, parts)], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            encoding="utf-8", **more)


def test_earlier_buyers_and_the_separate_seller(stall, before, tmp_path, rpc):
    """Both earlier buyers know only the earlier rule. They get it if the seller offers it, and otherwise nothing at all."""
    w = stall(rules=["staged"])
    deployment = tmp_path / "earlier.json"
    w.deployment.save(deployment, 5)
    account = load_or_create_key(tmp_path / "early")
    devchain.faucet(rpc, w.deployment, account.address, START)
    options = {"rpc": rpc, "key": str(tmp_path / "early-key"), "deployment": str(deployment), "way": "market", "metered": True, "url": w.url, "seller": w.seller,
               "prompt": "hello", "maxOutput": 100, "maxSpend": 50_000, "end": "confirm"}
    client = before / "interop"
    address = w.chain.w3.to_checksum_address(node("client.mjs", "trade", options | {"address": True}, client)[1]["address"])
    devchain.faucet(rpc, w.deployment, address, START)

    def python():
        out, err = earlier(before, OLD_BUYER, rpc, tmp_path / "early", deployment, w.url, w.seller).communicate(timeout=60)
        assert out, err
        return out.strip()

    assert python() == "sells nothing by use" and "does not sell in this way" in node("client.mjs", "trade", options, client)[2]
    assert paid(w.chain) == 0
    w.crash()
    w.start(rules=["staged", "metered"])
    assert python() == "40 []"
    code, said, trouble = node("client.mjs", "trade", options, client)
    assert (code, said.get("state"), said.get("output"), said.get("cost")) == (0, "Settled", TEXT, str(COST)), trouble
    assert [START - w.chain.balance(a) for a in (account.address, address)] == [COST, COST] and paid(w.chain) == 2


def test_the_separate_buyer_and_an_earlier_seller(before, tmp_path, rpc):
    deployment, file = devchain.deploy(rpc), tmp_path / "earlier.json"
    deployment.save(file, 5)
    deployment.save(tmp_path / "now.json")
    program = earlier(before, OLD_SELLER, before / "tests", rpc, tmp_path / "old-home", file)
    try:
        url, seller = program.stdout.readline().split()
        options = {"rpc": rpc, "key": str(tmp_path / "node-key"), "deployment": str(tmp_path / "now.json"), "record": str(tmp_path / "order.json"), "way": "market",
                   "url": url, "seller": seller, "prompt": "hello", "maxOutput": 100, "maxSpend": 50_000, "end": "confirm"}
        address = node("buyer.mjs", "buy", options | {"address": True})[1]["address"]
        devchain.faucet(rpc, deployment, address, START)
        chain = Chain(rpc, deployment)
        code, _, trouble = node("buyer.mjs", "buy", options)
        assert code == 1 and re.search(r"it sells: metered, fixed\. Nothing", trouble) and paid(chain) == 0
        code, said, trouble = node("buyer.mjs", "buy", options | {"rules": ["staged", "metered"]})
        assert (code, said.get("rule"), said.get("state"), said.get("cost")) == (0, "metered", "Settled", "8500"), trouble
        assert chain.balance(chain.w3.to_checksum_address(address)) == START - 8500 and chain.balance(seller) == 8500 - 85
    finally:
        program.stdin.close()
        program.wait(20)
        program.stdout.close()
        program.stderr.close()


def test_the_separate_programs_share_no_code():
    for name, own in (("buyer.mjs", {"./client.mjs"}), ("seller.mjs", {"./client.mjs", "./buyer.mjs"})):
        text = (HERE / name).read_text(encoding="utf-8")
        assert {m for m in re.findall(r'from "([^"]+)"', text) if not m.startswith("node:")} == own
        assert "child_process" not in text and "import(" not in text and "require(" not in text and "eval(" not in text
