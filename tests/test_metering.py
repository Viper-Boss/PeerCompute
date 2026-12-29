"""Statements of made-up meters: who said it, when, about what; and that nobody walks away from one."""

import json

import pytest
from eth_account import Account
from test_integration import check_page, measured  # noqa: F401
from test_market import fair  # noqa: F401
from test_nodes import CARD, farm  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, comparison, metering, nodes
from peercompute import market as trading
from peercompute.evidence import HOUR
from peercompute.metering import Evidence, Generated, outputs_digest
from peercompute.protocol import sign
from peercompute.worldid import ENVIRONMENTS, Trust


@pytest.fixture
def lab(measured):  # noqa: F811
    lab = measured
    lab.meter = Account.create()
    lab.trust = Trust(environment="test", meters=[lab.meter.address])
    lab.registry = lab.deployment.nodes
    lab.configs = lambda: trading.pool_configs(lab.nodes, lab.nodes.height())
    lab.pool = lab.nodes.node(lab.id).pool

    def made(times, hours=3, account=None, pool=None):
        return metering.simulate(lab.configs(), pool or lab.pool, times, hours, lab.chain.block_time(), lab.registry,
                                 account or lab.meter)

    def compared(*files, trust=lab.trust):
        report = comparison.compare(lab.chain, trust=trust, evidence=files)
        return {row["node"].split("/")[1]: row for row in report["rows"]}, report["evidence"]

    def signed(record, account=None, **changes):
        """The same record with other contents, properly signed again."""
        account, outputs = account or lab.meter, changes.pop("outputs", record.outputs)
        said = record.statement.model_copy(update={"meter": account.address, "outputs": outputs_digest(outputs), **changes})
        return metering.SignedHour(statement=said, outputs=outputs, signature=sign(said, lab.registry, account))

    lab.made, lab.compared, lab.signed = made, compared, signed
    return lab


# -- normal, too much, missing ----------------------------------------------------------------------
@pytest.mark.parametrize("times, hours, factor, above", [
    (0.8, 24, 1.0, 0), (1.2, 3, 1.0, 3), (2.3, 2, 1.0, 2), (1.6, 3, 0.6, 3), (2.3, 3, 0.35, 3)])
def test_score_follows_the_measurement_and_shows_why(lab, times, hours, factor, above):
    rows, account = lab.compared(lab.made(times, hours))
    row, why = rows["chat"], rows["chat"]["evidence"]
    assert row["risk"]["factor"] == why["factor"] == factor and why["complete_hours"] == hours
    assert [h["ratio"] for h in why["above_capacity"]] == [times] * above
    assert all(h["hour"] % HOUR == 0 for h in why["above_capacity"])
    assert (why["score_before"], why["score_after"], row["score"]) == (47.5, round(47.5 * factor, 1), round(47.5 * factor, 1))
    assert account == {"environment": "test", "simulated": True, "meters": 1, "used": hours, "ignored": {}}
    assert why["simulated"] is True, "a made-up measurement never looks real"


def test_nothing_known_changes_nothing(lab):
    for files, trust in (((), lab.trust), ((lab.made(3),), None),
                         ((lab.made(3),), Trust(environment="test", verifiers=[lab.meter.address]))):
        rows, account = lab.compared(*files, trust=trust)
        assert rows["chat"]["score"] == 47.5 and rows["chat"]["evidence"]["status"] == "unknown"
        assert rows["chat"]["evidence"]["complete_hours"] == 0
        assert account is None or (account["used"] == 0 and sum(account["ignored"].values()) == 3)


# -- who, when, what --------------------------------------------------------------------------------
def test_statements_that_do_not_count(lab):
    good = lab.made(3, 4)
    first, now = good.hours[0], lab.chain.block_time()
    last = now // HOUR * HOUR
    other = Account.create()
    forged = first.model_copy(update={"signature": lab.signed(first, other).signature})
    inflated = first.model_copy(update={"outputs": tuple(
        o.model_copy(update={"tokens": o.tokens * 9}) for o in first.outputs)})
    for reason, record in {
        "meter not trusted": lab.signed(first, other),
        "other environment": lab.signed(first, environment=ENVIRONMENTS.index("production")),
        "bad signature": forged,
        "content changed": inflated,
        "stated before the hour was over, or in the future": lab.signed(first, issuedAt=first.statement.hour + HOUR - 1),
    }.items():
        assert lab.compared(Evidence(hours=(record,)))[1]["ignored"] == {reason: 1}, reason
    for hour in (last, last - 25 * HOUR, first.statement.hour + 60):
        assert lab.compared(Evidence(hours=(lab.signed(first, hour=hour, issuedAt=now),)))[1]["ignored"] == {
            "not one of the last 24 complete hours": 1}
    assert lab.compared(Evidence(hours=(lab.signed(first, issuedAt=now + 10**6),)))[1]["used"] == 0
    for change in ({"config": "0x" + "11" * 32}, {"workload": "0x" + "11" * 32}, {"pool": "0x" + "11" * 32},
                   {"hour": first.statement.hour + HOUR}):
        assert lab.compared(Evidence(hours=(lab.signed(first, **change),)))[1]["ignored"] == {
            "does not fit what was declared at that time": 1}


def test_another_chain_or_contract_does_not_count(lab):
    record = lab.made(3, 1).hours[0]
    elsewhere = record.model_copy(update={"signature": sign(record.statement, lab.deployment.escrow, lab.meter)})
    assert lab.compared(Evidence(hours=(elsewhere,)))[1]["ignored"] == {"bad signature": 1}


def test_real_and_made_up_never_mix(lab):
    """The test meter cannot get into a real buyer's view, whatever it signs."""
    real = Trust(environment="production", meters=[lab.meter.address])
    rows, account = lab.compared(lab.made(3), trust=real)
    assert account["used"] == 0 and account["ignored"] == {"other environment": 3} and rows["chat"]["score"] == 47.5
    assert set(json.loads(lab.made(3).model_dump_json())["hours"][0]["statement"]) >= {"environment"}


# -- once -------------------------------------------------------------------------------------------
def test_repetition_does_not_add_up(lab):
    made = lab.made(0.9)
    colleague = Account.create()
    trust = Trust(environment="test", meters=[lab.meter.address, colleague.address])
    again = lab.made(0.9, account=colleague)
    rows, account = lab.compared(made, made, again, trust=trust)
    assert rows["chat"]["evidence"]["complete_hours"] == 3 and rows["chat"]["evidence"]["above_capacity"] == []
    assert account["used"] == 3 and account["ignored"] == {"repeated": 6} and account["meters"] == 2


def test_disagreement_is_unknown(lab):
    """Two statements about the same hour: nobody here can tell which one is right."""
    rows, _ = lab.compared(lab.made(3), lab.made(0.5))
    assert rows["chat"]["evidence"]["complete_hours"] == 0 and rows["chat"]["score"] == 47.5


def test_same_output_counts_once(lab):
    records = lab.made(0.9).hours
    [piece] = records[0].outputs
    twice = lab.signed(records[0], outputs=(piece, piece))
    rows, _ = lab.compared(Evidence(hours=(twice, *records[1:])))
    assert rows["chat"]["evidence"]["complete_hours"] == 3 and rows["chat"]["evidence"]["above_capacity"] == []
    cached = lab.signed(records[0], outputs=(piece, Generated(
        node=piece.node, key="0x" + "77" * 32, at=piece.at, tokens=10**9, cached=True)))
    rows, _ = lab.compared(Evidence(hours=(cached, *records[1:])))
    assert rows["chat"]["evidence"]["above_capacity"] == [], "an answer from a cache is no computation"


def test_output_cannot_belong_to_two_pools(lab):
    other = lab.seller("bob", 9031, node={**CARD, "id": "other", "pool": "rig-9"})
    other.publish()
    lab.advance(4 * HOUR)
    lab.node.publish()
    other.publish()
    mine = lab.made(3)
    [pool] = {v[-1].pool for v in nodes.read_nodes(lab.nodes).values() if v[0].seller == other.address} - {lab.pool}
    theirs = lab.made(3, pool=pool)
    rows, account = lab.compared(mine, theirs)
    assert account["used"] == 6
    copied = tuple(lab.signed(t, outputs=tuple(o.model_copy(update={"key": m.outputs[0].key}) for o in t.outputs))
                   for t, m in zip(theirs.hours, mine.hours, strict=True))
    rows, account = lab.compared(mine, Evidence(hours=copied))
    assert account["used"] == 0 and account["ignored"] == {"claimed for two pools": 6}


# -- walking away -----------------------------------------------------------------------------------
def test_shared_pool_counts_for_all_its_nodes(lab):
    lab.seller("alice", 9032, node={**CARD, "id": "node-2"}).publish(name="twin")
    rows, _ = lab.compared(lab.made(3))
    assert {name: r["risk"]["factor"] for name, r in rows.items()} == {"chat": 0.35, "twin": 0.35}


def test_new_name_configuration_or_pool_do_not_help(lab):
    evidence = lab.made(3)
    lab.node.publish(name="fresh")
    config = lab.reconfigure(gpu_count=64)
    trading.publish(lab.node.chain, trading.listing_from(config, "chat", lab.node.chain), 3600)
    rows, _ = lab.compared(evidence)
    assert rows["chat"]["risk"]["factor"] == 0.35 and "fresh" not in rows, "the old listing names an old configuration"
    moved = config.model_copy(update={"node": config.node.model_copy(update={"pool": "clean-rig"})})
    nodes.register(lab.node.chain, moved)
    trading.publish(lab.node.chain, trading.listing_from(moved, "clean", lab.node.chain), 3600)
    lab.alice.publish(name="plain")
    rows, _ = lab.compared(evidence)
    why = rows["clean"]["evidence"]
    assert rows["clean"]["risk"]["factor"] == 0.35 and why["earlier_pool"] and why["pool"] == lab.pool
    assert rows["clean"]["hardware"]["pool"] != lab.pool
    assert rows["plain"]["risk"]["factor"] == 1 and rows["plain"]["signals"] == ["other_pool"], "a hint, not a guess"
    assert rows["clean"]["signals"] == []


def test_contradicting_declarations_are_pointed_out(lab):
    """They make a measurement impossible from then on, but not what was measured before, and not silently."""
    evidence = lab.made(3)
    assert lab.compared()[0]["chat"]["signals"] == []
    lab.seller("alice", 9033, node={**CARD, "id": "node-2", "gpu_count": 7})
    rows, _ = lab.compared(evidence)
    assert rows["chat"]["signals"] == ["contradictory_pool"] and rows["chat"]["risk"]["factor"] == 0.35


def test_it_is_over_after_a_day(lab):
    evidence = lab.made(3)
    lab.advance(25 * HOUR)
    lab.node.publish()
    rows, account = lab.compared(evidence)
    assert rows["chat"]["risk"]["factor"] == 1 and account["ignored"] == {"not one of the last 24 complete hours": 3}


# -- the commands -----------------------------------------------------------------------------------
def test_commands_and_page(lab):
    lab.deployment.save(lab.tmp / "deployment.json")
    there = ["--rpc", lab.rpc, "--deployment", str(lab.tmp / "deployment.json")]
    home, file, trust = lab.tmp / "meter", lab.tmp / "evidence.json", lab.tmp / "trust.toml"

    def run(*parts, code=0):
        done = CliRunner().invoke(cli.app, list(map(str, parts)))
        assert done.exit_code == code, done.output
        return done.stdout

    address = run("meter", "address", "--home", home).strip()
    trust.write_text(f'environment = "test"\nmeters = ["{address}"]\n', encoding="utf-8")
    said = run("meter", "simulate", lab.id, "--times", 2.3, "--out", file, "--home", home, *there)
    assert "SIMULATED" in said
    options = ["--verifiers", trust, "--evidence", file, *there]
    listed = json.loads(run("market", "list", "--unchecked", *options))
    row = json.loads(run("market", "compare", *options))["rows"][0]
    assert listed["listings"][0]["score"] == row["score"] == 16.6
    assert listed["listings"][0]["capacity_evidence"]["above_capacity"] == row["evidence"]["above_capacity"]
    run("market", "compare", "--evidence", file, *there, code=2)
    page = lab.tmp / "page.html"
    run("market", "compare", "--html", page, *options)
    text = page.read_text(encoding="utf-8")
    assert '"simulated":true' in text and address not in text
    check_page(page)
    bad = lab.tmp / "bad.json"
    bad.write_text('{"version":1,"hours":[],"buyer":"x"}', encoding="utf-8")
    assert CliRunner().invoke(cli.app, ["market", "list", "--verifiers", str(trust), "--evidence", str(bad), *there]).exit_code
