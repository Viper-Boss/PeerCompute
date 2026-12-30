"""Orders must end correctly without extra transactions, through short outages, crashes and pauses.

Each fault ends in `ended`, which checks the final on-chain state, the three balances and the number of runs,
and prints them (`pytest -rP` shows the lines).
"""

import sqlite3
import threading
import time

import pytest
from conftest import PRICE, START, URL
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from peercompute import cli
from peercompute.backends import Generation
from peercompute.buyer import BuyerError, BuyerService, ProviderRefused
from peercompute.chain import Chain, ChainError
from peercompute.local import LockedError
from peercompute.protocol import digest
from peercompute.provider import Refused, admin_app
from peercompute.store import Store

UNPAID, LOCKED, PAID = (START, 0, 0), (START - PRICE, 0, PRICE), (START - PRICE, PRICE, 0)


def ended(world, purchase, state, balances, runs):
    order_id = purchase if isinstance(purchase, str) else purchase.order_id
    actual = (world.chain.order(order_id).state, world.balances(), world.backend.calls)
    print("OUTCOME state=%s buyer/seller/escrow=%s runs=%s" % actual)
    assert actual == (state, balances, runs)


def unavailable(*_):
    raise ChainError("temporary outage")


def wait_past(world, deadline):
    """Real time only: nothing is mined by hand and no transaction is sent."""
    time.sleep(max(0, deadline + 2 - time.time()))
    late = time.monotonic() + 15  # a busy computer mines its blocks some seconds late
    while world.chain.block_time() <= deadline:
        assert time.monotonic() < late, "the chain has stopped on its own"
        time.sleep(0.2)


# -- 1. idle chain ----------------------------------------------------------------------------------
def test_idle_buyer_gets_a_refund_without_the_provider(world):
    world.provider.config.offer.delivery_window = 20
    purchase = world.buy()
    deadline = world.chain.order(purchase.order_id).deliver_by
    time.sleep(max(0, deadline - 3 - time.time()))
    with pytest.raises(ChainError, match="TooEarly"):
        world.buyer.close("refund", purchase.order_id)
    wait_past(world, deadline)
    world.buyer.close("refund", purchase.order_id)
    ended(world, purchase, "Refunded", UNPAID, 0)


def test_idle_provider_collects_without_the_buyer(world):
    world.provider.config.offer.review_window = 12
    purchase = world.buy()
    assert world.buyer.collect(purchase).ok
    deadline = world.chain.order(purchase.order_id).review_by
    time.sleep(max(0, deadline - 3 - time.time()))
    world.provider.sweep()
    with pytest.raises(ChainError, match="TooEarly"):
        world.provider.chain.close("claim", purchase.order_id)
    wait_past(world, deadline)
    world.provider.sweep()
    ended(world, purchase, "Settled", PAID, 1)


def test_reads_do_not_fail_while_blocks_are_mined(world):
    order_id, stop, failures, reads = world.buy().order_id, threading.Event(), [], []

    def read():
        chain = Chain(world.rpc, world.deployment)
        while not stop.is_set():
            try:
                reads.append(chain.order(order_id).state)
            except Exception as error:
                failures.append(str(error))

    threads = [threading.Thread(target=read) for _ in range(2)]
    [t.start() for t in threads]
    for _ in range(200):
        world.chain.w3.provider.make_request("anvil_mine", ["0x1"])
    stop.set()
    [t.join() for t in threads]
    assert not failures and set(reads) == {"Funded"}


# -- 2. results stay available ----------------------------------------------------------------------
def test_result_survives_outage_restart_and_new_config(world, monkeypatch):
    world.provider.config.offer.result_ttl = 100
    purchase = world.buy()
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "deliver", unavailable)
        reply = world.http.post("/v0/inference", json=purchase.sent.model_dump())
        assert reply.json()["error"] == "chain_unavailable"
        world.advance(30)
        world.provider.sweep()
        assert world.chain.order(purchase.order_id).state == "Funded"
    restarted = world.restart(result_ttl=60)  # a shorter promise applies to new quotes only
    restarted.sweep()
    order = world.chain.order(purchase.order_id)
    assert order.state == "Delivered"
    committed = order.review_by - order.review_window

    assert world.buyer.collect(purchase).ok
    world.buyer.close("confirm", purchase.order_id)
    world.advance(committed + 90 - world.chain.block_time())
    with monkeypatch.context() as patch:
        patch.setattr(restarted.chain, "block_time", unavailable)
        with pytest.raises(ChainError):
            restarted.sweep()
    restarted.sweep()
    assert world.buyer.collect(purchase).ok, "kept for 100 s after the commit, although already settled"
    world.advance(15)
    restarted.sweep()
    assert restarted.store.get(purchase.order_id)["delivery"] is None
    with pytest.raises(ProviderRefused, match="erased"):
        world.buyer.collect(purchase)
    ended(world, purchase, "Settled", PAID, 1)


def test_result_is_kept_while_the_chain_does_not_answer(world, monkeypatch):
    world.provider.config.offer.result_ttl = 60
    purchase = world.buy()
    assert world.buyer.collect(purchase).ok
    world.advance(200)
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "order", unavailable)
        world.provider.sweep()
    assert world.provider.store.get(purchase.order_id)["delivery"] is not None
    world.provider.sweep()
    assert world.provider.store.get(purchase.order_id)["delivery"] is None
    ended(world, purchase, "Settled", PAID, 1)


def test_journal_from_v0_1_is_upgraded(tmp_path):
    path = tmp_path / "orders.sqlite"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE orders (id TEXT PRIMARY KEY, offer TEXT NOT NULL, forget_after INTEGER NOT NULL,"
        " state TEXT NOT NULL DEFAULT 'quoted', request_digest TEXT, delivery TEXT, completed_at INTEGER)"
    )
    old.execute("INSERT INTO orders VALUES ('a', '{}', 1, 'done', 'r', 'answer', 1000)")
    old.execute("INSERT INTO orders VALUES ('b', '{}', 1, 'closed', 'r', 'answer', 1000)")
    old.commit()
    old.close()
    for _ in range(2):
        store = Store(path)
        store.erase_outputs(1050, 100)
        assert store.get("b")["delivery"] == "answer"
        store.close()
    store = Store(path)
    store.erase_outputs(1101, 100)
    assert (store.get("a")["delivery"], store.get("b")["delivery"]) == ("answer", None)
    store.close()


# -- 3. paying ---------------------------------------------------------------------------------------
def record(world, purchase):
    return (world.buyer_home / f"orders/{purchase.order_id}.json").read_bytes()


def test_repeated_and_conflicting_payment_calls(world):
    purchase = world.buy("original")
    assert world.buyer.collect(purchase).ok
    before, height = record(world, purchase), world.chain.w3.eth.get_transaction_count(world.buyer_address)
    again = world.buyer.fund(URL, purchase.offer, "original", 32)
    assert (again.sent, again.fund_tx, again.delivery) == (purchase.sent, purchase.fund_tx, purchase.delivery)
    for change in (("other", 32), ("original", 31), ("original", 32, 500), ("original", 32, 0, 7)):
        with pytest.raises(BuyerError, match="already has a different request"):
            world.buyer.fund(URL, purchase.offer, *change)
    assert record(world, purchase) == before
    assert world.chain.w3.eth.get_transaction_count(world.buyer_address) == height, "sent another transaction"
    ended(world, purchase, "Delivered", LOCKED, 1)


@pytest.mark.parametrize("prompts", [("same", "same"), ("one", "two")])
def test_simultaneous_payment_of_one_quote(world, prompts):
    offer, start, done = world.buyer.request_offer(URL, PRICE), threading.Barrier(2), []

    def attempt(prompt):
        chain = Chain(world.rpc, world.deployment, world.chain.account)  # as separate programs would
        service = BuyerService(chain, world.buyer_home, client=world.http)
        start.wait()
        try:
            done.append(service.fund(URL, offer, prompt, 32))
        except BuyerError as error:
            done.append(error)

    threads = [threading.Thread(target=attempt, args=(p,)) for p in prompts]
    [t.start() for t in threads]
    [t.join() for t in threads]
    paid = [d for d in done if not isinstance(d, Exception)]
    assert len(paid) == (2 if prompts[0] == prompts[1] else 1) and len(done) == 2
    assert all(p.sent == paid[0].sent and p.fund_tx == paid[0].fund_tx for p in paid)
    stored = world.buyer.load(paid[0].order_id)
    assert (stored.sent, stored.fund_tx) == (paid[0].sent, paid[0].fund_tx)
    assert world.buyer.collect(stored).ok
    assert world.chain.token.functions.allowance(world.buyer_address, world.deployment.escrow).call() == 0
    ended(world, stored, "Delivered", LOCKED, 1)


@pytest.mark.parametrize("resume", ["fund", "fetch"])
def test_crash_between_payment_and_its_record(world, monkeypatch, resume):
    offer, write = world.buyer.request_offer(URL, PRICE), world.buyer._write

    def crash(purchase):
        if purchase.fund_tx:
            raise KeyboardInterrupt
        write(purchase)

    with monkeypatch.context() as patch:
        patch.setattr(world.buyer, "_write", crash)
        with pytest.raises(KeyboardInterrupt):
            world.buyer.fund(URL, offer, "hello", 32)
    (order_id,) = world.buyer.list_ids()
    assert world.buyer.load(order_id).fund_tx is None and world.balances() == LOCKED
    if resume == "fund":
        purchase = world.buyer.fund(URL, offer, "hello", 32)
        assert purchase.fund_tx and world.buyer.load(order_id).fund_tx == purchase.fund_tx
    else:
        purchase = world.buyer.load(order_id)
    assert world.buyer.collect(purchase).ok
    tx = world.buyer.load(order_id).fund_tx
    assert world.chain.w3.eth.get_transaction_receipt(tx)["to"] == world.deployment.escrow
    ended(world, purchase, "Delivered", LOCKED, 1)


def test_crash_before_payment_can_be_resumed(world, monkeypatch):
    offer = world.buyer.request_offer(URL, PRICE)
    with monkeypatch.context() as patch:
        patch.setattr(world.chain, "fund", unavailable)
        with pytest.raises(ChainError):
            world.buyer.fund(URL, offer, "hello", 32)
    (order_id,) = world.buyer.list_ids()
    before = world.buyer.load(order_id).sent
    purchase = world.buyer.fund(URL, offer, "hello", 32)
    assert purchase.sent == before and world.buyer.collect(purchase).ok
    ended(world, purchase, "Delivered", LOCKED, 1)


def sent_by_buyer(world):
    return world.chain.w3.eth.get_transaction_count(world.buyer_address)


@pytest.mark.parametrize("lost", ["payment", "receipt of the authorisation"])
def test_retry_reuses_the_authorisation(world, monkeypatch, lost):
    offer, before = world.buyer.request_offer(URL, PRICE), sent_by_buyer(world)
    approve = world.chain.approve

    def approved_but_unknown(amount):
        approve(amount)
        raise ChainError("no answer")

    with monkeypatch.context() as patch:
        if lost == "payment":
            patch.setattr(world.chain, "fund", unavailable)
        else:
            patch.setattr(world.chain, "approve", approved_but_unknown)
        with pytest.raises(ChainError):
            world.buyer.fund(URL, offer, "hello", 32)
    assert world.chain.allowance() == PRICE and world.balances() == UNPAID
    purchase = world.buyer.fund(URL, offer, "hello", 32)
    assert sent_by_buyer(world) - before == 2, "one authorisation and one payment"
    assert world.chain.allowance() == 0 and world.buyer.load(purchase.order_id).fund_tx == purchase.fund_tx
    ended(world, purchase, "Funded", LOCKED, 0)


@pytest.mark.parametrize("existing, transactions, left", [(PRICE - 1, 2, 0), (PRICE, 1, 0), (PRICE + 5, 1, 5)])
def test_existing_authorisation(world, existing, transactions, left):
    world.chain.approve(existing)
    before = sent_by_buyer(world)
    purchase = world.buy()
    assert (sent_by_buyer(world) - before, world.chain.allowance()) == (transactions, left)
    ended(world, purchase, "Funded", LOCKED, 0)


@pytest.mark.parametrize("authorised", [False, True])
def test_expired_quote_is_neither_authorised_nor_paid(world, monkeypatch, authorised):
    offer = world.buyer.request_offer(URL, PRICE)
    if authorised:
        with monkeypatch.context() as patch:
            patch.setattr(world.chain, "fund", unavailable)
            with pytest.raises(ChainError):
                world.buyer.fund(URL, offer, "hello", 32)
    world.advance(65)
    before = sent_by_buyer(world)
    with pytest.raises(ChainError, match="expired"):
        world.buyer.fund(URL, offer, "hello", 32)
    assert sent_by_buyer(world) == before
    ended(world, world.buyer.list_ids()[0], "None", UNPAID, 0)
    if authorised:  # the next order uses what the expired one left
        purchase = world.buy()
        assert sent_by_buyer(world) - before == 1 and world.chain.allowance() == 0
        ended(world, purchase, "Funded", LOCKED, 0)


# -- 4. output limits -------------------------------------------------------------------------------
def answer(world, tokens):
    def generate(*_):
        world.backend.calls += 1
        return Generation("some words", 1, tokens)

    world.backend.generate = generate


@pytest.mark.parametrize("tokens", [1, 2])
def test_output_up_to_the_limit_is_paid(world, tokens):
    answer(world, tokens)
    purchase = world.buy(max_tokens=2)
    assert world.buyer.collect(purchase).ok
    world.advance(65)
    world.provider.sweep()
    ended(world, purchase, "Settled", PAID, 1)


@pytest.mark.parametrize("outage", [False, True])
def test_output_over_the_limit_is_refunded(world, monkeypatch, outage):
    answer(world, 3)
    purchase = world.buy(max_tokens=2)
    with monkeypatch.context() as patch:
        if outage:
            patch.setattr(world.provider.chain, "close", unavailable)
        with pytest.raises(ProviderRefused, match="inference_failed"):
            world.buyer.collect(purchase)
        if outage:
            world.provider.sweep()
            ended(world, purchase, "Funded", LOCKED, 1)
    world.provider.sweep()
    world.advance(200)
    world.provider.sweep()
    with pytest.raises(ProviderRefused, match="inference_failed"):
        world.buyer.collect(purchase)
    ended(world, purchase, "Refunded", UNPAID, 1)


def test_failed_check_shows_the_choices_and_decides_nothing(world, monkeypatch):
    purchase, real = world.buy(), world.buyer._call
    assert world.buyer.collect(purchase).ok
    before = record(world, purchase)
    monkeypatch.setattr(world.buyer, "_call", lambda *a, **k: {**real(*a, **k), "output": "forged"})
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    shown = CliRunner().invoke(cli.app, ["buyer", "fetch", purchase.order_id])
    assert shown.exit_code == 3
    for text in ("output digest does not match", "is Delivered", "review deadline: 20", "s left)", "buyer reject 0x",
                 "125001 to you, 125000 to the seller", "buyer confirm 0x", "do nothing"):
        assert text in shown.output, shown.output
    assert record(world, purchase) == before, "a bad answer replaced a good one"
    monkeypatch.setattr(world.buyer, "_call", lambda *a, **k: {"output": "not a delivery"})
    broken = CliRunner().invoke(cli.app, ["buyer", "fetch", purchase.order_id])
    assert broken.exit_code == 1 and "malformed delivery" in broken.output and "review deadline" in broken.output
    ended(world, purchase, "Delivered", LOCKED, 1)


# -- 5. pausing -------------------------------------------------------------------------------------
def test_quote_paid_during_a_pause_is_refunded(world):
    offer = world.buyer.request_offer(URL, PRICE)
    world.provider.paused = True
    world.provider.sweep()
    purchase = world.buyer.fund(URL, offer, "hello", 32)  # the buyer then goes away
    for _ in range(3):
        world.provider.sweep()
    ended(world, purchase, "Refunded", UNPAID, 0)
    world.provider.paused = False
    world.provider.sweep()
    with pytest.raises(ProviderRefused, match="refunded"):
        world.buyer.collect(purchase)
    ended(world, purchase, "Refunded", UNPAID, 0)
    fresh = world.buy()
    assert world.buyer.collect(fresh).ok
    ended(world, fresh, "Delivered", LOCKED, 1)


def test_unpaid_quote_survives_a_short_pause(world):
    offer = world.buyer.request_offer(URL, PRICE)
    world.provider.paused = True
    world.provider.sweep()
    world.provider.paused = False
    purchase = world.buyer.fund(URL, offer, "hello", 32)
    assert world.buyer.collect(purchase).ok
    ended(world, purchase, "Delivered", LOCKED, 1)


def test_pause_refund_waits_for_the_chain(world, monkeypatch):
    purchase = world.buy()
    world.provider.paused = True
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "close", unavailable)
        world.provider.sweep()
        ended(world, purchase, "Funded", LOCKED, 0)
        world.provider.paused = False  # already promised back, so it must not start now
        with pytest.raises(ProviderRefused, match="refunded"):
            world.buyer.collect(purchase)
    world.provider.sweep()
    ended(world, purchase, "Refunded", UNPAID, 0)


@pytest.mark.parametrize("winner", ["pause", "start", "still running"])
def test_pause_and_start_at_the_same_moment(world, monkeypatch, winner):
    """Each side has passed its own checks before the other acts; only the atomic state change decides."""
    purchase, store = world.buy(), world.provider.store
    if winner == "pause":
        real = store.start

        def start(*args):
            world.provider.paused = True
            world.provider.sweep()
            return real(*args)

        monkeypatch.setattr(store, "start", start)
        with pytest.raises(Refused, match="refunded"):
            world.provider.infer(purchase.sent)
        ended(world, purchase, "Refunded", UNPAID, 0)
    else:
        move, results = store.move, []

        def late(order_id, old, new):
            if old == "quoted" and not results:
                results.append(None)
                world.provider.paused = False
                if winner == "still running":
                    results.append(store.start(order_id, "a request"))
                else:
                    results.append(world.provider.infer(purchase.sent))
                world.provider.paused = True
            return move(order_id, old, new)

        monkeypatch.setattr(store, "move", late)
        world.provider.paused = True
        world.provider.sweep()
        if winner == "still running":
            assert results[1] is True and store.get(purchase.order_id)["state"] == "running"
            ended(world, purchase, "Funded", LOCKED, 0)
        else:
            assert store.get(purchase.order_id)["state"] == "done" and world.buyer.collect(purchase).ok
            ended(world, purchase, "Delivered", LOCKED, 1)


def test_running_order_finishes_during_a_pause(world):
    purchase, entered, release = world.buy(), threading.Event(), threading.Event()
    real, verdicts = world.backend.generate, []

    def slow(*args):
        entered.set()
        release.wait(20)
        return real(*args)

    world.backend.generate = slow
    thread = threading.Thread(target=lambda: verdicts.append(world.buyer.collect(purchase)))
    thread.start()
    assert entered.wait(10)
    world.provider.paused = True
    world.provider.sweep()
    release.set()
    thread.join()
    assert verdicts[0].ok
    world.advance(65)
    world.provider.sweep()
    ended(world, purchase, "Settled", PAID, 1)


@pytest.fixture
def admin(world):
    """The admin interface of whichever provider instance is current."""
    headers = {"Authorization": "Bearer local-test"}
    return lambda path: TestClient(admin_app(world.provider, "local-test")).post(path, headers=headers)


@pytest.mark.parametrize("paid", ["before the pause", "during the pause"])
def test_quick_resume_does_not_forget_paid_orders(world, admin, paid):
    offer, unpaid = world.buyer.request_offer(URL, PRICE), world.buyer.request_offer(URL, PRICE)
    if paid == "during the pause":
        admin("/pause")
    purchase = world.buyer.fund(URL, offer, "hello", 32)
    admin("/pause")
    for _ in range(2):  # no sweep has run
        assert admin("/resume").json() == {"paused": False}
    ended(world, purchase, "Refunded", UNPAID, 0)
    with pytest.raises(ProviderRefused, match="refunded"):
        world.buyer.collect(purchase)
    for _ in range(2):
        world.provider.sweep()
    ended(world, purchase, "Refunded", UNPAID, 0)
    later = world.buyer.fund(URL, unpaid, "hello", 32)  # an old quote, paid only after resuming
    world.provider.sweep()
    assert world.buyer.collect(later).ok
    ended(world, later, "Delivered", LOCKED, 1)


class Barrier:
    """Holds one call made by another thread, before or after it does its work, until told to go on."""

    def __init__(self, monkeypatch, owner, name, holds=lambda *_: True, after=True):
        self.reached, self.go_on, self.value = threading.Event(), threading.Event(), None
        real = getattr(owner, name)

        def held(*args, **kwargs):
            if self.reached.is_set() or not holds(*args):
                return real(*args, **kwargs)
            self.value = real(*args, **kwargs) if after else None
            self.reached.set()
            assert self.go_on.wait(30)
            return self.value if after else real(*args, **kwargs)

        monkeypatch.setattr(owner, name, held)


def in_background(action):
    results = []

    def run():
        try:
            results.append(action())
        except Exception as error:
            results.append(error)

    thread = threading.Thread(target=run)
    thread.start()

    def finish():
        thread.join(30)
        assert results, "still running"
        return results[0]

    return finish


@pytest.mark.parametrize("target", [0, 1])
@pytest.mark.parametrize("swapped", [False, True])
def test_payment_after_its_check_but_before_the_end_of_the_pause(world, admin, monkeypatch, target, swapped):
    """The order was read as unpaid, is paid while the pause is still shown, and only then is that reading used."""
    offers = {digest(o.quote, world.deployment.escrow): o
              for o in (world.buyer.request_offer(URL, PRICE) for _ in range(2))}
    admin("/pause")
    ids = world.provider.store.quoted_ids()
    if swapped:
        ids.reverse()
        monkeypatch.setattr(world.provider.store, "quoted_ids", lambda: ids)
    check = Barrier(monkeypatch, world.provider.chain, "order", holds=lambda i: i == ids[target])
    resumed = in_background(lambda: admin("/resume").json())
    assert check.reached.wait(10) and check.value.state == "None"
    purchase = world.buyer.fund(URL, offers[ids[target]], "hello", 32)
    assert world.chain.order(purchase.order_id).state == "Funded"
    assert world.provider.paused and world.http.get("/v0/info").json()["accepting"] is False
    check.go_on.set()
    assert resumed() == {"paused": False} and not world.provider.paused
    world.provider.sweep()
    ended(world, purchase, "Refunded", UNPAID, 0)
    later = world.buyer.fund(URL, offers[ids[1 - target]], "hello", 32)
    world.provider.sweep()
    assert world.buyer.collect(later).ok
    ended(world, later, "Delivered", LOCKED, 1)


def post_inference(world, purchase):
    return in_background(lambda: world.http.post("/v0/inference", json=purchase.sent.model_dump()))


def still_sells(world):
    """The only slot is free again and a new order goes through."""
    calls, purchase = world.backend.calls, world.buy()
    assert world.buyer.collect(purchase).ok and world.backend.calls == calls + 1
    assert world.chain.order(purchase.order_id).state == "Delivered"


@pytest.mark.parametrize("held", ["before taking a slot", "before the start is stored"])
@pytest.mark.parametrize("resumed", [False, True])
def test_order_not_started_when_the_pause_is_confirmed_never_starts(world, admin, monkeypatch, held, resumed):
    purchase = world.buy()
    owner, name = (world.provider._slots, "acquire") if "slot" in held else (world.provider.store, "start")
    with monkeypatch.context() as patch:
        hold = Barrier(patch, owner, name, after=False)
        reply = post_inference(world, purchase)
        assert hold.reached.wait(10)
        assert admin("/pause").json() == {"paused": True}
        assert world.http.get("/v0/info").json()["accepting"] is False
        assert world.provider.store.get(purchase.order_id)["state"] == "quoted" and world.backend.calls == 0
        if resumed:  # both answers are in before the request goes on
            assert admin("/resume").json() == {"paused": False}
        hold.go_on.set()
        assert reply().status_code in (502, 503)
    assert world.provider.paused is not resumed
    world.provider.sweep()
    ended(world, purchase, "Refunded", UNPAID, 0)
    admin("/resume")
    still_sells(world)


def test_order_started_before_the_pause_is_confirmed_runs_once(world, admin, monkeypatch):
    purchase = world.buy()
    with monkeypatch.context() as patch:
        hold = Barrier(patch, world.provider.store, "start", after=True)
        reply = post_inference(world, purchase)
        assert hold.reached.wait(10) and hold.value is True
        assert admin("/pause").json() == {"paused": True}, "a running order must not hold up the pause"
        world.provider.sweep()
        assert world.provider.store.get(purchase.order_id)["state"] == "running"
        hold.go_on.set()
        assert reply().status_code == 200
    world.provider.sweep()
    assert world.provider.paused
    ended(world, purchase, "Delivered", LOCKED, 1)
    assert admin("/resume").status_code == 200
    assert world.buyer.collect(purchase).ok and world.backend.calls == 1
    still_sells(world)


def test_order_about_to_start_while_switching_waits_for_the_decision(world, admin, monkeypatch):
    purchase = world.buy()
    start = Barrier(monkeypatch, world.provider.store, "start", after=False)
    reply = post_inference(world, purchase)
    assert start.reached.wait(10)
    monkeypatch.setattr(world.provider.chain, "close", unavailable)  # so the pause itself cannot refund it
    monkeypatch.setattr(world.provider.store, "quoted_ids", lambda: [])
    admin("/pause")
    height = Barrier(monkeypatch, world.provider.chain, "height", after=False)
    resumed = in_background(lambda: admin("/resume").json())
    assert height.reached.wait(10)
    start.go_on.set()
    answer = reply()
    assert (answer.status_code, answer.json()["error"]) == (503, "busy")
    height.go_on.set()
    assert resumed() == {"paused": False}
    monkeypatch.undo()
    world.provider.sweep()
    ended(world, purchase, "Refunded", UNPAID, 0)
    still_sells(world)


def test_no_quote_is_issued_once_the_pause_is_confirmed(world, admin, monkeypatch):
    hold = Barrier(monkeypatch, world.provider.store, "add_quote", after=False)
    reply = in_background(lambda: world.http.post(f"/v0/quotes/{world.buyer_address}"))
    assert hold.reached.wait(10)
    admin("/pause")
    hold.go_on.set()
    answer = reply()
    assert (answer.status_code, answer.json()["error"]) == (503, "paused")
    assert world.provider.store.quoted_ids() == []


def test_pause_stored_by_an_earlier_commit_is_inherited_once(world, admin):
    path = world.tmp / "seller/orders.sqlite"

    def edit(*statements):
        world.provider.store.close()
        db = sqlite3.connect(path)
        for statement in statements:
            db.execute(statement)
        db.commit()
        db.close()

    # As left behind by 10fac0f: a `flags` table and no `settings`.
    edit("DROP TABLE settings", "CREATE TABLE flags (name TEXT PRIMARY KEY)", "INSERT INTO flags VALUES ('paused')")
    assert world.restart().paused and world.http.get("/v0/info").json()["accepting"] is False
    assert world.restart().paused
    assert admin("/resume").status_code == 200
    for _ in range(2):
        assert not world.restart().paused, "paused again by the old record"
    # The same table without the entry means it was not paused; and a newer setting always wins.
    edit("DROP TABLE settings", "DELETE FROM flags")
    assert not world.restart().paused
    edit("INSERT INTO flags VALUES ('paused')")
    assert not world.restart().paused
    still_sells(world)


def pay_two(world):
    """Two unpaid quotes; returns a function that pays the n-th."""
    offers = [world.buyer.request_offer(URL, PRICE) for _ in range(2)]
    return lambda n: world.buyer.fund(URL, offers[n], "hello", 32)


@pytest.mark.parametrize("first", [0, 1])
def test_one_block_separates_refunded_from_valid_payments(world, admin, monkeypatch, first):
    """Both are paid while the provider is switching: one before the block is read, one before it is used."""
    pay = pay_two(world)
    admin("/pause")
    before_block = Barrier(monkeypatch, world.provider.chain, "height", after=False)
    before_query = Barrier(monkeypatch, world.provider.chain, "paid_until", after=False)
    resumed = in_background(lambda: admin("/resume").json())
    assert before_block.reached.wait(10)
    assert not world.provider.paused
    early = pay(first)
    before_block.go_on.set()
    assert before_query.reached.wait(10)
    late = pay(1 - first)
    for purchase in (early, late):  # neither may start before the decision
        with pytest.raises(Refused, match="just resuming") as refused:
            world.provider.infer(purchase.sent)
        assert refused.value.code == "busy"
    with pytest.raises(ProviderRefused, match="just resuming"):
        world.buyer.request_offer(URL, PRICE)
    world.provider.sweep()
    before_query.go_on.set()
    assert resumed() == {"paused": False}
    world.provider.sweep()

    block = world.provider.store.setting("resumed_after_block")
    receipt = world.chain.w3.eth.get_transaction_receipt
    assert receipt(early.fund_tx)["blockNumber"] <= block < receipt(late.fund_tx)["blockNumber"]
    ended(world, early, "Refunded", LOCKED, 0)  # what is still locked belongs to the other order
    assert world.buyer.collect(late).ok
    ended(world, late, "Delivered", LOCKED, 1)


@pytest.mark.parametrize("side", ["before", "after"])
def test_payments_in_one_block_are_treated_alike(world, admin, monkeypatch, side):
    from eth_account import Account

    from peercompute import devchain

    other = Account.create()
    devchain.faucet(world.rpc, world.deployment, other.address, START)
    second = BuyerService(Chain(world.rpc, world.deployment, other), world.tmp / "other", client=world.http)
    offers = [(b, b.request_offer(URL, PRICE)) for b in (world.buyer, second)]
    for buyer, _ in offers:
        buyer.chain.approve(PRICE)
    admin("/pause")
    hold = Barrier(monkeypatch, world.provider.chain, "height", after=side == "after")
    resumed = in_background(lambda: admin("/resume").json())
    assert hold.reached.wait(10)

    rpc = world.chain.w3.provider.make_request
    rpc("evm_setAutomine", [False])
    rpc("evm_setIntervalMining", [0])
    payments = [in_background(lambda b=b, o=o: b.fund(URL, o, "hello", 32)) for b, o in offers]
    stop_at = time.monotonic() + 10
    while int(rpc("txpool_status", [])["result"]["pending"], 16) < 2:
        assert time.monotonic() < stop_at
        time.sleep(0.02)
    rpc("evm_mine", [])
    rpc("evm_setAutomine", [True])
    rpc("evm_setIntervalMining", [1])
    purchases = [finish() for finish in payments]
    blocks = {world.chain.w3.eth.get_transaction_receipt(p.fund_tx)["blockNumber"] for p in purchases}
    assert len(blocks) == 1

    hold.go_on.set()
    resumed()
    world.provider.sweep()
    states = {world.chain.order(p.order_id).state for p in purchases}
    if side == "before":
        assert states == {"Refunded"} and world.backend.calls == 0
        assert world.chain.balance(world.deployment.escrow) == 0
    else:
        assert states == {"Funded"}
        assert world.buyer.collect(purchases[0]).ok and second.collect(purchases[1]).ok
        assert world.backend.calls == 2 and world.chain.balance(world.deployment.escrow) == 2 * PRICE


@pytest.mark.parametrize("crash", ["before the decision is stored", "before the refund"])
def test_crash_while_resuming(world, admin, monkeypatch, crash):
    pay = pay_two(world)
    admin("/pause")
    hold = Barrier(monkeypatch, world.provider.chain, "height", after=False)
    resumed = in_background(world.provider.resume)
    assert hold.reached.wait(10)
    early = pay(0)
    with monkeypatch.context() as patch:
        if crash == "before the refund":
            patch.setattr(world.provider.chain, "close", unavailable)
        else:
            patch.setattr(world.provider.store, "end_pause", unavailable)
        hold.go_on.set()
        failure = resumed()
        assert (failure is None) == (crash == "before the refund")
    ended(world, early, "Funded", LOCKED, 0)
    sent = world.chain.w3.eth.get_transaction_count
    before = sent(world.seller)

    world.restart()
    assert world.provider.paused == (crash == "before the decision is stored")
    for _ in range(2):
        assert admin("/resume").status_code == 200
        world.provider.sweep()
    world.restart().sweep()
    assert sent(world.seller) - before == 1, "refunded exactly once"
    ended(world, early, "Refunded", UNPAID, 0)
    late = pay(1)
    world.provider.sweep()
    assert world.buyer.collect(late).ok
    ended(world, late, "Delivered", LOCKED, 1)


@pytest.mark.parametrize("outage", ["height", "paid_until"])
def test_outage_while_switching_keeps_the_pause(world, admin, monkeypatch, outage):
    purchase = pay_two(world)(0)
    admin("/pause")
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "close", unavailable)
        patch.setattr(world.provider.chain, outage, unavailable)
        assert admin("/resume").json()["error"] == "still_paused"
        assert world.provider.paused and world.http.get("/v0/info").json()["accepting"] is False
    assert world.provider.store.setting("resumed_after_block") is None
    ended(world, purchase, "Funded", LOCKED, 0)
    assert admin("/resume").status_code == 200
    world.provider.sweep()
    ended(world, purchase, "Refunded", UNPAID, 0)


@pytest.mark.parametrize("owner, step", [("chain", "payments"), ("store", "due")])
def test_sweep_begun_in_a_pause_spares_a_payment_made_after_it(world, admin, monkeypatch, owner, step):
    offer = world.buyer.request_offer(URL, PRICE)
    admin("/pause")
    hold = Barrier(monkeypatch, getattr(world.provider, owner), step, after=False)
    swept = in_background(world.provider.sweep)
    assert hold.reached.wait(10)
    assert admin("/resume").status_code == 200
    purchase = world.buyer.fund(URL, offer, "hello", 32)
    world.provider.sweep()  # another sweep notes the payment while the first still believes in the pause
    hold.go_on.set()
    swept()
    ended(world, purchase, "Funded", LOCKED, 0)
    assert world.buyer.collect(purchase).ok
    ended(world, purchase, "Delivered", LOCKED, 1)


def test_resume_needs_the_chain_and_survives_a_restart(world, admin, monkeypatch):
    purchase = world.buy()
    admin("/pause")
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "order", unavailable)
        reply = admin("/resume")
        assert (reply.status_code, reply.json()["error"]) == (503, "still_paused")
        world.provider.sweep()
    assert world.http.get("/v0/info").json()["accepting"] is False
    ended(world, purchase, "Funded", LOCKED, 0)
    world.restart()
    assert world.provider.paused, "a restart must not end the pause"
    assert admin("/resume").status_code == 200 and not world.provider.paused
    ended(world, purchase, "Refunded", UNPAID, 0)
    assert not world.restart().paused


def test_resume_with_a_failing_refund_still_refunds_later(world, admin, monkeypatch):
    purchase = world.buy()
    admin("/pause")
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "close", unavailable)
        assert admin("/resume").status_code == 200
        ended(world, purchase, "Funded", LOCKED, 0)
        with pytest.raises(ProviderRefused, match="refunded"):
            world.buyer.collect(purchase)
    for _ in range(2):
        world.provider.sweep()
    ended(world, purchase, "Refunded", UNPAID, 0)


def test_resume_sweep_and_request_at_once(world, admin):
    """Whoever wins, the order is either refunded without a run or delivered after exactly one."""
    purchase = world.buy()
    admin("/pause")
    start, results = threading.Barrier(5), []

    def attempt(action):
        start.wait()
        try:
            results.append(action())
        except Refused as error:
            results.append(error.code)

    actions = [world.provider.resume, world.provider.resume, world.provider.sweep, world.provider.sweep,
               lambda: world.provider.infer(purchase.sent)]
    threads = [threading.Thread(target=attempt, args=(a,)) for a in actions]
    [t.start() for t in threads]
    [t.join() for t in threads]
    world.provider.sweep()
    assert len(results) == 5 and not world.provider.paused
    ended(world, purchase, "Refunded", UNPAID, 0)


# -- 6. one provider per folder ---------------------------------------------------------------------
def test_second_instance_leaves_a_running_order_alone(world):
    purchase, entered, release = world.buy(), threading.Event(), threading.Event()
    real, verdicts = world.backend.generate, []

    def slow(*args):
        entered.set()
        release.wait(20)
        return real(*args)

    world.backend.generate = slow
    thread = threading.Thread(target=lambda: verdicts.append(world.buyer.collect(purchase)))
    thread.start()
    assert entered.wait(10)
    for _ in range(2):
        with pytest.raises(LockedError, match="another provider is running"):
            world.new_provider()
    world.provider.sweep()
    release.set()
    thread.join()
    assert verdicts[0].ok
    ended(world, purchase, "Delivered", LOCKED, 1)


def test_late_result_never_replaces_a_final_state(world):
    purchase, store, real = world.buy(), world.provider.store, world.backend.generate

    def closed_meanwhile(*args):
        assert store.move(purchase.order_id, "running", "failed")
        world.provider.sweep()
        return real(*args)

    world.backend.generate = closed_meanwhile
    with pytest.raises(ProviderRefused, match="refunded"):
        world.buyer.collect(purchase, wait=3)
    row = store.get(purchase.order_id)
    assert (row["state"], row["delivery"]) == ("refunded", None)
    store.set_delivery(purchase.order_id, "late")
    assert not store.finish(purchase.order_id, "late", 1) and store.get(purchase.order_id)["delivery"] is None
    ended(world, purchase, "Refunded", UNPAID, 1)
