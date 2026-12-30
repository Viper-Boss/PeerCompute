"""Older folders, lost records and a chain that goes back: nothing is run, paid or given back twice, and nothing is guessed."""

import contextlib
import json
import shutil
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import PRICE, START, URL
from metered_world import STEP, Writer, make_world
from test_api import Desk, publish
from typer.testing import CliRunner
from web3.exceptions import BlockNotFound

import recovery_lab

from peercompute import buyer, cli, devchain, reconcile, recovery
from peercompute.buyer import BuyerError, BuyerService, ProviderRefused
from peercompute.metered import StagedStream, TooLow
from peercompute.protocol import charge, units
from peercompute.provider import Refused
from peercompute.webui import explain


def copied(home, to):
    recovery_lab.copy_folder(home, to)
    return to


def put_back(copy, home, only=None):
    """`only`: these files; otherwise the whole folder but its key."""
    for path in home.iterdir():
        if path.name != "test-key" and not only:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    recovery_lab.copy_folder(copy, home, only)


def looks(report):
    return {e["order"]: (e["here"], e["chain"], e["found"], e["why"]) for e in report["orders"]}


def of_seller(w):
    return reconcile.seller(w.tmp / "seller", w.provider.chain, w.seller)


def of_buyer(w):
    return reconcile.buyer(w.buyer_home, w.chain, w.buyer_address)


# -- wherever a program ends ----------------------------------------------------------------------------
def test_ended_anywhere_and_older_folders(tmp_path):
    """Some of the trials of scripts/recovery_lab.py; the report in docs/results has all of them."""
    crashed = [(side, kind, None, end) for side, end in (("buyer", 11), ("seller", 9)) for kind in recovery_lab.KINDS]
    # From before the order, which was paid since; and one from the middle of it.
    lost = [("buyer", "fixed", 1, 9), ("buyer", "metered", 3, 10), ("buyer", "staged", 0, 10), ("seller", "fixed", 0, 5), ("seller", "metered", 0, 11)]
    behind = [("seller", "metered", 6, 13), ("seller", "staged", 13, 23), ("buyer", "staged", 6, 16)]
    done = {}
    with recovery_lab.Lab(tmp_path) as lab:
        for what in crashed + lost + behind:
            done[what] = recovery_lab.trial(lab, *what)
        for what in lost[3:4] + behind[:1]:
            done[(*what, "database only")] = recovery_lab.trial(lab, *what, whole=False)
    assert not (wrong := [said for said in done.values() if said["wrong"]]), json.dumps(wrong)
    assert all(done[what]["held"] == [what[0]] and done[what]["refused_while_held"] in ("older_records", "paused") for what in lost)
    assert not any(done[what]["held"] for what in crashed)


def test_program_never_ends_in_a_later_question_than_planned(tmp_path, monkeypatch):
    """On a busy computer the first question may get no offer in time: then it is asked again. And a plan for a step that
    never comes ends the program after its last step."""
    info, late = BuyerService.info, []

    def slow_once(*args, **more):
        late.append(1)
        if len(late) == 1:
            raise ConnectionError("no answer within 3 s")
        return info(*args, **more)

    with recovery_lab.Lab(tmp_path) as lab:
        monkeypatch.setattr(BuyerService, "info", slow_once)
        said = recovery_lab.trial(lab, "seller", "staged", 13, 23)
        assert len(late) > 1 and said["wrong"] == [] and said["next"] == "answered", said
        assert (said["copy_of_step"], said["ended_after_step"]) == (13, 23)
        said = recovery_lab.trial(lab, "seller", "staged", None, 40)
        assert said["wrong"] == [] and said["next"] == "answered", said
        assert said["ended_after_step"] == said["copy_of_step"] == said["steps"] < 40


# -- seller ---------------------------------------------------------------------------------------------
def test_old_database_is_noticed_by_the_count_of_runs(world):
    """It says `quoted`, but the order was run since. Nothing about that is on the chain."""
    w, order = world, world.buy()
    before = copied(w.tmp / "seller", w.tmp / "copy")
    w.provider.chain.deliver = lambda *_: (_ for _ in ()).throw(OSError("the program ends before the delivery"))
    with pytest.raises(BuyerError):
        w.buyer.collect(order, wait=2)
    assert w.backend.calls == 1
    w.provider.store.close()
    put_back(before, w.tmp / "seller", ["orders.sqlite"])
    w.restart()
    with pytest.raises(ProviderRefused):
        w.buyer.collect(order, wait=0)
    assert w.backend.calls == 1 and w.balances() == (START, 0, 0)
    w.buyer.collect(w.buy("another"), wait=5)  # taken at once: nothing is unknown
    w.restart()  # and the same folder is not old for ever
    waiting = w.buy("paid before a restart")
    w.restart()
    w.buyer.collect(waiting, wait=5)
    assert w.backend.calls == 3


def test_whole_old_folder_needs_the_word_of_its_owner(world, monkeypatch):
    w, order = world, world.buy()
    w.provider.store.close()
    with pytest.raises(Exception, match="no orders of a seller"):
        cli.provider_reconcile(restored=True, home=w.tmp / "nobody")
    assert CliRunner().invoke(cli.app, ["provider", "reconcile", "--restored", "--home", str(w.tmp / "seller")]).exit_code == 0
    w.restart()
    assert w.balances() == (START, 0, 0) and w.provider.store.get(order.order_id)["state"] == "refunded"
    assert not (w.tmp / "seller" / recovery.RESTORED).exists() and w.backend.calls == 0


def test_a_record_behind_the_chain_makes_all_others_doubtful(world):
    w, delivered, waiting = world, world.buy("one"), world.buy("two")
    before = copied(w.tmp / "seller", w.tmp / "copy")
    w.buyer.collect(delivered, wait=5)
    w.provider.store.close()
    put_back(before, w.tmp / "seller")  # with the count of runs, which says nothing now
    assert looks(of_seller(w))[delivered.order_id] == ("quoted", "Delivered", "open", "older")
    w.restart()
    assert w.balances() == (START - PRICE, 0, PRICE) and w.backend.calls == 1
    with pytest.raises(ProviderRefused):
        w.buyer.collect(waiting, wait=0)
    w.advance(200)
    w.provider.sweep()
    w.provider.sweep()
    assert w.balances() == (START - PRICE, PRICE, 0) and w.backend.calls == 1  # paid for the one delivery, once


def test_missing_order_holds_back_new_ones_until_the_owner_decides(world):
    w = world
    known = w.buy("known")
    w.provider.sweep()
    before = copied(w.tmp / "seller", w.tmp / "copy")
    lost = w.buy("lost")
    w.provider.store.close()
    put_back(before, w.tmp / "seller")
    w.restart()
    status = w.provider.status()
    assert status["quotes"]["reason"] == "checking" and status["recovery"]["waiting"] == {lost.order_id: "not_here"}
    assert not w.provider.takes_orders()
    assert w.balances() == (START - PRICE, 0, PRICE)  # `known` went back, for the lost one a word is needed
    w.provider.sweep()
    with pytest.raises(ProviderRefused, match="paused"):
        w.buyer.request_offer(URL, PRICE)
    assert looks(of_seller(w))[lost.order_id] == (None, "Funded", "unknown", "not_here") and of_seller(w)["holds_new_orders"]
    assert w.provider.recovery.settle() == [lost.order_id] and w.provider.recovery.settle() == []
    assert w.balances() == (START, 0, 0) and w.provider.takes_orders()
    w.buyer.collect(w.buy("next"), wait=5)
    assert w.backend.calls == 1 and looks(of_seller(w))[known.order_id][2] == "settled"


def test_owner_may_go_on_with_an_order_unknown(world):
    w, lost = world, world.buy("lost")
    w.provider.store.close()
    (w.tmp / "seller" / "orders.sqlite").unlink()
    w.restart()
    assert w.provider.recovery.accept() == [lost.order_id] and w.provider.takes_orders()
    w.restart()
    assert w.provider.takes_orders() and w.balances()[2] == PRICE  # remembered, and nothing was sent
    w.advance(200)
    w.buyer.close("refund", lost.order_id)
    assert w.balances() == (START, 0, 0)


def test_lost_delivery_is_collected_once(world):
    w, order = world, world.buy()
    w.buyer.collect(order, wait=5)
    w.provider.store.close()
    (w.tmp / "seller" / "orders.sqlite").unlink()
    w.restart()
    assert w.provider.takes_orders()  # nothing can happen twice to a delivered order
    w.provider.sweep()
    assert w.balances()[1] == 0
    after = w.buy("paid before another restart")
    w.restart()  # the lost one was seen before, so it says nothing about the records of today
    w.buyer.collect(after, wait=5)
    w.buyer.close("confirm", after.order_id)
    assert w.backend.calls == 2 and w.balances() == (START - 2 * PRICE, PRICE, PRICE)
    w.advance(200)
    for _ in range(3):
        w.provider.sweep()
    assert w.balances() == (START - 2 * PRICE, 2 * PRICE, 0)


def test_nothing_is_promised_or_run_before_the_first_comparison(world, monkeypatch):
    w, order = world, world.buy()
    w.provider.store.close()
    with monkeypatch.context() as broken:
        broken.setattr(recovery, "paid", lambda *_, **__: (_ for _ in ()).throw(OSError("no chain")))
        w.restart()
        assert w.provider.recovery.view() == {"checked": False, "holds_new_orders": True, "waiting": {}}
        busy_seen = threading.Event()
        orig_infer = w.provider.infer

        def watch_infer(*args, **kwargs):
            try:
                return orig_infer(*args, **kwargs)
            except Refused as error:
                if error.code == "busy":
                    busy_seen.set()
                raise

        real_monotonic = time.monotonic
        broken.setattr(w.provider, "infer", watch_infer)
        broken.setattr(buyer, "time", SimpleNamespace(
            time=time.time,
            sleep=time.sleep,
            monotonic=lambda: real_monotonic() + (20 if busy_seen.is_set() else 0),
        ))
        with pytest.raises(ProviderRefused, match="busy"):
            w.buyer.collect(order, wait=15)
        assert busy_seen.is_set() and w.backend.calls == 0
        with pytest.raises(ProviderRefused, match="paused"):
            w.buyer.request_offer(URL, PRICE)
    w.provider.sweep()
    w.buyer.collect(order, wait=10)
    assert w.backend.calls == 1 and w.provider.takes_orders()


def test_chain_that_goes_back(world):
    """What it has forgotten is done again: the same delivery and the same refund, and no second run."""
    w = world
    rpc = w.chain.w3.provider.make_request
    delivered, refunded = w.buy("one"), w.buy("two")
    point = rpc("evm_snapshot", [])["result"]
    w.buyer.collect(delivered, wait=5)
    w.buyer.close("confirm", delivered.order_id)
    w.provider.pause()
    w.provider.sweep()
    assert w.balances() == (START - PRICE, PRICE, 0)
    assert rpc("evm_revert", [point])["result"] and w.balances() == (START - 2 * PRICE, 0, 2 * PRICE)
    assert looks(of_seller(w)) == {delivered.order_id: ("closed", "Funded", "unknown", "chain_went_back"),
                                   refunded.order_id: ("refunded", "Funded", "unknown", "chain_went_back")}
    w.provider.sweep()
    w.provider.sweep()
    assert w.backend.calls == 1 and w.chain.order(delivered.order_id).state == "Delivered" and w.chain.order(refunded.order_id).state == "Refunded"
    w.buyer.close("confirm", delivered.order_id)
    assert w.balances() == (START - PRICE, PRICE, 0)


def test_delivery_that_the_chain_has_forgotten(world):
    """In review here, and paid but not delivered there: the stored answer is delivered again."""
    w, order = world, world.buy()
    rpc = w.chain.w3.provider.make_request
    point = rpc("evm_snapshot", [])["result"]
    w.buyer.collect(order, wait=5)
    w.provider.sweep()
    assert rpc("evm_revert", [point])["result"] and w.chain.order(order.order_id).state == "Funded"
    w.provider.sweep()
    w.provider.sweep()
    assert w.chain.order(order.order_id).state == "Delivered" and w.backend.calls == 1


def test_payment_that_the_chain_has_forgotten(world):
    w = world
    rpc, point = w.chain.w3.provider.make_request, None
    point = rpc("evm_snapshot", [])["result"]
    order = w.buy()
    w.provider.sweep()
    assert rpc("evm_revert", [point])["result"]
    w.provider.sweep()
    assert w.provider.recovery.view()["waiting"] == {order.order_id: "not_on_the_chain"} and not w.provider.takes_orders()
    assert looks(of_seller(w))[order.order_id][2:] == looks(of_buyer(w))[order.order_id][2:] == ("unknown", "not_on_the_chain")
    w.advance(100)  # the quote has expired, so it cannot come back
    w.provider.sweep()
    assert w.provider.takes_orders() and w.backend.calls == 0


def test_block_that_is_gone_means_that_the_chain_went_back(world, monkeypatch):
    """The test chain can take blocks back while it makes one. Then it goes on at a greater height, and the block that
    the seller remembers is missing for good."""
    w = world
    rpc = w.chain.w3.provider.make_request
    point = rpc("evm_snapshot", [])["result"]
    order = w.buy()
    w.provider.sweep()
    eth, seen, get_block = w.provider.chain.w3.eth, w.provider.store.setting("seen_block"), w.provider.chain.w3.eth.get_block
    assert rpc("evm_revert", [point])["result"]
    while w.chain.height() <= seen:
        rpc("evm_mine", [])

    def without_it(number, *more):
        if number == seen:
            raise BlockNotFound(f"Block with id: {number} not found.")
        return get_block(number, *more)

    monkeypatch.setattr(eth, "get_block", without_it)
    w.provider.sweep()
    assert w.provider.recovery.view() == {"checked": True, "holds_new_orders": True, "waiting": {order.order_id: "not_on_the_chain"}}


@pytest.mark.parametrize("noted", ["in the same sweep", "by the request of the buyer"])
def test_chain_goes_back_to_a_point_after_the_last_look(world, noted):
    """The payment came after the block that the last sweep remembered, and that block is still there."""
    w = world
    rpc = w.chain.w3.provider.make_request
    w.provider.sweep()
    point = rpc("evm_snapshot", [])["result"]
    order = w.buy()
    if noted == "in the same sweep":
        w.provider._notice_payments()
    else:
        w.buyer.collect(order, wait=5)
    assert rpc("evm_revert", [point])["result"] and w.chain.order(order.order_id).state == "None"
    w.provider.sweep()
    assert w.provider.recovery.view()["waiting"] == {order.order_id: "not_on_the_chain"} and not w.provider.takes_orders()


def test_claim_that_the_chain_has_forgotten_before_the_next_look(world, monkeypatch):
    """The seller got its money in the sweep, after that had compared the chain. It asks for it again."""
    w = world
    rpc, order, points, notice = w.chain.w3.provider.make_request, w.buy(), [], w.provider._notice_payments
    w.buyer.collect(order, wait=5)
    w.advance(w.chain.order(order.order_id).review_by - w.chain.block_time() + 1)
    monkeypatch.setattr(w.provider, "_notice_payments", lambda: (points.append(rpc("evm_snapshot", [])["result"]), notice()))
    w.provider.sweep()
    assert w.chain.order(order.order_id).state == "Settled" and w.balances() == (START - PRICE, PRICE, 0)
    monkeypatch.undo()
    assert rpc("evm_revert", points)["result"] and w.chain.order(order.order_id).state == "Delivered"
    w.provider.sweep()
    w.provider.sweep()
    assert w.chain.order(order.order_id).state == "Settled" and w.balances() == (START - PRICE, PRICE, 0) and w.backend.calls == 1


# -- buyer ----------------------------------------------------------------------------------------------
def test_buyer_who_lost_sight_of_a_payment_buys_nothing_new(world):
    w = world
    first = w.buy("first")
    before = copied(w.buyer_home, w.tmp / "copy")
    lost = w.buy("lost")
    put_back(before, w.buyer_home)
    offer = w.buyer.request_offer(URL, PRICE)
    with pytest.raises(BuyerError, match="have no record here") as said:
        w.buyer.fund(URL, offer, "lost", 32)
    assert explain(said.value).code == "older_records" and w.balances()[2] == 2 * PRICE
    w.buyer.collect(first, wait=5)  # what is on record goes on
    found = of_buyer(w)
    assert looks(found)[lost.order_id] == (None, "Funded", "unknown", "not_here")
    assert found["holds_new_orders"] and found["older_than_the_chain"] and found["locked"] == str(2 * PRICE)
    w.advance(200)
    assert set(reconcile.settle_buyer(w.chain, w.buyer_address)) == {lost.order_id}  # the first was delivered
    assert reconcile.settle_buyer(w.chain, w.buyer_address) == []
    with pytest.raises(BuyerError, match="have no record here"):  # given back, but has the owner seen it?
        w.buyer.fund(URL, w.buyer.request_offer(URL, PRICE), "next", 32)
    assert reconcile.accept_buyer(w.buyer_home, w.chain) == {"accepted": [lost.order_id], "confirmations_unknown": []}
    assert not of_buyer(w)["holds_new_orders"]
    w.buyer.collect(w.buy("next"), wait=5)
    assert w.backend.calls == 2


def test_every_name_for_an_order_of_the_buyer(world, monkeypatch):
    w = world
    settled, waiting, delivered = w.buy("a"), w.buy("b"), w.buy("c")
    for order in (settled, delivered):
        w.buyer.collect(order, wait=5)
    w.buyer.close("confirm", settled.order_id)
    monkeypatch.setattr(w.chain, "fund_offer", lambda offer: (_ for _ in ()).throw(OSError("lost")))
    with pytest.raises(OSError):
        w.buy("d")
    [open_payment] = set(w.buyer.list_ids()) - {settled.order_id, waiting.order_id, delivered.order_id}
    found = looks(of_buyer(w))
    assert found == {settled.order_id: ("answered", "Settled", "settled", None), waiting.order_id: ("waiting", "Funded", "open", None),
                     delivered.order_id: ("answered", "Delivered", "open", None), open_payment: ("waiting", "None", "unknown", "maybe_paid")}
    assert not of_buyer(w)["holds_new_orders"] and not of_buyer(w)["older_than_the_chain"]
    w.advance(100)
    assert looks(of_buyer(w))[open_payment][2] == "unpaid"
    # Records of another order, a broken one, one from before the payment, and no chain at all.
    path = w.buyer_home / "orders" / f"{waiting.order_id}.json"
    kept = path.read_text(encoding="utf-8")
    path.write_text("{", encoding="utf-8")
    assert looks(of_buyer(w))[waiting.order_id] == ("kept", "Funded", "unknown", "unreadable")
    path.write_text(json.dumps(json.loads(kept) | {"payment_sent": False}), encoding="utf-8")
    assert looks(of_buyer(w))[waiting.order_id][2:] == ("open", "older") and of_buyer(w)["older_than_the_chain"]
    assert {e["why"] for e in reconcile.buyer(w.buyer_home, None, w.buyer_address)["orders"]} == {"unreachable"}
    assert "b" not in json.dumps([e for e in of_buyer(w)["orders"]]).split('"')  # no question is in a report


# -- paid by use, and requests with a key ---------------------------------------------------------------
@pytest.fixture
def staged(rpc, tmp_path):
    w = make_world(rpc, tmp_path, devchain.deploy(rpc), metered={**STEP, "confirm_wait": 2}, staged=True, backend=Writer(*"字" * 40))
    publish(w)
    yield w
    w.close()


def test_request_whose_record_is_gone_is_not_paid_again(staged):
    w, d = staged, Desk(staged)
    try:
        assert d.ask().status_code == 200
        [order] = [p for p in (w.tmp / "buyer" / "staged").glob("0x*.json")]
        d.requests.jobs.clear()
        order.unlink()
        said = d.ask()
        assert said.status_code == 409 and said.json()["error"]["code"] == "record_lost" and d.funded() == 1
        assert d.ask("another key").json()["error"]["code"] == "older_records" and d.funded() == 1
        found = reconcile.buyer(w.tmp / "buyer", d.chain, d.chain.account.address)
        assert found["keys"] == {"requests": 1, "without_an_order": 0, "record_missing": [order.stem], "paid_without_a_record": [order.stem]}
        # Without the list of requests, too. What the lost order cost counts against the budget from then on.
        w.streams.chain.w3.provider.make_request("evm_increaseTime", [200])
        w.streams.chain.w3.provider.make_request("evm_mine", [])
        w.service.sweep()
        d.close()
        d.requests._db.close()  # the program that had it open is gone; Windows does not remove a file that is in use
        (w.tmp / "buyer" / "requests.sqlite").unlink()
        d.open()
        assert d.requests.used()["spent"] == "0"
        reconcile.accept_buyer(w.tmp / "buyer", d.chain)
        assert d.requests.used()["spent"] == str(d.spent()) != "0"
        assert d.ask("another key").status_code == 200 and d.funded() == 2
    finally:
        d.close()


def test_old_record_does_not_promise_what_may_have_been_signed(staged, monkeypatch):
    w = staged
    buyer = w.buyer()
    stream = w.buy(buyer, most=40)
    first = copied(w.tmp / "buyer", w.tmp / "copy")
    w.backend.gate_at = 20
    with contextlib.suppress(Exception):  # the seller waits in the middle of its answer
        buyer.run(stream, wait=2)
    assert stream.signed > 6
    put_back(first, w.tmp / "buyer")
    old = w.buyer().record(stream.order_id)
    quote, cap = old.offer.quote, old.offer.cap
    assert old.signed == 0 and not old.forgot
    view = w.buyer().view(old)
    assert int(view["if_ended_now"]["most"]) == charge(quote, units(old.sent.prompt), quote.step)  # wrong, and nobody can know it yet
    # The text goes further than one step beyond what this record says was signed: so it is an old one.
    again = w.buyer()
    monkeypatch.setattr(again, "_confirm", lambda *_: None)
    old.text = stream.text
    again._received(old)
    assert old.forgot and int(again.view(old)["if_ended_now"]["most"]) == cap
    with pytest.raises(TooLow):
        again.lower(old, cap - 1)
    assert StagedStream.from_json(old.to_json()).forgot and "forgot" not in json.loads(stream.to_json())
    w.backend.go.set()


def test_after_the_owners_word_open_records_promise_the_whole_amount(staged):
    w, buyer = staged, staged.buyer()
    stream = w.buy(buyer, most=40)
    assert reconcile.accept_buyer(w.tmp / "buyer", buyer.chain)["confirmations_unknown"] == [stream.order_id]
    kept = w.buyer().record(stream.order_id)
    assert kept.forgot and int(buyer.view(kept)["if_ended_now"]["most"]) == kept.offer.cap
    assert buyer.run(kept, wait=30).problems == []  # and is read as usual
    lost = w.buy(buyer, most=40)
    (w.tmp / "buyer" / "staged" / f"{lost.order_id}.json").unlink()
    w.streams.chain.w3.provider.make_request("evm_increaseTime", [200])
    w.streams.chain.w3.provider.make_request("evm_mine", [])
    w.service.sweep()  # given back, so there is a place for another order
    with pytest.raises(BuyerError, match="have no record here"):
        w.buy(w.buyer(), most=40)


# -- command line ---------------------------------------------------------------------------------------
def test_command_line(world, monkeypatch):
    w = world
    w.deployment.save(w.tmp / "deployment.json")
    order = w.buy("a question")
    runner = CliRunner()

    def said(side, home, *more):
        done = runner.invoke(cli.app, [side, "reconcile", "--rpc", w.rpc, "--deployment", str(w.tmp / "deployment.json"), "--home", str(home), *more])
        return done.exit_code, done.output

    code, words = said("buyer", w.buyer_home)
    assert code == 0 and json.loads(words)["counts"] == {"settled": 0, "open": 1, "unpaid": 0, "unknown": 0} and "question" not in words
    assert said("provider", w.tmp / "seller")[0] == 0
    (w.buyer_home / "orders" / f"{order.order_id}.json").unlink()
    code, words = said("buyer", w.buyer_home)
    assert code == 1 and json.loads(words)["words"].keys() == {"not_here"}
    assert said("buyer", w.buyer_home, "--accept", "--settle")[0] != 0
    w.advance(200)
    assert json.loads(said("buyer", w.buyer_home, "--settle")[1]) == {"taken_back": [order.order_id]} and w.balances()[0] == START
    assert json.loads(said("buyer", w.buyer_home, "--accept")[1])["accepted"] == [order.order_id]
    assert said("buyer", w.buyer_home)[0] == 0
    done = runner.invoke(cli.app, ["buyer", "reconcile", "--rpc", "http://127.0.0.1:9", "--deployment", str(w.tmp / "deployment.json"),
                                   "--home", str(w.buyer_home)])
    assert done.exit_code in (0, 1) and "no order is taken for unpaid" in done.output


def test_owner_settles_through_the_admin_port(world):
    from fastapi.testclient import TestClient

    from peercompute.provider import admin_app

    w, lost = world, world.buy("lost")
    w.provider.store.close()
    (w.tmp / "seller" / "orders.sqlite").unlink()
    admin = TestClient(admin_app(w.restart(), "token"))
    assert admin.post("/recovery/settle").status_code == 401 and w.balances()[2] == PRICE
    owner = {"Authorization": "Bearer token"}
    assert admin.post("/recovery/anything", headers=owner).status_code == 422
    assert admin.post("/recovery/settle", headers=owner).json() == {
        "orders": [lost.order_id], "checked": True, "holds_new_orders": False, "waiting": {}}
    assert w.balances() == (START, 0, 0)
