"""The second judge of orders paid by use: it finds what is false in a folder, and its bounds hold for real orders and all small ones."""

import json
import re
import socket
from copy import deepcopy
from itertools import product
from pathlib import Path

import pytest
import usage_ledger
from eth_utils import keccak
from metered_world import METERED, STEP, Writer, make_world
from usage_ledger import EVENTS, Judge, Node, at_stake, earned, judge, price, worst

from peercompute import casefile, devchain, disputes
from peercompute.chain import Chain
from peercompute.protocol import StagedQuote, exposure

ROOT = Path(__file__).parents[1]
PIECES = [f"{n}🙂你好。" for n in range(8)]
TEXT, ASKED = "".join(PIECES), "一个虚构的问题：什么是哈希？"
WORDS = {"appeal": "a private reason of the seller", "rejection-withdrawal": "a private reason of the buyer"}


class Drill:
    """Real orders on a test chain, each written down as a folder, the way separate programs would do it."""

    def __init__(self, rpc: str, home: Path):
        self.rpc, self.home, self.out, self.worlds, self.signed = rpc, home, home / "out", [], {}
        self.node, self.deployment = Node(rpc), devchain.deploy(rpc)

    def world(self, name: str, **more):
        (self.home / name).mkdir()
        w = make_world(self.rpc, self.home / name, self.deployment, backend=Writer(*PIECES), **more)
        self.worlds.append(w)
        return w

    def buyer(self, w, confirms: bool = True):
        buyer = w.buyer()
        call = buyer._base._call

        def heard(method, url, body=None, **more):
            if url.endswith("/staged/confirm"):
                self.signed.setdefault(body["progress"]["orderId"], []).append(body)
            return call(method, url, body, **more)
        buyer._base._call = heard
        if not confirms:
            buyer._received = lambda *_, **__: None
        return buyer

    def write(self, name: str, w, buyer, stream, lie=None, case=None, counted=None) -> str:
        order, by_use = stream.order_id, w.streams
        raw, row = self.node.about(order), buyer.chain.order(order)
        end = stream.end and stream.end.model_dump(exclude={"output_salt"})
        private = {"prompt": ASKED, "arrived": stream.text, "written": stream.text, "pieces": [], "prompt_salt": stream.sent.prompt_salt,
                   "output_salt": stream.end and stream.end.output_salt, "request": stream.sent.request.model_dump()}
        folder = {
            "scenario": name, "rule": "staged" if by_use is w.service.staged else "metered", "market": by_use.escrow in (
                w.deployment.staged_market, w.deployment.metered_market),
            "order": order, "chain_id": 31337, "rpc": self.rpc, "escrow": by_use.escrow, "offer": stream.offer.model_dump(),
            "progress": self.signed.get(order, []), "receipt": end, "lie": lie, "payment": raw["txs"][0]["tx"],
            "counted": counted or {"seller": end and {"input": row.input_units, "output": row.output_units},
                                   "buyer": end and {"input": len(ASKED), "output": len(stream.text)}},
            "closing": next(e["tx"]["tx"] for e in usage_ledger.events(raw) if e["name"] == "Closed"), "end": row.state, "case": case}
        there = self.out / f"{len(list(self.out.glob('*'))) + 1:02d}-{name}"
        there.mkdir(parents=True)
        (there / "order.json").write_text(json.dumps(folder), encoding="utf-8")
        (there / "private.json").write_text(json.dumps(private), encoding="utf-8")
        return there.name

    def case(self, w, buyer, stream) -> dict:
        """Appeal and correction through the programs of both sides, and what each of them exports of it afterwards."""
        order, sides = stream.order_id, {}
        for side, home, key, kind in (("seller", w.tmp / "seller", w.service.chain.account, "appeal"),
                                      ("buyer", w.tmp / "buyer", buyer.chain.account, "rejection-withdrawal")):
            chain = Chain(self.rpc, w.deployment, key).market()
            disputes.submit(chain, home, kind, order, WORDS[kind])
            sides[side] = chain, home
        held = {"buyer": casefile.of_stream(stream), "seller": casefile.of_seller(w.service, order)}
        return {side: {"evidence": casefile.evidence(chain, order, held[side], home), "public": disputes.public_view(chain, order),
                       "view": casefile.view(chain, order, side, chain.account.address, held[side], home)} for side, (chain, home) in sides.items()}


def counts_more(w, more: int):
    """The seller reports more than it wrote, and what the contract refuses once more with the most that it takes."""
    chain = w.streams.chain
    honest = type(chain).deliver_use
    chain.deliver_use = lambda order, digest, asked, wrote, *proof: honest(chain, order, digest, asked, wrote + more, *proof)
    return lambda: chain.__dict__.pop("deliver_use")


@pytest.fixture(scope="module")
def drill(tmp_path_factory):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = devchain.start_anvil(port)
    d = None
    try:
        d = Drill(f"http://127.0.0.1:{port}", tmp_path_factory.mktemp("drill"))
        play(d)
        yield d
    finally:
        for w in d.worlds if d else ():
            w.close()
        devchain.stop_anvil(process)


def play(d: Drill) -> None:
    quick = {**STEP, "confirm_wait": 1}
    market, direct = d.world("market", metered=quick, staged=True), d.world("direct", metered=quick, staged=True, market=False)
    old = d.world("old", metered=METERED)
    over = lambda n: {"by": "seller", "what": "reports more than it wrote", "characters": n}  # noqa: E731

    def bought(w, buyer, more=0):
        put_right = counts_more(w, more) if more else lambda: None
        stream = buyer.run(w.buy(buyer, prompt=ASKED, most=200))
        put_right()
        return stream

    for w, name in ((market, "honest"), (direct, "honest-direct"), (old, "honest-earlier-rule")):
        buyer = d.buyer(w)
        stream = bought(w, buyer)
        buyer.chain.close("confirm", stream.order_id)
        d.write(name, w, buyer, stream)
    for w, name in ((market, "counts-more"), (direct, "counts-more-direct")):
        buyer = d.buyer(w)
        stream = bought(w, buyer, STEP["step_chars"])
        buyer.dispute(stream)
        d.write(name, w, buyer, stream, over(6), d.case(w, buyer, stream) if w is market else None)
    buyer = d.buyer(old)
    stream = bought(old, buyer, 160)
    buyer.dispute(stream)
    d.write("counts-more-earlier-rule", old, buyer, stream, over(160))
    # The buyer reads and confirms nothing, and rejects; and one that denies half of an answer by the earlier rule.
    buyer = d.buyer(market, confirms=False)
    stream = bought(market, buyer)
    buyer.reject(stream)
    d.write("rejects-everything", market, buyer, stream, {"by": "buyer", "what": "says it is of no use", "characters": 0})
    buyer = d.buyer(old)
    stream = bought(old, buyer)
    buyer.chain.dispute(stream.order_id, len(ASKED), 20)
    d.write("counts-less-earlier-rule", old, buyer, stream, {"by": "buyer", "what": "counts less", "characters": 20})
    # One who counts less than arrived. Both programs export what they hold, and nobody appeals: that is all right, too.
    buyer = d.buyer(market)
    honest = buyer._received
    buyer._received = lambda stream, asked=False: honest(stream, asked) if len(stream.text) <= 34 else None
    stream = bought(market, buyer)
    buyer.chain.dispute(stream.order_id, len(ASKED), len(stream.text) - 1)
    d.write("counts-less", market, buyer, stream, {"by": "buyer", "what": "counts less", "characters": 1}, {
        "buyer": casefile.evidence(market.service.chain, stream.order_id, casefile.of_stream(stream), market.tmp / "buyer")})
    # Last those that need the clock: nobody starts, and nobody objects.
    buyer = d.buyer(direct)
    never = direct.buy(buyer, prompt=ASKED, most=200)
    silent = d.buyer(market)
    stream = bought(market, silent, STEP["step_chars"])
    market.advance(65)
    for w in (market, direct):
        w.service.sweep()
    d.write("nobody-objects", market, silent, stream, over(6))
    d.write("never-started", direct, buyer, never)


def named(d: Drill, name: str) -> dict:
    [path] = d.out.glob(f"*-{name}")
    return json.loads((path / "order.json").read_text(encoding="utf-8")), json.loads((path / "private.json").read_text(encoding="utf-8"))


# -- real orders --------------------------------------------------------------------------------------------
def test_real_orders_fit_and_nobody_loses_more_than_the_rule_allows(drill, capsys):
    assert usage_ledger.main([str(drill.out), "--copy", "--json"]) == 0, capsys.readouterr().out
    said = capsys.readouterr().out
    report = json.loads(said)
    by = {r["scenario"]: r for r in report["orders"]}
    assert len(by) == 11 and all(r["source"] == "chain" for r in by.values())
    fact = lambda name: (by[name]["exit"]["how"], by[name]["exit"]["by"], *(by[name]["losses"][s]["lost"] for s in ("buyer", "seller")))  # noqa: E731
    one, step = 400_000 // 1000, STEP["step_chars"]
    asked = 100_000 * len(ASKED) // 1000
    assert {name: fact(name) for name in by} == {
        "honest": ("confirm", "buyer", 0, 0), "honest-direct": ("confirm", "buyer", 0, 0), "honest-earlier-rule": ("confirm", "buyer", 0, 0),
        "counts-more": ("dispute", "buyer", step * one // 2, 0), "counts-more-direct": ("dispute", "buyer", step * one // 2, 0),
        "counts-more-earlier-rule": ("dispute", "buyer", 160 * one // 2, 0), "rejects-everything": ("reject", "buyer", 0, (asked + step * one) // 2),
        "counts-less-earlier-rule": ("dispute", "buyer", 0, 20 * one // 2), "nobody-objects": ("claim", "seller", step * one, 0),
        "counts-less": ("dispute", "buyer", 0, one // 2),
        "never-started": ("refund", "seller", 0, 0)}
    for r in by.values():
        money = r["money"]
        assert money["locked"] == money["back"] + money["seller"] + money["fee"] and money["fee"] == (money["earned"] // 100 if r["market"] else 0)
    lied = {name: {f["code"] for f in r["found"] if f.get("expected")} for name, r in by.items()}
    assert lied["counts-less"] == lied["counts-less-earlier-rule"] == {"objection_below_what_arrived"} and not lied["rejects-everything"] and not lied["honest"]
    # Money of one order that was disputed, appealed and corrected is the money of the same order without all that, except for the fee.
    first, second = by["counts-more"], by["counts-more-direct"]
    assert [e["entry"] for e in first["entries"]] == ["appeal", "rejection-withdrawal"] and not any(e["money moved"] for e in first["entries"])
    assert first["money"]["back"] == second["money"]["back"] and first["money"]["seller"] + first["money"]["fee"] == second["money"]["seller"]
    checked = {e["what"]: e["can be checked by"] for e in first["evidence"]}
    assert checked["appeal: its words"].startswith("whoever is given them") and checked["count of the seller on the chain, beyond the last confirmation"] == "whoever has the answer"
    assert all(e["holds"] for r in by.values() for e in r["evidence"])
    assert usage_ledger.main([str(drill.out)]) == 0
    said += capsys.readouterr().out + (drill.out / "chain.json").read_text(encoding="utf-8")
    for private in (ASKED, TEXT, *PIECES, *WORDS.values()):
        assert private not in said and json.dumps(private)[1:-1] not in said


def test_the_copy_judges_alike_when_the_chain_is_gone(drill, tmp_path):
    before = judge(drill.out, copy=True)
    kept = json.loads((drill.out / "chain.json").read_text(encoding="utf-8"))
    for name in ("counts-more", "never-started"):
        folder, private = named(drill, name)
        (tmp_path / name).mkdir()
        (tmp_path / name / "order.json").write_text(json.dumps({**folder, "rpc": "http://127.0.0.1:1"}), encoding="utf-8")
    assert not judge(tmp_path)["good"] and "gone" in judge(tmp_path)["orders"][0]["found"][0]["what"]
    (tmp_path / "chain.json").write_text(json.dumps(kept), encoding="utf-8")
    after = judge(tmp_path)
    money = {r["scenario"]: (r["money"], r["exit"]) for r in before["orders"]}
    assert after["good"] and all((r["money"], r["exit"]) == money[r["scenario"]] and r["source"] == "copy" for r in after["orders"])


# -- false folders --------------------------------------------------------------------------------------------
def codes(folder, raw, private=None, public=b"") -> set[str]:
    """What speaks against this folder, apart from the lie that it declares."""
    said = Judge(folder, raw, private, public).result()
    against = {f["code"] for f in said["found"] if f["kind"] != "note" and not f.get("expected")}
    assert said["good"] is not bool(against)
    return against


def false_folders():
    """name: (what is changed in the folder f, in what the chain said c, with another folder o), what has to be found)"""
    entry = lambda f, side="buyer": f["case"][side]["evidence"]["files"][-1]  # noqa: E731
    at = lambda c, name: next((t, log) for t in c["txs"] for log in t["logs"] if EVENTS.get(log["topics"][0]) == name)  # noqa: E731

    def words(c, name, change, event=0):
        """The numbers in the data of this event, changed."""
        tx = next(t for t in c["txs"] if any(EVENTS.get(log["topics"][0]) == "Closed" for log in t["logs"]))
        log = [log for t in (c["txs"] if name != "Transfer" else [tx]) for log in t["logs"] if EVENTS.get(log["topics"][0]) == name][event]
        numbers = [int(log["data"][i:i + 64], 16) for i in range(2, len(log["data"]), 64)]
        change(numbers)
        log["data"] = "0x" + "".join(f"{n:064x}" for n in numbers)

    def fee_off_by_one(f, c, o):
        """In every event and transfer alike, so that the sum is still right."""
        words(c, "FeePaid", lambda n: n.__setitem__(1, n[1] + 1))
        words(c, "Closed", lambda n: n.__setitem__(2, n[2] - 1))
        words(c, "Transfer", lambda n: n.__setitem__(0, n[0] - 1), 1)
        words(c, "Transfer", lambda n: n.__setitem__(0, n[0] + 1), 2)

    def swap(f, c, o):
        f["progress"][0], f["progress"][-1] = f["progress"][-1], f["progress"][0]  # neighbours can be the same one, said twice

    def swap_signatures(f, c, o):
        one, two = f["progress"][0], f["progress"][-1]
        one["signature"], two["signature"] = two["signature"], one["signature"]

    def late(f, c, o):
        at(c, "Closed")[0]["at"] += 3600

    def early(f, c, o):  # as if somebody had claimed the money, which is possible only after the time to object
        tx = at(c, "Closed")[0]
        tx["input"] = "0x" + keccak(text="claim(bytes32)")[:4].hex() + tx["input"][10:74]

    def paid_again(f, c, o):
        """The correction comes with a payment."""
        c["txs"][-1]["logs"].append(deepcopy(next(log for log in at(c, "Closed")[0]["logs"] if EVENTS.get(log["topics"][0]) == "Transfer")))

    def another_entry(f, c, o):
        at(c, "Appealed")[1]["data"] = at(c, "Appealed")[1]["data"].replace(at(c, "Appealed")[1]["data"][66:130], "ab" * 32)

    put = lambda path, value: lambda f, c, o: into(f, path, value)  # noqa: E731
    return {
        "receipt of another order": (lambda f, c, o: f.update(receipt=o["receipt"]), "receipt_of_another_order"),
        "receipt of another order with this number": (
            lambda f, c, o: f.update(receipt={**o["receipt"], "receipt": {**o["receipt"]["receipt"], "orderId": f["order"]}}), "receipt_not_signed_by_the_seller"),
        "count in the receipt": (put("receipt.receipt.outputUnits", 39), "receipt_not_signed_by_the_seller"),
        "confirmations of another order": (lambda f, c, o: f.update(progress=o["progress"]), "confirmation_of_another_order"),
        "confirmations swapped": (swap, "confirmations_out_of_order"),
        "signatures of confirmations swapped": (swap_signatures, "confirmation_not_signed_by_the_buyer"),
        "the last confirmation left out": (lambda f, c, o: f["progress"].pop() and [f["progress"].remove(p) for p in f["progress"][:] if p["progress"]["outputUnits"] == 40],
                                           "confirmation_on_the_chain_is_missing_here"),
        "offer of another order": (lambda f, c, o: f.update(offer=o["offer"]), "offer_of_another_order"),
        "another price": (put("offer.quote.outputPrice", 400_001), "offer_not_signed_by_the_seller"),
        "another model": (put("offer.terms.model", "a better one"), "other_terms"),
        "another end": (put("end", "Settled"), "ended_otherwise"),
        "another payment": (lambda f, c, o: f.update(payment=o["payment"]), "other_payment"),
        "another closing": (lambda f, c, o: f.update(closing=o["closing"]), "other_closing"),
        "called direct": (put("market", False), "another_fee"),
        "fee off by one everywhere": (fee_off_by_one, "another_fee"),
        "share off by one": (lambda f, c, o: words(c, "Closed", lambda n: n.__setitem__(1, n[1] + 1)), "other_shares"),
        "one payment off by one": (lambda f, c, o: words(c, "Transfer", lambda n: n.__setitem__(0, n[0] + 1)), "not_everybody_got_his_share"),
        "count beyond the step": (lambda f, c, o: words(c, "Used", lambda n: n.__setitem__(1, 47)), "count_beyond_the_step"),
        "objection after its time": (late, "exit_was_not_open"),
        "claimed before its time": (early, "exit_does_not_fit"),
        "correction that claims money": (lambda f, c, o: entry(f).update(refund="1200"), "entry_claims_more_than_it_can"),
        "public view that claims money": (put("case.buyer.public.money", "1200 back to the buyer"), "entry_claims_money"),
        "view with other shares": (put("case.seller.view.final.seller_net", "1"), "record_with_other_shares"),
        "correction that comes with a payment": (paid_again, "money_moved_besides"),
        "correction with other words": (lambda f, c, o: entry(f).update(text="other words"), "entry_is_not_on_the_chain"),
        "appeal by another digest": (another_entry, "entry_is_not_on_the_chain"),
        "nobody is said to lie": (put("lie", None), "count_beyond_what_was_written"),
        "the other one is said to lie": (put("lie.by", "buyer"), "count_beyond_what_was_written"),
        "some salt in the receipt": (put("receipt.output_salt", "0x" + "12" * 32), "salt_is_shown"),
        "salt of the question among other things": (lambda f, c, o: f.update(more=[{"prompt_salt": "0x" + "12" * 32}]), "salt_is_shown"),
        "salt of an appeal without its words": (lambda f, c, o: entry(f, "seller").pop("text"), "salt_is_shown"),
        "answer shown": (put("lie.what", f"it was only {TEXT[5:20]}, wasn't it"), "text_is_shown"),
        "something missing": (lambda f, c, o: f["offer"].pop("terms"), "unreadable"),
    }


@pytest.mark.parametrize("name, left, by, good", [
    ("counts-more", 0, "buyer", True), ("counts-more", -1, "buyer", False), ("counts-more", 5, "seller", False),  # objecting: the buyer, and in time
    ("nobody-objects", 0, "seller", False), ("nobody-objects", -1, "seller", True), ("nobody-objects", -1, "stranger", True),  # claiming: anybody, afterwards
    ("never-started", 5, "seller", True), ("never-started", 0, "buyer", False), ("never-started", -1, "stranger", True),  # giving back
    ("honest", -5, "buyer", True), ("honest", 5, "seller", False)])  # accepting: only the buyer, at any time
def test_each_exit_is_open_to_its_side_in_its_time(drill, name, left, by, good):
    folder, private = named(drill, name)
    raw = drill.node.about(folder["order"])
    end, events = next(t for t in raw["txs"] if t["tx"] == folder["closing"]), usage_ledger.events(raw)
    until = next((e["words"][2] for e in events if e["name"] == "Delivered"), None) or next(e["words"][4] for e in events if e["name"] == "Funded")
    end["at"], end["from"] = until - left, folder["offer"]["quote"].get(by, "0x" + "77" * 20)
    raw["txs"] = [t for t in raw["txs"] if t["block"] <= end["block"]]  # the appeal is another matter
    folder["case"] = None
    assert codes(folder, raw, private) == (set() if good else {"exit_was_not_open"})


def into(value: dict, path: str, new) -> None:
    *there, last = path.split(".")
    for name in there:
        value = value[name]
    value[last] = new


@pytest.mark.parametrize("name", false_folders())
def test_false_folders_are_found(drill, name):
    change, expected = false_folders()[name]
    (folder, private), (other, _) = named(drill, "counts-more"), named(drill, "honest")
    raw = drill.node.about(folder["order"])
    assert codes(folder, raw, private) == set(), "nothing is wrong with it before"
    change(folder, raw, other)
    said = Judge(folder, raw, private).result()
    assert not said["good"] and expected in {f["code"] for f in said["found"]}
    assert not any(p in json.dumps(said, ensure_ascii=False) for p in PIECES), "the report does not repeat a text that it finds"


def test_folders_together(drill, tmp_path):
    folder, _ = named(drill, "honest")
    for name, there in (("1", folder), ("2", folder), ("3", {**folder, "rpc": "http://example.com"}), ("4", [])):
        (tmp_path / name).mkdir()
        (tmp_path / name / "order.json").write_text(json.dumps(there), encoding="utf-8")
    report = judge(tmp_path)
    assert [r["good"] for r in report["orders"]] == [True, False, False, False]
    assert [r["found"][-1]["code"] for r in report["orders"][1:]] == ["same_order_twice", "unreadable", "unreadable"]
    assert "not on this computer" in report["orders"][2]["found"][0]["what"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert usage_ledger.main([str(empty)]) == 1, "nothing to judge is not good"


# -- what others can read --------------------------------------------------------------------------------------
def test_what_the_salt_hides(drill):
    """Without it a right guess cannot be confirmed; a digest without salt, or with the salt next to it, gives a short answer away."""
    folder, private = named(drill, "honest")
    raw, everything = drill.node.about(folder["order"]), drill.node.everything()
    assert codes(folder, raw, private, everything) == set()
    text = private["written"].encode()
    for more, found in ((private["prompt"].encode(), "text_is_on_the_chain"), (keccak(text), "guess_can_be_confirmed"),
                        (keccak(text[:len("".join(PIECES[:1]).encode())]), None), (keccak(private["written"][:folder["progress"][0]["progress"]["outputUnits"]].encode()),
                                                                                  "guess_can_be_confirmed")):
        assert codes(folder, raw, private, everything + more) == ({found} if found else set())
    for name, digest, of in (("output_salt", folder["receipt"]["receipt"]["outputDigest"], text),
                             ("prompt_salt", folder["progress"][0]["progress"]["textDigest"], private["written"][:folder["progress"][0]["progress"]["outputUnits"]].encode())):
        salt = private[name]
        assert codes({**folder, "note": f"see {salt}"}, raw, private, everything) == {"salt_is_shown"}, "under whatever name"
        # Even to somebody who is not told the texts and salts: found by the name of the field.
        assert codes({**folder, name: salt}, raw, None, everything) == {"salt_is_shown"}
        assert codes({**folder, name: salt}, raw, private, everything) == {"salt_is_shown", "guess_can_be_confirmed"}
        assert codes(folder, raw, private, everything + bytes.fromhex(salt[2:])) == {"salt_is_shown"}
        assert keccak(bytes.fromhex(salt[2:]) + of).hex() == digest[2:], "and it really opens that digest"


# -- the rules by themselves ----------------------------------------------------------------------------------
def test_bounds_hold_for_every_small_order_and_are_reached():
    """Every count, confirmation and objection that the contract accepts, against everything that could have been written."""
    for rule, prices, step in product(("staged", "metered"), ((0, 1000), (333, 2469), (1500, 700), (999, 1)), (1, 2, 5)):
        quote = {"inputPrice": prices[0], "outputPrice": prices[1], "maxInput": 2, "maxOutput": 5, "step": step}
        counts, most = list(product(range(3), range(6))), {}
        for used in counts:
            confirmed = [None, *((used[0], n) for n in range(used[1] + 1))] if rule == "staged" else [None]
            for sure in confirmed:
                floor = sure or (0, 0)
                if rule == "staged" and used[1] - floor[1] > step:
                    continue
                whole, when = price(quote, used), "whole order" if rule == "metered" else "after a confirmation" if sure else "before the first confirmation"
                for agreed in counts:
                    if agreed == used or not all(a <= b <= c for a, b, c in zip(floor, agreed, used, strict=True)):
                        continue
                    pays = earned(quote, "dispute", used, agreed)
                    # the buyer tells the truth, or the seller does
                    for case, side, lost in (("a", "buyer", pays - price(quote, agreed)), ("b", "seller", whole - pays), ("a silent", "buyer", whole - price(quote, agreed))):
                        most[case, when] = max(most.get((case, when), 0), lost)
                        row = next(r for r in worst(rule, quote) if (r["case"], r["when"]) == (case[0], when) and ("not object" in r["what"]) == ("silent" in case))
                        assert 0 <= lost <= row[side], (quote, used, sure, agreed, case)
        for when, stake in at_stake(rule, quote).items():
            if when != "after a confirmation" or prices[1] % 1000 == 0:  # there rounding can keep it one unit below
                assert (most["a", when], most["a silent", when], most["b", when]) == (stake // 2, stake, stake - stake // 2)
            assert most["a silent", when] >= stake - 1


def test_bounds_are_those_that_the_documents_and_the_program_give(drill):
    """The numbers of docs/metered-disputes.zh-CN.md: a question of 50 characters, an answer of 2000, steps of 200."""
    quote = {"inputPrice": 100_000, "outputPrice": 400_000, "maxInput": 50, "maxOutput": 4000, "step": 200}
    shown = {(r["case"], r["when"], "not object" in r["what"]): (r["buyer"], r["seller"]) for r in worst("staged", quote)}
    assert shown["c", "before the first confirmation", False] == (0, 42_500) and shown["b", "after a confirmation", False] == (0, 40_000)
    assert shown["a", "after a confirmation", False] == (40_000, 0) and shown["a", "after a confirmation", True] == (80_000, 0)
    assert earned(quote, "dispute", (50, 2000), (0, 0)) == 805_000 - 402_500 and earned(quote, "dispute", (50, 4000), (50, 2000)) == 805_000 + 400_000
    assert not [r for r in worst("staged", quote) if r["case"] == "d" and (r["buyer"] or r["seller"])]
    folder, _ = named(drill, "honest")
    real = folder["offer"]["quote"]
    ours = at_stake("staged", real)
    for when, said in exposure(StagedQuote.model_validate(real)).items():
        assert said == {"buyer": ours[when.replace("_", " ").replace("before first", "before the first")] // 2,
                        "buyer_silent": (whole := ours[when.replace("_", " ").replace("before first", "before the first")]), "seller": whole - whole // 2}


def test_every_rule_still_stands_where_the_judge_took_it_from():
    for name, (file, text, test) in usage_ledger.SOURCES.items():
        assert text in (ROOT / file).read_text(encoding="utf-8"), name
        there, _, function = test.partition("::")
        assert f"def {function}" in (ROOT / there).read_text(encoding="utf-8"), name
    earlier, later = ((ROOT / f"contracts/src/PeerCompute{n}.sol").read_text(encoding="utf-8") for n in ("Metered", "Staged"))
    assert usage_ledger.QUOTES["metered"] in earlier and usage_ledger.QUOTES["staged"] in later and usage_ledger.PROGRESS in later
    for name in ("price", "limit", "silence pays the count", "fee"):  # both contracts say the same there
        assert usage_ledger.SOURCES[name][1] in earlier
    public = json.loads((ROOT / "interop/format.json").read_text(encoding="utf-8"))["messages"]
    for form in (*usage_ledger.QUOTES.values(), usage_ledger.PROGRESS, usage_ledger.RECEIPT):
        name, fields = re.fullmatch(r"(\w+)\((.*)\)", form).groups()
        assert [f.split(" ")[::-1] for f in fields.split(",")] == public[name]


def test_the_judge_shares_no_code_with_the_programs():
    source = (ROOT / "scripts/usage_ledger.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(from|import) (peercompute|recount|usage_nodes|web3|eth_account)", source, re.M)
