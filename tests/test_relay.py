"""The simulated passing on of listings in the buyer's hall and at the seller, up to the payment."""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from test_console import Desk
from test_discovery import ESCROW, FLEET, GATE, SELLER, VIEW, listing, net  # noqa: F401
from test_hall import KEY, PORT, Page, payments, sent
from test_market import FEE, NET, fair  # noqa: F401
from test_nodes import CARD

from peercompute import comparison, devchain, webui
from peercompute import market as trading
from peercompute.api import Wish
from peercompute.buyer import BuyerError
from peercompute.config import ProviderConfig
from peercompute.discovery import FRESH, LONGEST, Announcement, Peer, announce, best, capacity
from peercompute.fleet import SimulatedFleet
from peercompute.hall import Hall, hall_app
from peercompute.performance import summary
from peercompute.provider import ProviderService
from peercompute.relay import LOOK_AGAIN, Relay
from peercompute.store import Store

OTHER_MARKET = "0x" + "22" * 20


# -- what a peer keeps -------------------------------------------------------------------------------
def test_nothing_comes_back_after_a_restart(net, tmp_path):  # noqa: F811
    wall, path = lambda: net.clock.now, tmp_path / "peer.sqlite"
    first, old = Peer(ESCROW, wall=wall, path=path), net.say(1)
    first.take(old)
    first.take(net.say(2, withdrawn=True))
    twin = net.say(1, gate=GATE.address, said=listing(name="b"))
    first.take(twin)
    first.take(net.say(1, {**VIEW, "free": 2}, said=listing(name="b")))
    first.close()
    again = Peer(ESCROW, wall=wall, path=path)
    assert again.take(old) == "older than known" and again.take(twin) == "known"
    board = [*net.board, trading.Entry(SELLER.address, b"b", 1, "active", listing=listing(name="b"))]
    assert {(r["listing"][-1], r["state"], r["may_ask"]) for r in again.view(board)} == {
        ("t", "withdrawn", False), ("b", "contradictory", False)}
    assert again.take(net.say(3)) == "new" and best(again.view(board), net.board[0].ref)["may_ask"]
    again.close()


def test_a_clock_that_is_set_back_revives_nothing(net):  # noqa: F811
    peer = net.peers[0]
    peer.take(net.say(1))
    net.clock.now += LONGEST
    assert peer.view(net.board)[0]["state"] == "expired"
    net.clock.now -= LONGEST - 1
    [row] = peer.view(net.board)
    assert (row["state"], row["free"], row["may_ask"], row["valid_for_s"]) == ("expired", None, False, 0)


def test_a_contradiction_is_passed_on_as_one(net):  # noqa: F811
    net.peers[0].take(net.say(1))
    net.peers[0].take(net.say(1, {**VIEW, "free": 2}))
    net.pass_on()
    assert [r["state"] for p in net.peers for r in p.view(net.board)] == ["contradictory"] * 4
    before = net.peers[3].refused.copy()
    net.pass_on()
    assert net.peers[3].refused == before, "the same two again are no news"


def test_another_market_is_refused(net):  # noqa: F811
    other = listing(market=OTHER_MARKET).to_bytes().decode()
    said = announce(SELLER, OTHER_MARKET, GATE.address, other, 1, VIEW, net.clock.now, FLEET)
    assert net.peers[0].take(said) == "another market"
    both = Peer([ESCROW, OTHER_MARKET], wall=lambda: net.clock.now)
    assert both.take(said) == "new"
    wrong = announce(SELLER, ESCROW, GATE.address, other, 2, VIEW, net.clock.now, FLEET)
    assert both.take(wrong) == "bad signature", "signed for one market, listed in the other"


def test_seats_are_counted_once(net):  # noqa: F811
    peer, names = net.peers[0], ("chat", "code")
    board = [trading.Entry(SELLER.address, n.encode(), 1, "active", listing=listing(name=n)) for n in names]
    for n in names:  # two listings, two gateways each, one fleet
        for gate in (GATE.address, SELLER.address):
            peer.take(net.say(1, gate=gate, said=listing(name=n)))
    rows = peer.view(board)
    assert len(rows) == 4 and capacity(rows) == {"groups": 1, "seats": 2, "free": 1, "unknown_groups": 0}
    net.clock.now += 2
    peer.take(net.say(2, {**VIEW, "free": 0}, gate=GATE.address))
    assert capacity(peer.view(board))["free"] == 0, "the newest statement about these seats decides"
    peer.take(net.say(1, fleet="0x" + 32 * "cc", said=listing(name="else")))
    more = [*board, trading.Entry(SELLER.address, b"e", 1, "active", listing=listing(name="else"))]
    assert capacity(peer.view(more)) == {"groups": 2, "seats": 4, "free": 1, "unknown_groups": 0}
    net.clock.now += FRESH + 1
    assert capacity(peer.view(more)) == {"groups": 0, "seats": 0, "free": 0, "unknown_groups": 2}


# -- in the hall --------------------------------------------------------------------------------------
class Net:
    """Alice, the first to be heard of, is in segment A; bob and the buyer are in B. Both publish how full they are."""

    def __init__(self, fair):  # noqa: F811
        self.fair, self.offset = fair, 0
        for one in (fair.alice, fair.bob):
            one.service.config = one.config.model_copy(update={
                "server": one.config.server.model_copy(update={"publish_load": True})})
        fair.alice.publish()
        fair.bob.publish()
        self.page = Page(fair)
        self.open()

    def open(self):
        hall = self.page.hall
        hall.relay = hall.streams.relay = Relay(self.fair.home, [
            self.fair.deployment.market, self.fair.deployment.node_market], wall=lambda: time.time() + self.offset)
        hall._seen = None
        assert self.relay.side(self.fair.alice.address) == "A" and self.relay.side(self.fair.bob.address) == "B"

    def reopen(self):
        self.page.hall.close()
        self.page = Page(self.fair)
        self.open()

    @property
    def relay(self):
        return self.page.hall.relay

    def pick(self):
        said = self.page.post("pick", {"fresh": True})
        by = {self.fair.alice.address: "alice", self.fair.bob.address: "bob"}
        found = {by[r["node"].split("/")[0]]: r for r in said["rows"]}
        return found, {by[r["node"].split("/")[0]]: r for r in said["excluded"]}, said["relay"]


@pytest.fixture
def halls(fair):  # noqa: F811
    made = Net(fair)
    yield made
    made.page.hall.close()


def test_both_sides_see_the_same_thing_with_its_age(halls, fair):  # noqa: F811
    found, _, whole = halls.pick()
    alice, bob = found["alice"]["relay"], found["bob"]["relay"]
    assert (alice["segment"], alice["relayed"], bob["segment"], bob["relayed"]) == ("A", True, "B", False)
    for one in (alice, bob):
        assert (one["source"], one["state"], one["may_order"], one["seats"], one["free"], one["free_within_s"]) == (
            "statement", "fresh", True, 1, 1, 0)
        assert 0 <= one["age_s"] <= 3 and time.time() - one["at"] < 5 and one["simulated"]
    assert whole["capacity"] == {"groups": 2, "seats": 2, "free": 2, "unknown_groups": 0} and whole["cut"] is False
    assert found["alice"]["measured"] is None and "streaming" not in found["alice"], "unknown, not zero"
    status = fair.alice.service.status()
    [own] = status["announced"]["listings"]
    assert (own["name"], own["revision"], own["free"], own["seats"], own["withdrawn"]) == ("chat", 1, 1, 1, False)
    assert own["at"] == alice["at"]
    assert status["speed"] == {"first_ms_p50": None, "chars_per_s_p50": None, "sampled_until": None, "answers": 0,
                               "simulated": True, "published": False}


def test_a_taken_seat_is_seen_and_an_offer_can_still_be_paid_with_it(halls, fair, monkeypatch):  # noqa: F811
    draft = halls.page.quote()
    monkeypatch.setattr("peercompute.relay.SAY_AGAIN", 0)
    _, out, whole = halls.pick()
    assert (out["alice"]["relay"]["free"], whole["capacity"]["free"]) == (0, 1) and out["alice"]["because"] == "available"
    assert 0 < out["alice"]["relay"]["free_within_s"] <= 61
    order = halls.page.post(f"quotes/{draft['id']}/pay", halls.page.wanted())["order"]
    halls.page.wait(order)
    halls.page.act(order, "confirm")
    assert fair.chain.balance(fair.alice.address) == NET and fair.chain.balance(fair.chain.maintenance) == FEE
    assert payments(fair) == 1


def test_a_cut_stops_new_orders_and_no_old_one(halls, fair):  # noqa: F811
    page = halls.page
    paid, reserved, quoted = page.bought(), page.quote(), None
    page.post(f"quotes/{reserved['id']}/cancel")
    quoted = page.quote()
    count = sent(fair)
    halls.pick()
    assert page.post("relay", {"cut": True})["cut"]
    found, out, whole = halls.pick()
    assert set(found) == {"bob"} and out["alice"]["relay"]["why"] == "cut off"
    assert whole["capacity"] == {"groups": 1, "seats": 1, "free": 1, "unknown_groups": 1} and whole["refused"] == {}
    [check] = [c for c in out["alice"]["checks"] if not c["ok"]]
    assert (check["have"], check["ok"], out["alice"]["unknown"]) == ("cut off", None, True)
    said = page.post(f"quotes/{quoted['id']}/pay", page.wanted(prompt="another question"))
    stop = time.monotonic() + 20
    while (now := page.get("quotes/" + quoted["id"]))["state"] == "paying" and time.monotonic() < stop:
        time.sleep(0.05)
    assert (now["state"], now["may_be_paid"], now["trouble"]["error"]) == ("failed", False, "not_confirmed")
    assert "没有付款" in now["trouble"]["message"] and fair.chain.order(said["order"]).state == "None"
    entry = fair.board()[0][0]
    assert page.post("quotes", {"listing": entry.ref, "revision": 1, "budget": str(PRICE)}, 409)["error"] == "not_confirmed"
    assert (sent(fair), payments(fair)) == (count, 1), "not even an authorisation"
    # The order from before is looked up, shown and settled as always.
    assert next(o for o in page.get("orders")["orders"] if o["order"] == paid)["state"] == "Delivered"
    assert page.get(f"orders/{paid}/answer")["output"] and page.act(paid, "confirm")["state"] == "Settled"
    assert page.post("relay", {"cut": False})["cut"] is False
    found, _, _ = halls.pick()
    assert set(found) == {"alice", "bob"} and found["alice"]["relay"]["may_order"]


def test_a_cut_after_the_reservation_stops_the_reserved_one_too(halls, fair, monkeypatch):  # noqa: F811
    draft, approve = halls.page.quote(), fair.chain.approve
    monkeypatch.setattr(fair.chain, "approve", lambda amount: (approve(amount), halls.relay.set_cut(True))[0])
    halls.page.post(f"quotes/{draft['id']}/pay", halls.page.wanted())
    stop = time.monotonic() + 20
    while (now := halls.page.get("quotes/" + draft["id"]))["state"] == "paying" and time.monotonic() < stop:
        time.sleep(0.05)
    assert now["trouble"]["error"] in ("not_confirmed", "approved_only") and payments(fair) == 0


def test_nothing_passes_the_cut_and_no_seat_is_asked_for(halls, fair, monkeypatch):  # noqa: F811
    monkeypatch.setattr("peercompute.relay.SAY_AGAIN", 0)
    halls.pick()
    draft, asked, service = halls.page.quote(), [], fair.alice.service
    halls.relay.set_cut(True)
    monkeypatch.setattr(service, "reserve", lambda *a: asked.append(a))
    assert halls.page.post(f"quotes/{draft['id']}/reserve", {}, 409)["error"] == "not_confirmed"
    assert asked == [] and payments(fair) == 0
    service.pause()
    [entry] = [e for e in fair.board()[0] if e.seller == fair.alice.address]
    said = {"announcements": [s.model_dump() for s in service.announcer.statements()]}
    [seen] = halls.relay.look([entry], [said])
    assert (seen["free"], seen["may_order"]) == (1, False), "what was known before the cut, and no order for it"
    halls.relay.set_cut(False)
    assert halls.relay.look([entry], [said])[0]["free"] == 0


def test_a_cut_right_before_a_fixed_payment_of_a_program(halls, fair, monkeypatch):  # noqa: F811
    streams, recheck = halls.page.hall.streams, trading.recheck
    halls.pick()
    monkeypatch.setattr("peercompute.api.trading.recheck", lambda *a: (recheck(*a), halls.relay.set_cut(True))[0])
    [entry] = [e for e in fair.board()[0] if e.seller == fair.alice.address]
    job = streams.begin("0123456789abcdef", Wish("a question", max_spend=PRICE, billing="fixed", listing=entry.ref))
    assert job.done.wait(20) and job.trouble.code == "not_confirmed" and payments(fair) == 0


def test_a_replayed_or_reordered_statement_changes_nothing(halls, fair, monkeypatch):  # noqa: F811
    monkeypatch.setattr("peercompute.relay.SAY_AGAIN", 0)
    early = [s.model_dump() for s in fair.alice.service.announcer.statements()]
    halls.pick()
    draft = halls.page.quote()
    halls.pick()
    alice, relay = fair.alice.address, halls.relay
    [entry] = [e for e in fair.board()[0] if e.seller == alice]
    for _ in range(3):
        [seen] = relay.look([entry], [{"announcements": early}])
        assert (seen["state"], seen["free"]) == ("fresh", 0), "the seat is taken, whatever arrives late"
    assert relay.peers["A"].refused == {"older than known": 3}
    halls.reopen()
    [seen] = halls.relay.look([entry], [{"announcements": early * 2}])
    assert seen["free"] == 0, "also after a restart of the hall"
    halls.page.hall._drafts.clear()
    assert draft["state"] == "reserved"


def test_a_withdrawn_listing_is_gone_for_everybody(halls, fair, monkeypatch):  # noqa: F811
    monkeypatch.setattr("peercompute.relay.SAY_AGAIN", 0)
    early = [s.model_dump() for s in fair.alice.service.announcer.statements()]
    [entry] = [e for e in fair.board()[0] if e.seller == fair.alice.address]
    halls.pick()
    fair.alice.chain.withdraw(entry.service, entry.revision + 1)
    fair.alice.service.announcer.look_again()
    late = fair.alice.service.announcer.statements()
    assert [s.beacon.withdrawn for s in late] == [1]
    found, out, whole = halls.pick()
    assert "alice" not in found | out and whole["capacity"]["groups"] == 1
    halls.relay.hear(fair.alice.address, {"announcements": [s.model_dump() for s in late]})
    for _ in range(2):  # somebody who does not know the board yet, and gets the old statement again
        [seen] = halls.relay.look([entry], [{"announcements": early}])
        assert (seen["state"], seen["why"], seen["may_order"], seen["free"]) == ("withdrawn", "withdrawn", False, None)
        halls.reopen()
    fair.alice.publish()
    fair.alice.service.announcer.look_again()
    assert halls.pick()[0]["alice"]["relay"]["may_order"], "listed anew by its owner"


def test_old_and_expired_statements_allow_nothing(halls, fair):  # noqa: F811
    page = halls.page
    halls.pick()
    [entry] = [e for e in fair.board()[0] if e.seller == fair.alice.address]
    kept = [s.model_dump() for s in fair.alice.service.announcer.statements()]
    for halls.offset, why in ((FRESH + 3, "old"), (LONGEST + 3, "expired")):
        [seen] = halls.relay.look([entry], [{"announcements": kept}])
        assert (seen["why"], seen["may_order"]) == (why, False)
        found, out, whole = halls.pick()  # the clock of the hall is ahead of that of the sellers
        assert not found and out["alice"]["relay"]["why"] == why and whole["capacity"]["free"] == 0
        assert page.post("quotes", {"listing": entry.ref, "revision": 1, "budget": str(PRICE)}, 409)["error"] == "not_confirmed"


def test_a_seller_speaks_for_itself_only(halls, fair):  # noqa: F811
    bob = [s.model_dump() for s in fair.bob.service.announcer.statements()]
    [entry] = [e for e in fair.board()[0] if e.seller == fair.bob.address]
    halls.relay.hear(fair.alice.address, {"announcements": [*bob, {"beacon": 1}, "x"]})
    [seen] = halls.relay.look([entry], [{"announcements": []}])
    assert (seen["why"], halls.relay.unreadable) == ("no statement", 3)
    for odd in ("x", 5, {"a": 1}):
        [seen] = halls.relay.look([entry], [{"announcements": odd}])
        assert not seen["may_order"]


def test_a_changed_price_needs_a_new_statement(halls, fair):  # noqa: F811
    halls.pick()
    early = [s.model_dump() for s in fair.alice.service.announcer.statements()]
    fair.alice.publish(price=PRICE + 5)
    [entry] = [e for e in fair.board()[0] if e.seller == fair.alice.address]
    [seen] = halls.relay.look([entry], [{"announcements": early}], fair.board()[0])
    assert (seen["why"], seen["free"]) == ("not listed", None)


# -- earlier versions, other markets, several machines --------------------------------------------------
def test_an_earlier_seller_is_asked_directly(halls, fair):  # noqa: F811
    fair.alice.service.config = fair.alice.config  # does not publish how full it is: as before, no statement
    assert "announcements" not in fair.alice.service.info()
    found, _, whole = halls.pick()
    alice = found["alice"]["relay"]
    assert (alice["source"], alice["may_order"], alice["free"], alice["state"]) == ("direct", True, None, None)
    assert whole["capacity"]["groups"] == 1, "not known is not counted"
    halls.page.act(halls.page.bought(), "confirm")
    halls.page.post("relay", {"cut": True})
    assert "alice" not in halls.pick()[0], "it is on the other side, too"


def test_an_earlier_buyer_does_not_notice(fair):  # noqa: F811
    fair.alice.service.config = fair.alice.config.model_copy(update={
        "server": fair.alice.config.server.model_copy(update={"publish_load": True})})
    fair.alice.publish()
    assert fair.alice.service.info()["announcements"]
    page = Page(fair)
    try:
        said = page.post("pick", {})
        assert said["relay"] is None and "relay" not in said["rows"][0]
        assert page.post("relay", {"cut": True}, 409)["error"] == "no_relay"
        page.act(page.bought(), "confirm")
        [entry] = fair.board()[0]
        order = fair.buy(entry)
        assert fair.buyer.collect(order).ok
    finally:
        page.hall.close()


def test_direct_orders_have_no_statement_and_no_fee(fair, tmp_path):  # noqa: F811
    from peercompute.chain import Chain

    chain = Chain(fair.rpc, fair.deployment, fair.alice.chain.account)
    assert not chain.fee_bps
    config = ProviderConfig.model_validate({**CONFIG, "server": {"publish_load": True}})
    service = ProviderService(config, chain, fair.alice.backend, Store(tmp_path / "direct.sqlite"))
    try:
        assert "announcements" not in service.info() and service.status()["announced"] == {
            "offered": False, "why": "direct", "listings": []}
    finally:
        service.store.close()


def test_the_node_market_is_understood_and_kept_apart(halls, fair):  # noqa: F811
    node = fair.seller("bob", 9100, node=CARD)
    node.service.config = node.config.model_copy(update={"server": node.config.server.model_copy(update={"publish_load": True})})
    node.publish(name="card")
    statements = node.service.announcer.statements()
    assert statements and node.service.escrow == fair.deployment.node_market
    found, out, whole = halls.pick()
    assert found["bob"]["relay"]["may_order"] and whole["capacity"]["groups"] == 3
    only_one = Relay(fair.tmp / "x", [fair.deployment.market])
    [entry] = [e for e in fair.board()[0] if e.listing.name == "card"]
    [seen] = only_one.look([entry], [node.service.info()])
    assert seen["why"] == "no statement" and only_one.peers[only_one.side(entry.seller)].refused == {"another market": 1}
    only_one.close()


def test_two_listings_of_one_computer_are_one_capacity(halls, fair):  # noqa: F811
    fair.alice.publish(name="second")
    fair.alice.service.announcer.look_again()
    said = halls.page.post("pick", {"fresh": True})
    assert len(said["rows"]) == 3 and said["relay"]["capacity"] == {"groups": 2, "seats": 2, "free": 2, "unknown_groups": 0}


def test_a_fleet_without_a_majority(halls, fair, tmp_path):  # noqa: F811
    whole = SimulatedFleet(tmp_path / "f", fair.alice.chain.account, fair.deployment.market, seats=2, here=1)
    service = fair.alice.service
    service.fleet = whole.gateway()
    try:
        halls.pick()
        [said] = service.announcer.statements()
        assert said.beacon.fleet == whole.members.digest() and said.beacon.gateway == service.fleet.account.address
        whole.wires.cut = True
        service.fleet.tidy()
        _, out, all_of_it = halls.pick()
        alice = out["alice"]["relay"]
        assert (alice["why"], alice["free"], alice["free_within_s"], alice["may_order"]) == ("unconfirmed", None, None, False)
        assert all_of_it["capacity"] == {"groups": 1, "seats": 1, "free": 1, "unknown_groups": 1}
        assert service.announcer.view()["listings"][0]["free"] is None
        whole.wires.cut = False
        service.fleet.tidy()
        found, _, _ = halls.pick()
        assert found["alice"]["relay"]["may_order"], "the end of an outage is news at once, too"
    finally:
        service.fleet.close()
        service.fleet = None
        whole.close()


def test_many_buyers_at_once_sell_no_seat_twice(halls, fair, tmp_path):  # noqa: F811
    """Everybody sees one free seat. At most one gets it, and nobody else pays."""
    from peercompute.chain import Chain
    from peercompute.local import load_or_create_key

    pages = []
    for n in range(5):
        key = load_or_create_key(tmp_path / f"b{n}")
        devchain.faucet(fair.rpc, fair.deployment, key.address, START)
        chain = Chain(fair.rpc, fair.deployment, key).market()
        relay = Relay(tmp_path / f"b{n}", [fair.deployment.market])
        page = Page.__new__(Page)
        page.fair, page.hall = fair, Hall(chain, tmp_path / f"b{n}", client=fair.router, relay=relay)
        page.http = TestClient(webui.protect(hall_app(page.hall), PORT, KEY)[0], base_url=f"http://127.0.0.1:{PORT}",
                               headers={webui.KEY_HEADER: KEY})
        pages.append(page)
    together = threading.Barrier(len(pages))
    try:
        def go(page):
            [row] = [r for r in page.post("pick", {})["rows"] if r["seller"] == fair.alice.address]
            assert row["relay"]["free"] == 1
            draft = page.post("quotes", {"listing": row["node"], "revision": 1, "budget": str(PRICE)})
            together.wait(20)
            got = page.http.post(f"/api/quotes/{draft['id']}/reserve", json={})
            if got.status_code != 200:
                return got.json()["error"]
            order = page.post(f"quotes/{draft['id']}/pay", page.wanted(prompt=f"q {draft['id']}"))["order"]
            page.wait(order)
            return "paid"

        with ThreadPoolExecutor(len(pages)) as pool:
            ends = sorted(pool.map(go, pages))
        assert ends == ["busy"] * 4 + ["paid"] and payments(fair) == 1 and fair.alice.backend.calls == 1
    finally:
        for page in pages:
            page.hall.close()


# -- the seller's program ---------------------------------------------------------------------------------
def test_numbers_grow_over_a_restart_and_a_clock_set_back(fair, monkeypatch):  # noqa: F811
    fair.alice.publish()
    clock = SimpleNamespace(now=time.time())
    desk = Desk(fair, "provider.simulated.toml")
    config = desk.service.config
    desk.service.config = config.model_copy(update={"server": config.server.model_copy(update={"publish_load": True})})
    desk.http.post("/api/publish", json={"name": "chat", "lifetime": 3600}).raise_for_status()
    said = desk.service.announcer
    said._wall = lambda: clock.now
    first = said.statements()
    assert said.statements() is first, "the same one for everybody for a moment"
    clock.now += LOOK_AGAIN
    second = said.statements()
    again = type(said)(desk.service, wall=lambda: clock.now - 3600)
    third = again.statements()
    numbers = [s[0].beacon.sequence for s in (first, second, third)]
    assert numbers == sorted(set(numbers)) and third[0].beacon.issuedAt < second[0].beacon.issuedAt
    desk.service.pause()
    clock.now += LOOK_AGAIN
    beacon = said.statements()[0].beacon
    assert (beacon.confirmed, beacon.free, said.view()["listings"][0]["free_within_s"]) == (1, 0, None), "no queue to wait in"
    monkeypatch.setattr(trading, "read_board", lambda *a, **k: (_ for _ in ()).throw(ConnectionError()))
    clock.now += LOOK_AGAIN
    assert said.statements() == [] and desk.service.info()["announcements"] is not None
    text = json.dumps([a.model_dump() for a in second])
    assert str(fair.tmp) not in text and Announcement.model_validate(json.loads(text)[0])


def test_figures_of_streams_are_unknown_until_there_are_enough(fair, monkeypatch):  # noqa: F811
    assert summary([], 5) == {"first_ms_p50": None, "chars_per_s_p50": None, "first_ms_p95": None, "chars_per_s_p5": None,
                              "samples_at_least": 0, "sampled_until": 5}
    assert summary([(100, None), (None, 7.25), (300, 9)], 5) == {
        "first_ms_p50": 200, "chars_per_s_p50": 8.1, "first_ms_p95": None, "chars_per_s_p5": None, "samples_at_least": 1,
        "sampled_until": 5}
    service, now = fair.alice.service, int(time.time())
    made = []
    service.by_use = [SimpleNamespace(speeds=lambda a, b: made, announce=lambda: None, status=lambda: None, name="staged")]
    service.config = fair.alice.config.model_copy(update={"server": fair.alice.config.server.model_copy(update={"publish_load": True})})
    made += [(100, 50.0)] * 19
    assert "streaming" not in service.info() and service._own_speed()["answers"] == 19
    made.append((100, 50.0))
    said = service.info()
    windows = said["streaming"].pop("windows")
    assert 4 <= len(windows) <= 5 and all(w["from"] % 21600 == 0 and w["chars_per_s_p5"] == 50 for w in windows)
    assert said["streaming"] == {"first_ms_p50": 100, "chars_per_s_p50": 50.0, "first_ms_p95": 100, "chars_per_s_p5": 50.0, "samples_at_least": 20,
                                 "sampled_until": now // 3600 * 3600}
    assert comparison.streaming(said, now) == {**said["streaming"], "windows": []}
    said["streaming"]["windows"] = [*windows, 1, {"from": "x"}, {"from": 0}]
    assert comparison.streaming(said, now)["windows"][:4] == windows[:4]
    for bad in ({"samples_at_least": 3}, {"samples_at_least": True}, {"sampled_until": now + 60}, {"sampled_until": now - 10**6}):
        assert comparison.streaming({"streaming": {**said["streaming"], **bad}}, now) == {}
    odd = comparison.streaming({"streaming": {**said["streaming"], "first_ms_p50": -1, "chars_per_s_p50": float("nan")}}, now)
    assert (odd["first_ms_p50"], odd["chars_per_s_p50"]) == (None, None)
    service.by_use = []


def test_a_damaged_memory_stops_the_hall(tmp_path):
    Relay(tmp_path, [ESCROW]).close()
    (tmp_path / "relay" / "a.sqlite").write_bytes(b"not a database" * 100)
    with pytest.raises(BuyerError, match="cannot be read"):
        Relay(tmp_path, [ESCROW])


def test_every_reason_has_its_words():
    states = {"cut off", "unreachable", "no statement", "old", "expired", "withdrawn", "not listed", "unconfirmed", "contradictory"}
    assert set(webui.NOT_CONFIRMED) == states and all("没有付款" in w for w in webui.NOT_CONFIRMED.values())


# -- paid by use --------------------------------------------------------------------------------------------
def test_streams_wait_for_the_statement_and_leave_a_figure(rpc, tmp_path):
    from metered_world import STEP, make_world
    from test_api import Page as StreamPage
    from test_streaming import TEXT, until

    w = make_world(rpc, tmp_path, devchain.deploy(rpc), metered=STEP, staged=True)
    try:
        w.config = w.service.config = w.config.model_copy(update={"server": w.config.server.model_copy(update={
            "publish_load": True, "public_port": w.served.port})})
        trading.publish(w.service.chain, trading.listing_from(w.config, "chat", w.service.chain), 3600)
        page = StreamPage(w)
        relay = page.hall.relay = page.hall.streams.relay = Relay(tmp_path / "buyer", [w.deployment.market])
        assert relay.side(w.seller) == "A"
        pick = lambda: page.said("POST", "pick", {"fresh": True})  # noqa: E731
        [row] = pick()["rows"]
        assert row["measured"] is None and row["relay"]["may_order"]
        wanted = {"key": "0123456789abcdef", "listing": row["node"], "prompt": "hello", "max_chars": 100, "max_spend": "40500",
                  "step": row["metered"]["step"], "agreed": True}
        # The connection is lost between the offers and the payment.
        find, chain = trading.find, page.hall.streams.buyers["staged"].chain
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("peercompute.api.trading.find", lambda *a: (relay.set_cut(True), find(*a))[1])
            page.said("POST", "streams", wanted)
            ended = until(lambda: (p := page.said("GET", "streams/request/0123456789abcdef"))["over"] and p)
        assert "没有付款" in ended["trouble"] and "模拟断网" in ended["trouble"] and page.said("GET", "streams")["orders"] == []
        assert not chain.escrow.events.Funded.get_logs(from_block=0)
        page.said("POST", "relay", {"cut": False})
        page.said("POST", "streams", wanted)
        done = until(lambda: (p := page.said("GET", "streams/request/0123456789abcdef"))["over"] and p)
        assert done["text"] == TEXT and done["trouble"] is None
        [row] = pick()["rows"]
        mine = row["measured"]
        assert mine["answers"] == 1 and mine["simulated"] and mine["first_ms_p50"] == done["view"]["first_ms"]
        record = page.hall.streams.buyers["staged"].orders / f"{done['order']}.json"
        os.utime(record, (time.time() + 10**6,) * 2)  # decided about it much later: the answer was given when it was given
        assert abs(pick()["rows"][0]["measured"]["sampled_until"] - time.time()) < 600
        assert row["pace"] == {"status": "unknown", "why": "no claim", "waiting": None, "answers": 0, "windows": []}
        until(lambda: w.service.status()["speed"]["answers"] == 1)
        assert w.service.status()["queue"]["past"]["answers"] == 1
        speed = w.service.status()["speed"]
        assert speed["first_ms_p50"] is not None and not speed["published"] and "streaming" not in row, "one answer is private"
        # Already paid: decided and shown while the seller cannot be reached.
        page.said("POST", "relay", {"cut": True})
        assert pick()["rows"] == [] and page.said("GET", "streams")["orders"][0]["state"] == "Delivered"
        assert page.said("POST", f"streams/{done['order']}/confirm", {"agreed": True})["state"] == "Settled"
        page.hall.close()
    finally:
        w.close()
