"""Loss limits of the separate programs for Node: the same numbers as this program, and real orders between both.

What an order can cost was worked out by loss_samples.py from the contracts. The limits of this program itself are in
test_loss_limits.py and test_limit_nodes.py, how the separate programs trade without a limit in test_interop_by_use.py."""

import json
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import loss_samples
import node_world
import pytest
from conftest import PRICE, START
from eth_account import Account
from limit_nodes import charge, rejected, worst
from metered_world import STEP
from node_world import Line, begin, kill, node
from test_interop_by_use import paid, shop, stall  # noqa: F401
from test_staged import TEXT, until

from peercompute import devchain, losslimit
from peercompute.buyer import ProviderRefused
from peercompute.chain import Chain
from peercompute.config import LimitsConfig
from peercompute.exposure import (
    BuyerLimit,
    OverLimit,
    Unknown,
    of,
    require_buyer,
    require_seller,
)
from peercompute.local import read_private
from peercompute.protocol import (
    MeteredQuote,
    Quote,
    QuoteRequest,
    SignedQuoteRequest,
    StagedQuote,
    new_salt,
    sign,
)

SAMPLES = json.loads(loss_samples.FILE.read_text(encoding="utf-8"))
QUOTES = {"fixed": Quote, "metered": MeteredQuote, "staged": StagedQuote}
IN, OUT = 100_003, 400_033  # prices that leave an odd number, so that every halving has a unit over
ODD = {**STEP, "input_price": IN, "output_price": OUT}
WORTH = charge(5, len(TEXT), (IN, OUT))  # of "hello" and the whole answer
# Every way in which the two programs of a buyer can buy: (file, command, options), by the rule of settlement.
BUYERS = {
    "trade, fixed": ("fixed", "client.mjs", "trade", {"metered": False, "maxTokens": 8}),
    "trade, by use": ("metered", "client.mjs", "trade", {"metered": True}),
    "buy, in steps": ("staged", "buyer.mjs", "buy", {}),
    "buy, by use": ("metered", "buyer.mjs", "buy", {"rules": ["metered"]}),
    "buy, fixed": ("fixed", "buyer.mjs", "buy", {"rules": ["fixed"], "maxTokens": 8})}


def cost(rule: str, prices=(IN, OUT), price: int = PRICE) -> dict[str, int]:
    """The most that an order of these tests can cost: "hello", at most 100 characters, steps of 6."""
    return worst(rule, asked=5, most=100, step=6, prices=prices, price=price)


# -- the shared samples ----------------------------------------------------------------------------------
def whole(sample: dict, model: bool = False):
    """The quote of a sample with all of its fields."""
    quote = loss_samples.read(sample["quote"])
    if isinstance(quote, dict):
        quote = {**SAMPLES["others"], **(SAMPLES["others_in_steps"] if sample["kind"] == "staged" else {}), **quote}
    return QUOTES[sample["kind"]](**quote) if model else quote


def test_the_samples_can_be_made_again():
    """Also what stands in them for numbers that some parsers would round, and that both of the bounds that differ are known."""
    assert loss_samples.FILE.read_bytes() == loss_samples.text().encode()
    assert loss_samples.read(SAMPLES["cases"][5]["quote"]) == {"amount": 2**53 + 1} and SAMPLES["cases"][5]["quote"] == {"amount": {"int": str(2**53 + 1)}}
    for case in SAMPLES["cases"]:
        q = loss_samples.read(case["quote"])
        if case["kind"] == "fixed" or q["maxInput"] * q["maxOutput"] <= 2000 and q["maxInput"]:
            found = worst("fixed", price=q["amount"]) if case["kind"] == "fixed" else worst(
                case["kind"], q["maxInput"], q["maxOutput"], q.get("step"), (q["inputPrice"], q["outputPrice"]))
            true = [case["expected"]["first"], *([case.get("possible") or case["expected"]["confirmed"]] if case["expected"]["confirmed"] else [])]
            assert found == {short: max(int(p[name]) for p in true) for short, name in
                             (("silent", "buyer_silent"), ("objects", "buyer_objects"), ("seller", "seller"))}, case["name"]
    assert sum("possible" in case for case in SAMPLES["cases"]) >= 1


def test_this_program_gives_what_the_samples_say(tmp_path):
    for case in SAMPLES["cases"]:
        quote = whole(case, model=True)
        assert of(quote).view() == case["expected"], case["name"]
        for one in case["limits"]:
            if limit := one.get("lossLimit"):
                ask, fits = (lambda q, limit=limit: require_buyer(BuyerLimit(int(limit["most"]), limit.get("silent", True)), q)), one["buyer_fits"]
            else:
                ask, fits = (lambda q, one=one: require_seller(int(one["max_loss"]), q)), one["seller_fits"]
            if fits:
                ask(quote)
            else:
                with pytest.raises(OverLimit):
                    ask(quote)
    for case in SAMPLES["cannot_be_computed"]:
        fields = whole(case)
        quote = QUOTES[case["kind"]].model_construct(**fields) if case["kind"] in QUOTES and isinstance(fields, dict) else fields
        with pytest.raises(Unknown):
            of(quote)
    for one in SAMPLES["invalid_limits"]:
        if "max_loss" not in one and isinstance(one["lossLimit"], dict):  # as the file that this program keeps
            (tmp_path / losslimit.FILE).write_text(json.dumps({"version": 1, **one["lossLimit"]}), encoding="utf-8")
            if set(one["lossLimit"]) != {"most", "silent", "version"}:  # there it is no key too many
                with pytest.raises(losslimit.Damaged):
                    losslimit.load(tmp_path)


def test_node_gives_what_the_samples_say():
    asked, wanted = [], []
    for case in SAMPLES["cases"]:
        quote = {"kind": case["kind"], "quote": whole(case)}
        for one in ({}, *case["limits"]):
            asked.append(quote | {k: v for k, v in one.items() if k in ("lossLimit", "max_loss")})
            wanted.append((case["name"], one, {"exposure": case["expected"], "buyer_fits": one.get("buyer_fits"), "seller_fits": one.get("seller_fits")}))
        both = {"lossLimit": {"most": "0"}, "max_loss": str(loss_samples.LONGEST)}
        asked.append(quote | both)
        fits = int(case["expected"]["worst"]["seller"]) <= loss_samples.LONGEST
        wanted.append((case["name"], both, {"exposure": case["expected"], "buyer_fits": False, "seller_fits": fits}))
    known = len(asked)
    good = {"kind": "fixed", "quote": whole(SAMPLES["cases"][0])}
    asked += [{"kind": case["kind"], "quote": whole(case)} for case in SAMPLES["cannot_be_computed"]]
    asked += [good | {k: v for k, v in one.items() if k != "name"} for one in SAMPLES["invalid_limits"]]
    code, said, trouble = node("client.mjs", "exposure", asked)
    assert code == 0, trouble
    assert len(said) == len(asked)
    for (name, one, right), found in zip(wanted, said[:known], strict=True):
        assert found == right, (name, one)
    first = len(SAMPLES["cannot_be_computed"])
    for number, (one, found) in enumerate(zip(asked[known:], said[known:], strict=True)):
        assert list(found) == ["error"] and found["error"].startswith("loss cannot be computed" if number < first else "invalid loss limit"), (one, found)


# -- looking ------------------------------------------------------------------------------------------------
def quick(w):
    """A block for each transaction and none in between, which saves most of the waiting."""
    for method, value in (("evm_setIntervalMining", 0), ("evm_setAutomine", True)):
        w.chain.w3.provider.make_request(method, [value])
    return w


def contract(w, rule: str, market: bool):
    way = w.chain.market() if market else w.chain.direct()
    return {"fixed": lambda: way, "metered": way.metered, "staged": way.staged}[rule]()


def standing(w, who: str) -> dict:
    """What a refusal must leave as it was."""
    everywhere = [*w.chain.contracts(), *w.chain.by_use()]
    return {"balance": w.chain.balance(who), "sent": w.chain.w3.eth.get_transaction_count(who, "pending"), "payments": paid(w.chain),
            "allowed": [w.chain.token.functions.allowance(who, c.deployment.escrow).call() for c in everywhere]}


def finished(w, rule: str, market: bool, order: str, gross: int, state: str, locked: int | None = None) -> None:
    """The money of this one order, from its own events."""
    there = contract(w, rule, market)
    events = there.escrow.events
    assert there.order(order).state == state
    [funded], [closed] = (e.get_logs(argument_filters={"orderId": order}, from_block=0) for e in (events.Funded, events.Closed))
    fees = events.FeePaid.get_logs(argument_filters={"orderId": order}, from_block=0) if market else []
    amount, back, net, fee = funded.args.amount, closed.args.toBuyer, closed.args.toSeller, sum(f.args.fee for f in fees)
    assert (amount, amount - back, fee) == (back + net + fee, gross, gross // 100 if market else 0)
    assert locked in (None, amount)


class Buyer:
    """One of the ways to buy for Node, with an account of its own."""

    def __init__(self, w, name: str, how: str, market: bool = True, coins: int = START, **more):
        self.w, self.market, self.shop = w, market, hasattr(w, "service")
        self.rule, self.program, self.command, options = BUYERS[how]
        self.record, self.folder = w.tmp / f"{name}.json", w.tmp
        base = w.options if self.shop else {"rpc": w.config["rpc"], "deployment": w.config["deployment"]}
        self.options = {**base, "key": str(w.tmp / f"{name}-wallet"), "record": str(self.record), "way": "market" if market else "direct", "url": w.line.url if self.shop else w.url,
                        "seller": w.seller, "prompt": "hello", "maxOutput": 100, "maxSpend": str(coins), "end": "none", **options, **more}
        small = node(self.program, self.command, self.options | {"address": True})[1]["address"]
        devchain.faucet(w.chain.w3.provider.endpoint_uri, w.deployment, small, coins)
        self.address = w.chain.w3.to_checksum_address(small)

    def __call__(self, limit=None, code: int = 0, **changes):
        if limit is not None:
            changes["lossLimit"] = limit if isinstance(limit, dict) else {"most": str(limit)}
        got, said, trouble = node(self.program, self.command, self.options | changes)
        assert got == code, (trouble, said)
        return trouble if code else said

    def begin(self, **changes):
        return begin(self.program, self.command, self.options | changes)

    def kept(self) -> dict:
        return json.loads(read_private(self.record))

    def refused(self, limit, words: str, **changes) -> str:
        """One order that must leave nothing behind, neither here nor at the seller."""
        w = self.w
        before = standing(w, self.address), w.runs(), w.places()
        said = self(limit, 1, **changes)
        assert said.startswith("error: " + words), said
        until(lambda: w.places() == before[2])
        assert (standing(w, self.address), w.runs()) == before[:2]
        return said


@pytest.fixture
def sells(shop):  # noqa: F811
    """This program sells, and says how many orders it ran and how many places are taken."""
    def new(**more):
        w = quick(shop(**{"metered": ODD, **more}))
        fixed, generate = [], w.backend.generate
        w.backend.generate = lambda *a: (fixed.append(1), generate(*a))[1]
        w.runs = lambda: w.backend.calls + len(fixed)
        w.places = lambda: w.service._slots.reserved + w.service._slots.used
        return w
    return new


# -- a buyer for Node, and this program sells ----------------------------------------------------------------
@pytest.mark.parametrize("market", [True, False])
def test_node_buys_up_to_its_limit_and_not_one_unit_over(sells, market, tmp_path, monkeypatch):
    """With one place at the seller, so that every order also shows that the refusal before it kept none."""
    # A limit of this program lies where one could find it. The separate programs know only what they are told.
    for name in (".peercompute/buyer", "."):
        losslimit.save(tmp_path / name, BuyerLimit(0))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PEERCOMPUTE_HOME", str(tmp_path / ".peercompute"))
    w = sells(market=market)
    for number, how in enumerate(BUYERS):
        buyer, loss = Buyer(w, f"node{number}", how, market), cost(BUYERS[how][0])
        gross = {"fixed": (PRICE, PRICE // 2), "metered": (WORTH, WORTH // 2), "staged": (WORTH, WORTH)}[buyer.rule]
        for silent, name, end, paid_ in ((True, "silent", "confirm", gross[0]), (False, "objects", "reject", gross[1])):
            buyer.refused({"most": str(loss[name] - 1), "silent": silent}, "over your loss limit", end=end)
            assert not buyer.record.exists()
            assert not any(p.startswith("/v0/") and p.endswith(("/quotes", "/reservations")) for p in w.line.seen), "the announced terms are enough to refuse"
            said = buyer({"most": str(loss[name]), "silent": silent}, end=end)
            finished(w, buyer.rule, market, said["order"], paid_, "Settled" if silent else "Rejected")
            buyer.record.unlink(missing_ok=True)  # the next one is another order
            w.line.seen.clear()
        assert not any(standing(w, buyer.address)["allowed"]), "each order used up its own approval"


def test_signed_terms_count_and_not_the_announced_ones(sells):
    """The seller announces less than it signs. The limit is the loss by what was announced."""
    w = sells()
    info = w.service.info

    def cheaper():
        said = info()
        for rule in ("metered", "staged"):
            said[rule] = said[rule] | {"output_price": str(OUT - 1000)}  # a step costs 6 units less
        return said | {"price": str(PRICE - 1)}
    w.service.info = cheaper
    for number, how in enumerate(BUYERS):
        buyer, loss = Buyer(w, f"node{number}", how), cost(BUYERS[how][0])["silent"]
        w.line.seen.clear()
        buyer.refused(loss - 1, "over your loss limit")
        asked = [p.split("/")[-1] for p in w.line.seen if p != "/v0/info"]
        assert [a.lower() for a in asked] == ([buyer.address.lower()] if buyer.rule == "fixed" else ["quotes", "stop"]), (how, "a quote was made, and its place given back")
        finished(w, buyer.rule, True, buyer(loss, end="confirm")["order"], PRICE if buyer.rule == "fixed" else WORTH, "Settled")


def unsent(w, buyer, **changes) -> str:
    """The quote is on record, and not even the approval reached the chain."""
    w.chain_line.faults = [("eth_sendRawTransaction", "request")]
    buyer(code=1, **changes)
    record = buyer.kept()
    assert not record["paying"] and paid(w.chain) == 0 and w.places() == 1
    return record["id"]


def test_a_record_that_was_never_sent_is_a_new_order(sells):
    w = sells()
    buyer, loss = Buyer(w, "node", "buy, in steps"), cost("staged")["silent"]
    first = unsent(w, buyer, lossLimit={"most": str(loss)})
    assert w.places() == 1
    before = standing(w, buyer.address)
    assert buyer(loss - 1, 1).startswith("error: over your loss limit")
    until(lambda: w.places() == 0)
    assert w.line.seen[-1] == "/v0/staged/stop" and standing(w, buyer.address) == before and w.runs() == 0 and not buyer.record.exists()
    said = buyer(loss, end="confirm")
    assert said["order"] != first, "what was given back is not paid"
    finished(w, "staged", True, said["order"], WORTH, "Settled")
    assert paid(w.chain) == w.runs() == 1


def test_a_new_quote_after_the_old_one_ran_out_is_dearer(sells):
    w = sells()
    buyer, loss = Buyer(w, "node", "buy, in steps"), cost("staged")["silent"]
    first = unsent(w, buyer, lossLimit={"most": str(loss)})
    w.advance(65)
    w.streams.store._run("UPDATE staged SET pay_by=0")
    w.streams._free(first)  # the seller's own clock did not move on
    w.streams.rules = w.streams.rules.model_copy(update={"output_price": OUT + 1000})
    dearer = cost("staged", (IN, OUT + 1000))["silent"]
    assert dearer > loss
    buyer.refused(loss, "over your loss limit")
    said = buyer(dearer, end="confirm")
    assert said["order"] != first
    finished(w, "staged", True, said["order"], charge(5, 40, (IN, OUT + 1000)), "Settled")


def test_a_payment_directly_after_the_limit_was_lowered(sells):
    """Between the approval and the payment nothing can change the limit of a call. A second call with a lower one, while the
    first is cut off after its approval, pays nothing and gives the place back."""
    w = sells()
    buyer, loss = Buyer(w, "node", "buy, in steps"), cost("staged")["silent"]
    w.chain_line.faults = [("eth_sendRawTransaction", "answer")]  # the approval is there, but the program never hears of it
    buyer(loss, 1)
    assert not buyer.kept()["paying"] and paid(w.chain) == 0
    before = standing(w, buyer.address)
    assert [n for n in before["allowed"] if n] == [charge(5, 100, (IN, OUT))], "the approval stays; only this contract could use it, for an order of this buyer"
    assert buyer(loss - 1, 1).startswith("error: over your loss limit") and standing(w, buyer.address) == before
    until(lambda: w.places() == 0)
    assert not buyer.record.exists() and w.line.seen[-1] == "/v0/staged/stop"


def test_the_limit_is_told_to_nobody(sells, monkeypatch):
    w, bodies = sells(), []
    real = httpx.stream

    def heard(method, url, **more):
        bodies.append(url + str(more))
        return real(method, url, **more)
    monkeypatch.setattr(node_world, "httpx", SimpleNamespace(stream=heard))
    for number, how in enumerate(BUYERS):
        buyer, most = Buyer(w, f"node{number}", how), "98765432109876"
        bodies.clear()
        said = buyer({"most": most, "silent": False}, end="confirm")
        assert said["state"] == "Settled" and any("/v0/" in b for b in bodies) and any("eth_sendRawTransaction" in b for b in bodies)
        everything = "".join(bodies) + json.dumps(said) + (buyer.record.read_text(encoding="utf-8") if buyer.record.exists() else "")
        assert most not in everything and f"{int(most):x}" not in everything and "lossLimit" not in everything, how
        if buyer.record.exists():
            assert buyer({"most": "0"}, end="confirm")["again"], "another limit is no other request"


@pytest.mark.parametrize("how", ["trade, by use", "buy, in steps", "buy, by use"])
def test_nothing_is_signed_for_a_quote_that_does_not_fit(sells, how):
    """A dishonest seller answers with the quote of an order that runs at an honest one. The stop that gives a place back would
    end that order: whoever gets it can hand it on."""
    w = sells(max_concurrency=2, max_open_orders=2)
    buyer = Buyer(w, "node", how)
    loss = cost(buyer.rule)["silent"]
    w.backend.gate_at = 3
    first = w.tmp / "first.json"
    running = begin("buyer.mjs", "buy", buyer.options | {"record": str(first), "rules": [buyer.rule], "lossLimit": {"most": str(loss)}, "end": "confirm"})
    try:
        until(lambda: first.exists() and len(json.loads(read_private(first))["output"]) >= 6)
        offer, thief, asked = json.loads(read_private(first))["offer"], Account.create().address, []

        class Thief(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.say(w.service.info() | {"seller": thief})

            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                asked.append(self.path.split("/")[-1])
                self.say(offer if asked[-1] == "quotes" else {})

            def say(self, value):
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Thief)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for limit in (loss, loss - 1):  # with the lower one the announced terms already are too much
                said = buyer(limit, 1, url=f"http://127.0.0.1:{server.server_port}", seller=thief)
                assert said.startswith("error: the offer does not fit" if limit == loss else "error: over your loss limit"), said
        finally:
            server.shutdown()
            server.server_close()
        assert asked == ["quotes"], "asked for once, and nothing else signed"
        w.backend.go.set()
        out, trouble = running.communicate(timeout=60)
    finally:
        w.backend.go.set()
        if running.poll() is None:
            kill(running)
    said = json.loads(out or "{}")
    assert said.get("output") == TEXT, trouble
    finished(w, buyer.rule, True, said["order"], WORTH, "Settled")
    assert paid(w.chain) == w.runs() == 1


def test_an_invalid_limit_ends_a_new_order_before_anybody_hears_of_it(sells):
    w = sells()
    buyers = [Buyer(w, f"node{n}", how) for n, how in enumerate(("trade, fixed", "buy, in steps"))]
    before = [standing(w, b.address) for b in buyers]
    wrong = [s for s in SAMPLES["invalid_limits"] if "lossLimit" in s]

    def attempt(job):
        number, buyer, sample = job
        return sample["name"], buyer(code=1, lossLimit=sample["lossLimit"], record=str(w.tmp / f"wrong{number}.json"))
    with ThreadPoolExecutor(4) as pool:
        for name, said in pool.map(attempt, [(n, b, s) for n, (b, s) in enumerate((b, s) for b in buyers for s in wrong)]):
            assert said.startswith("error: invalid loss limit"), (name, said)
    assert w.line.seen == [] and [standing(w, b.address) for b in buyers] == before and not list(w.tmp.glob("wrong*"))


@pytest.mark.parametrize("how", ["buy, in steps", "buy, fixed"])
def test_a_paid_order_is_finished_whatever_the_limit_is_by_then(sells, how):
    """Three buyers at once, who paid within their limits and then come back with another one."""
    w = sells(max_concurrency=4, max_open_orders=4)
    later = [{"most": "0"}, None, {"most": 8000}]
    buyers = [Buyer(w, f"node{n}", how) for n in range(len(later))]
    w.line.faults = [("/start" if how == "buy, in steps" else "/v0/inference", "request")] * 999
    with ThreadPoolExecutor(3) as pool:
        said = list(pool.map(lambda buyer: buyer(cost(buyer.rule)["silent"], 1, seconds=1), buyers))
        assert paid(w.chain) == 3 and w.runs() == 0, said
        w.line.faults = []
        for again in range(2):
            said = list(pool.map(lambda buyer, limit: buyer(lossLimit=limit, end="confirm"), buyers, later))
            assert [(one["state"], one["again"]) for one in said] == [("Settled", True)] * 3, again
    for buyer, one in zip(buyers, said, strict=True):
        finished(w, buyer.rule, True, one["order"], PRICE if buyer.rule == "fixed" else WORTH, "Settled")
    assert paid(w.chain) == w.runs() == 3


# -- payments of unknown outcome -----------------------------------------------------------------------------
SILENT = [("eth_sendRawTransaction", "request"), *[("jsonrpc", "request")] * 999]  # it does not arrive, and the chain says nothing more


def test_a_payment_of_unknown_outcome_is_only_looked_at(sells):
    """It was sent, and the chain has nothing: it may still be under way."""
    w = sells()
    buyer, loss = Buyer(w, "node", "buy, in steps"), cost("staged")["silent"]
    w.chain_line.faults = [("eth_sendRawTransaction", 9), *SILENT]  # the approval
    said, record, before = buyer(loss, 1), buyer.kept(), standing(w, buyer.address)
    w.chain_line.faults = []
    assert record["paying"] and before["payments"] == 0 and said.startswith("error: payment unknown") and record["id"] in said, said

    def again(limit):  # with a copy of the record, only so that the three can look at the same time
        copy = w.tmp / f"copy{limit}.json"
        shutil.copy2(buyer.record, copy)
        return buyer(limit, 1, record=str(copy)), json.loads(read_private(copy))
    with ThreadPoolExecutor(3) as pool:
        for said, kept in pool.map(again, (loss, 0, loss_samples.LONGEST)):
            assert said.startswith("error: payment unknown") and record["id"] in said, said
            assert kept == record
    assert standing(w, buyer.address) == before and w.places() == 1 and not any(p.endswith("/stop") for p in w.line.seen)
    # The quote is over, and the chain knows of no payment: only now there may be another order.
    w.advance(65)
    w.streams.store._run("UPDATE staged SET pay_by=0")
    w.streams._free(record["id"])
    said = buyer(loss, end="confirm")
    assert said["order"] != record["id"] and paid(w.chain) == w.runs() == 1
    finished(w, "staged", True, said["order"], WORTH, "Settled")


def test_without_a_limit_such_a_payment_is_made_again_as_before(sells):
    w = sells()
    buyer = Buyer(w, "node", "buy, in steps")
    w.chain_line.faults = [("eth_sendRawTransaction", 9), ("eth_sendRawTransaction", "request")]
    buyer(code=1)
    said = buyer(end="confirm")
    assert said["again"] and said["order"] == buyer.kept()["id"] and paid(w.chain) == 1  # the contract takes no order twice


@pytest.mark.parametrize("killed", [False, True])
def test_a_payment_that_nobody_heard_of_is_found(sells, killed):
    """The program itself looks for it if only the answer was lost, and the next one if it was killed."""
    w = sells()
    buyer, loss = Buyer(w, "node", "buy, in steps"), cost("staged")["silent"]
    w.chain_line.faults = [("eth_sendRawTransaction", 9), ("eth_sendRawTransaction", "hold" if killed else "answer")]
    if killed:
        process = buyer.begin(lossLimit={"most": str(loss)})
        until(w.chain_line.held.is_set)
        kill(process)
        w.chain_line.release.set()
        assert buyer.kept()["paying"] and not buyer.kept()["started"]
    else:
        said = buyer(loss, end="none")
        assert (said["state"], w.chain_line.faults) == ("Delivered", [])
    assert paid(w.chain) == 1
    said = buyer(0, end="confirm")
    assert (said["again"], said["state"]) == (True, "Settled") and paid(w.chain) == w.runs() == 1
    finished(w, "staged", True, said["order"], WORTH, "Settled")


def test_a_payment_that_waits_for_its_block(sells):
    """The program was killed after it had sent the payment, which is mined only much later."""
    w = sells()
    buyer, loss = Buyer(w, "node", "buy, in steps"), cost("staged")["silent"]
    account = Account.from_key(Path(buyer.options["key"]).read_text(encoding="utf-8").strip())
    Chain(w.rpc, w.deployment, account).market().staged().approve(charge(5, 100, (IN, OUT)))
    w.chain.w3.provider.make_request("evm_setAutomine", [False])
    w.chain_line.faults = [("eth_sendRawTransaction", "hold")]
    process = buyer.begin(lossLimit={"most": str(loss)})
    until(w.chain_line.held.is_set)
    kill(process)
    w.chain_line.release.set()
    record, before = buyer.kept(), standing(w, buyer.address)
    assert record["paying"] and before["payments"] == 0
    said = buyer(0, 1)
    assert standing(w, buyer.address) == before and buyer.kept() == record and w.places() == 1, said
    assert not any(p.endswith("/stop") for p in w.line.seen)
    w.advance(1)
    quick(w)
    said = buyer(0, end="confirm")
    assert (said["order"], said["state"]) == (record["id"], "Settled") and paid(w.chain) == w.runs() == 1


def test_trade_says_that_it_does_not_know(sells):
    """It keeps no record, so that the name of the order is all that is left to look it up."""
    w = sells(max_concurrency=2, max_open_orders=4)
    ways = ["trade, fixed", "trade, by use"]
    names, lines = {}, [Line(w.rpc) for _ in ways]  # to the chain, one for each, so that both can wait at the same time
    buyers = {name: [Buyer(w, name + str(n), how) for n, how in enumerate(ways)] for name in ("node", "other")}  # one after the other: one faucet
    try:
        def order(name, number, lost, code, **changes):
            lines[number].faults = [("eth_sendRawTransaction", 9), *lost]  # the approval, the payment
            buyer = buyers[name][number]
            return buyer.rule, buyer(cost(buyer.rule)["silent"], code, rpc=lines[number].url, **changes)
        with ThreadPoolExecutor(2) as pool:
            for rule, said in pool.map(lambda n: order("node", n, SILENT, 1), range(2)):
                assert said.startswith("error: payment unknown"), said
                names[rule], = re.findall("0x[0-9a-f]{64}", said)
                assert contract(w, rule, True).order(names[rule]).state == "None"
            assert w.places() == 2, "nothing was given back"
            w.streams._free(names["metered"])
            w.service._slots.cancel(names["fixed"])
            assert not any(p.endswith("/stop") for p in w.line.seen) and paid(w.chain) == 0
            # The same with a payment that is there: looked up and not made again.
            for rule, said in pool.map(lambda n: order("other", n, [("eth_sendRawTransaction", "answer")], 0, end="confirm"), range(2)):
                finished(w, rule, True, said["order"], PRICE if rule == "fixed" else WORTH, "Settled")
        assert paid(w.chain) == w.runs() == 2
    finally:
        for line in lines:
            line.close()


# -- numbers that floating point does not have ----------------------------------------------------------------
HUGE = 2**53 + 1
HUGE_OUT = 10**18 + 1  # 100 characters cost more than 2^53, too


def test_large_amounts_stay_exact(sells, monkeypatch):
    monkeypatch.setattr(devchain, "MAX_ORDER", 2**80)
    w = sells(price=HUGE, metered=ODD | {"output_price": HUGE_OUT})
    prices = IN, HUGE_OUT
    worth = charge(5, 40, prices)
    assert worth % 2 == 1 or charge(5, 100, prices) > 2**53
    for number, how in enumerate(BUYERS):
        buyer = Buyer(w, f"node{number}", how, coins=2**70)
        loss = cost(buyer.rule, prices, HUGE)["silent"]
        buyer.refused(loss - 1, "over your loss limit", end="reject")
        said = buyer(loss, end="reject")
        locked = HUGE if buyer.rule == "fixed" else charge(5, 100, prices)
        assert (said["locked"], locked > 2**53) == (str(locked), True)
        gross = {"fixed": HUGE // 2, "metered": rejected(worth, 0), "staged": worth}[buyer.rule]
        finished(w, buyer.rule, True, said["order"], gross, "Rejected", locked)
        assert w.chain.balance(buyer.address) == 2**70 - gross


# -- limits of the seller ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("market", [True, False])
def test_node_hears_of_the_limit_of_this_seller(sells, market):
    w = sells(market=market)
    for number, how in enumerate(BUYERS):
        buyer = Buyer(w, f"node{number}", how, market)
        loss = cost(buyer.rule)["seller"]
        w.service.adopt(w.service.config.model_copy(update={"limits": LimitsConfig(max_loss=loss - 1)}))
        said = buyer.refused(loss_samples.LONGEST, "over the seller's loss limit")
        assert str(loss - 1) not in said and not buyer.record.exists()
        buyer.refused(None, "over the seller's loss limit")
        w.service.adopt(w.service.config.model_copy(update={"limits": LimitsConfig(max_loss=loss)}))
        finished(w, buyer.rule, market, buyer(end="confirm")["order"], PRICE if buyer.rule == "fixed" else WORTH, "Settled")


@pytest.fixture
def stand(stall):  # noqa: F811
    """The separate seller, with what it wrote down as the only sign of a place that is taken."""
    def new(market=True, **more):
        w = quick(stall(market, **{"rules": ["staged", "metered"], "input_price": IN, "output_price": OUT, "slots": 1, **more}))
        w.orders = lambda: [json.loads(read_private(f)) for f in sorted((w.tmp / "sold").glob("0x*.json"))]
        w.runs = lambda: sum(o["runs"] for o in w.orders())
        w.places = lambda: sum(o["state"] in ("quoted", "running") for o in w.orders())

        def again(**changes):
            w.crash()
            w.start(**changes)
        w.again = again
        return w
    return new


def raw(w, buyer, rule: str, most: int = 100) -> httpx.Response:
    """A signed request as anybody could send it."""
    asked = QuoteRequest(buyer=buyer.address, maxInput=5, maxOutput=most, issuedAt=int(time.time()), nonce=new_salt())
    return httpx.post(f"{w.url}/v0/{rule}/quotes", trust_env=False, timeout=30,
                      json=SignedQuoteRequest(request=asked, signature=sign(asked, buyer.escrow, buyer.chain.account)).model_dump())


@pytest.mark.parametrize("market", [True, False])
def test_node_sells_up_to_its_limit_and_not_one_unit_over(stand, market):
    w = stand(market)
    for rule in ("staged", "metered"):
        buyer, loss = w.buyer(rule, metered=rule == "metered"), cost(rule)["seller"]
        w.again(max_loss=str(loss - 1))
        before, known = standing(w, buyer.address), len(w.orders())
        with pytest.raises(ProviderRefused) as refused:
            buyer.quote(w.url, w.seller, 5, 100, START)
        said = raw(w, buyer, rule)
        assert refused.value.code == said.json()["error"] == "seller_loss_limit" and said.status_code == 409
        assert not any(str(loss + n) in said.text for n in (-1, 0))
        assert (standing(w, buyer.address), len(w.orders()), w.places()) == (before, known, 0), "nothing written down, and no place taken"
        assert "free_place\":true" in httpx.get(w.url + "/v0/info", trust_env=False).text.replace(" ", "")
        fits = raw(w, w.buyer(rule + " small", metered=rule == "metered"), rule, most=5)
        assert fits.status_code == 200, "one that fits is still sold"
        w.again(max_loss=str(loss), slots=2)  # the small one keeps its place
        stream = buyer.run(w.buy(buyer))
        assert (stream.text, stream.problems) == (TEXT, [])
        buyer.reject(stream)
        finished(w, rule, market, stream.order_id, WORTH if rule == "staged" else rejected(WORTH, 0), "Rejected")
        w.crash()
        for file in (w.tmp / "sold").glob("0x*.json"):
            file.unlink()
        w.start(slots=1)


def test_nothing_of_the_seller_tells_its_limit(stand):
    most = "98765432109876"
    w = stand(listing="node-made", max_loss=most)
    buyer = w.buyer()
    stream = buyer.run(w.buy(buyer))
    buyer.chain.close("confirm", stream.order_id)
    eth = w.chain.w3.eth
    published = b"".join(bytes(tx["input"]) for n in range(eth.block_number + 1) for tx in eth.get_block(n, True)["transactions"])
    said = httpx.get(w.url + "/v0/info", trust_env=False).text + json.dumps(stream.offer.model_dump()) + json.dumps(w.orders())
    assert b"node-made" in published and b"loss" not in published and most.encode() not in published
    assert most not in said and "loss" not in said


@pytest.mark.parametrize("wrong", [8000, None])
def test_node_with_an_invalid_limit_finishes_its_orders_and_sells_nothing_new(stand, wrong):
    w = stand(slots=3)
    paid_, quoted, late = (w.buyer(name) for name in ("paid", "quoted", "late"))
    stream, offer = w.buy(paid_), quoted.quote(w.url, w.seller, 5, 100, START)
    w.again(max_loss=wrong)
    assert httpx.get(w.url + "/v0/info", trust_env=False).json()["accepting"] is False
    before = standing(w, late.address), len(w.orders())
    said = raw(w, late, "staged")
    assert (said.status_code, said.json()["error"]) == (503, "paused") and (standing(w, late.address), len(w.orders())) == before
    streams = [stream, quoted.buy(w.url, offer, "hello")]
    for buyer, one in zip((paid_, quoted), streams, strict=True):
        assert (buyer.run(one).text, one.problems) == (TEXT, [])
        buyer.chain.close("confirm", one.order_id)
        finished(w, "staged", True, one.order_id, WORTH, "Settled")
    w.process.kill()
    w.process.wait(20)
    assert "max_loss" in w.process.stderr.read(), "the owner is told"
    w.process.stdout.close()
    w.process.stderr.close()
    w.process = None


def test_every_other_invalid_limit_of_a_seller(stand):
    w = stand()
    buyer = w.buyer()
    for sample in SAMPLES["invalid_limits"]:
        if "max_loss" in sample:
            w.again(max_loss=sample["max_loss"])
            assert httpx.get(w.url + "/v0/info", trust_env=False).json()["accepting"] is False, sample["name"]
            assert raw(w, buyer, "staged").json()["error"] == "paused" and w.orders() == [], sample["name"]
    w.config.pop("max_loss")
    w.again()
    assert httpx.get(w.url + "/v0/info", trust_env=False).json()["accepting"] is True and raw(w, buyer, "staged").status_code == 200


def test_node_keeps_its_signed_word_after_a_lower_limit(stand):
    w = stand(slots=3, max_loss=str(cost("staged")["seller"]))
    paid_, quoted, late = (w.buyer(name) for name in ("paid", "quoted", "late"))
    stream, offer = w.buy(paid_), quoted.quote(w.url, w.seller, 5, 100, START)
    w.again(max_loss="0")
    for buyer, one in ((paid_, stream), (quoted, quoted.buy(w.url, offer, "hello"))):
        assert (buyer.run(one).text, one.problems) == (TEXT, [])
        buyer.chain.close("confirm", one.order_id)
        finished(w, "staged", True, one.order_id, WORTH, "Settled")
    assert raw(w, late, "staged").json()["error"] == "seller_loss_limit" and [o["runs"] for o in w.orders()] == [1, 1]


def test_large_prices_of_node_stay_exact(stand, monkeypatch):
    monkeypatch.setattr(devchain, "MAX_ORDER", 2**80)
    prices = IN, HUGE_OUT
    loss, worth = cost("staged", prices)["seller"], charge(5, 40, prices)
    w = stand(output_price=HUGE_OUT, max_loss=str(loss))
    buyer = w.buyer()
    devchain.faucet(w.chain.w3.provider.endpoint_uri, w.deployment, buyer.address, 2**70)
    assert buyer.tariff(w.url).output_price == HUGE_OUT
    offer = buyer.quote(w.url, w.seller, 5, 100, 2**70)
    assert offer.quote.outputPrice == HUGE_OUT and offer.cap == charge(5, 100, prices) > 2**53
    stream = buyer.run(buyer.buy(w.url, offer, "hello"))
    assert (stream.text, stream.problems) == (TEXT, [])
    buyer.chain.close("confirm", stream.order_id)
    finished(w, "staged", True, stream.order_id, worth, "Settled", offer.cap)
    w.again(max_loss=str(loss - 1))
    assert raw(w, w.buyer("other"), "staged").json()["error"] == "seller_loss_limit"


def test_a_listing_that_became_dearer_after_the_quote(stand):
    """Found on the board of the market. The old quote is not paid any more, and the new one is over the limit."""
    w = stand(listing="node-made")
    buyer, loss = Buyer(w, "node", "buy, in steps", listing="node-made"), cost("staged")["silent"]
    w.line.faults = [("eth_sendRawTransaction", "request")]
    buyer(loss, 1)
    first = buyer.kept()["id"]
    w.again(output_price=OUT + 1000)
    assert buyer(loss, 1).startswith("error: the listing changed") and paid(w.chain) == 0
    before = standing(w, buyer.address)
    w.advance(65)
    file = w.tmp / "sold" / f"{first}.json"  # the seller's own clock did not move on
    w.crash()
    file.write_text(json.dumps(json.loads(file.read_text(encoding="utf-8")) | {"state": "expired"}), encoding="utf-8")
    w.start()
    assert buyer(loss, 1).startswith("error: over your loss limit")
    assert standing(w, buyer.address) == before and w.places() == 0
    said = buyer(cost("staged", (IN, OUT + 1000))["silent"], end="confirm")
    finished(w, "staged", True, said["order"], charge(5, 40, (IN, OUT + 1000)), "Settled")


# -- both sides for Node ---------------------------------------------------------------------------------------------
def test_both_sides_for_node_with_limits(stand):
    loss = cost("staged")
    w = stand(max_loss=str(loss["seller"]))
    buyer = Buyer(w, "node", "buy, in steps")
    known = len(w.orders())
    buyer.refused(loss["silent"] - 1, "over your loss limit")
    assert len(w.orders()) - known in (0, 1) and w.places() == 0
    said = buyer(loss["silent"], end="reject")
    finished(w, "staged", True, said["order"], WORTH, "Rejected")
    assert (said["output"], w.runs()) == (TEXT, 1)
    w.again(max_loss=str(loss["seller"] - 1))
    buyer.record.unlink()
    buyer.refused(loss["silent"], "over the seller's loss limit")
