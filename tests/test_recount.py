"""The judge that counts again: real orders through a model server that cuts its text in every way, and made-up false counts.

What the two rules do with different counts is shown in test_streaming.py, test_staged.py and test_metered_disputes.py."""

import ast
import json
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest
from eth_account import Account
from metered_world import STEP, make_world

from peercompute import devchain
from peercompute.backends import OpenAIBackend
from peercompute.buyer import ProviderRefused
from peercompute.protocol import (NOWHERE, UNIT, MeteredQuote, Progress, StagedQuote, StreamRequest, UsageReceipt, charge, digest,
                                  salted_digest, sign, split_use, units)

SCRIPTS = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import recount  # noqa: E402
from sample_model import SampleModel, samples  # noqa: E402

PROMPT = "数一数：e\u0301 é 👩🏽‍🔬🇨🇳\r\n"  # 17 characters
TEXT = "".join(samples()["mixed"]["clusters"]) * 2  # 38
SELLER, BUYER = (Account.from_key(bytes([n]) * 32) for n in (1, 2))  # of nobody
ESCROW = Account.from_key(bytes([3]) * 32).address
SALT, OWN_SALT, ANSWER_SALT = ("0x" + pair * 32 for pair in ("ab", "cd", "ef"))


def made(rule="staged", *, text=TEXT, prompt=PROMPT, says=(0, 0), chain=None, receipt_text=None, buyer=(0, 0), confirm=(10, 30, 38),
         step_off=0, step_text=None, lie=None, end="Settled", **more):
    """An order as the programs would leave it. `says`, `buyer` and `step_off` are how far a count is off."""
    common = {"buyer": BUYER.address, "seller": SELLER.address, "token": ESCROW, "unit": UNIT, "inputPrice": 100_000, "outputPrice": 400_001,
              "maxInput": 100, "maxOutput": 200, "termsHash": SALT, "expiresAt": 9, "deliveryWindow": 600, "reviewWindow": 600, "nonce": SALT}
    quote = StagedQuote(**common, step=20, patience=3, node=NOWHERE) if rule == "staged" else MeteredQuote(**common)
    order, asked, wrote = digest(quote, ESCROW), units(prompt), units(text)
    request = StreamRequest(orderId=order, promptDigest=salted_digest(OWN_SALT, prompt), temperatureMilli=0, seed=1)
    receipt = UsageReceipt(orderId=order, requestDigest=digest(request, ESCROW), termsHash=SALT, outputDigest=salted_digest(ANSWER_SALT, receipt_text or text),
                           inputUnits=asked + says[0], outputUnits=wrote + says[1], finish=0, completedAt=9)
    steps = [Progress(orderId=order, inputUnits=asked, outputUnits=n + step_off, textDigest=salted_digest(OWN_SALT, (step_text or text)[:n]))
             for n in confirm if rule == "staged"]
    chain = chain or says
    return {
        "scenario": "made up", "rule": rule, "market": True, "order": order, "chain_id": 31337, "rpc": "http://127.0.0.1:1", "escrow": ESCROW,
        "offer": {"quote": quote.model_dump(), "signature": sign(quote, ESCROW, SELLER)},
        "progress": [{"progress": s.model_dump(), "signature": sign(s, ESCROW, BUYER)} for s in steps],
        "receipt": {"receipt": receipt.model_dump(), "signature": sign(receipt, ESCROW, SELLER), "deliver_tx": None},
        "counted": {"seller": {"input": asked + chain[0], "output": wrote + chain[1]}, "buyer": {"input": asked + buyer[0], "output": wrote + buyer[1]}},
        "lie": lie, "payment": SALT, "closing": SALT, "end": end, "case": None, **more,
    }, {"prompt": prompt, "arrived": text, "written": text, "pieces": [1], "output_salt": ANSWER_SALT, "prompt_salt": OWN_SALT, "request": request.model_dump()}


def judged(order, private=None):
    return recount.Judge(json.loads(json.dumps(order)), private).judge()


# -- real orders ------------------------------------------------------------------------------------------
def kept(folder, w, buyer, stream, signed, written, lie=None):
    order = buyer.chain.order(stream.order_id)
    folder.mkdir()
    shown = {
        "scenario": folder.name, "rule": buyer.name, "market": True, "order": stream.order_id, "chain_id": 31337, "rpc": w.rpc, "escrow": buyer.escrow,
        "offer": stream.offer.model_dump(), "progress": signed, "receipt": stream.end.model_dump(exclude={"output_salt"}), "payment": SALT, "closing": SALT, "end": order.state,
        "counted": {"seller": {"input": order.input_units, "output": order.output_units}, "buyer": dict(zip(("input", "output"), stream.counted, strict=True))},
        "lie": lie, "case": None}
    (folder / "order.json").write_text(json.dumps(shown), encoding="utf-8")
    (folder / "private.json").write_text(json.dumps({
        "prompt": stream.sent.prompt, "arrived": stream.text, "written": written, "pieces": [],
        "output_salt": stream.end.output_salt, "prompt_salt": stream.sent.prompt_salt, "request": stream.sent.request.model_dump()}), encoding="utf-8")


def listen(buyer):
    """What this buyer signs while it reads."""
    call, signed = buyer._base._call, []

    def through(method, url, body=None, **more):
        if url.endswith("/confirm"):
            signed.append(body)
        return call(method, url, body, **more)

    buyer._base._call = through
    return signed


def test_real_orders_count_the_same_however_the_text_was_cut(rpc, tmp_path):
    """The seller's real backend over HTTP, its server, the buyer's program and the chain. Then the judge, as a program."""
    prompts = {"é": 1, "e\u0301": 2, PROMPT: 17}  # the first two look the same
    counts, out = {}, tmp_path / "out"
    out.mkdir()
    with SampleModel("mixed", "whole") as model:
        w = make_world(rpc, tmp_path, devchain.deploy(rpc), backend=OpenAIBackend(model.url, "m", 10), metered={**STEP, "step_chars": 9}, staged=True)
        try:
            buyer = w.buyer()
            signed = listen(buyer)
            ways = [("mixed", "whole"), ("mixed", "codepoints"), ("mixed", "graphemes"), ("mixed", "bytes"), ("mixed", "odd:1"), ("mixed", "odd:2"),
                    ("mixed", "halves"), ("separators", "whole")]
            for number, (sample, pieces) in enumerate(ways):
                signed.clear()
                with SampleModel(sample, pieces, repeat=2) as server:
                    w.service.backend = OpenAIBackend(server.url, "m", 10)
                    stream = buyer.run(w.buy(buyer, prompt=list(prompts)[number % 3]))
                assert stream.problems == [] and stream.text == server.text and signed
                buyer.chain.close("confirm", stream.order_id)
                kept(out / f"{number:02}-{sample}-{pieces.replace(':', '')}", w, buyer, stream, list(signed), server.text)
                assert stream.counted == (prompts[stream.sent.prompt], units(server.text))
                counts.setdefault(sample, set()).add(stream.counted[1])
            assert counts == {"mixed": {38}, "separators": {14}}

            before = buyer.chain.balance(buyer.address)
            with SampleModel("chinese", "torn") as server:  # twelve characters, which were thirty-six to be paid
                w.service.backend = OpenAIBackend(server.url, "m", 10)
                stream = w.buy(buyer)
                with pytest.raises(ProviderRefused):
                    buyer.run(stream)
            assert buyer.chain.order(stream.order_id).state == "Refunded" and buyer.chain.balance(buyer.address) == before
        finally:
            w.close()

    ran = subprocess.run([sys.executable, str(SCRIPTS / "recount.py"), str(out), "--json"], capture_output=True, text=True, encoding="utf-8", timeout=60)
    report = json.loads(ran.stdout)
    assert ran.returncode == 0 and report["passed"] and len(report["orders"]) == len(ways), ran.stdout
    for one in report["orders"].values():
        assert one["verdict"] == "both counted right" and one["not_checked"] == one["leaks"] == [] and one["money"]["for_the_right_count"] == one["money"]["for_the_sellers_count"]
    assert not any(ord(c) > 127 for c in ran.stdout) and "\\u" not in ran.stdout  # nothing of the texts


# -- false counts -------------------------------------------------------------------------------------------
def test_the_judge_shares_no_code_with_the_programs():
    tree = ast.parse((SCRIPTS / "recount.py").read_text(encoding="utf-8"))
    names = {n.name for i in ast.walk(tree) if isinstance(i, ast.Import) for n in i.names} | {i.module for i in ast.walk(tree) if isinstance(i, ast.ImportFrom)}
    assert names and not any("peercompute" in n or "sample" in n for n in names) and "__import__" not in ast.dump(tree)


def test_its_own_counting_agrees_with_the_counts_by_hand():
    for name, s in samples().items():
        assert recount.sizes("".join(s["clusters"])) == {"characters": s["code_points"], "utf8_bytes": s["utf8_bytes"], "as_seen": s["graphemes"]}, name


@pytest.mark.parametrize("rule", ["staged", "metered"])
def test_an_honest_order_and_its_price(rule):
    order, private = made(rule)
    said = judged(order, private)
    assert said["verdict"] == "both counted right" and said["as_told"] and said["not_checked"] == said["broken_evidence"] == []
    # 17 * 100000 + 38 * 400001 = 16900038, for a thousand units
    assert said["money"]["for_the_right_count"] == 16900 and said["money"]["locked"] == 90000
    assert "not verified" in said["tokens"] and "does not prove which model" in recount.NO_PROOF


@pytest.mark.parametrize("off", [1, -1, 7])
def test_a_seller_that_is_wrong_by_as_little_as_one(off):
    for says, where in (((0, off), "answer"), ((off, 0), "question")):
        order, private = made(says=says, confirm=(10, 20), lie={"by": "seller", "what": "", "characters": abs(off)})
        said = judged(order, private)
        assert said["verdict"] == "seller wrong" and said["as_told"], said
        assert {(w["where"], w["off"]) for w in said["wrong"]} == {(f"the receipt, {where}", off), (f"the count on the chain, {where}", off)}
    order, private = made(chain=(0, off))  # another number on the chain than in the receipt
    assert [w["where"] for w in judged(order, private)["wrong"]] == ["the count on the chain, answer"]


@pytest.mark.parametrize("off", [1, -1])
def test_a_buyer_that_is_wrong_by_as_little_as_one(off):
    order, private = made(buyer=(0, off), lie={"by": "buyer", "what": "", "characters": 1})
    said = judged(order, private)
    assert said["verdict"] == "buyer wrong" and said["as_told"] and [w["off"] for w in said["wrong"]] == [off]
    order, private = made(confirm=(10, 20), step_off=off)  # the digest stands for another length than the number
    said = judged(order, private)
    assert said["verdict"] == "buyer wrong" and [w["off"] for w in said["wrong"]] == [off, off] and said["as_told"] is False


def test_the_money_for_different_counts_is_that_of_the_programs():
    for rule in ("staged", "metered"):
        for said_, own in (((0, 7), (0, 0)), ((0, 0), (0, -5)), ((0, 0), (0, -28))):
            order, private = made(rule, says=said_, buyer=own, confirm=(10,))
            quote = (StagedQuote if rule == "staged" else MeteredQuote).model_validate(order["offer"]["quote"])
            reported, counted = (tuple(order["counted"][who].values()) for who in ("seller", "buyer"))
            money = judged(order, private)["money"]
            assert money["if_the_buyer_objects"] == split_use(quote, reported, counted)[1] and money["for_the_sellers_count"] == charge(quote, *reported)
            assert money["if_rejected"] == split_use(quote, reported, (17, 10) if rule == "staged" else (0, 0))[1]


def test_the_same_signs_in_another_form_are_another_text():
    looks = unicodedata.normalize("NFC", TEXT)
    assert units(looks) == 36  # two characters fewer, and nobody sees it
    for change in ({"receipt_text": looks, "says": (0, -2)}, {"step_text": looks, "confirm": (30,)}):
        said = judged(*made(**change))
        assert said["verdict"] == ("seller wrong" if "says" in change else "buyer wrong")
        assert any("NFC" in str(w["said"]) for w in said["wrong"]) and said["as_told"] is False
    said = judged(*made(receipt_text=TEXT.replace("\r\n", "\n"), says=(0, -2)))
    assert any("ends of lines" in str(w["said"]) for w in said["wrong"])
    said = judged(*made(step_text="x" * 40))
    assert {w["said"] for w in said["wrong"]} == {"another text"}


def test_what_was_not_confirmed_or_did_not_arrive_is_no_false_count():
    order, private = made(confirm=(10, 30), lie={"by": "buyer", "what": "does not confirm the last", "characters": 8})
    said = judged(order, private)
    assert said["verdict"] == "both counted right" and said["arrived_but_not_confirmed"] == 8 and said["as_told"]
    order, private = made(buyer=(0, -3), confirm=(10, 30))
    said = judged(order, {**private, "arrived": TEXT[:-3]})
    assert said["verdict"] == "both counted right" and "3 characters were written but did not arrive" in said["notes"]


def test_a_lie_must_be_the_one_that_was_told():
    lie = {"by": "seller", "what": "", "characters": 7}
    assert judged(*made(says=(0, 7), lie=lie))["as_told"] is True
    for change in ({"lie": None}, {"lie": {**lie, "characters": 6}}, {"lie": {**lie, "by": "buyer"}}, {"lie": lie, "says": (0, 0)},
                   {"lie": lie, "buyer": (0, -1)}):
        assert judged(*made(**{"says": (0, 7), **change}))["as_told"] is False


def test_without_text_or_with_broken_evidence_it_does_not_judge():
    order, private = made(says=(0, 7))
    said = judged(order)
    assert said["verdict"] == "cannot be judged" and said["as_told"] is None and said["wrong"] == []
    assert said["money"]["for_the_sellers_count"] == 19700 and said["money"]["for_the_right_count"] is None
    less = {k: v for k, v in private.items() if k not in ("output_salt", "prompt_salt", "request")}
    assert len(judged(made()[0], less)["not_checked"]) == 3

    def broken(change):
        order, private = made()
        change(order)
        said = judged(order, private)
        assert said["verdict"] == "cannot be judged" and said["as_told"] is None
        return said["broken_evidence"]

    assert broken(lambda o: o["offer"]["quote"].update(unit=SALT)) == [
        "the quote counts in another unit", "the quote is of another order", "the quote is not signed by the seller"]
    assert broken(lambda o: o["receipt"]["receipt"].update(outputUnits=5)) == ["the receipt is not signed by the seller"]
    assert broken(lambda o: o["progress"][0]["progress"].update(outputUnits=5)) == ["a confirmation is not signed by the buyer"]
    assert broken(lambda o: o["progress"].reverse()) == ["a confirmation takes back an earlier one"]
    assert broken(lambda o: o["counted"]["buyer"].update(output=201)) == ["more was counted than agreed"]
    assert broken(lambda o: o.update(rule="staged", order=SALT))[0] == "the quote is of another order"


def test_a_salt_in_what_may_be_shown_is_a_leak(tmp_path):
    """The programs' own form of the receipt has the salt in it. It is not even used from there."""
    answer, question = "the salt of the answer", "the salt of the question"
    order, private = made()
    assert judged(order, private)["leaks"] == []
    order["receipt"]["output_salt"] = ANSWER_SALT
    less = {k: v for k, v in private.items() if k != "output_salt"}
    assert judged(order, private)["leaks"] == judged(order, less)["leaks"] == judged(order)["leaks"] == [answer]
    assert "which answer the receipt means: its salt is missing" in judged(order, less)["not_checked"]
    for hidden in ({"case": {"buyer": {"records": [{"prompt_salt": OWN_SALT}]}}}, {"case": {"seller": ["see " + OWN_SALT[2:].upper()]}}):
        assert judged({**made()[0], **hidden}, private)["leaks"] == [question]
    folder = tmp_path / "01-leak"
    folder.mkdir()
    (folder / "order.json").write_text(json.dumps(order), encoding="utf-8")
    (folder / "private.json").write_text(json.dumps(private), encoding="utf-8")
    for more in ((), ("--json",)):
        ran = subprocess.run([sys.executable, str(SCRIPTS / "recount.py"), str(tmp_path), *more], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert ran.returncode == 1 and answer in ran.stdout and "both counted right" in ran.stdout and ANSWER_SALT[2:] not in ran.stdout


def test_as_a_program_it_shows_no_text(tmp_path):
    def run(*more):
        return subprocess.run([sys.executable, str(SCRIPTS / "recount.py"), str(tmp_path), *more], capture_output=True, text=True, encoding="utf-8", timeout=60)

    def keep(name, order, private):
        (tmp_path / name).mkdir()
        (tmp_path / name / "order.json").write_text(json.dumps(order), encoding="utf-8")
        if private:
            (tmp_path / name / "private.json").write_text(json.dumps(private), encoding="utf-8")

    assert run().returncode == 2  # nothing there is not "passed"
    keep("01-lie", *made(says=(0, 7), lie={"by": "seller", "what": "", "characters": 7}))
    first = run()
    assert first.returncode == 0 and "45 instead of 38 (+7)" in first.stdout and "does not prove which model" in first.stdout
    keep("02-no-text", made()[0], None)
    keep("03-nonsense", {"scenario": "数一数", "output_salt": SALT}, None)
    for more in ((), ("--json",)):
        said = run(*more)
        assert said.returncode == 1 and "unreadable: KeyError" in said.stdout and "the salt of the answer" in said.stdout and "数" not in said.stdout and "\\u" not in said.stdout and OWN_SALT not in said.stdout
