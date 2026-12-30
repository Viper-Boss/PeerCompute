"""A slot is kept before anything is authorised or paid, so two buyers never pay for the same one."""

import json
import threading
import time

import pytest
from conftest import PRICE, START, URL
from test_integration import sharing  # noqa: F401
from test_market import fair  # noqa: F401
from test_nodes import farm  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, devchain, nodes
from peercompute import market as trading
from peercompute.buyer import BuyerError, BuyerService, ProviderRefused
from peercompute.chain import Chain, ChainError
from peercompute.load_report import LoadReport
from peercompute.local import load_or_create_key
from peercompute.protocol import ProtocolError, SignedReservation, SignedSlotRequest, digest, sign
from peercompute.provider import ProviderService


def another(place, name="second", chain=None, router=None, amount=START):
    """One more buyer with a key and test money of its own."""
    home = place.tmp / name
    key = load_or_create_key(home)
    devchain.faucet(place.rpc, place.deployment, key.address, amount)
    plain = Chain(place.rpc, place.deployment, key)
    settled = plain.settling((chain or place.chain).deployment.escrow) or plain
    return BuyerService(settled, home, client=router or place.http)


def sent(buyer):
    return buyer.chain.w3.eth.get_transaction_count(buyer.address)


def offer_to(buyer, url=URL, limit=PRICE):
    return buyer.request_offer(url, limit)


@pytest.fixture
def clock(monkeypatch):
    """Moves the clock of this computer, which reservations go by. The chain is not affected."""
    now = [0.0]
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + now[0])
    return lambda seconds: now.__setitem__(0, now[0] + seconds)


# -- two buyers, one slot ---------------------------------------------------------------------------
def test_two_buyers_race_for_the_last_slot_of_a_shared_pool(sharing):  # noqa: F811
    """At the same moment, through two sellers' services that share one card."""
    buyers = [another(sharing, name, sharing.nodes, sharing.router) for name in ("x", "y")]
    entries = {e.listing.name: e for e in trading.read_board(sharing.chain)[0]}
    offers = [offer_to(b, entries[n].listing.url) for b, n in zip(buyers, ("one", "two"), strict=True)]
    gate, done = threading.Barrier(2), {}

    def buy(number, name):
        gate.wait()
        try:
            done[number] = buyers[number].fund(entries[name].listing.url, offers[number], "hello", 16, reserve=True)
        except BuyerError as error:
            done[number] = error

    threads = [threading.Thread(target=buy, args=a) for a in ((0, "one"), (1, "two"))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    [lost] = [n for n, result in done.items() if isinstance(result, Exception)]
    winner, loser = buyers[1 - lost], buyers[lost]
    assert isinstance(done[lost], ProviderRefused) and done[lost].code == "busy", done[lost]
    assert 50 <= done[lost].retry_after <= 61 and "try again in" in str(done[lost])
    assert sent(loser) == 0 and loser.chain.balance(loser.address) == START and loser.chain.allowance() == 0
    assert loser.list_ids() == [], "the question does not stay behind either"
    assert sent(winner) == 2 and winner.collect(done[1 - lost], wait=5).ok
    # The slot is free again, so now the other one can buy.
    url = entries[("one", "two")[lost]].listing.url
    assert loser.collect(loser.fund(url, offer_to(loser, url), "hello", 16, reserve=True), wait=5).ok


def test_many_at_once_never_get_more_than_there_is(tmp_path):
    pools = [LoadReport(3, pool=nodes.Pool(tmp_path / "pool", 4)) for _ in range(4)]
    until, got = int(time.time()) + 60, []

    def take(number):
        if pools[number % 4].reserve(str(number), until):
            got.append(number)

    threads = [threading.Thread(target=take, args=(n,)) for n in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(got) == 4 and {p.can_start() for p in pools} == {False}


def test_reserved_slot_is_for_its_order_only(world):
    first, second = world.buyer, another(world)
    mine, other = offer_to(first), offer_to(second)
    first.reserve(URL, mine)
    with pytest.raises(ProviderRefused, match="busy") as refused:
        second.fund(URL, other, "hello", 16, reserve=True)
    assert refused.value.retry_after and sent(second) == 0
    paid = second.fund(URL, other, "hello", 16)  # as earlier versions do: at the buyer's own risk
    with pytest.raises(ProviderRefused, match="busy"):
        second.collect(paid, wait=1.5)
    assert world.backend.calls == 0
    assert first.collect(first.fund(URL, mine, "hello", 16, reserve=True), wait=5).ok
    assert second.collect(paid, wait=5).ok, "a paid order without a reservation runs as soon as there is space"


# -- what a reservation says ------------------------------------------------------------------------
def test_reservation_names_buyer_order_configuration_and_pool(sharing, monkeypatch):  # noqa: F811
    buyer = sharing.node_buyer
    entry = next(e for e in trading.read_board(sharing.chain)[0] if e.listing.name == "two")
    offer = offer_to(buyer, entry.listing.url)
    got = buyer.reserve(entry.listing.url, offer)
    assert (got.orderId, got.buyer) == (digest(offer.quote, buyer.escrow), buyer.address)
    assert (got.node, got.version, got.pool) == (offer.binding.node, 1, sharing.nodes.node(offer.binding.node).pool)
    assert buyer.reserve(entry.listing.url, offer) == got, "asking again changes nothing"
    for wrong in ({"buyer": sharing.alice.address}, {"version": 2}, {"pool": "0x" + "11" * 32}, {"orderId": "0x" + "22" * 32}):
        changed = got.model_copy(update=wrong)
        answer = SignedReservation(reservation=changed, signature=sign(changed, buyer.escrow, sharing.two.chain.account))
        with monkeypatch.context() as m, pytest.raises(ProtocolError, match="something else"):
            m.setattr(buyer, "_call", lambda *a, answer=answer, **k: answer.model_dump())
            buyer.reserve(entry.listing.url, offer)
    forged = SignedReservation(reservation=got, signature=sign(got, buyer.escrow, buyer.chain.account))
    monkeypatch.setattr(buyer, "_call", lambda *a, **k: forged.model_dump())
    with pytest.raises(ProtocolError):
        buyer.reserve(entry.listing.url, offer)


@pytest.mark.parametrize("left", [5, 4000])
def test_reservation_must_last_long_enough_but_not_forever(world, monkeypatch, left):
    offer, seller = offer_to(world.buyer), world.provider.chain.account
    good = world.buyer.reserve(URL, offer).model_copy(update={"expiresAt": int(time.time()) + left})
    answer = SignedReservation(reservation=good, signature=sign(good, world.buyer.escrow, seller))
    real = world.buyer._call
    monkeypatch.setattr(world.buyer, "_call", lambda m, url, body=None, **k: answer.model_dump()
                        if "reservations" in url and not body["request"]["release"] else real(m, url, body, **k))
    with pytest.raises(BuyerError, match="reservation"):
        world.buyer.fund(URL, offer, "hello", 16, reserve=True)
    assert sent(world.buyer) == 0 and world.provider._slots.reserved == 0


def test_only_the_buyer_can_reserve_or_release(world):
    buyer, stranger = world.buyer, another(world)
    offer = offer_to(buyer)
    order_id = digest(offer.quote, buyer.escrow)
    for release in (False, True):
        answer = world.http.post(URL + "/v0/reservations", json=stranger._slot_request(order_id, release))
        assert answer.status_code == 401 and answer.json()["error"] == "bad_signature"
    old = buyer._slot_request(order_id, False)
    buyer.reserve(URL, offer)
    buyer.release(URL, order_id)
    answer = world.http.post(URL + "/v0/reservations", json=old)
    assert answer.json()["error"] == "reservation_over", "a copied request cannot take the slot again"
    assert world.provider._slots.reserved == 0


def test_stale_request_is_refused(world, clock):
    offer = offer_to(world.buyer)
    old = world.buyer._slot_request(digest(offer.quote, world.buyer.escrow), False)
    clock(130)
    assert world.http.post(URL + "/v0/reservations", json=old).json()["error"] == "stale"


# -- how it ends ------------------------------------------------------------------------------------
def test_used_once_and_never_twice(world):
    buyer, offer = world.buyer, offer_to(world.buyer)
    order = buyer.fund(URL, offer, "hello", 16, reserve=True)
    assert world.provider._slots.reserved == 1
    assert buyer.fund(URL, offer, "hello", 16, reserve=True).fund_tx == order.fund_tx, "repeating it pays nothing"
    assert buyer.collect(order, wait=5).ok and buyer.collect(order, wait=5).ok
    assert world.backend.calls == 1 and world.provider._slots.reserved == world.provider._slots.used == 0
    with pytest.raises(ProviderRefused, match="order_used"):
        buyer.reserve(URL, offer)


def test_nothing_is_kept_after_the_time_is_over(world, clock):
    offer = offer_to(world.buyer)
    world.buyer.reserve(URL, offer)
    clock(61)
    assert world.provider._slots.can_start() and world.provider._slots.reserved == 0
    with pytest.raises(ProviderRefused, match="reservation_over|expired"):
        world.buyer.reserve(URL, offer)
    with pytest.raises(ChainError, match="expired"):  # the buyer sees it first
        world.buyer.fund(URL, offer, "hello", 16, reserve=True)
    assert sent(world.buyer) == 0
    other = another(world)
    assert other.reserve(URL, offer_to(other))


def test_failed_check_and_interruption_give_the_slot_back(world):
    for problem in (BuyerError("changed"), KeyboardInterrupt()):
        def check(problem=problem):
            assert world.provider._slots.reserved == 1, "the slot is taken before the last look"
            raise problem

        with pytest.raises(type(problem)):
            world.buyer.fund(URL, offer_to(world.buyer), "hello", 16, before_payment=check, reserve=True)
        assert world.provider._slots.reserved == 0 and sent(world.buyer) == 0


def test_unclear_payment_keeps_the_slot(world, monkeypatch):
    """The payment was made, but the answer got lost: the order still runs in its slot."""
    offer, real = offer_to(world.buyer), world.chain.fund_offer

    def lost(paid):
        real(paid)
        raise ChainError("no answer")

    monkeypatch.setattr(world.chain, "fund_offer", lost)
    with pytest.raises(ChainError):
        world.buyer.fund(URL, offer, "hello", 16, reserve=True)
    assert world.provider._slots.reserved == 1
    order = world.buyer.fund(URL, offer, "hello", 16, reserve=True)
    assert world.buyer.collect(order, wait=5).ok and world.buyer.chain.balance(world.buyer.address) == START - PRICE


def test_restart_keeps_reservations_in_a_shared_pool(sharing):  # noqa: F811
    entry = next(e for e in trading.read_board(sharing.chain)[0] if e.listing.name == "one")
    offer, old = offer_to(sharing.node_buyer, entry.listing.url), sharing.one.service
    before = sharing.node_buyer.reserve(entry.listing.url, offer)
    new = ProviderService(old.config, old.chain, old.backend, old.store)
    assert new._slots.reserved == 1 and not sharing.two.service._slots.can_start()
    request = sharing.node_buyer._slot_request(before.orderId, False)
    assert new.reserve(SignedSlotRequest.model_validate(request)).reservation == before


def test_restart_of_a_direct_seller(world):
    offer = offer_to(world.buyer)
    before = world.buyer.reserve(URL, offer)
    world.restart()
    assert world.provider._slots.reserved == 1 and world.buyer.reserve(URL, offer) == before
    with pytest.raises(ProviderRefused, match="busy"):
        other = another(world)
        other.reserve(URL, offer_to(other))
    assert world.buyer.collect(world.buyer.fund(URL, offer, "hello", 16, reserve=True), wait=5).ok
    world.restart()
    assert world.provider._slots.reserved == 0, "used up"


def test_paid_but_never_started_is_refunded_as_before(world, clock):
    order = world.buyer.fund(URL, offer_to(world.buyer), "hello", 16, reserve=True)
    clock(61)
    world.advance(65)
    world.provider.sweep()
    assert world.chain.order(order.order_id).state == "Refunded" and world.chain.balance(world.buyer.address) == START


# -- against buyers who only occupy slots -----------------------------------------------------------
def test_unpaid_reservations_are_limited(world, clock):
    world.restart(max_concurrency=4)
    buyer = world.buyer
    buyer.reserve(URL, offer_to(buyer))
    with pytest.raises(ProviderRefused, match="too_many") as refused:
        buyer.reserve(URL, offer_to(buyer))
    assert 50 <= refused.value.retry_after <= 60
    for _ in range(2):
        clock(61)
        buyer.reserve(URL, offer_to(buyer))
    clock(61)
    with pytest.raises(ProviderRefused, match="too_many") as refused:
        buyer.reserve(URL, offer_to(buyer))
    assert 400 <= refused.value.retry_after <= 420
    clock(refused.value.retry_after + 1)
    assert buyer.reserve(URL, offer_to(buyer))


def test_trying_again_while_all_is_busy_is_no_abuse(world):
    """A refused purchase also says "give it back", in case only the answer got lost. That must not count."""
    first, second = world.buyer, another(world)
    kept = first.reserve(URL, offer_to(first))
    for _ in range(5):
        with pytest.raises(ProviderRefused, match="busy") as refused:
            second.fund(URL, offer_to(second), "hello", 16, reserve=True)
        assert refused.value.retry_after
    first.release(URL, kept.orderId)
    second.fund(URL, offer_to(second), "hello", 16, reserve=True)


def test_paid_orders_do_not_count(world):
    world.restart(max_concurrency=8)
    for _ in range(5):
        world.buyer.fund(URL, offer_to(world.buyer), "hello", 16, reserve=True)
    assert world.provider._slots.reserved == 5


def test_who_cannot_pay_gets_no_slot(world):
    poor = another(world, amount=PRICE - 1)
    with pytest.raises(ProviderRefused, match="insufficient_balance"):
        poor.reserve(URL, offer_to(poor))


def test_paused_or_expired(world):
    offer = offer_to(world.buyer)
    world.provider.pause()
    with pytest.raises(ProviderRefused, match="paused"):
        world.buyer.reserve(URL, offer)
    world.provider.resume()
    world.advance(100)
    with pytest.raises(ProviderRefused, match="expired|stale"):
        world.buyer.reserve(URL, offer)


# -- the commands -----------------------------------------------------------------------------------
def test_direct_purchase_reserves_and_pays_no_fee(world, monkeypatch):
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    seen, real = [], world.chain.fund_offer
    monkeypatch.setattr(world.chain, "fund_offer", lambda o: (seen.append(world.provider._slots.reserved), real(o))[1])
    run = ["buyer", "buy", URL, "--max-spend", str(PRICE), "--prompt", "x", "--max-tokens", "16", "--yes"]
    done = CliRunner().invoke(cli.app, run)
    assert done.exit_code == 0 and seen == [1], done.output
    assert world.balances() == (START - PRICE, PRICE, 0)


def test_direct_purchase_from_an_earlier_version(world, monkeypatch):
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    real = world.buyer.info
    monkeypatch.setattr(world.buyer, "info", lambda *a, **k: {
        key: value for key, value in real(*a, **k).items() if key not in ("reservations", "capabilities")})
    monkeypatch.setattr(world.buyer, "reserve", None)
    run = ["buyer", "buy", URL, "--max-spend", str(PRICE), "--prompt", "x", "--max-tokens", "16", "--yes"]
    done = CliRunner().invoke(cli.app, run)
    assert done.exit_code == 0 and "cannot reserve" in done.output, done.output


def test_market_does_not_pay_an_earlier_version(fair, monkeypatch):  # noqa: F811
    ref = fair.alice.publish()["listing"]
    fair.deployment.save(fair.tmp / "test.json")
    monkeypatch.setattr(cli.httpx, "Client", lambda **_: fair.router)
    real = BuyerService.info
    monkeypatch.setattr(BuyerService, "info", lambda *a, **k: {
        key: value for key, value in real(*a, **k).items() if key not in ("reservations", "capabilities")})
    done = CliRunner().invoke(cli.app, [
        "market", "buy", ref, "--revision", "1", "--max-spend", str(PRICE), "--prompt", "x", "--yes", "--home",
        str(fair.home), "--deployment", str(fair.tmp / "test.json"), "--rpc", fair.rpc])
    assert done.exit_code == 1 and "earlier version" in str(done.exception) and sent(fair.buyer) == 0


def test_release_command_after_a_crash(world, monkeypatch):
    offer = offer_to(world.buyer)

    def unheard(*_):
        raise ConnectionError

    monkeypatch.setattr(world.buyer, "release", unheard)

    def die():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        world.buyer.fund(URL, offer, "hello", 16, before_payment=die, reserve=True)
    monkeypatch.undo()
    assert world.provider._slots.reserved == 1
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    order_id = digest(offer.quote, world.buyer.escrow)
    done = CliRunner().invoke(cli.app, ["buyer", "release", order_id])
    assert done.exit_code == 0 and world.provider._slots.reserved == 0, done.output


# -- the shared folder ------------------------------------------------------------------------------
def test_pool_file(tmp_path):
    now = [1000]
    one, two = (nodes.Pool(tmp_path, 1, clock=lambda: now[0]) for _ in range(2))
    assert one.reserve("a", 1060) and two.reserve("a", 1060) and not two.reserve("b", 1060)
    assert two.state() == (0, 1, 1060) and two.acquire("b") is None
    handle = two.acquire("a", 1090)
    assert handle is not None and one.state() == (1, 0, 1090) and not one.reserve("c", 1100)
    two.release(handle)
    assert one.state() == (0, 0, None) and one.reserve("c", 1100)
    now[0] = 1100
    assert one.state() == (0, 0, None) and one.reserve("d", 1160)
    one.cancel("d")
    assert two.state()[1] == 0
    (tmp_path / "state.json").write_text("{}", encoding="utf-8")
    assert one.state()[0] == 1 and not one.reserve("e", 1200) and one.acquire() is None, "unreadable counts as full"


def test_next_free_is_the_earliest_known_end(tmp_path):
    slots = LoadReport(2, timeout=30, clock=lambda: 0.0, wall=lambda: 1000)
    assert slots.next_free() is None
    slots.reserve("a", 1050)
    assert slots.next_free() is None and slots.acquire(8, "m")
    assert slots.next_free() == 30
    report = slots.report(profile="m", output_tokens=8, deadline=60, timeout=30, accepting=True)
    assert (report["admission"], report["running"], report["reserved"]) == ("busy", 1, 1)
    assert json.dumps(report).count('"a"') == 0
