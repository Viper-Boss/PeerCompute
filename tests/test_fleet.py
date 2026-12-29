"""One pool of seats behind machines in two simulated network segments: never sold twice, whatever breaks."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from conftest import CONFIG, PRICE, START
from eth_account import Account
from fastapi.testclient import TestClient
from test_market import ALICE, fair  # noqa: F401

from peercompute import devchain, fleet
from peercompute import market as trading
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerError, BuyerService, ProviderRefused
from peercompute.chain import Chain, ChainError
from peercompute.config import ProviderConfig
from peercompute.fleet import MAX_SKEW, NoMajority, SimulatedFleet, check_proof
from peercompute.local import load_or_create_key
from peercompute.protocol import ProtocolError, digest
from peercompute.provider import ProviderService, admin_app, public_app
from peercompute.store import Store

ESCROW = "0x" + "11" * 20
SELLER = Account.from_key("0x" + "77" * 32)
NOW = 1_800_000_000


def order(n):
    return "0x" + f"{n:064x}"


@pytest.fixture
def make(tmp_path):
    made = []

    def new(seats=1, machines=3, here=None, name="fleet"):
        clock = SimpleNamespace(now=NOW)
        whole = SimulatedFleet(tmp_path / name, SELLER, ESCROW, seats=seats, machines=machines, here=here, wall=lambda: clock.now)
        gates = [whole.gateway(n) for n in range(machines)]
        made.extend([whole, *gates])
        return SimpleNamespace(whole=whole, gates=gates, wires=whole.wires, clock=clock)

    yield new
    for thing in made:
        thing.close()


# -- who gets the last seat -------------------------------------------------------------------------
@pytest.mark.parametrize("machines", [1, 2, 3, 4, 5])
def test_one_seat_goes_to_one_order_at_most(make, machines):
    f, sold = make(machines=machines), 0
    for n in range(8):
        start = threading.Barrier(machines)

        def grab(gate, number, start=start):
            start.wait()
            return gate.take(order(number), f.clock.now + 60)

        with ThreadPoolExecutor(machines) as pool:
            got = list(pool.map(grab, f.gates, range(100 * n, 100 * n + machines)))
        winners = [proof for proof in got if proof]
        assert len(winners) <= 1
        sold += len(winners)
        for gate, number in zip(f.gates, range(100 * n, 100 * n + machines), strict=True):
            gate.give_back(order(number))
        assert f.gates[0].view()["free"] == 1, "nothing is left behind by those who got nothing"
    assert sold, "a tie is possible, but not every time"


def test_the_same_order_keeps_its_seat_and_others_wait(make):
    f = make(seats=2)
    a, b, c = f.gates
    first = a.take(order(1), NOW + 60)
    assert a.take(order(1), NOW + 60) == first, "asking again gives the same seat"
    assert b.take(order(2), NOW + 90) and c.take(order(3), NOW + 60) is None
    assert c.view() | {"as_of": 0} == {
        "seats": 2, "taken": 2, "free": 0, "free_within_s": 60 + 2 * MAX_SKEW, "confirmed": True, "machines": 3, "needed": 2,
        "answering": 3, "as_of": 0, "simulated": True}
    a.give_back(order(1))
    assert c.take(order(3), NOW + 60).claim.seat == first.claim.seat


# -- cut into two parts -----------------------------------------------------------------------------
def test_only_the_larger_part_sells_and_nothing_is_sold_twice_afterwards(make):
    f = make(seats=2)  # two machines in A, one in B
    small, large = f.gates[2], f.gates[0]
    held = small.take(order(1), NOW + 300)
    f.wires.cut = True
    with pytest.raises(NoMajority):
        small.take(order(2), NOW + 60)
    view = small.view()
    assert (view["confirmed"], view["free"], view["taken"], view["answering"]) == (False, None, None, 1), "unknown, not zero"
    assert small.proof(order(1)) == held, "a seat promised before the cut stays good without asking anybody"
    assert large.take(order(3), NOW + 60) and large.take(order(4), NOW + 60) is None, "the seat of the other part is respected"
    small.give_back(order(1))  # only its own machine hears it
    assert large.take(order(4), NOW + 60) is None, "nobody guesses that the other part is done"
    f.wires.cut = False
    small.tidy()
    assert large.take(order(4), NOW + 60) and small.take(order(5), NOW + 60) is None
    assert small.view()["taken"] == 2


def test_two_equal_halves_both_stop(make):
    f = make(machines=4)
    f.wires.cut = True
    for gate in f.gates:
        assert not gate.ready()
        with pytest.raises(NoMajority):
            gate.take(order(1), NOW + 60)
    f.wires.cut = False
    assert f.gates[3].take(order(1), NOW + 60)


def test_a_cut_in_the_middle_of_asking_gives_no_seat(make, monkeypatch):
    f = make(machines=3, here=1)
    gate, vote = f.gates[0], fleet.Voter.vote

    def cut_first(self, *args):
        f.wires.cut = True
        return vote(self, *args)

    monkeypatch.setattr(fleet.Voter, "vote", cut_first)
    with pytest.raises(NoMajority):
        gate.take(order(1), NOW + 60)
    assert gate.proof(order(1)) is None
    monkeypatch.undo()
    f.wires.cut = False
    gate.tidy()
    assert f.gates[1].take(order(2), NOW + 60), "what was promised halfway is given back"


def test_lost_answers_never_make_a_second_seat(make):
    f = make()
    f.wires.lose_answers = 1  # of the first machine asked for its seats
    a = f.gates[0].take(order(1), NOW + 60)
    f.wires.lose_answers = 3
    b = None
    try:
        b = f.gates[1].take(order(2), NOW + 60)
    except NoMajority:
        pass
    assert not (a and b)
    f.wires.lose_answers = 0
    assert (f.gates[1].take(order(2), NOW + 60) is None) == bool(a)


def test_late_and_repeated_messages_change_nothing(make):
    f = make()
    f.wires.record = []
    f.gates[0].take(order(1), NOW + 300)
    f.gates[0].give_back(order(1))
    late, f.wires.record = f.wires.record, None
    now = f.gates[1].take(order(2), NOW + 300)
    assert now
    for to, what, args in [m for m in reversed(late) for _ in range(2)]:
        said = getattr(f.wires.machines[to], what)(*args)
        assert what != "vote" or said is None, "a claim that was given back takes no seat any more"
    assert f.gates[2].take(order(3), NOW + 60) is None and f.gates[1].proof(order(2)) == now


def test_a_late_request_for_a_free_seat_does_not_take_it(make):
    f = make()
    f.wires.record = []
    f.gates[0].take(order(1), NOW + 300)
    f.gates[0].give_back(order(1))
    late, f.wires.record = f.wires.record, None
    for to, what, args in late:
        if what == "vote":
            assert f.wires.machines[to].vote(*args) is None
    assert f.gates[1].take(order(2), NOW + 300)


def test_a_machine_lets_go_only_after_the_margin_for_clocks(make):
    f = make(machines=1)
    f.wires.record = []
    held = f.gates[0].take(order(1), NOW + 60)
    [voter] = f.wires.machines.values()

    def ask():
        claim = held.claim.model_copy(update={"orderId": order(2), "until": f.clock.now + 60, "nonce": order(f.clock.now)})
        return voter.vote(claim, fleet.sign(claim, ESCROW, f.gates[0].account))

    f.clock.now = held.claim.until + MAX_SKEW - 1
    assert ask() is None
    f.clock.now += 1
    assert ask()


# -- crashes and clocks -----------------------------------------------------------------------------
def test_promises_survive_a_restart(make):
    f = make()
    held = f.gates[0].take(order(1), NOW + 300)
    f.whole.close()
    f.gates[0].close()
    again = make()
    assert again.gates[0].proof(order(1)) == held
    assert again.gates[1].take(order(2), NOW + 60) is None


def test_a_machine_that_lost_its_memory_does_not_vote(make, tmp_path):
    f = make()
    f.gates[0].take(order(1), NOW + 300)
    f.whole.close()
    [gate.close() for gate in f.gates]
    for n in (1, 2):
        (tmp_path / "fleet" / f"machine-{n}" / "votes.sqlite").unlink()
    again = make()
    with pytest.raises(NoMajority):
        again.gates[2].take(order(2), NOW + 60)
    again.clock.now += fleet.LONGEST_CLAIM + 2 * MAX_SKEW
    assert again.gates[2].take(order(2), again.clock.now + 60), "everything it may have promised is over"


def test_a_vanished_seller_blocks_its_seat_only_for_the_life_of_the_order(make):
    f = make()
    held = f.gates[0].take(order(1), NOW + 60)
    f.wires.down.add(f.gates[0].account.address)
    f.clock.now = held.claim.until + MAX_SKEW - 1
    assert f.gates[1].take(order(2), f.clock.now + 60) is None
    f.clock.now += 1
    assert f.gates[1].take(order(2), f.clock.now + 60)
    f.wires.down.clear()
    assert f.gates[0].proof(order(1)) is None, "back again, it knows that its own time is over"


def test_gateway_stops_trusting_before_voters_let_go(make):
    f = make()
    held = f.gates[0].take(order(1), NOW + 60)
    f.clock.now = NOW + 60  # the end that was asked for
    f.clock.now = held.claim.until - MAX_SKEW
    assert f.gates[0].proof(order(1)) is None and f.gates[1].take(order(2), f.clock.now + 60) is None


def test_another_membership_is_another_fleet(make, tmp_path):
    f = make()
    f.whole.close()
    with pytest.raises(ValueError, match="another membership"):
        SimulatedFleet(tmp_path / "fleet", SELLER, ESCROW, seats=2)


# -- what a buyer can check -------------------------------------------------------------------------
def test_proof_is_for_one_order_with_enough_votes(make):
    f = make(seats=2)
    proof = f.gates[0].take(order(1), NOW + 60)
    check_proof(proof, ESCROW, order(1), SELLER.address, NOW + 60)
    other = f.gates[0].take(order(2), NOW + 60)
    vote = proof.votes[0]
    for changed, problem in (
        (proof.model_copy(update={"votes": proof.votes[:1]}), "only 1 of 3"),
        (proof.model_copy(update={"votes": (vote, vote, vote)}), "only 1 of 3"),
        (proof.model_copy(update={"votes": other.votes}), "a vote for something else"),
        (proof.model_copy(update={"signature": other.signature}), "not signed by"),
        (proof.model_copy(update={"members": proof.members.model_copy(update={"seats": 9})}), "another fleet"),
    ):
        with pytest.raises(ProtocolError, match=problem):
            check_proof(changed, ESCROW, order(1), SELLER.address, NOW + 60)
    for wrong in ((order(2), SELLER.address, NOW), (order(1), ESCROW, NOW), (order(1), SELLER.address, NOW + 61)):
        with pytest.raises(ProtocolError):
            check_proof(proof, ESCROW, *wrong)


# -- two real providers of one seller, with money -----------------------------------------------------
class Busy(SimulatedBackend):
    """Counts how many answers are being made at the same time, by both machines together."""

    def __init__(self):
        self.now = self.most = self.calls = 0
        self.lock, self.hold = threading.Lock(), None

    def generate(self, *args):
        with self.lock:
            self.now, self.calls = self.now + 1, self.calls + 1
            self.most = max(self.most, self.now)
        if self.hold:
            self.hold.wait(20)
        with self.lock:
            self.now -= 1
        return super().generate(*args)


@pytest.fixture
def pair(rpc, tmp_path):
    """The seller has one seat and two computers. The first is alone in its segment after a cut."""
    deployment, key = devchain.deploy(rpc), load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, key.address, 0)
    whole = SimulatedFleet(tmp_path / "fleet", key, deployment.market, seats=1, here=1)
    backend, sellers, gates = Busy(), [], []
    config = ProviderConfig.model_validate({**CONFIG, "fleet": {"simulated": True}, "offer": {**CONFIG["offer"], "max_concurrency": 2}})
    for n in range(2):
        gate = whole.gateway(n)
        service = ProviderService(config, Chain(rpc, deployment, key).market(), backend, Store(tmp_path / f"{n}.sqlite"), gate)
        http = TestClient(public_app(service), base_url="http://127.0.0.1")
        sellers.append(SimpleNamespace(service=service, http=http, gate=gate))
        gates.append(gate)

    def buyer(name, seller):
        account = load_or_create_key(tmp_path / name)
        devchain.faucet(rpc, deployment, account.address, START)
        return BuyerService(Chain(rpc, deployment, account).market(), tmp_path / name, client=sellers[seller].http)

    yield SimpleNamespace(rpc=rpc, wires=whole.wires, sellers=sellers, backend=backend, buyer=buyer, tmp=tmp_path,
                          deployment=deployment, config=config, key=key, whole=whole)
    for thing in (*gates, whole):
        thing.close()


URL = "http://127.0.0.1"


def closed(buyer):
    return [e["args"] for e in buyer.chain.escrow.events.Closed.get_logs(from_block=0)]


def test_two_computers_race_for_the_last_seat_and_one_buyer_pays(pair):
    buyers = [pair.buyer("anna", 0), pair.buyer("ben", 1)]
    offers = [b.request_offer(URL, PRICE) for b in buyers]
    start = threading.Barrier(2)

    def buy(n):
        start.wait()
        try:
            return buyers[n].fund(URL, offers[n], "hello", 8, reserve=True, before_payment=lambda: buyers[n].check_seat(URL, offers[n]))
        except ProviderRefused as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        got = list(pool.map(buy, range(2)))
    assert sorted(isinstance(g, str) for g in got) == [False, True] and "busy" in got
    winner = next(n for n, g in enumerate(got) if not isinstance(g, str))
    loser = 1 - winner
    assert buyers[loser].chain.balance(buyers[loser].address) == START, "who got no seat has paid nothing"
    assert buyers[winner].collect(got[winner]).ok and pair.backend.most == 1
    offer = buyers[loser].request_offer(URL, PRICE)  # the seat is free again at once
    second = buyers[loser].fund(URL, offer, "hello", 8, reserve=True)
    assert buyers[loser].collect(second).ok
    for buyer, purchase in ((buyers[winner], got[winner]), (buyers[loser], second)):
        buyer.close("confirm", purchase.order_id)
        with pytest.raises(ChainError):
            buyer.close("confirm", purchase.order_id)
    assert len(closed(buyers[0])) == 2 and pair.backend.calls == 2


def test_cut_off_seller_refuses_new_orders_but_serves_what_it_promised(pair):
    anna = pair.buyer("anna", 0)
    offer, later = anna.request_offer(URL, PRICE), anna.request_offer(URL, PRICE)
    anna.reserve(URL, offer)
    pair.wires.cut = True
    purchase = anna.fund(URL, offer, "hello", 8, reserve=True, before_payment=lambda: anna.check_seat(URL, offer))
    pair.sellers[0].gate._seen = None
    info = anna.info(URL)
    assert info["fleet"]["confirmed"] is False and info["fleet"]["free"] is None and info["can_start"] is None
    assert info["fleet"]["as_of"] and info["fleet"]["answering"] == 1
    for ask in (lambda: anna.request_offer(URL, PRICE), lambda: anna.reserve(URL, later)):
        with pytest.raises(ProviderRefused) as refused:
            ask()
        assert refused.value.code == "unconfirmed"
    ben = pair.buyer("ben", 1)
    with pytest.raises(ProviderRefused) as refused:  # the larger part knows that the seat is taken
        ben.reserve(URL, ben.request_offer(URL, PRICE))
    assert refused.value.code == "busy" and refused.value.retry_after > 60
    assert anna.collect(purchase).ok, "paid before or during the cut: delivered all the same"
    with pytest.raises(ProviderRefused):
        ben.reserve(URL, ben.request_offer(URL, PRICE))
    pair.wires.cut = False
    pair.sellers[0].service.sweep()  # tells the others what they missed
    assert ben.reserve(URL, ben.request_offer(URL, PRICE))
    assert pair.backend.most == 1 and pair.backend.calls == 1


def test_paid_without_a_seat_waits_and_is_refunded_rather_than_run_twice(pair):
    """Buyers of earlier versions pay without a reservation."""
    anna, ben = pair.buyer("anna", 0), pair.buyer("ben", 1)
    offers = [b.request_offer(URL, PRICE) for b in (anna, ben)]
    first, second = anna.fund(URL, offers[0], "hello", 8), ben.fund(URL, offers[1], "hello", 8)
    pair.backend.hold = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(anna.collect, first)
        while not pair.backend.now:
            pass
        with pytest.raises(ProviderRefused) as refused:
            ben.collect(second, wait=1.5)
        assert refused.value.code == "busy" and pair.backend.most == 1
        pair.backend.hold.set()
        assert running.result().ok
    pair.wires.cut = True
    ben.chain.w3.provider.make_request("evm_increaseTime", [61])
    ben.chain.w3.provider.make_request("evm_mine", [])
    pair.sellers[1].service.sweep()
    assert ben.chain.order(second.order_id).state == "Refunded" and ben.chain.balance(ben.address) == START
    assert pair.backend.calls == 1 and len(closed(ben)) == 1


def test_restart_gives_back_what_no_order_needs(pair):
    anna, seller = pair.buyer("anna", 0), pair.sellers[0]
    offer = anna.request_offer(URL, PRICE)
    anna.reserve(URL, offer)
    seller.service.sweep()
    assert seller.gate.proof(digest(offer.quote, anna.escrow)), "a reservation that still runs keeps its seat"
    seller.service.store._run("UPDATE reservations SET until=0")
    seller.service.sweep()
    assert seller.gate.view()["free"] == 1


def test_release_and_pause_free_the_seat_at_once(pair):
    anna, ben = pair.buyer("anna", 0), pair.buyer("ben", 1)
    offer = anna.request_offer(URL, PRICE)
    anna.reserve(URL, offer)
    anna.release(URL, digest(offer.quote, anna.escrow))
    second = ben.request_offer(URL, PRICE)
    assert ben.reserve(URL, second)
    pair.sellers[1].service.close_for_owner()
    assert anna.reserve(URL, anna.request_offer(URL, PRICE))


def test_fleet_in_the_file_without_machines_does_not_start(pair):
    with pytest.raises(ChainError, match="fleet"):
        ProviderService(pair.config, Chain(pair.rpc, pair.deployment, pair.key), pair.backend, Store(pair.tmp / "x.sqlite"))


def test_owner_cuts_and_heals(pair):
    from peercompute.owner import Owner

    path = pair.tmp / "provider.toml"
    path.write_text("")
    service = pair.sellers[0].service
    admin = TestClient(admin_app(service, "t", Owner(service, path, pair.tmp)), headers={"Authorization": "Bearer t"})
    assert admin.get("/status").json()["fleet"]["confirmed"] is True
    assert admin.post("/owner/fleet", json={"cut": True}).json()["confirmed"] is False
    assert admin.get("/status").json()["fleet"]["free"] is None
    assert admin.post("/owner/fleet", json={"cut": False}).json()["free"] == 1


# -- what the market shows --------------------------------------------------------------------------
def test_buyers_see_seats_age_and_an_unknown_number(fair, tmp_path):  # noqa: F811
    from peercompute import comparison

    alice = fair.alice
    whole = SimulatedFleet(tmp_path / "f", alice.chain.account, fair.deployment.market, seats=1, here=1)
    alice.service.fleet = gate = whole.gateway(0)
    fair.router.apps[ALICE] = TestClient(public_app(alice.service), base_url="http://127.0.0.1")
    alice.publish()
    [row] = comparison.compare(fair.chain, fair.buyer)["rows"]
    assert row["state"] == "available" and row["fleet"]["free"] == 1 and row["fleet"]["age_s"] <= 3
    entry = trading.find(fair.board()[0], row["node"])
    offer = fair.buyer.request_offer(entry.listing.url, PRICE)
    fair.buyer.reserve(entry.listing.url, offer)
    trading.recheck(fair.buyer, entry, offer)
    gate.give_back(digest(offer.quote, fair.buyer.escrow))
    with pytest.raises(BuyerError, match="no seat"):  # the seller says there is one, but cannot show the promises
        trading.recheck(fair.buyer, entry, offer)
    fair.buyer.release(entry.listing.url, digest(offer.quote, fair.buyer.escrow))
    whole.wires.cut, gate._seen = True, None
    [row] = comparison.compare(fair.chain, fair.buyer)["rows"]
    assert row["state"] == "capacity unknown" and (row["fleet"]["free"], row["fleet"]["confirmed"]) == (None, False)
    assert comparison.seats({"fleet": {**row["fleet"], "confirmed": True, "free": 99}}, row["fleet"]["as_of"])["free"] is None
    old = comparison.seats({"fleet": {**row["fleet"], "confirmed": True, "free": 1}}, row["fleet"]["as_of"] + 16)
    assert (old["confirmed"], old["free"], old["age_s"]) == (False, None, 16), "an old number is not the present one"
    gate.close()
    whole.close()
