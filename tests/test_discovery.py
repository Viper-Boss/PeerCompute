"""Statements about free seats, passed on between peers in two simulated segments."""

from types import SimpleNamespace

import pytest
from conftest import CONFIG
from eth_account import Account

from peercompute import market as trading
from peercompute.config import ProviderConfig
from peercompute.discovery import FRESH, LONGEST, MAX_AHEAD, Peer, announce
from peercompute.protocol import Terms, sign

ESCROW = "0x" + "11" * 20
SELLER, GATE, THIEF = (Account.from_key("0x" + 32 * c) for c in ("77", "78", "79"))
NOW = 1_800_000_000
FLEET, OTHER = "0x" + 32 * "aa", "0x" + 32 * "bb"
VIEW = {"confirmed": True, "seats": 2, "free": 1, "free_within_s": 0}
CONFIGURED = ProviderConfig.model_validate(CONFIG)


def listing(**changes):
    return trading.Listing(version=1, name="chat", url="http://127.0.0.1:9001", market=ESCROW, price=250_001, capacity=1,
                           delivery_window=60, review_window=60, terms=Terms(**CONFIG["terms"])).model_copy(update=changes)


@pytest.fixture
def net():
    clock = SimpleNamespace(now=NOW)
    peers = [Peer(ESCROW, wall=lambda: clock.now) for _ in range(4)]

    def say(sequence, view=VIEW, *, seller=SELLER, gate=GATE.address, said=None, **more):
        text = (said or listing()).to_bytes().decode()
        return announce(seller, ESCROW, gate, text, sequence, view, more.pop("now", clock.now), more.pop("fleet", FLEET), **more)

    def pass_on(cut=False):
        for _ in range(3):
            for a, b in ((0, 1), (2, 3), *(() if cut else ((1, 2),))):
                peers[a].exchange(peers[b])

    board = [trading.Entry(SELLER.address, b"", 1, "active", listing=listing())]
    return SimpleNamespace(clock=clock, peers=peers, say=say, pass_on=pass_on, board=board)


def states(peer, board):
    return [(row["state"], row["free"], row["may_ask"]) for row in peer.view(board)]


def test_everybody_hears_of_it_with_its_age(net):
    assert net.peers[0].take(net.say(1)) == "new"
    net.pass_on()
    net.clock.now += 4
    [row] = net.peers[3].view(net.board)
    assert (row["state"], row["free"], row["age_s"], row["valid_for_s"], row["may_ask"]) == ("fresh", 1, 4, LONGEST - 4, True)
    net.clock.now += FRESH
    assert states(net.peers[3], net.board) == [("old", 1, False)]
    net.clock.now += LONGEST
    assert states(net.peers[3], net.board) == [("expired", None, False)]


def test_a_recorded_listing_cannot_be_played_back(net):
    peer, old = net.peers[0], net.say(1)
    peer.take(old)
    assert peer.take(net.say(2, {**VIEW, "free": 0})) == "new"
    assert peer.take(old) == "older than known" and states(peer, net.board) == [("fresh", 0, False)]
    assert peer.take(net.say(3, withdrawn=True)) == "new"
    assert peer.take(old) == "older than known" and states(peer, net.board) == [("withdrawn", None, False)]
    net.clock.now += LONGEST
    for one in (peer, net.peers[3]):  # also at somebody who never heard of it
        assert one.take(old) == "expired" and not one.view(net.board) or one.view(net.board)[0]["state"] == "expired"
    assert peer.refused == {"older than known": 2, "expired": 1}


def test_forgetting_brings_nothing_back(net, monkeypatch):
    monkeypatch.setattr("peercompute.discovery.MOST", 1)
    peer, old = net.peers[0], net.say(1)
    peer.take(old)
    peer.take(net.say(2, withdrawn=True, lifetime=2))
    net.clock.now += 10
    another = net.say(1, gate=THIEF.address)
    assert peer.take(another) == "no room", "the withdrawal is over, but the older statement would still be valid"
    assert peer.take(old) == "older than known"
    net.clock.now += LONGEST + 2 * MAX_AHEAD
    assert peer.take(net.say(1, gate=THIEF.address)) == "new"


@pytest.mark.parametrize("change, why", [
    (lambda n: n.say(1, now=NOW + MAX_AHEAD + 1), "from the future"),
    (lambda n: n.say(1, lifetime=LONGEST + 1), "valid for too long"),
    (lambda n: n.say(1, {**VIEW, "free": 3}), "does not fit together"),
    (lambda n: n.say(1).model_copy(update={"listing": listing(price=1).to_bytes().decode()}), "does not fit together"),
    (lambda n: n.say(1).model_copy(update={"signature": sign(n.say(1).beacon, ESCROW, THIEF)}), "bad signature")])
def test_refused(net, change, why):
    assert net.peers[0].take(change(net)) == why and net.peers[0].view(net.board) == []


def test_nobody_else_can_use_up_the_numbers_of_a_seller(net):
    peer = net.peers[0]
    forged = net.say(99)
    peer.take(forged.model_copy(update={"signature": sign(forged.beacon, ESCROW, THIEF)}))
    assert peer.take(net.say(1)) == "new"


def test_two_segments_and_back_together(net):
    net.peers[0].take(net.say(1))
    net.pass_on()
    net.clock.now += 5
    net.peers[0].take(net.say(2, {**VIEW, "free": 0}))  # sold, in the first segment
    net.pass_on(cut=True)
    assert states(net.peers[1], net.board) == [("fresh", 0, False)]
    assert states(net.peers[3], net.board) == [("fresh", 1, True)], "not known yet: the seller will still refuse"
    net.clock.now += FRESH
    assert states(net.peers[3], net.board)[0][2] is False, "without news it soon counts as old"
    net.pass_on()
    assert net.peers[3].view(net.board) == net.peers[0].view(net.board), "the newer one wins everywhere, not the reverse"
    assert states(net.peers[3], net.board)[0][1] == 0


def test_without_a_majority_no_number_is_given(net):
    said = net.say(1, {"confirmed": False, "seats": 2, "free": None, "free_within_s": None})
    net.peers[0].take(said)
    [row] = net.peers[0].view(net.board)
    assert (row["state"], row["free"], row["free_within_s"], row["may_ask"]) == ("unconfirmed", None, None, False)


def test_contradictions_are_not_believed(net):
    peer = net.peers[0]
    peer.take(net.say(1))
    assert peer.take(net.say(1, {**VIEW, "free": 2})) == "contradictory"
    assert states(peer, net.board) == [("contradictory", None, False)]
    two = net.peers[3]  # two gateways that count on different machines could sell one seat twice
    two.take(net.say(1))
    two.take(net.say(1, gate=THIEF.address, fleet=OTHER))
    assert states(two, net.board) == [("contradictory", None, False)] * 2


def test_the_chain_decides_what_is_listed(net):
    peer = net.peers[0]
    peer.take(net.say(1))
    assert states(peer, None) == [("fresh", 1, False)], "without the chain it is shown, but nothing is bought"
    changed = [trading.Entry(SELLER.address, b"", 2, "active", listing=listing(price=300_000))]
    gone = [trading.Entry(SELLER.address, b"", 2, "withdrawn", listing=listing())]
    for board in ([], changed, gone):
        assert states(peer, board) == [("not listed", None, False)]
