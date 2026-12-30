"""Limits of buyer and seller for what one order may cost them in a dispute: refused before anything is paid, signed or kept.

What an order can cost is worked out in test_exposure.py; how the money is split, in test_staged.py and test_settlement.py."""

import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from conftest import CONFIG, PRICE, START, URL
from fastapi.testclient import TestClient
from metered_world import METERED, STEP, Writer, make_world
from pydantic import ValidationError
from test_api import Desk as Program
from test_api import earlier, publish
from test_console import CONFIGS, Desk
from test_cross_end_seller import no_blocks
from test_files import check_private, open_to_everyone
from test_fleet import pair  # noqa: F401
from test_hall import Page
from test_market import fair  # noqa: F401
from test_nodes import farm  # noqa: F401
from test_pricing import ANCHOR, FOLLOW, exchange  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, devchain, idle, losslimit, negotiation, streaming, webui
from peercompute.api import Requests, Shown, Wish
from peercompute.buyer import BuyerError, BuyerService, LossUnknown, OverLossLimit, ProviderRefused, stored_purchase
from peercompute.chain import Unsure
from peercompute.config import ProviderConfig
from peercompute.exposure import BuyerLimit, of
from peercompute.hall import Hall, Job, hall_app
from peercompute.local import private_home
from peercompute.metered import Tariff
from peercompute.protocol import digest
from peercompute.tape import Tape
from peercompute.webui import explain

BAD = ["", "{", "null", "[]", "8000", '{"version":1,"most":"8000"}', '{"version":2,"most":"8000","silent":true}',
       '{"version":1,"most":8000,"silent":true}', '{"version":1,"most":"1e3","silent":true}', '{"version":1,"most":" 8","silent":true}',
       '{"version":1,"most":"+8","silent":true}', '{"version":1,"most":"-1","silent":true}', '{"version":1,"most":"08","silent":true}',
       '{"version":1,"most":"8.0","silent":true}', '{"version":1,"most":"8\\n","silent":true}', '{"version":1,"most":"８","silent":true}',
       '{"version":1,"most":null,"silent":true}', '{"version":1,"most":"8","silent":1}', '{"version":true,"most":"8","silent":true}',
       '{"version":1.0,"most":"8","silent":true}', '{"version":1,"most":"8","silent":true,"more":1}', "[" * 100_000, "\udcff"]


def limit(home, most, silent=True):
    losslimit.save(home, None if most is None else BuyerLimit(most, silent))


def nothing_paid(chain, address, *folders):
    assert chain.balance(address) == START and not any(list(f.glob("0x*.json")) for f in folders)
    assert chain.escrow.events.Funded.get_logs(from_block=0) == []


# -- the file of the buyer ------------------------------------------------------------------------------
@pytest.mark.parametrize("text", BAD)
def test_a_file_that_is_not_exactly_right_is_never_no_limit(tmp_path, text):
    (tmp_path / losslimit.FILE).write_bytes(text.encode("utf-8", "surrogateescape"))
    with pytest.raises(losslimit.Damaged) as error:
        losslimit.load(tmp_path)
    assert "8" not in str(error.value) and losslimit.view(tmp_path) == {"limit": None, "damaged": True}
    limit(tmp_path, 5)  # it can be set anew
    assert losslimit.load(tmp_path) == BuyerLimit(5)
    limit(tmp_path, None)
    assert losslimit.load(tmp_path) is None and losslimit.view(tmp_path) == {"limit": None, "damaged": False}


def test_other_things_of_that_name_are_no_missing_limit_either(tmp_path):
    path = tmp_path / losslimit.FILE
    path.symlink_to(tmp_path / "gone")
    with pytest.raises(losslimit.Damaged):
        losslimit.load(tmp_path)
    path.unlink()
    path.mkdir()
    with pytest.raises(losslimit.Damaged):
        losslimit.load(tmp_path)


def test_the_file_is_private_and_exactly_as_agreed(tmp_path):
    open_to_everyone(tmp_path)  # so that inheriting from the parent would be noticed
    home = private_home(tmp_path / "home")  # as every program of a buyer makes it
    limit(home, 8000)
    path = home / losslimit.FILE
    assert json.loads(path.read_text()) == {"version": 1, "most": "8000", "silent": True}
    check_private(path)
    assert [p.name for p in home.iterdir()] == [losslimit.FILE]


# -- fixed price, direct use of the classes ----------------------------------------------------------------
@pytest.mark.parametrize("silent, loss", [(True, PRICE), (False, PRICE // 2)])
def test_fixed_price_equal_to_the_limit_and_one_over(world, silent, loss):
    w = world
    offer = w.buyer.request_offer(URL, PRICE)
    limit(w.buyer_home, loss - 1, silent)
    for reserve in (True, False):
        with pytest.raises(OverLossLimit) as error:
            w.buyer.fund(URL, offer, "hello", 32, reserve=reserve)
        assert (error.value.loss, error.value.limit) == (loss, loss - 1)
    with pytest.raises(OverLossLimit):
        w.buyer.reserve(URL, offer)
    nothing_paid(w.chain, w.buyer_address, w.buyer.orders)
    assert w.chain.allowance() == 0 and w.backend.calls == 0
    assert w.provider.status()["capacity"]["inference"]["reserved"] == 0
    limit(w.buyer_home, loss, silent)
    done = w.buyer.fund(URL, w.buyer.request_offer(URL, PRICE), "hello", 32, reserve=True)
    assert w.buyer.collect(done, wait=20).ok


def test_without_a_file_everything_is_as_before(world):
    assert world.buyer.collect(world.buy(), wait=20).ok
    assert not (world.buyer_home / losslimit.FILE).exists()


@pytest.mark.parametrize("reserve", [True, False])
@pytest.mark.parametrize("damage", [False, True])
def test_limit_lowered_or_damaged_while_the_money_is_authorised(world, monkeypatch, reserve, damage):
    w, approve = world, world.chain.approve
    limit(w.buyer_home, PRICE)

    def lower(amount):
        """Another thread, as from another window."""
        said = approve(amount)
        change = (lambda: (w.buyer_home / losslimit.FILE).write_text("{")) if damage else lambda: limit(w.buyer_home, PRICE - 1)
        other = threading.Thread(target=change)
        other.start()
        other.join()
        return said

    monkeypatch.setattr(w.chain, "approve", lower)
    offer = w.buyer.request_offer(URL, PRICE)
    with pytest.raises(BuyerError, match="token approval succeeded") as error:
        w.buyer.fund(URL, offer, "hello", 32, reserve=reserve)
    said = explain(error.value)
    assert (said.code, said.status) == (("loss_limit_unreadable", 409) if damage else ("over_loss_limit", 402))
    assert "没有付款" in said.message and "授权" in said.message
    assert w.chain.balance(w.buyer_address) == START and w.chain.order(digest(offer.quote, w.buyer.escrow)).state == "None"
    assert w.provider.status()["capacity"]["inference"]["reserved"] == 0
    assert bool(list(w.buyer.orders.glob("0x*.json"))) is not reserve, "as after every refusal before the payment"
    if reserve and not damage:  # a smaller one goes through, with what was authorised
        w.restart(price=PRICE - 1)
        monkeypatch.setattr(w.chain, "approve", lambda amount: pytest.fail("there is an allowance"))
        done = w.buyer.fund(URL, w.buyer.request_offer(URL, PRICE), "hello", 32, reserve=True)
        assert w.buyer.collect(done, wait=20).ok and w.chain.balance(w.buyer_address) == START - PRICE + 1
    if not reserve:  # taken up again once the limit allows it, with the same question
        limit(w.buyer_home, None)
        assert w.buyer.collect(w.buyer.fund(URL, offer, "hello", 32), wait=20).ok


def test_limit_lowered_in_the_very_last_look(world):
    """The slot is kept, nothing had to be authorised, and only one step is left."""
    w = world
    w.chain.approve(PRICE)
    with pytest.raises(OverLossLimit):
        w.buyer.fund(URL, w.buyer.request_offer(URL, PRICE), "hello", 32, reserve=True, before_payment=lambda: limit(w.buyer_home, 1))
    assert w.provider.status()["capacity"]["inference"]["reserved"] == 0
    nothing_paid(w.chain, w.buyer_address, w.buyer.orders)


def test_a_slot_that_was_kept_before_is_given_back(world):
    w = world
    offer = w.buyer.request_offer(URL, PRICE)
    w.buyer.reserve(URL, offer)
    limit(w.buyer_home, 1)
    with pytest.raises(OverLossLimit):
        w.buyer.fund(URL, offer, "hello", 32, reserve=True)
    assert w.provider.status()["capacity"]["inference"]["reserved"] == 0
    nothing_paid(w.chain, w.buyer_address, w.buyer.orders)


def test_a_paid_order_is_resumed_whatever_the_limit_is_by_then(world, monkeypatch):
    w = world
    offer = w.buyer.request_offer(URL, PRICE)
    done = w.buyer.fund(URL, offer, "hello", 32, reserve=True)
    limit(w.buyer_home, 0)
    again = BuyerService(w.chain, w.buyer_home, client=w.http)  # as after a restart
    assert again.fund(URL, offer, "hello", 32, reserve=True).fund_tx == done.fund_tx
    (w.buyer_home / losslimit.FILE).write_text("damaged")
    resumed = again.fund(URL, offer, "hello", 32, reserve=True)
    assert again.collect(resumed, wait=20).ok and again.close("confirm", done.order_id)
    assert w.balances()[0] == START - PRICE


def unanswered(chain, monkeypatch):
    """What is sent goes out, but gets no block and no answer."""
    monkeypatch.setattr(type(chain.w3.eth), "wait_for_transaction_receipt",
                        lambda self, tx, timeout=0: (_ for _ in ()).throw(TimeoutError("no answer")))


def test_payment_without_an_answer_and_a_lower_limit_after_a_restart(world, monkeypatch):
    w = world
    limit(w.buyer_home, PRICE)
    w.chain.approve(PRICE)
    offer = w.buyer.request_offer(URL, PRICE)
    with no_blocks(w.chain):
        with monkeypatch.context() as cut, pytest.raises(Unsure):
            unanswered(w.chain, cut)
            w.buyer.fund(URL, offer, "hello", 32, reserve=True)
        limit(w.buyer_home, 0)
        again = BuyerService(w.chain, w.buyer_home, client=w.http)
        with pytest.raises(Unsure):
            again.fund(URL, offer, "hello", 32, reserve=True)
        [kept] = w.buyer.orders.glob("0x*.json")
        assert json.loads(kept.read_text())["payment_sent"] is True and w.provider.status()["capacity"]["inference"]["reserved"] == 1
    done = again.fund(URL, offer, "hello", 32, reserve=True)
    assert done.fund_tx and again.collect(done, wait=20).ok and w.chain.balance(w.buyer_address) == START - PRICE
    assert len(w.chain.escrow.events.Funded.get_logs(from_block=0)) == 1


def test_a_payment_that_was_lost_is_not_made_again_over_the_limit_and_not_forgotten(world, monkeypatch):
    """The node knows nothing of it now, but it was sent."""
    w = world
    offer = w.buyer.request_offer(URL, PRICE)
    with monkeypatch.context() as cut, pytest.raises(Unsure):
        cut.setattr(w.chain, "fund_offer", lambda offer: (_ for _ in ()).throw(Unsure("lost")))
        w.buyer.fund(URL, offer, "hello", 32, reserve=True)
    limit(w.buyer_home, 0)
    with pytest.raises(OverLossLimit):
        w.buyer.fund(URL, offer, "hello", 32, reserve=True)
    assert len(list(w.buyer.orders.glob("0x*.json"))) == 1 and w.provider.status()["capacity"]["inference"]["reserved"] == 1
    limit(w.buyer_home, None)
    assert w.buyer.collect(w.buyer.fund(URL, offer, "hello", 32, reserve=True), wait=20).ok


def test_a_payment_under_way_is_not_called_unpaid(world, monkeypatch):
    w = world
    offer = w.buyer.request_offer(URL, PRICE)
    limit(w.buyer_home, 0)
    monkeypatch.setattr(w.chain, "require_quiet", lambda order: (_ for _ in ()).throw(Unsure("under way")))
    with pytest.raises(Unsure):
        w.buyer.fund(URL, offer, "hello", 32, reserve=True)


# -- paid by use, direct use of the classes -----------------------------------------------------------------
@pytest.fixture
def by_use(rpc, tmp_path):
    made = []

    def new(**more):
        made.append(make_world(rpc, tmp_path, devchain.deploy(rpc), **{"backend": Writer("你好，", "世界"), "metered": STEP, "staged": True, **more}))
        return made[-1]

    yield new
    for w in made:
        w.close()


def slots(w):
    return w.service.status()["capacity"]["inference"]["reserved"]


@pytest.mark.parametrize("staged", [True, False])
def test_by_use_equal_to_the_limit_and_one_over(by_use, staged):
    w = by_use(staged=staged)
    buyer = w.buyer()
    loss = of(Tariff.of(w.service.info(), buyer.escrow, buyer.name).quote(5, 100)).buyer()
    assert loss < 40_500 if staged else loss == 40_500
    limit(buyer.home, loss - 1)
    with pytest.raises(OverLossLimit):
        buyer.quote(w.url, w.seller, 5, 100, 10**7)
    assert slots(w) == 0, "and the next quote, below, is not refused because of an open one"
    limit(buyer.home, loss)
    offer = buyer.quote(w.url, w.seller, 5, 100, 10**7)
    assert slots(w) == 1
    limit(buyer.home, loss - 1)
    with pytest.raises(OverLossLimit):
        buyer.buy(w.url, offer, "hello")
    assert slots(w) == 0 and buyer.chain.allowance() == 0
    nothing_paid(buyer.chain, buyer.address, buyer.orders)
    limit(buyer.home, loss)
    stream = buyer.run(w.buy(buyer))
    assert stream.problems == [] and buyer.chain.order(stream.order_id).state == "Delivered" and buyer.view(stream)["exposure"]["worst"]["buyer_silent"] == str(loss)
    assert w.backend.calls == 1


@pytest.mark.parametrize("damage", [False, True])
def test_by_use_limit_lowered_or_damaged_at_the_last_moment(by_use, damage):
    w = by_use()
    buyer = w.buyer()
    limit(buyer.home, 10**6)

    def last_look():
        assert buyer.chain.allowance() > 0, "after the authorisation"
        if damage:
            (buyer.home / losslimit.FILE).write_text("{}")
        else:
            limit(buyer.home, 1)

    with pytest.raises(LossUnknown if damage else OverLossLimit):
        w.buy(buyer, before_payment=last_look)
    assert slots(w) == 0 and w.backend.calls == 0
    nothing_paid(buyer.chain, buyer.address, buyer.orders)


def test_damaged_file_takes_no_slot_by_use(by_use, monkeypatch):
    w = by_use()
    buyer = w.buyer()
    (buyer.home / losslimit.FILE).write_text("")
    monkeypatch.setattr(w.service, "require_loss_limit", lambda quote: pytest.fail("the seller was asked"))
    with pytest.raises(LossUnknown):
        buyer.quote(w.url, w.seller, 5, 100, 10**7)


def test_paid_by_use_goes_on_after_the_limit_was_lowered(by_use):
    w = by_use()
    buyer = w.buyer()
    offer = buyer.quote(w.url, w.seller, 5, 100, 10**7)
    stream = buyer.buy(w.url, offer, "hello")
    limit(buyer.home, 0)
    again = w.buyer()  # a restart
    assert again.buy(w.url, offer, "hello").fund_tx == stream.fund_tx
    done = again.run(again.record(stream.order_id))
    assert done.problems == [] and again.chain.order(stream.order_id).state == "Delivered"
    again.chain.close("confirm", stream.order_id)


def test_by_use_without_an_answer_and_a_lower_limit_after_a_restart(by_use, monkeypatch):
    w = by_use()
    buyer = w.buyer()
    buyer.chain.approve(10**7)
    offer = buyer.quote(w.url, w.seller, 5, 100, 10**7)
    with no_blocks(buyer.chain):
        with monkeypatch.context() as cut, pytest.raises(Unsure):
            unanswered(buyer.chain, cut)
            buyer.buy(w.url, offer, "hello")
        limit(buyer.home, 0)
        with pytest.raises(Unsure):
            w.buyer().buy(w.url, offer, "hello")
        assert buyer.record(digest(offer.quote, buyer.escrow)).payment_sent and slots(w) == 1
    again = w.buyer()
    assert again.run(again.buy(w.url, offer, "hello")).problems == [] and w.backend.calls == 1


# -- the page of the buyer ------------------------------------------------------------------------------------
@pytest.fixture
def page(fair):
    fair.alice.publish()
    made = Page(fair)
    yield made
    made.hall.close()


def test_the_page_shows_and_sets_the_limit(page, fair):
    assert page.get("limit") == {"limit": None, "damaged": False}
    assert page.post("limit", {"most": "8000", "silent": False}) == {"limit": {"most": "8000", "silent": False}, "damaged": False}
    for bad in ({"most": 8000}, {"most": "-1"}, {"most": "1e3"}, {"most": ""}, {"silent": True}, {"most": "1", "silent": 1}, {"most": "1", "x": 1}):
        page.post("limit", bad, 422)
    assert page.get("limit")["limit"]["most"] == "8000"
    (fair.home / losslimit.FILE).write_text("?")
    assert page.get("limit") == {"limit": None, "damaged": True}
    assert page.post("limit", {"most": None}) == {"limit": None, "damaged": False} and not (fair.home / losslimit.FILE).exists()
    assert page.http.post("/api/limit", json={"most": None}, headers={webui.KEY_HEADER: "x"}).status_code == 401


def test_quote_on_the_page_says_what_is_at_stake(page, fair):
    draft = page.quote(reserve=False)
    assert draft["exposure"]["worst"] == {"buyer_objects": "125000", "buyer_silent": str(PRICE), "seller": "125001"}
    assert draft["limit"] is None and draft["damaged"] is False
    page.post("limit", {"most": str(PRICE - 1)})
    said = page.get(f"quotes/{draft['id']}")["limit"]
    assert (said["loss"], said["fits"]) == (str(PRICE), False) and {w["way"] for w in said["ways"]} == {"cheaper", "object_in_time", "raise_limit"}
    assert "limit" not in json.dumps(fair.alice.service.info()).lower()
    refused = page.post(f"quotes/{draft['id']}/reserve", status=402)
    assert refused["error"] == "over_loss_limit" and "没有付款" in refused["message"]
    assert fair.alice.service.status()["capacity"]["inference"]["reserved"] == 0
    page.post("limit", {"most": str(PRICE)})  # raised: this quote is still good
    draft = page.post(f"quotes/{draft['id']}/reserve")
    assert draft["state"] == "reserved" and draft["limit"]["fits"] is True and draft["limit"]["ways"] == []


@pytest.mark.parametrize("damage", [False, True])
def test_paying_over_the_limit_gives_the_slot_back(page, fair, damage):
    draft = page.quote()
    page.post("limit", {"most": str(PRICE - 1)})
    if damage:
        (fair.home / losslimit.FILE).write_text("{")
        shown = page.get(f"quotes/{draft['id']}")
        assert shown["damaged"] and shown["limit"] is None and shown["exposure"]
    refused = page.post(f"quotes/{draft['id']}/pay", page.wanted(), 409 if damage else 402)
    assert refused["error"] == ("loss_limit_unreadable" if damage else "over_loss_limit") and "没有付款" in refused["message"]
    assert fair.alice.service.status()["capacity"]["inference"]["reserved"] == 0 and fair.alice.backend.calls == 0
    nothing_paid(fair.chain, fair.address, fair.home / "orders")
    now = page.get(f"quotes/{draft['id']}")
    assert (now["state"], now["trouble"]["error"], now["may_be_paid"]) == ("failed", refused["error"], False)
    assert page.post(f"quotes/{draft['id']}/pay", page.wanted(), 409)["error"] == "not_reserved"
    page.post("limit", {"most": None})
    assert page.bought()


def test_limit_lowered_by_another_window_while_the_page_pays(page, fair, monkeypatch):
    draft, approve = page.quote(), fair.chain.approve
    monkeypatch.setattr(fair.chain, "approve", lambda amount: (approve(amount), page.post("limit", {"most": "1"}))[0])
    order = page.post(f"quotes/{draft['id']}/pay", page.wanted())["order"]
    page.wait(order, "failed")
    now = page.get(f"quotes/{draft['id']}")
    assert now["trouble"]["error"] == "over_loss_limit" and now["may_be_paid"] is False
    assert fair.alice.service.status()["capacity"]["inference"]["reserved"] == 0
    nothing_paid(fair.chain, fair.address, fair.home / "orders")


def test_page_asks_for_an_order_while_its_record_is_removed(page, monkeypatch):
    """A refusal before the payment removes the record. Who asks at that moment is told of the refusal, not of an error."""
    order, read = page.bought(), stored_purchase

    def read_and_removed(home, wanted):
        found = read(home, wanted)
        (home / "orders" / f"{wanted}.json").unlink()
        return found

    page.hall.jobs[order] = Job("failed", webui.Problem("over_loss_limit", "refused", 402), {"amount": "1"})
    monkeypatch.setattr("peercompute.hall.stored_purchase", read_and_removed)
    now = page.get(f"orders/{order}")
    assert (now["phase"], now["trouble"], now["state"]) == ("failed", "refused", "unpaid")


def test_orders_of_the_page_from_before_the_limit_stay_open_to_decisions(page, fair):
    order = page.bought()
    page.post("limit", {"most": "0"})
    page.hall.close()
    other = Page(fair)  # a restart
    try:
        assert other.get(f"orders/{order}/answer")["output"] and other.act(order, "confirm")["state"] == "Settled"
    finally:
        other.hall.close()


# -- programs and the page, by use ---------------------------------------------------------------------------
@pytest.fixture
def program(by_use):
    made = []

    def new(staged=True, **more):
        w = by_use(staged=staged, metered={**METERED, "confirm_wait": 2}, **more)
        if not staged:
            w.service.info = (lambda info=w.service.info: earlier(info()))
        publish(w)
        made.append(Program(w))
        return made[-1]

    yield new
    for d in made:
        d.close()


@pytest.mark.parametrize("staged", [True, False])
def test_a_program_cannot_go_around_the_limit(program, staged, monkeypatch):
    d = program(staged)
    home = d.w.tmp / "buyer"
    buyer = d.requests.buyers["staged" if staged else "metered"]
    quotes, ask = [], buyer.quote
    monkeypatch.setattr(buyer, "quote", lambda *a, **k: quotes.append(a) or ask(*a, **k))
    limit(home, 40_499)
    said = d.ask()
    assert said.status_code == 402 and said.json()["error"]["code"] == "over_loss_limit" and "0.040499" in said.text and "没有付款" in said.text
    assert quotes == [], "no slot was asked for"
    (home / losslimit.FILE).write_text("{}")
    with monkeypatch.context() as early:
        early.setattr(d.requests, "_offers", lambda wish: pytest.fail("no seller need be looked for"))
        assert (said := d.ask("k2")).status_code == 409 and said.json()["error"]["code"] == "loss_limit_unreadable"
    assert quotes == [] and d.spent() == 0 and d.funded() == 0 and d.w.backend.calls == 0
    assert d.http.post("/v1/limit", json={"most": None}).status_code == 404 and d.http.get("/api/limit").status_code == 404
    limit(home, 40_500)
    assert d.ask().json()["peercompute"]["state"] == "Delivered", "the same key, once it fits"


def test_a_program_with_a_fixed_price_and_over_the_limit(program):
    d = program()
    limit(d.w.tmp / "buyer", PRICE - 1)
    asked = {"peercompute": {"billing": "fixed", "max_output_chars": None}}
    said = d.ask(**asked)
    assert said.status_code == 402 and said.json()["error"]["code"] == "over_loss_limit"
    assert slots(d.w) == 0 and d.funded() == 0
    limit(d.w.tmp / "buyer", PRICE)
    assert d.ask(**asked).status_code == 200


def test_another_seller_is_asked_if_the_first_does_not_fit(fair, monkeypatch):
    """The dearer one is over the limit. More of them than are asked in turn do not hide the one that fits."""
    fair.alice.publish()
    fair.bob.publish()  # one less
    requests = Requests(fair.chain, fair.home, client=fair.router)
    try:
        real = requests._offers
        monkeypatch.setattr(requests, "_offers", lambda wish: sorted(real(wish), key=lambda e: -e.price)[:1] * 4 + sorted(real(wish), key=lambda e: e.price)[:1])
        limit(fair.home, PRICE - 1)
        job = requests.begin("a key", Wish("hello", max_spend=PRICE, billing="fixed", max_tokens=8))
        assert job.done.wait(20) and job.trouble is None, job.trouble
        assert fair.bob.backend.calls == 1 and fair.alice.backend.calls == 0
    finally:
        requests.close()


@pytest.fixture
def hall(program):
    """The page of a buyer in front of a seller by use."""
    d = program()
    d.close = lambda: None
    d.served.stop()
    d.requests.close()
    made = Hall(d.chain, d.w.tmp / "buyer", client=httpx.Client(trust_env=False))
    http = TestClient(webui.protect(hall_app(made), 8811, "key")[0], base_url="http://127.0.0.1:8811", headers={webui.KEY_HEADER: "key"})
    yield SimpleNamespace(hall=made, http=http, w=d.w, home=d.w.tmp / "buyer", d=d)
    made.close()


def test_what_is_at_stake_by_use_is_said_before_anything_is_asked(hall):
    [row] = hall.http.post("/api/pick", json={}).json()["rows"]
    wanted = {"listing": row["node"], "revision": row["revision"], "input": 5, "output": 100}
    said = hall.http.post("/api/streams/exposure", json=wanted).json()
    assert said["exposure"]["rule"] == "staged" and said["exposure"]["locked"] == "40500" and said["limit"] is None and said["damaged"] is False
    limit(hall.home, 40_499)
    said = hall.http.post("/api/streams/exposure", json=wanted).json()["limit"]
    assert said["fits"] is False and "shorter_answer" in [w["way"] for w in said["ways"]]
    shorter = next(int(w["most"]) for w in said["ways"] if w["way"] == "shorter_answer")
    assert hall.http.post("/api/streams/exposure", json={**wanted, "output": shorter}).json()["limit"]["fits"]
    (hall.home / losslimit.FILE).write_text("x")
    said = hall.http.post("/api/streams/exposure", json=wanted)
    assert said.status_code == 200 and said.json()["damaged"] and said.json()["limit"] is None and said.json()["exposure"]
    assert hall.http.post("/api/streams/exposure", json={**wanted, "output": 1001}).status_code == 400
    assert hall.http.post("/api/streams/exposure", json={**wanted, "input": -1}).status_code == 422
    assert slots(hall.w) == 0 and hall.w.service.store.open_count() == 0


def test_typing_does_not_use_up_what_a_seller_answers(hall, monkeypatch):
    """It answers 60 requests a minute, for all buyers together."""
    asked, info = [], hall.w.service.info
    monkeypatch.setattr(hall.w.service, "info", lambda: asked.append(1) or info())
    [row] = hall.http.post("/api/pick", json={}).json()["rows"]
    wanted, before = {"listing": row["node"], "revision": row["revision"], "input": 5, "output": 100}, len(asked)
    with ThreadPoolExecutor(8) as pool:
        said = list(pool.map(lambda n: hall.http.post("/api/streams/exposure", json={**wanted, "output": n + 1}).status_code, range(100)))
    assert set(said) == {200} and len(asked) - before <= 3
    limit(hall.home, 1)
    assert hall.http.post("/api/streams/exposure", json=wanted).json()["limit"]["fits"] is False, "the own limit is read each time"
    limit(hall.home, None)
    order = hall.hall.streams.begin("0123456789abcdef", Wish("hello", max_spend=40_500, max_chars=100))
    assert order.done.wait(20) and order.trouble is None, order.trouble
    # Another revision is not hidden by what was kept.
    publish(hall.w)
    assert hall.http.post("/api/streams/exposure", json=wanted).json()["error"] == "listing_changed"
    before = len(asked)
    assert hall.http.post("/api/streams/exposure", json={**wanted, "revision": row["revision"] + 1}).status_code == 200
    assert len(asked) == before + 1


def test_a_seller_that_did_not_answer_is_asked_again():
    shown, asked = Shown(), []

    def ask():
        asked.append(1)
        if len(asked) == 1:
            raise ConnectionError("gone")
        return "a tariff"

    with pytest.raises(ConnectionError):
        shown.get(("a", 1), ask)
    assert [shown.get(("a", 1), ask) for _ in range(3)] == ["a tariff"] * 3 and len(asked) == 2
    for n in range(200):
        shown.get(("b", n), lambda: None)
    assert len(shown._kept) == shown.MOST
    shown._kept["b", 199].until = 0
    assert shown.get(("b", 199), lambda: "new") == "new"


def test_page_by_use_is_refused_and_later_served(hall):
    [row] = hall.http.post("/api/pick", json={}).json()["rows"]
    wanted = {"key": "0123456789abcdef", "listing": row["node"], "prompt": "hello", "max_chars": 100, "max_spend": "40500",
              "step": row["metered"]["step"], "agreed": True}

    def outcome():
        assert hall.http.post("/api/streams", json=wanted).status_code == 200
        stop = time.monotonic() + 20
        while not (said := hall.http.get("/api/streams/request/0123456789abcdef").json())["over"]:
            assert time.monotonic() < stop
            time.sleep(0.05)
        return said

    limit(hall.home, 40_499)
    said = outcome()
    assert said["code"] == "over_loss_limit" and "没有付款" in said["trouble"] and said["order"] is None
    limit(hall.home, None)
    said = outcome()
    assert said["trouble"] is None and said["view"]["exposure"]["locked"] == "40500"


# -- the seller ------------------------------------------------------------------------------------------------
def accept(service, most):
    """As the owner's console does it, without the file."""
    service.adopt(service.config.model_copy(update={"limits": ProviderConfig.model_validate({**CONFIG, "limits": {"max_loss": most}}).limits}))


def test_seller_signs_nothing_over_its_limit(world):
    w = world
    accept(w.provider, PRICE - PRICE // 2 - 1)
    with pytest.raises(ProviderRefused) as error:
        w.buyer.request_offer(URL, PRICE)
    assert error.value.code == "seller_loss_limit" and "125000" not in str(error.value)
    said = w.http.post(f"/v0/quotes/{w.buyer_address}")
    assert said.status_code == 409 and set(said.json()) == {"error", "message"} and not re.search(r"\d", said.json()["message"])
    assert w.provider.store.open_count() == 0 and "limit" not in json.dumps(w.provider.info()).lower()
    accept(w.provider, PRICE - PRICE // 2)
    offer = w.buyer.request_offer(URL, PRICE)
    accept(w.provider, 0)  # lowered between the quote and the reservation
    with pytest.raises(ProviderRefused, match="seller_loss_limit"):
        w.buyer.fund(URL, offer, "hello", 32, reserve=True)
    assert w.provider.status()["capacity"]["inference"]["reserved"] == 0 and w.chain.allowance() == 0
    nothing_paid(w.chain, w.buyer_address, w.buyer.orders)


def test_seller_carries_out_what_was_paid(world):
    w = world
    done = w.buyer.fund(URL, w.buyer.request_offer(URL, PRICE), "hello", 32, reserve=True)
    accept(w.provider, 0)
    assert w.buyer.collect(done, wait=20).ok and w.backend.calls == 1
    w.buyer.close("confirm", done.order_id)


@pytest.mark.parametrize("staged", [True, False])
def test_seller_by_use_equal_and_one_over(by_use, staged, monkeypatch):
    w = by_use(staged=staged)
    buyer = w.buyer()
    loss = of(Tariff.of(w.service.info(), buyer.escrow, buyer.name).quote(5, 100)).seller()
    accept(w.service, loss - 1)
    with monkeypatch.context() as unsigned, pytest.raises(ProviderRefused, match="seller_loss_limit"):
        unsigned.setattr(streaming, "sign", lambda *a: pytest.fail("signed"))
        w.buy(buyer)
    assert slots(w) == 0 and w.service.by_use[0]._count() == 0
    accept(w.service, loss)
    stream = w.buy(buyer)
    accept(w.service, 0)
    assert buyer.run(stream).problems == [], "paid before"


def test_seller_limit_lowered_while_a_quote_by_use_is_made(by_use, monkeypatch):
    w = by_use()
    buyer, balance = w.buyer(), w.streams.chain.balance
    monkeypatch.setattr(w.streams.chain, "balance", lambda who: (accept(w.service, 0), balance(who))[1])
    with pytest.raises(ProviderRefused, match="seller_loss_limit"):
        buyer.quote(w.url, w.seller, 5, 100, 10**7)
    assert slots(w) == 0


def test_seller_with_several_machines_keeps_no_seat(pair):
    anna, ben = pair.buyer("anna", 0), pair.buyer("ben", 1)
    first, [here, there] = anna.request_offer("http://127.0.0.1", PRICE), pair.sellers
    accept(here.service, 0)
    for _ in range(2):
        with pytest.raises(ProviderRefused, match="seller_loss_limit"):
            anna.reserve("http://127.0.0.1", first)
    assert here.gate.view()["free"] == there.gate.view()["free"] == 1
    assert here.service.status()["capacity"]["inference"]["reserved"] == 0
    assert ben.reserve("http://127.0.0.1", ben.request_offer("http://127.0.0.1", PRICE)), "the one seat goes to somebody else"


def test_seller_of_the_node_market(farm):
    accept(farm.node.service, 1)
    with pytest.raises(ProviderRefused, match="seller_loss_limit"):
        farm.node_buyer.request_offer("http://127.0.0.1:9011", PRICE)
    accept(farm.node.service, PRICE)
    assert farm.node_buyer.request_offer("http://127.0.0.1:9011", PRICE).binding


def test_moving_price_that_rises_over_the_limit_and_talks_about_it(exchange):
    x = exchange
    carol, dora = x.moving("carol", 9041, FOLLOW), x.moving("dora", 9042, ANCHOR)
    x.everybody(200_000)
    x.next_hour()
    low = x.ask(carol).offer.quote.amount
    accept(carol.service, low - low // 2)
    for _ in range(3):
        x.everybody(290_000)
        x.next_hour()
    x.advance(130)
    assert carol.service.price()[0] > low + 1
    with pytest.raises(ProviderRefused, match="seller_loss_limit"):
        x.ask(carol)
    # Dora would go down to 9/10 of the price. A bid that is too high for the own limit does not end the talks.
    accept(dora.service, 115_000)
    with pytest.raises(ProviderRefused, match="seller_loss_limit"):
        negotiation.negotiate(x.buyer, x.entry(dora), 300_000, x.tape(), start=PRICE)
    accept(dora.service, 120_000)
    priced, _ = negotiation.negotiate(x.buyer, x.entry(dora), 300_000, x.tape(), start=210_000)
    assert priced.offer.quote.amount - priced.offer.quote.amount // 2 <= 120_000
    limit(x.home, priced.offer.quote.amount - 1)
    with pytest.raises(OverLossLimit):
        x.buyer.fund(x.entry(dora).listing.url, priced.offer, "hello", 32, reserve=True)


@pytest.mark.parametrize("wrong", ["-1", "8000.0", '"8000"', "true", "1" + 31 * "0", "8000\nmost = 1"])
def test_a_wrong_limit_stops_the_start(tmp_path, wrong):
    path = tmp_path / "provider.toml"
    path.write_text((CONFIGS / "provider.simulated.toml").read_text() + f"\n[limits]\nmax_loss = {wrong}\n")
    with pytest.raises(ValidationError, match="limits"):
        ProviderConfig.load(path)
    for command in (["provider", "run"], ["provider", "terms"]):
        done = CliRunner().invoke(cli.app, [*command, "--config", str(path)])
        assert done.exit_code != 0


@pytest.fixture
def desk(fair):
    return Desk(fair, "provider.simulated.toml")


def test_the_owner_sets_the_limit_without_a_restart(desk, fair):
    offered = lambda: fair.buyer.request_offer("http://127.0.0.1:9001", 10**6, fair.alice.address)  # noqa: E731
    price = desk.service.config.offer.price
    before = desk.path.read_bytes()
    shown = desk.state()["owner"]
    assert shown["limits"] == {"max_loss": None, "now": {"fixed": {"seller": str(price // 2), "fits": True}}}
    old = offered()
    assert desk.post("limits", {"version": shown["version"], "max_loss": str(price // 2 - 1)}) == {"saved": True}
    shown = desk.state()["owner"]
    assert shown["limits"] == {"max_loss": str(price // 2 - 1), "now": {"fixed": {"seller": str(price // 2), "fits": False}}}
    assert desk.path.read_bytes().startswith(before), "nothing else in the file is touched"
    with pytest.raises(ProviderRefused, match="seller_loss_limit"):
        offered()
    desk.restart()
    with pytest.raises(ProviderRefused, match="seller_loss_limit"):
        offered()
    done = fair.buyer.fund("http://127.0.0.1:9001", old, "hello", 32)  # signed before; paid without a reservation
    assert fair.buyer.collect(done, wait=20).ok
    for change in ("0", str(price // 2), None):
        desk.post("limits", {"version": desk.state()["owner"]["version"], "max_loss": change})
        assert desk.state()["owner"]["limits"]["max_loss"] == change
    assert offered()


def test_the_owner_page_refuses_what_is_no_limit_or_was_changed_meanwhile(desk):
    version = desk.state()["owner"]["version"]
    assert desk.post("limits", {"version": version, "max_loss": None}) == {"saved": True} and desk.state()["owner"]["version"] == version
    for bad in ("-1", "1.5", "", 5, True, "01"):
        assert desk.post("limits", {"version": version, "max_loss": bad}, 422)["error"] == "bad_settings"
    desk.post("limits", {"version": version, "max_loss": "7"})
    assert desk.post("limits", {"version": version, "max_loss": "8"}, 409)["error"] == "settings_changed"
    assert desk.service.config.limits.max_loss == 7


def test_the_owner_sees_every_kind_that_is_sold(by_use):
    from peercompute.owner import Owner

    w = by_use(metered={**STEP, "output_price": 3})  # so cheap that one character costs nothing
    seen = lambda: Owner._limits(SimpleNamespace(service=w.service), w.service.config)["now"]  # noqa: E731
    assert set(seen()) == {"fixed", "staged", "metered"} and all(k["fits"] and k.get("smallest_fits", True) for k in seen().values())
    accept(w.service, 200)
    now = seen()
    assert (now["staged"]["fits"], now["staged"]["smallest_fits"], now["metered"]["fits"], now["fixed"]["fits"]) == (False, True, False, False)
    accept(w.service, 0)
    assert not any(k["fits"] or k.get("smallest_fits") for k in seen().values())


# -- from before there were limits ---------------------------------------------------------------------------
def test_settings_without_a_limit_look_as_they_did(tmp_path):
    config = ProviderConfig.model_validate(CONFIG)
    assert "limits" not in config.model_dump() and "limits" not in config.model_dump(mode="json")
    told = ProviderConfig.model_validate({**CONFIG, "limits": {"max_loss": 0}})
    assert told.model_dump()["limits"] == {"max_loss": 0} and idle._about(told, "x") != idle._about(config, "x")


def test_folder_and_database_from_before(world):
    """Neither the records nor the tables know anything of a limit, so those of an earlier version stay as they are."""
    w = world
    done = w.buy()
    record = json.loads((w.buyer.orders / f"{done.order_id}.json").read_text())
    assert set(record) == {"url", "offer", "sent", "fund_tx", "delivery", "delivery_ok", "payment_sent"}
    accept(w.provider, 0)
    limit(w.buyer_home, 0)
    tables = sqlite3.connect(w.tmp / "seller" / "orders.sqlite").execute("SELECT sql FROM sqlite_master").fetchall()
    assert "limit" not in str(tables).lower() and "loss" not in str(tables).lower()
    again = BuyerService(w.chain, w.buyer_home, client=w.http)
    assert again.collect(again.load(done.order_id), wait=20).ok
    again.close("reject", done.order_id)
    assert w.balances() == (START - PRICE // 2, PRICE // 2, 0)


# -- the command line ------------------------------------------------------------------------------------------
def test_command_shows_sets_and_removes(tmp_path):
    def run(*said, code=0):
        done = CliRunner().invoke(cli.app, ["buyer", "limit", "--home", str(tmp_path / "me"), *said])
        assert done.exit_code == code, done.output
        return json.loads(done.output) if not code else None

    assert run() == {"limit": None, "damaged": False} and not (tmp_path / "me").exists(), "looking creates nothing"
    assert run("--most", "8000") == {"limit": {"most": "8000", "silent": True}, "damaged": False}
    assert run("--most", "0", "--if-i-object")["limit"] == {"most": "0", "silent": False}
    run("--if-i-object", code=2)
    run("--none", "--most", "1", code=2)
    run("--most", "-1", code=2)
    assert run()["limit"]["most"] == "0" and run("--none")["limit"] is None
    private_home(tmp_path / "me")  # is one of a buyer from then on


def test_command_refuses_before_it_asks(world, monkeypatch):
    w = world
    monkeypatch.setattr(cli, "_buyer", lambda *a, **k: w.buyer)
    limit(w.buyer_home, 1)
    done = CliRunner().invoke(cli.app, ["buyer", "buy", URL, "--max-spend", str(PRICE), "--prompt", "hello", "--home", str(w.buyer_home)])
    assert isinstance(done.exception, OverLossLimit) and "Lock" not in done.output and '"loss": "250001"' in done.output
    nothing_paid(w.chain, w.buyer_address, w.buyer.orders)
