"""Nodes, certifications, shared hardware and evidence as the buyer's comparison shows them, and the last look
before paying. Made-up persons, measurements and models on a new test chain."""

import json
import subprocess
from collections import defaultdict
from pathlib import Path

import pytest
from conftest import PRICE, START
from test_market import fair  # noqa: F401
from test_nodes import CARD, farm  # noqa: F401
from test_worldid import HIGH, LOW, town  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, comparison, nodes
from peercompute import market as trading
from peercompute.buyer import BuyerError, BuyerService
from peercompute.evidence import HOUR, Chunk, ReviewedHour
from peercompute.insights import Trade


def names(report):
    return [row["node"].split("/")[0] for row in report["rows"]]


# -- certified first, among those that fit ----------------------------------------------------------
def test_comparison_puts_certified_nodes_first(town):  # noqa: F811
    a, b = town.dear.address, town.cheap.address
    assert names(comparison.compare(town.chain, trust=town.trust)) == [b, a]
    town.certify(town.dear)
    report = comparison.compare(town.chain, town.buyer, trust=town.trust)
    assert names(report) == [a, b]
    first, second = report["rows"]
    assert first["identity_mode"] == "mock" and first["identity_status"] == "certified", "a simulation never looks real"
    assert first["score"] == second["score"] + 5 and second["identity_mode"] is None
    assert names(comparison.compare(town.chain, trust=town.trust, max_price=LOW)) == [b]
    assert names(comparison.compare(town.chain)) == [b, a], "whoever trusts nobody sees no preference"
    town.dear.service.pause()
    report = comparison.compare(town.chain, town.buyer, trust=town.trust)
    assert names(report) == [b, a] and report["rows"][1]["state"] == "paused"
    town.dear.service.resume()
    town.verifier.revoke(town.node(town.dear))
    report = comparison.compare(town.chain, trust=town.trust)
    assert names(report) == [b, a] and report["rows"][1]["identity_status"] == "revoked"
    assert not report["rows"][1]["verified"]


def test_list_and_comparison_agree(town, monkeypatch):  # noqa: F811
    """Also after a bad end: the better score then comes before the lower price."""
    monkeypatch.setattr(cli.httpx, "Client", lambda **_: town.router)
    asker = BuyerService(town.nodes, town.home, client=town.router)
    url = "http://127.0.0.1:9022"
    order = asker.fund(url, asker.request_offer(url, LOW, town.cheap.address), "hello", 32)
    assert asker.collect(order, wait=5).ok
    asker.close("reject", order.order_id)
    town.deployment.save(town.tmp / "deployment.json")
    options = ["--rpc", town.rpc, "--deployment", str(town.tmp / "deployment.json")]
    listed = json.loads(CliRunner().invoke(cli.app, ["market", "list", *options]).stdout)["listings"]
    report = comparison.compare(town.chain, town.buyer)
    assert [e["listing"] for e in listed] == [r["node"] for r in report["rows"]]
    assert names(report) == [town.dear.address, town.cheap.address]
    assert listed[1]["score"] == report["rows"][1]["score"] < 47.5 and listed[0]["score"] is None


# -- history that can be looked up ------------------------------------------------------------------
def test_every_reported_dispute_is_found_on_the_chain(farm):  # noqa: F811
    farm.node.publish()
    orders = {}
    for action in ("reject", "refund"):
        order = farm.buy_node()
        if action == "refund":
            farm.advance(65)
        else:
            assert farm.node_buyer.collect(order, wait=5).ok
        farm.node_buyer.close(action, order.order_id)
        orders[{"reject": "Rejected", "refund": "Refunded"}[action]] = order.order_id
        farm.node.publish()
    [row] = comparison.compare(farm.chain)["rows"]
    assert row["scope"] == "node" and (row["rejections"], row["refunds"]) == (1, 1) and row["weekly"] is None
    bindings = nodes.read_bindings(farm.nodes)
    for event in row["recent_events"]:
        [found] = [e for e in farm.nodes.escrow.events.Closed.get_logs(from_block=event["block"], to_block=event["block"])
                   if e["logIndex"] == event["index"]]
        order_id = "0x" + bytes(found["args"]["orderId"]).hex()
        assert order_id == orders[event["state"]] and bindings[order_id][0].node == farm.id
    farm.deployment.save(farm.tmp / "deployment.json")
    options = ["--rpc", farm.rpc, "--deployment", str(farm.tmp / "deployment.json")]
    history = json.loads(CliRunner().invoke(cli.app, ["buyer", "history", farm.id, *options]).stdout)
    assert history["scope"] == "node"
    assert {(e["block"], e["log_index"]) for e in history["adverse_events"]} == {
        (e["block"], e["index"]) for e in row["recent_events"]}
    shown = json.dumps(row) + json.dumps(history)
    assert farm.address not in shown and not any(i in shown for i in orders.values())


def test_history_refuses_an_order_without_its_node(farm, monkeypatch):  # noqa: F811
    farm.node.publish()
    farm.buy_node()
    monkeypatch.setattr(farm.nodes.escrow.events.Bound, "get_logs", lambda **_: [])
    with pytest.raises(ValueError, match="without its node"):
        comparison.compare(farm.chain)


def test_bad_history_cannot_be_left_behind(farm):  # noqa: F811
    """Neither by a new name, nor by listing without the node."""
    farm.node.publish()
    order = farm.buy_node()
    assert farm.node_buyer.collect(order, wait=5).ok
    farm.node_buyer.close("reject", order.order_id)
    farm.node.publish(name="fresh")
    farm.alice.publish(name="plain")
    rows = {r["node"].split("/")[1]: r for r in comparison.compare(farm.chain)["rows"]}
    assert {n: r["rejections"] for n, r in rows.items()} == {"chat": 1, "fresh": 1, "plain": 1}
    assert rows["chat"]["hardware"]["pool_listings"] == 2, "two names, one card"
    other = farm.seller("alice", 9015, node={**CARD, "id": "node-2"})
    other.publish(name="second")
    [row] = [r for r in comparison.compare(farm.chain)["rows"] if r["node"].endswith("/second")]
    assert row["rejections"] == 0 and row["hardware"]["seller_rejections"] == 1, "shown beside a new node"


def test_small_numbers_stay_hidden_and_cannot_be_subtracted():
    """Volume of a node, and of orders without a node, never overlap. Below the limit there is only `None`."""
    history = object.__new__(comparison.History)

    def trades(kind, count, buyers):
        return [Trade(f"{kind}{i}", str(i % buyers), "Settled", 10, 1000) for i in range(count)]

    node, loose = trades("n", 25, 12), trades("l", 3, 3)
    history.trades = defaultdict(list, {"node": node, "seller": node + loose})
    history.without_node, history.events = {"seller": loose}, defaultdict(list)
    assert history.record("node")["settled"] == 25
    assert "settled" not in history.record("seller", settled=False)
    row = comparison._row("x", "m", 10, 1, history.trades["seller"], [], 1741564800, countable=loose)
    assert row["weekly"] is None and row["settled_percent"] is None
    for few in (trades("a", 19, 19), trades("b", 40, 9)):
        history.trades["few"] = few
        assert history.record("few")["settled"] is None


# -- capacity ---------------------------------------------------------------------------------------
@pytest.fixture
def measured(farm):  # noqa: F811
    """A node that was listed all day, and an independent meter that is made up here."""
    farm.node.publish()
    farm.advance(25 * HOUR)
    farm.node.publish()

    def audit(times, hours, configs=None):
        """`times` the conservative capacity (1.25 x cards x seconds x ceiling) in the last complete hours."""
        found = configs or trading.pool_configs(farm.nodes, farm.nodes.height())
        reviews = []
        for config in sorted(found, key=lambda c: c.start)[-hours:]:
            tokens = round(times * 1.25 * config.cards * (config.end - config.start) * 100)
            [node] = config.listings
            output = Chunk(config.pool, node, config.version, f"{config.start}", config.start, tokens)
            reviews.append(ReviewedHour(config.start // HOUR * HOUR, config, 100.0, frozenset({output})))
        return reviews

    farm.audit = audit
    return farm


@pytest.mark.parametrize("times, hours, factor, band", [
    (0.9, 3, 1.0, "within"), (1.2, 3, 1.0, "above"), (2.5, 2, 1.0, "severe"), (1.5, 3, 0.6, "elevated"), (2, 3, 0.35, "severe"),
])
def test_only_repeated_measured_excess_lowers_the_score(measured, times, hours, factor, band):
    [row] = comparison.compare(measured.chain, reviewed=measured.audit(times, hours))["rows"]
    assert (row["risk"]["factor"], row["risk"]["band"], row["risk"]["status"]) == (factor, band, "partial")
    assert row["score"] == round(row["raw"] * factor, 1)


def test_without_an_independent_meter_capacity_is_unknown(measured, monkeypatch):
    real = measured.buyer.info
    monkeypatch.setattr(measured.buyer, "info", lambda *a, **k: {
        **real(*a, **k), "risk": {"factor": 0.35}, "reviewed": True, "tokens": 10**12})
    [row] = comparison.compare(measured.chain, measured.buyer)["rows"]
    assert row["risk"] == {"hours": None, "peak": None, "status": "unknown", "factor": 1.0, "warning": False, "band": None}
    assert row["hardware"]["declared"]["gpu"] == "Example GPU" and row["load"] == {}


def test_later_declarations_do_not_shake_off_a_measurement(measured):
    before = trading.pool_configs(measured.nodes, measured.nodes.height())
    reviews = measured.audit(3, 5)
    other_model = measured.node.config.terms.model_copy(update={"model": "something else"})
    measured.node.publish(name="more", terms=other_model)
    config = measured.reconfigure(gpu_count=64)
    trading.publish(measured.node.chain, trading.listing_from(config, "chat", measured.node.chain), 3600)
    assert trading.pool_configs(measured.nodes, measured.nodes.height()) == before
    [row] = [r for r in comparison.compare(measured.chain, reviewed=reviews)["rows"] if r["node"].endswith("/chat")]
    assert row["risk"]["factor"] == 0.35 and row["hardware"]["configuration"] == 2


def test_change_within_an_hour_is_measured_in_pieces(measured):
    measured.reconfigure(gpu_count=8)
    measured.advance(HOUR)
    found = sorted(trading.pool_configs(measured.nodes, measured.nodes.height()), key=lambda c: c.start)
    old, new = found[-2:]
    assert old.end == new.start and (old.cards, new.cards) == (2, 8) and (new.end - old.start) == HOUR
    assert old.version != new.version and new.profile == "", "nothing was offered with it, so no benchmark fits"


def test_nodes_that_contradict_each_other_are_not_judged(measured):
    reviews = measured.audit(3, 5)
    measured.seller("alice", 9016, node={**CARD, "id": "node-2", "gpu_count": 7})
    measured.advance(3 * HOUR)
    measured.node.publish()
    found = trading.pool_configs(measured.nodes, measured.nodes.height())
    assert max(c.end for c in found) <= measured.chain.block_time() - 3 * HOUR + 60, "nothing since the contradiction"
    assert reviews


def test_other_listings_of_a_flagged_seller_say_so(measured):
    measured.alice.publish(name="plain")
    measured.bob.publish()
    rows = {r["node"]: r for r in comparison.compare(measured.chain, reviewed=measured.audit(3, 3))["rows"]}
    a, b = measured.alice.address, measured.bob.address
    assert rows[f"{a}/plain"]["signals"] == ["other_pool"] and rows[f"{a}/plain"]["risk"]["factor"] == 1
    assert rows[f"{a}/chat"]["signals"] == [] and rows[f"{b}/chat"]["signals"] == []


# -- shared hardware --------------------------------------------------------------------------------
@pytest.fixture
def sharing(farm, tmp_path):  # noqa: F811
    shared = {**CARD, "pool_folder": str(tmp_path / "pool")}
    farm.one = farm.seller("alice", 9013, node={**shared, "id": "one"})
    farm.two = farm.seller("alice", 9014, node={**shared, "id": "two"})
    for number, node in (("one", farm.one), ("two", farm.two)):
        node.service.config.server.publish_load = True
        node.publish(name=number)
    return farm


def test_work_of_one_node_makes_the_other_busy(sharing):
    states = lambda: {r["node"].split("/")[1]: r for r in comparison.compare(sharing.chain, sharing.node_buyer)["rows"]}  # noqa: E731
    before = states()
    assert {r["state"] for r in before.values()} == {"available"}
    assert before["one"]["load"]["pool"] == {"slots": 1, "running": 0, "reserved": 0}
    assert {r["hardware"]["pool_listings"] for r in before.values()} == {2}
    ticket = sharing.one.service._slots.acquire(32, "work")
    during = states()
    assert {r["state"] for r in during.values()} == {"busy"}
    assert during["two"]["load"]["running"] == 0 and during["two"]["load"]["pool"] == {"slots": 1, "running": 1, "reserved": 0}
    assert "retry_after_s" not in during["two"]["load"], "nobody knows when the other node is done"
    sharing.one.service._slots.release(ticket)
    assert {r["state"] for r in states().values()} == {"available"}


@pytest.mark.parametrize("bad", [{"slots": 1}, {"slots": 1, "running": 2}, {"slots": 1, "running": 1}, "x", {"slots": True, "running": 0}])
def test_impossible_pool_reports_are_dropped(bad):
    load = {"slots": 1, "running": 0, "queued": 0, "observed_at": 100}
    good = {"slots": 2, "running": 1, "buyer": "never show"}
    assert comparison.workload({"load": {**load, "pool": good}, "can_start": True}, 100, 1)["pool"] == {"slots": 2, "running": 1, "reserved": 0}
    assert comparison.workload({"load": {**load, "pool": bad}, "can_start": True}, 100, 1) == {}


# -- the last look before paying --------------------------------------------------------------------
def buy_after(place, change, monkeypatch, *, late=False):
    """`market buy` for a node, while something changes after the buyer agreed, or after the authorisation."""
    changed = []

    def once(*_, **__):
        if not changed:
            changed.append(change())
        return True

    monkeypatch.setattr(cli.httpx, "Client", lambda **_: place.router)
    if late:
        original = cli.MarketChain.approve
        monkeypatch.setattr(cli.MarketChain, "approve", lambda chain, amount: (original(chain, amount), once())[0])
    monkeypatch.setattr(cli.typer, "confirm", (lambda *_, **__: True) if late else once)
    place.deployment.save(place.tmp / "deployment.json")
    done = CliRunner().invoke(cli.app, [
        "market", "buy", f"{place.alice.address}/two", "--revision", "1", "--max-spend", str(PRICE), "--prompt", "x",
        "--max-tokens", "16", "--home", str(place.home), "--rpc", place.rpc, "--deployment",
        str(place.tmp / "deployment.json")])
    assert changed, done.output
    return done


@pytest.mark.parametrize("change, late", [
    ("configuration", False), ("configuration", True), ("other node busy", False), ("withdrawn", False), ("withdrawn", True)])
def test_nothing_is_paid_after_a_change(sharing, monkeypatch, change, late):
    def configuration():
        config = sharing.two.config
        nodes.register(sharing.two.chain, config.model_copy(update={"node": config.node.model_copy(update={"gpu_count": 1})}))

    done = buy_after(sharing, {
        "configuration": configuration, "other node busy": lambda: sharing.one.service._slots.acquire(32, "work"),
        "withdrawn": lambda: sharing.two.chain.withdraw(trading.service_id("two"), 2)}[change], monkeypatch, late=late)
    assert done.exit_code == 1 and isinstance(done.exception, BuyerError), done.output
    assert ("allowance can remain" in str(done.exception)) is late
    assert sharing.chain.balance(sharing.address) == START and sharing.two.backend.calls == 0
    assert sharing.chain.w3.eth.get_transaction_count(sharing.address) == late


def test_reserved_slot_cannot_be_taken_after_the_authorisation(sharing, monkeypatch):
    taken = []
    done = buy_after(sharing, lambda: taken.append(sharing.one.service._slots.acquire(32, "work")), monkeypatch, late=True)
    assert taken == [None] and done.exit_code == 0 and sharing.two.backend.calls == 1, done.output


def test_unchanged_node_is_bought(sharing, monkeypatch):
    done = buy_after(sharing, lambda: None, monkeypatch)
    assert done.exit_code == 0 and sharing.two.backend.calls == 1, done.output
    assert '"ttft_ms": null' in done.output, "not measured, so not claimed"


# -- the page ---------------------------------------------------------------------------------------
def test_page_of_the_demo_works(tmp_path):
    page = tmp_path / "demo.html"
    assert CliRunner().invoke(cli.app, ["market", "compare", "--demo", "--html", str(page)]).exit_code == 0
    check_page(page)


def check_page(page):
    script = Path(__file__).with_name("test_comparison_ui.cjs")
    checked = subprocess.run(["node", str(script), str(page)], capture_output=True, encoding="utf-8", timeout=60)
    assert checked.returncode == 0, checked.stderr


def test_page_of_real_data_works_offline(town):  # noqa: F811
    town.certify(town.dear)
    town.deployment.save(town.tmp / "deployment.json")
    trust, page = town.tmp / "trust.toml", town.tmp / "page.html"
    trust.write_text(f'environment = "test"\nverifiers = ["{town.verifier.address}"]\n', encoding="utf-8")
    done = CliRunner().invoke(cli.app, ["market", "compare", "--verifiers", str(trust), "--html", str(page), "--rpc", town.rpc,
                                        "--deployment", str(town.tmp / "deployment.json")])
    assert done.exit_code == 0, done.output
    text = page.read_text(encoding="utf-8")
    assert '"identity_mode":"mock"' in text and '"identity_mode":"verified"' not in text and "http://" not in text
    assert town.address not in text and str(HIGH) in text
    check_page(page)
