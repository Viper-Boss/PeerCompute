"""Why a score is what it is, how a mistake is put right, and that nobody is called a cheat or a good seller for nothing."""

import json
from collections import defaultdict

import pytest
from eth_account import Account
from test_hall import SECRET, Page
from test_integration import measured  # noqa: F401
from test_market import fair  # noqa: F401
from test_metering import lab  # noqa: F401
from test_nodes import farm  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, comparison, metering, review
from peercompute.chain import ChainError
from peercompute.evidence import WEEK
from peercompute.insights import Trade
from peercompute.metering import Evidence, SignedCorrection, SignedObjection
from peercompute.protocol import MeterCorrection, Objection, digest, new_salt, salted_digest, sign
from peercompute.worldid import Trust


@pytest.fixture
def desk(lab):  # noqa: F811
    lab.ref = f"{lab.alice.address}/chat"
    lab.why = lambda *files, trust=lab.trust, ref=None: review.review(lab.chain, ref or lab.ref, trust=trust, evidence=files)
    lab.correct = lambda *files, reason=1, account=None, hour=None: metering.correct(
        list(files), reason, lab.chain.block_time(), lab.registry, account or lab.meter, hour)
    return lab


def texts(value):
    return json.dumps(value).lower()


# -- new, and trades between the same addresses ----------------------------------------------------
def test_no_history_is_not_a_good_record(fair):
    fair.alice.publish()
    said = review.review(fair.chain, f"{fair.alice.address}/chat")
    assert said["findings"] == ["no_history"] and said["score"]["now"] == said["score"]["neutral_start"] == 47.5
    assert "not a good record" in said["score"]["meaning"] and said["history"]["enough"] is False
    assert said["history"]["orders"] == said["history"]["buyer_addresses"] == "0"
    assert said["linked_trades"]["status"] == "insufficient" and said["capacity"]["status"] == "unknown"


@pytest.mark.parametrize("n, orders, buyers", [
    (0, "0", "0"), (1, "1-19", "1-9"), (19, "1-19", "10-19"), (20, "20-49", "20-49"), (99, "50-99", "50-99"),
    (100, "100-499", "100+"), (500, "500+", "100+")])
def test_ranges(n, orders, buyers):
    assert (review.span(n), review.span(n, review.HOW_MANY_BUYERS)) == (orders, buyers)


def with_trades(fair, monkeypatch, groups):
    """Invented history: a hundred real orders would only take longer."""
    seller = fair.alice.address

    class Made(comparison.History):
        def __init__(self, chain, block, reviewers=()):
            super().__init__(chain, block, reviewers)
            week = self.time - (self.time - 345600) % WEEK - WEEK
            for owner, buyers in groups(seller).items():
                self.trades[owner] = [Trade(f"1/x/{owner[2:]}{n:024x}", b, state, 1000, week + 60 + n)
                                      for n, (b, state) in enumerate(buyers)]

    monkeypatch.setattr(comparison, "History", Made)
    fair.alice.publish()
    return review.review(fair.chain, f"{seller}/chat")


def test_trades_in_both_directions_are_a_question_not_a_verdict(fair, monkeypatch):
    peers = [Account.create().address for _ in range(12)]

    def groups(seller):
        return defaultdict(list, {seller: [(p, "Settled") for p in peers * 2],
                                  **{p: [(seller, "Settled")] * 2 for p in peers}})

    said = with_trades(fair, monkeypatch, groups)
    linked = said["linked_trades"]
    assert linked["in_both_directions"] is True and linked["mostly_one_address"] is False
    assert linked["effect_on_score"] == "none" and (linked["orders"], linked["buyer_addresses"]) == ("20-49", "10-19")
    assert linked["period"]["to"] - linked["period"]["from"] == WEEK
    assert "reciprocal" in said["findings"] and said["fraud"] == "never decided here"
    assert [s["from"] for s in said["score"]["steps"]] == ["chain"] and said["capacity"]["factor"] == 1
    assert not any(p.lower() in texts(said) for p in peers), "no buyer is named"


def test_one_large_customer(fair, monkeypatch):
    said = with_trades(fair, monkeypatch, lambda seller: {
        seller: [("big", "Settled")] * 15 + [(f"b{n}", "Settled") for n in range(12)]})
    assert said["linked_trades"]["mostly_one_address"] is True and "concentrated" in said["findings"]


def test_rejections_are_one_sided(fair, monkeypatch):
    said = with_trades(fair, monkeypatch, lambda seller: {
        seller: [(f"b{n}", "Settled") for n in range(20)] + [("x", "Rejected")] * 5})
    rejected = said["rejections"]
    assert rejected["count"] == 5 and "no proof" in rejected["decided_by"] and "rejections" in said["findings"]
    assert rejected["score_if_not_counted"] >= rejected["score_with_them"] == said["score"]["now"]


# -- a meter was wrong ------------------------------------------------------------------------------
def test_false_alarm_is_corrected_and_stays_visible(desk):
    wrong = desk.made(2.3)
    before = desk.why(wrong)
    assert before["score"]["now"] == 16.6 and before["findings"] == ["no_history", "above_capacity"]
    assert before["capacity"]["statements"]["counted"] == 3 and before["capacity"]["simulated"] is True
    assert [h["ratio"] for h in before["capacity"]["above"]] == [2.3] * 3 and before["capacity"]["hours_missing"] == 21
    fixed = desk.correct(wrong)
    after = desk.why(fixed)
    assert [(s["step"], s["score"]) for s in after["score"]["steps"]] == [
        ("history", 47.5), ("first measurements", 16.6), ("after corrections", 47.5)]
    assert after["capacity"]["statements"]["taken back"] == 3 and after["capacity"]["hours_complete"] == 0
    assert [c["reason"] for c in after["corrections"]] == ["wrong benchmark"] * 3 and "corrected" in after["findings"]
    assert fixed.hours == wrong.hours, "nothing is removed from the record"
    rows, account = desk.compared(fixed)
    assert rows["chat"]["score"] == 47.5 and account["ignored"] == {"taken back by the meter": 3}
    assert account["corrections"] == {"used": 3, "ignored": {}}
    # The old file next to the new one does not bring the mistake back, and a better measurement counts.
    assert desk.compared(wrong, fixed)[0]["chat"]["score"] == 47.5
    better = desk.made(0.9)
    again = desk.why(wrong, fixed, better)
    assert again["capacity"]["statements"] == {"counted": 3, "repeated": 0, "contradicted": 0, "claimed for two pools": 0,
                                               "taken back": 3}
    assert again["score"]["now"] == 47.5 and again["capacity"]["hours_complete"] == 3


def test_one_corrected_hour(desk):
    wrong = desk.made(2.3)
    fixed = desk.correct(wrong, hour=wrong.hours[0].statement.hour, reason=2)
    said = desk.why(fixed)
    assert (said["capacity"]["factor_before_corrections"], said["capacity"]["factor"]) == (0.35, 1.0)
    assert said["capacity"]["statements"]["counted"] == 2 and said["corrections"][0]["reason"] == "output counted twice"
    with pytest.raises(ChainError, match="no such statement"):
        desk.correct(wrong, hour=1)
    with pytest.raises(ChainError, match="no such statement"):
        desk.correct(wrong, account=Account.create())
    with pytest.raises(ChainError, match="reason"):
        desk.correct(wrong, reason=99)


def test_only_the_meter_itself_can_take_it_back(desk):
    wrong, other, now = desk.made(2.3), Account.create(), desk.chain.block_time()
    both = Trust(environment="test", meters=[desk.meter.address, other.address])
    name = digest(wrong.hours[0].statement, desk.registry)

    def said(account=desk.meter, by=None, board=desk.registry, **changes):
        made = MeterCorrection(**{"meter": account.address, "statement": name, "reason": 1, "environment": 1,
                                  "issuedAt": now, **changes})
        made = made.model_copy(update={"environment": changes.get("environment", wrong.hours[0].statement.environment)})
        return Evidence(version=2, hours=wrong.hours, corrections=(
            SignedCorrection(correction=made, signature=sign(made, board, by or account)),))

    for reason, file, trust in (
        ("meter not trusted", said(other), desk.trust), ("bad signature", said(by=other), both),
        ("bad signature", said(board=desk.deployment.escrow), both), ("other environment", said(environment=77), both),
        ("not valid", said(reason=77), both), ("not valid", said(issuedAt=now + 10**6), both),
    ):
        rows, account = desk.compared(file, trust=trust)
        assert rows["chat"]["score"] == 16.6 and account["corrections"] == {"used": 0, "ignored": {reason: 1}}, reason
    # A trusted colleague may not take back what somebody else said, nor may it be done before it was said.
    for file in (said(other), said(issuedAt=wrong.hours[0].statement.issuedAt - 1)):
        rows, account = desk.compared(file, trust=both)
        assert rows["chat"]["score"] == 16.6 and account["corrections"]["used"] == 0


def test_repeated_missing_and_contradicted(desk):
    first, colleague = desk.made(2.3), Account.create()
    trust = Trust(environment="test", meters=[desk.meter.address, colleague.address])
    said = desk.why(first, desk.made(2.3, account=colleague), trust=trust)
    assert said["capacity"]["statements"]["repeated"] == 3 and said["capacity"]["hours_complete"] == 3
    assert said["capacity"]["above"][0]["ratio"] == 2.3, "two meters do not double it"
    clash = desk.why(first, desk.made(0.5, account=colleague), trust=trust)
    assert clash["findings"] == ["no_history", "contradicted"] and clash["score"]["now"] == 47.5
    assert clash["capacity"]["statements"]["contradicted"] == 6 and clash["capacity"]["hours_contradicted"] == 3
    # When one of the two takes its word back, the other one counts.
    settled = desk.why(desk.correct(first), desk.made(0.5, account=colleague), trust=trust)
    assert settled["capacity"]["statements"]["contradicted"] == 0 and settled["capacity"]["hours_complete"] == 3
    short = desk.why(desk.made(2.3, 2))
    assert short["score"]["now"] == 47.5 and short["capacity"]["hours_missing"] == 22, "two hours are not enough"
    nothing = desk.why()
    assert nothing["capacity"]["status"] == "unknown" and nothing["capacity"]["hours_missing"] == 24
    untrusted = desk.why(first, trust=Trust(environment="test", meters=[colleague.address]))
    assert untrusted["not_used"]["evidence"] == {"meter not trusted": 3} and untrusted["score"]["now"] == 47.5


# -- the seller disagrees ---------------------------------------------------------------------------
def objection(desk, about, account=None, by=None, kind=0, text="private words of the seller", **changes):
    account = account or desk.alice.service.chain.account
    said = Objection(**{"seller": account.address, "kind": kind, "about": about, "reason": 1, "issuedAt": desk.chain.block_time(),
                        "text": salted_digest(new_salt(), text), **changes})
    return SignedObjection(objection=said, signature=sign(said, desk.deployment.market, by or account))


def test_objection_is_recorded_and_decides_nothing(desk):
    wrong = desk.made(2.3)
    [name, *_] = review.statements_about(desk.chain, [wrong], desk.alice.address)
    mine = objection(desk, name)
    said = desk.why(Evidence(version=2, hours=wrong.hours, objections=(mine, mine)))
    assert [o["outcome"] for o in said["objections"]] == ["open; nobody decides it here"], "said twice, shown once"
    assert said["objections"][0]["hour"] == wrong.hours[0].statement.hour and said["score"]["now"] == 16.6
    assert "private words" not in texts(said)
    fixed = desk.correct(Evidence(version=2, hours=wrong.hours, objections=(mine,)))
    assert desk.why(fixed)["objections"][0]["outcome"] == "the meter took the statement back"
    other = Account.create()
    for bad in (objection(desk, "0x" + "1" * 64), objection(desk, name, other), objection(desk, name, by=other),
                objection(desk, name, other, by=desk.alice.service.chain.account),
                objection(desk, name, reason=77), objection(desk, name, issuedAt=desk.chain.block_time() + 10**6),
                objection(desk, name, kind=1)):
        assert desk.why(Evidence(version=2, hours=wrong.hours, objections=(bad,)))["objections"] == []


def test_files_of_both_versions(desk, tmp_path):
    old = desk.made(1.0)
    assert set(json.loads(old.model_dump_json())) == {"version", "hours"}, "earlier programs still read it"
    fixed = desk.correct(old)
    path = tmp_path / "e.json"
    path.write_text(fixed.model_dump_json(), encoding="utf-8")
    assert Evidence.load(path) == fixed and fixed.version == 2
    with pytest.raises(ValueError):
        Evidence(version=1, hours=old.hours, corrections=fixed.corrections)


# -- the commands and the page ----------------------------------------------------------------------
def test_commands(desk):
    desk.deployment.save(desk.tmp / "deployment.json")
    there = ["--rpc", desk.rpc, "--deployment", str(desk.tmp / "deployment.json")]
    meter, trust = desk.tmp / "meter", desk.tmp / "trust.toml"

    def run(*parts, code=0):
        done = CliRunner().invoke(cli.app, list(map(str, parts)))
        assert done.exit_code == code, done.output
        return done.stdout

    trust.write_text(f'environment = "test"\nmeters = ["{run("meter", "address", "--home", meter).strip()}"]\n', encoding="utf-8")
    first, objected, fixed = (desk.tmp / f"{n}.json" for n in ("first", "objected", "fixed"))
    run("meter", "simulate", desk.id, "--times", 2.3, "--out", first, "--home", meter, *there)
    words = desk.tmp / "words.txt"
    words.write_text(SECRET, encoding="utf-8")
    home = desk.tmp / "alice"
    out = run("market", "object", "--reason", 1, "--text-file", words, "--evidence", first, "--out", objected, "--home", home, *there)
    assert "3 objections" in out and SECRET not in objected.read_text(encoding="utf-8")
    kept = [json.loads(p.read_text(encoding="utf-8")) for p in (home / "objections").iterdir()]
    assert len(kept) == 3 and {k["text"] for k in kept} == {SECRET}
    run("meter", "correct", objected, "--reason", 1, "--out", fixed, "--home", meter, *there)
    said = json.loads(run("market", "review", desk.ref, "--verifiers", trust, "--evidence", fixed, *there))
    assert said["score"]["now"] == 47.5 and len(said["corrections"]) == len(said["objections"]) == 3
    assert SECRET not in json.dumps(said)
    assert CliRunner().invoke(cli.app, ["meter", "correct", str(first), "--reason", "1", "--out", str(fixed),
                                        "--home", str(meter), *there]).exit_code, "never overwrites"
    run("market", "object", "--reason", 1, "--text-file", words, "--out", desk.tmp / "x.json", "--home", home, *there, code=2)


def test_page_explains_without_names(fair):
    fair.alice.publish()
    page = Page(fair)
    try:
        order = page.bought()
        page.act(order, "reject")
        said = page.post("review", {"listing": f"{fair.alice.address}/chat"})
        assert said["findings"] == ["little_history", "rejections"] and said["rejections"]["count"] == 1
        assert said["history"]["orders"] == "1-19" and said["history"]["buyer_addresses"] == "1-9"
        assert not any(x in texts(said) for x in (order, fair.address.lower(), SECRET))
        # The seller objects to this rejection. It is shown, and nothing else changes.
        mine = objection(fair, order, kind=1, account=fair.alice.service.chain.account, reason=4)
        after = review.review(fair.chain, f"{fair.alice.address}/chat",
                              evidence=[Evidence(version=2, hours=(), objections=(mine,))])
        assert after["rejections"]["with_objection"] == 1 and after["score"] == said["score"]
        assert order not in texts(after)
    finally:
        page.hall.close()
