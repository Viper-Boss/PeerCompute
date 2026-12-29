"""One customer is one voice: orders with oneself, with friends or in many pieces do not make a good seller."""

import importlib.util
import json
import random
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import PRICE, START
from eth_account import Account
from test_integration import measured  # noqa: F401
from test_market import entry, fair  # noqa: F401
from test_metering import lab  # noqa: F401
from test_nodes import farm  # noqa: F401
from test_review import desk, texts  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, comparison, devchain, review
from peercompute import market as trading
from peercompute.buyer import BuyerService
from peercompute.chain import Chain, ChainError
from peercompute.counterparties import BOUGHT, SENT, pair, state
from peercompute.insights import RULE, RULES, Trade, rating
from peercompute.local import load_or_create_key
from peercompute.metering import Evidence, SignedIndependence
from peercompute.protocol import Quote, digest, new_salt, sign
from peercompute.worldid import Trust

ROOT, NOW = Path(__file__).parents[1], 400 * 86400


def trades(*groups):
    """(buyer, state, how many) and possibly True for a linked one."""
    return [Trade(f"{n}/{i}", buyer, state, 1000, NOW, linked=bool(linked))
            for n, (buyer, state, count, *linked) in enumerate(groups) for i in range(count)]


def score(*groups, **more):
    return rating(trades(*groups), NOW, **more)["score"]


# -- the rule ---------------------------------------------------------------------------------------
def test_splitting_an_order_gains_nothing_beyond_two():
    assert RULE == 2 and score(("a", "Settled", 1)) < score(("a", "Settled", 2)) == score(("a", "Settled", 200))
    assert score(("a", "Settled", 200)) < score(("a", "Settled", 200), rule=1), "the earlier rule gave three"
    assert score(("a", "Rejected", 2)) == score(("a", "Rejected", 50)) > score(("a", "Rejected", 1), ("b", "Rejected", 1), ("c", "Rejected", 1))
    many = [(f"b{n}", "Settled", 1) for n in range(40)]
    assert score(*many) > score(*many[:20]) > score(*many[:5]) > score() == score(rule=1) == 47.5


def test_the_earlier_rule_still_gives_the_earlier_scores():
    """Worked out with the program before this rule."""
    dice = random.Random(7)
    old = [Trade(str(n), f"b{dice.randrange(12)}", dice.choice(("Settled",) * 6 + ("Rejected", "Refunded")), 1000,
                 NOW - dice.randrange(90 * 86400), dice.choice((True, False, None)), dice.choice((None, 500, 1500))) for n in range(80)]
    found = rating(old, NOW, rule=1)
    assert (found["score"], round(found["history"], 6)) == (65.8, 32.296179)
    assert rating([replace(t, linked=True) for t in old], NOW, rule=1) == found != rating(old, NOW)


def test_a_linked_customer_can_not_help_and_can_not_be_silenced():
    honest = [(f"b{n}", "Settled", 1) for n in range(8)]
    alone = score(*honest)
    assert score(*honest, ("x", "Settled", 50, True)) == alone < score(*honest, ("x", "Settled", 50))
    # Otherwise a seller could send a few coins to whoever rejected its answers.
    assert score(*honest, ("x", "Rejected", 3, True)) == score(*honest, ("x", "Rejected", 3)) < alone
    assert score(("x", "Refunded", 3, True)) == score(("x", "Refunded", 3)) < 47.5
    said = rating(trades(("x", "Settled", 50, True)), NOW)
    assert said["score"] == 47.5 and said["history"] == 0 and said["sparse"]


def test_no_gift_raises_a_score():
    """Also not when the customer was happy sometimes, and leaving out the whole record would hide the rejections."""
    for seed in range(400):
        dice = random.Random(seed)
        unhappy = dice.random() * 0.6
        plain = [Trade(f"{b}/{i}", f"b{b}", "Settled" if dice.random() > unhappy else dice.choice(("Rejected", "Refunded")), 1000,
                       NOW - dice.randrange(90 * 86400)) for b in range(dice.randint(1, 25)) for i in range(dice.randint(1, 6))]
        given = {f"b{dice.randrange(6)}" for _ in range(dice.randint(1, 3))}
        after = rating([replace(t, linked=t.buyer in given) for t in plain], NOW)["score"]
        assert after <= rating(plain, NOW)["score"], seed
        assert after <= rating([t for t in plain if t.buyer not in given], NOW)["score"], seed


def test_the_range_narrows_with_more_customers_and_not_with_more_orders():
    width = lambda *groups: (lambda r: r[1] - r[0])(rating(trades(*groups), NOW)["range"])  # noqa: E731
    assert width(("a", "Settled", 2)) == width(("a", "Settled", 99)) > width(*((f"b{n}", "Settled", 2) for n in range(30)))
    low, high = rating([], NOW)["range"]
    assert low < 47.5 < high
    assert rating([], NOW, verified=True)["range"] == (low + 5, high + 5)


# -- what the chain shows ---------------------------------------------------------------------------
@pytest.fixture
def town(fair):  # noqa: F811
    """Alice and bob sell; both can buy, too, and so can carol."""
    fair.alice.publish()
    fair.bob.publish()
    fair.people = {"alice": (fair.alice.chain, fair.alice.home), "bob": (fair.bob.chain, fair.bob.home), "buyer": (fair.chain, fair.home)}
    for name in ("alice", "bob", "carol"):
        key = load_or_create_key(fair.tmp / name)
        devchain.faucet(fair.rpc, fair.deployment, key.address, START)
        fair.people.setdefault(name, (Chain(fair.rpc, fair.deployment, key).market(), fair.tmp / name))

    def trade(who, seller, end="confirm"):
        chain, home = fair.people[who]
        buyer, listed = BuyerService(chain, home / "buys", client=fair.router), entry(fair, f"{seller.address}/chat")
        offer = buyer.request_offer(listed.listing.url, PRICE, listed.seller)
        trading.check_against_listing(offer, listed)
        order = buyer.fund(listed.listing.url, offer, "hello", 32).order_id
        buyer.collect(buyer.load(order))
        buyer.close(end, order)
        return order

    def send(who, to):
        chain, _ = fair.people[who]
        chain._send(chain.token.functions.transfer(fair.people[to][0].account.address, 5))

    fair.trade, fair.send = trade, send
    fair.addr = lambda who: fair.people[who][0].account.address
    fair.links = lambda *files, reviewers=(): comparison.History(fair.chain, fair.chain.height(), reviewers, files).links
    fair.why = lambda *files, trust=None: review.review(fair.chain, f"{fair.alice.address}/chat", trust=trust, evidence=files)
    return fair


def test_only_what_the_seller_did_itself_is_a_link(town):
    alice = town.alice.address
    for who in ("buyer", "bob", "carol"):
        town.trade(who, town.alice)
    # Nobody can hang a link on alice: neither by paying her, nor by paying her customer.
    town.send("carol", "alice")
    town.send("carol", "buyer")
    assert town.links().of(alice) == {}
    before = town.why()
    assert before["counting"]["linked"]["customers"] == "0" and "linked" not in before["findings"]
    town.trade("alice", town.bob)
    assert town.links().of(alice) == {town.addr("bob"): (BOUGHT,)} and town.links().of(town.bob.address) == {alice: (BOUGHT,)}
    town.send("alice", "carol")
    assert town.links().of(alice) == {town.addr("bob"): (BOUGHT,), town.addr("carol"): (SENT,)}
    after = town.why()
    assert after["score"]["now"] < before["score"]["now"] and after["counting"]["earlier_rule"]["score"] == before["counting"]["earlier_rule"]["score"]
    assert after["counting"]["linked"]["reasons"] == [BOUGHT, SENT] and after["counting"]["linked"]["orders"] == "1-19"
    assert "linked" in after["findings"] and after["fraud"] == "never decided here"
    assert not any(town.addr(who).lower() in texts(after) for who in ("buyer", "bob", "carol")), "no customer is named"
    row = next(r for r in comparison.compare(town.chain)["rows"] if r["node"].startswith(alice))
    assert row["score"] == after["score"]["now"] and row["score_rule"] == 2 and row["range"] == after["counting"]["range"]


def test_orders_outside_the_market_link_as_well(town):
    """Without a fee, trading back would otherwise be free and unseen."""
    town.trade("bob", town.alice)
    chain = town.people["alice"][0].direct()
    offer = seller_offer(town, chain)
    assert town.links().of(town.alice.address) == {}, "a price that was only asked for is no link"
    chain.approve(offer.quote.amount)
    chain.fund_offer(offer)
    assert town.links().of(town.alice.address) == {}, "not finished"
    order = digest(offer.quote, chain.deployment.escrow)
    town.people["bob"][0].direct().deliver(order, "0x" + "11" * 32)
    chain.close("confirm", order)
    assert town.links().of(town.alice.address) == {town.addr("bob"): (BOUGHT,)}


def seller_offer(town, chain):
    """An offer by bob to alice under the contract without a fee."""
    quote = Quote(buyer=chain.account.address, seller=town.bob.address, token=chain.deployment.token, amount=1000, termsHash="0x" + "22" * 32,
                  expiresAt=chain.block_time() + 100, deliveryWindow=60, reviewWindow=60, nonce=new_salt())
    return SimpleNamespace(quote=quote, signature=sign(quote, chain.deployment.escrow, town.people["bob"][0].account))


def test_a_gift_does_not_silence_a_rejection(town):
    town.trade("buyer", town.alice, "reject")
    before = town.why()
    town.send("alice", "buyer")
    after = town.why()
    assert after["score"] == before["score"] and after["score"]["now"] < 47.5 and after["rejections"]["count"] == 1


# -- a link that says nothing -----------------------------------------------------------------------
@pytest.fixture
def linked(town):
    town.trade("bob", town.alice)
    town.trade("bob", town.alice)
    town.trade("alice", town.bob)
    for name in ("rita", "ron", "eve"):
        key = load_or_create_key(town.tmp / name)
        town.people[name] = Chain(town.rpc, town.deployment, key).market(), town.tmp / name
    town.trust = Trust(environment="test", reviewers=[town.addr("rita"), town.addr("ron")])
    town.say = lambda who, independent=True, before=None: state(
        town.chain, town.people[who][0].account, town.alice.address, town.addr("bob"), independent, before)
    return town


def test_a_reviewer_puts_it_right_and_every_word_stays(linked):
    before = linked.why(trust=linked.trust)
    assert before["score"]["now"] == 47.5 and "linked" in before["findings"]
    said = linked.say("rita")
    after = linked.why(said, trust=linked.trust)
    assert after["score"]["now"] > 47.5 and "linked" not in after["findings"]
    kept = after["counting"]["linked"]
    assert kept["customers"] == "1-9" and kept["reviewed"] == {"independent": "1-9"} and [s["independent"] for s in kept["statements"]] == [True]
    # For somebody who does not trust her, nothing has changed.
    assert linked.why(said)["score"] == linked.why(said, trust=Trust(environment="test", reviewers=[linked.addr("ron")]))["score"] == before["score"]
    linked.advance(5)
    back = linked.say("rita", False, said)
    for files in ((back,), (said, back), (back, said)):
        again = linked.why(*files, trust=linked.trust)
        assert again["score"] == before["score"] and [s["independent"] for s in again["counting"]["linked"]["statements"]] == [True, False]


def test_reviewers_who_disagree_put_nothing_right(linked):
    said = linked.say("ron", False, linked.say("rita"))
    found = linked.why(said, trust=linked.trust)
    assert found["score"]["now"] == 47.5 and found["counting"]["linked"]["reviewed"] == {"reviewers disagree": "1-9"}


def test_statements_that_do_not_count(linked):
    good = linked.say("rita").independence[0]
    everybody = Trust(environment="test", reviewers=[linked.addr(n) for n in ("rita", "alice", "bob")])
    verdict = lambda *made: linked.links(Evidence(version=3, hours=(), independence=made), reviewers=everybody.reviewers).verdict(  # noqa: E731
        linked.alice.address, linked.addr("bob"))
    assert verdict(good) == "independent"
    other = SignedIndependence(independence=good.independence.model_copy(update={"independent": 0}), signature=good.signature)
    assert verdict(other) is None, "the signature is of something else"
    for who in ("alice", "bob"):  # neither of the two is a reviewer, even if somebody trusts them
        with pytest.raises(ChainError):
            linked.say(who)
        said = good.independence.model_copy(update={"reviewer": linked.addr(who)})
        assert verdict(SignedIndependence(independence=said, signature=sign(
            said, linked.deployment.market, linked.people[who][0].account))) is None
    late = good.independence.model_copy(update={"issuedAt": good.independence.issuedAt + 10_000})
    assert verdict(SignedIndependence(independence=late, signature=sign(
        late, linked.deployment.market, linked.people["rita"][0].account))) is None
    assert pair(linked.alice.address, linked.addr("bob")) != pair(linked.addr("bob"), linked.alice.address)


def test_the_file_is_kept_whole_by_other_commands(linked):
    said = linked.say("rita")
    assert json.loads(said.model_dump_json())["version"] == 3 and Evidence.model_validate_json(said.model_dump_json()) == said
    with pytest.raises(ValueError):
        Evidence(version=2, hours=(), independence=said.independence)
    for version in (1, 2):
        assert "independence" not in json.loads(Evidence(version=version, hours=()).model_dump_json()), "earlier programs can read it"


def test_a_correction_and_an_objection_leave_the_statement_in_the_file(desk):  # noqa: F811
    counted, other = desk.made(2.3), Account.create()
    said = state(desk.chain, Account.create(), desk.alice.address, other.address, True, counted)
    assert said.hours == counted.hours and counted.version == 1
    fixed = desk.correct(said)
    assert (fixed.version, fixed.independence) == (3, said.independence) and len(fixed.corrections) == 3
    source, reason, out, file = (desk.tmp / n for n in ("said.json", "why.txt", "out.json", "d.json"))
    source.write_text(said.model_dump_json(), encoding="utf-8")
    reason.write_text("made up", encoding="utf-8")
    desk.deployment.save(file)
    run = CliRunner().invoke(cli.app, ["market", "object", "--reason", "1", "--text-file", str(reason), "--evidence", str(source), "--out", str(out),
                                       "--home", str(desk.alice.home), "--rpc", desk.rpc, "--deployment", str(file)])
    assert run.exit_code == 0, run.output
    assert Evidence.load(out).independence == said.independence and Evidence.load(out).objections


def test_reviewer_and_reader_at_the_command_line(linked):
    file, trust, out = linked.tmp / "d.json", linked.tmp / "trust.toml", linked.tmp / "said.json"
    linked.deployment.save(file)
    trust.write_text(f'environment = "test"\nreviewers = ["{linked.addr("rita")}"]\n', encoding="utf-8")
    where = ["--rpc", linked.rpc, "--deployment", str(file)]
    run = lambda *args: CliRunner().invoke(cli.app, ["market", *args, *where])  # noqa: E731
    made = run("independent", linked.alice.address, linked.addr("bob").lower(), "--out", str(out), "--home", str(linked.tmp / "rita"))
    assert made.exit_code == 0, made.output
    read = run("review", f"{linked.alice.address}/chat", "--verifiers", str(trust), "--evidence", str(out))
    said = json.loads(read.output)
    assert said["score"]["now"] > 47.5 and linked.addr("bob") not in read.output
    listed = json.loads(run("list", "--unchecked", "--verifiers", str(trust), "--evidence", str(out)).output)["listings"]
    assert next(e["score"] for e in listed if e["listing"].startswith(linked.alice.address)) == said["score"]["now"]
    assert run("independent", "nobody", linked.addr("bob"), "--out", str(linked.tmp / "x.json")).exit_code != 0


# -- mistakes in both directions --------------------------------------------------------------------
@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("rating_guard", ROOT / "scripts/rating_guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_published_mistakes_can_be_made_again(guard):
    kept = json.loads((ROOT / "docs/results/rating-guard.json").read_text(encoding="utf-8"))
    assert set(guard.DEVELOPMENT).isdisjoint(guard.TEST) and kept["seeds"]["test"] == [guard.TEST[0], guard.TEST[-1]]
    assert kept["rules"]["rule_2"] == vars(RULES[RULE]) and RULES[RULE] in guard.GRID
    found = guard.run(guard.TEST, {"rule_1": RULES[1], "rule_2": RULES[2]})
    for name, by in found.items():
        for rule, result in by.items():
            assert kept["scenarios"][name][rule] == result, (name, rule)


def test_what_the_rule_stops_and_what_it_can_not(guard):
    found = guard.run(range(2_000_000, 2_000_100), {"old": RULES[1], "new": RULES[2]})
    rate = lambda name, rule: found[name][rule]["rate"]  # noqa: E731
    assert all(rate(name, "old") > 0.9 and rate(name, "new") < 0.05 for name in ("self_buying", "mutual_ring"))
    assert all(rate(name, "new") <= 0.05 for name in guard.HONEST)
    assert rate("many_fresh", "new") > 0.9, "new addresses paid through a third one look like customers; the documents say so"
