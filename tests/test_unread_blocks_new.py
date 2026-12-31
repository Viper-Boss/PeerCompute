"""No new order while a folder with the records of earlier ones cannot be read, see `records` in payment.py.

One of them may be paid without anybody knowing it yet. The seller here gives a buyer as many places as he wants, as if the new order
went to another one: so nobody but this program stops it. The faults are put in at an exact point: nothing waits, no permission is changed."""

import contextlib
import os
from types import SimpleNamespace

import pytest
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count
from test_payment_states import ONE, PRICE, SPEND, THREE, TWO, mine, silent  # noqa: F401
from test_retry_wallet import each, purse  # noqa: F401
from test_stream_snapshot import signed  # noqa: F401
from test_streaming import until
from test_streams_unread import broken

from peercompute import failover, payment, recovery, wallet
from peercompute.api import ANY_STEP, Wish
from peercompute.buyer import Blocked, BuyerError, BuyerService, UnusableRecord, require_all_known
from peercompute.provider import ProviderService
from peercompute.streaming import Streams
from peercompute.webui import Problem

FAULTS = ["refused", "fails half-way", "no folder at all"]
faults = pytest.mark.parametrize("fault", FAULTS)
UNREAD, FIRST = "records_unread", "0x" + "0" * 63 + "1"


@pytest.fixture
def places(monkeypatch):
    monkeypatch.setattr(Streams, "_limit_unpaid", lambda *_: None)
    monkeypatch.setattr(ProviderService, "_limit_unpaid", lambda *_: None)


@pytest.fixture
def new(purse, places, signed):  # noqa: F811
    """`runs`: what the model was asked, whichever way it is paid."""
    def made(kind):
        one = purse(kind)
        watch(one)
        return one
    return made


def watch(one):
    one.runs, backend = [], one.w.backend
    for name in ("generate", "stream"):
        real = getattr(type(backend), name)
        setattr(backend, name, lambda *a, _real=real, **more: (one.runs.append(1), _real(backend, *a, **more))[1])


def folder_of(one):
    return one.home / (one.buyer.folder if one.kind == "use" else "orders")


@contextlib.contextmanager
def unread(monkeypatch, folder, fault, held=False):
    """`no folder at all` is real: something else stands in its place. The others are what a system says. held: a lock in it is taken."""
    if held and fault == FAULTS[2] and os.name == "nt":
        pytest.skip("Windows does not rename a folder with an open file")
    if fault != FAULTS[2]:
        with broken(monkeypatch, folder, fault):
            yield
        return
    aside, was = folder.with_name("aside"), folder.exists()
    if was:
        folder.rename(aside)
    folder.write_text("")
    try:
        yield
    finally:
        folder.unlink()
        if was:
            aside.rename(folder)


def old_record(folder):
    """The first name in the folder, and long over: what is read before the disk fails stops nobody."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{FIRST}.json").write_text("{")
    os.utime(folder / f"{FIRST}.json", (1, 1))


def over(one):
    if one.kind == "use":
        until(lambda: all(job.over for job in one.hall.streams.jobs.values()))
    else:
        until(lambda: one.hall.jobs[one.order].phase not in ("paying", "working"))


def everything(one, signed):  # noqa: F811
    """What must not change when an order is refused."""
    slots = one.w.service.status()["capacity"]["inference"]["reserved"]
    left = [c.allowance() for c in one.hall.chain.settlement_contracts()]
    return list(signed), count(one.chain, one.who, "pending"), one.chain.balance(one.who), slots, left, len(one.runs), one.quiet()


def refused(one, code=UNREAD):
    """By every way to a new order: a fixed price, by use, and a program that asks for either."""
    row = {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}
    said = [one.said("POST", "quotes", row, 409), one.press(TWO, 409, prompt="another question"), one.press(THREE, 409)]
    for wish in (Wish("a third one", max_spend=int(SPEND), max_chars=100, billing="metered", step=ANY_STEP),
                 Wish("a third one", max_spend=PRICE, max_tokens=32, billing="fixed")):
        with pytest.raises(Blocked) as no:
            one.hall.streams.begin("a program", wish)
        assert no.value.code == code and str(one.home) not in str(no.value)
    for each_ in said:
        assert each_["error"] == code, each_
        if code == UNREAD:
            assert "没有付款" in each_["message"] and "order" not in each_
            assert not any(part in str(each_) for part in (str(one.home), "Errno", "disk"))


@pytest.mark.parametrize("again", [False, True], ids=["same program", "started anew"])
@faults
@each
def test_an_unknown_payment_that_cannot_be_seen(new, kind, fault, again, signed, silent, monkeypatch):  # noqa: F811
    """The payment is sent, and nobody knows what became of it. No second one, and what is said of the first one stays."""
    one = new(kind)
    w, folder = one.w, folder_of(one)
    old_record(folder)
    with silent(one.chain):
        one.yes(ONE)
        until(lambda: count(one.chain, one.who, "pending") == 1)
        mine(one.chain)
        until(lambda: count(one.chain, one.who, "pending") == 2)
        over(one)
        if again:
            runs, one = one.runs, w.program()
            one.runs = runs
        refused(one, "maybe_paid")
        before = everything(one, signed)
        contract = one.hall.chain if kind == "fixed" else one.buyer.chain
        with unread(monkeypatch, folder, fault):
            for _ in range(2):
                refused(one)
            wallet.take_back(contract, folder / ".lock")  # the payment may still need this allowance
            if kind == "use":
                request = one.said("GET", "streams/request/" + ONE, status=200 if fault != FAULTS[2] else 409)  # its record cannot be used
                assert one.said("POST", "streams", {"key": ONE, "listing": one.row["node"], "prompt": "hello", "max_chars": 100, "max_spend": SPEND,
                                                    "step": one.row["metered"].get("step", 0), "agreed": True}, 409)["error"] != "over"
            else:
                request = one.said("GET", f"orders/{one.order}")
            if "payment" in request:
                assert (request["payment"]["state"], request["payment"]["charged"]) == ("unknown", None), request
            money = one.said("GET", f"orders/{one.order}/money")
            assert money["verdict"] == "unknown" and set(money["amounts"].values()) == {None}
            assert everything(one, signed) == before
        refused(one, "maybe_paid")
        assert everything(one, signed) == before and signed == ["approve", "fund"] and one.funded() == 0
    until(lambda: one.chain.order(one.order).state != "None")
    first = one.order
    one.yes(TWO, prompt="other")  # known again, and it was paid: the next one may be made
    until(lambda: one.chain.order(one.order).state == "Delivered")
    over(one)
    assert one.order != first and signed == ["approve", "fund"] * 2 and one.funded() == 2


@faults
@pytest.mark.parametrize("by_use", ["staged", "metered"], indirect=True)
def test_the_other_kind_of_order(new, fault, signed, silent, monkeypatch):  # noqa: F811
    """A payment by use is unknown, and the next order has a fixed price. That is another contract, so nothing else would stop it: neither
    the turn of the wallet nor the chain, which knows no lost order."""
    one = new("use")
    old_record(folder_of(one))
    with silent(one.chain):
        one.yes(ONE)
        until(lambda: count(one.chain, one.who, "pending") == 1)
        mine(one.chain)
        until(lambda: count(one.chain, one.who, "pending") == 2)
        over(one)
        before = everything(one, signed)
        assert recovery.lost(one.hall.chain, one.home, one.who) == {}
        with unread(monkeypatch, folder_of(one), fault):
            row = {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}
            assert one.said("POST", "quotes", row, 409)["error"] == UNREAD
            service = BuyerService(one.hall.chain, one.home, client=one.hall.client)
            with pytest.raises(Blocked):
                service.fund(one.w.url, service.request_offer(one.w.url, PRICE), "other", 32, reserve=True)
        assert everything(one, signed) == before and signed == ["approve", "fund"]


@faults
@each
def test_one_that_is_confirmed(new, kind, fault, signed, monkeypatch):  # noqa: F811
    """The chain knows the only order, and so does its folder: the next one may be made, as long as every folder can be read."""
    one = new(kind)
    one.yes(ONE)
    until(lambda: one.chain.order(one.order).state == "Delivered")
    over(one)
    for which in payment.FOLDERS:
        old_record(one.home / which)
    before = everything(one, signed)
    for which in payment.FOLDERS:
        with unread(monkeypatch, one.home / which, fault):
            refused(one)
            with pytest.raises(Blocked) as no:  # it is not called lost: that advice would end the protection
                require_all_known(one.hall.chain, one.home, one.who)
            assert no.value.code == UNREAD
    assert everything(one, signed) == before
    require_all_known(one.hall.chain, one.home, one.who)
    one.yes(TWO, prompt="other")
    until(lambda: one.chain.order(one.order).state == "Delivered")
    over(one)
    assert signed == ["approve", "fund"] * 2 and one.funded() == 2


@each
def test_the_very_first_order(new, kind, signed):  # noqa: F811
    """No folder yet is no fault."""
    one = new(kind)
    assert not any((one.home / name).exists() for name in payment.FOLDERS)
    one.yes(ONE)
    until(lambda: one.chain.order(one.order).state == "Delivered")
    over(one)
    assert signed == ["approve", "fund"] and one.funded() == 1 and len(one.runs) == 1


@faults
@pytest.mark.parametrize("which", ["staged", "streams", "orders"])
@each
def test_while_the_wallet_is_asked(new, kind, which, fault, signed, monkeypatch):  # noqa: F811
    """It was fine when the button was pressed. The owner of the wallet agrees, and still nothing is signed."""
    one = new(kind)
    asked = one.begin(ONE)
    old_record(one.home / which)
    with unread(monkeypatch, one.home / which, fault, held=True):
        one.said("POST", "wallet/decide", {"id": asked["id"], "mark": asked["mark"], "agreed": True})
        over(one)
        if fault != FAULTS[2]:
            found = one.look(ONE) if kind == "use" else one.said("GET", f"orders/{one.order}")
            assert found["payment"]["charged"] == "0" and "没有付款" in found["trouble"], found
        assert signed == [] and one.funded() == 0 and count(one.chain, one.who, "pending") == 0 and one.runs == []
    one.yes(TWO, prompt="other")
    until(lambda: one.chain.order(one.order).state == "Delivered")
    over(one)
    assert signed == ["approve", "fund"] and one.funded() == 1 and len(one.runs) == 1


@faults
@each
def test_right_after_it_was_certain(new, kind, fault, signed, monkeypatch):  # noqa: F811
    """The same folders are read for the question, too. That look does not take a folder it cannot read for one without the question."""
    one = new(kind)
    old_record(folder_of(one))
    monkeypatch.setattr(payment, "require_certain", lambda *_, **__: None)
    monkeypatch.setattr("peercompute.hall.require_all_known", lambda *_: None)
    said = SimpleNamespace(chain=one.hall.chain, home=one.home)
    with unread(monkeypatch, folder_of(one), fault):
        for ask in (payment.answered, payment.still_open):
            with pytest.raises(Blocked) as no:
                ask(said.chain, said.home, "hello", Blocked)
            assert no.value.code == UNREAD
        with pytest.raises(Blocked) as no, payment.only_once(said.chain, said.home, "hello", Blocked, FIRST, set()):
            pytest.fail("nobody may pay now")
        assert no.value.code == UNREAD
        assert one.press(ONE, 409)["error"] == UNREAD
        if kind == "fixed":
            row = {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}
            draft = one.said("POST", "quotes", row)
            one.said("POST", f"quotes/{draft['id']}/reserve", {})
            paid = {"amount": str(PRICE), "prompt": "hello", "max_tokens": 32, "agreed": True}
            assert one.said("POST", f"quotes/{draft['id']}/pay", paid, 409)["error"] == UNREAD
    assert signed == [] and one.quiet() and one.funded() == 0 and one.runs == []


@faults
@each
def test_without_the_page(new, kind, fault, signed, monkeypatch):  # noqa: F811
    """As a command does it: the buyer itself refuses, and gives the seller the place back."""
    one = new(kind)
    for which in payment.FOLDERS:
        old_record(one.home / which)
    w, service = one.w, BuyerService(one.hall.chain, one.home, client=one.hall.client)

    def pay():
        if kind == "use":
            return one.buyer.buy(w.url, one.buyer.quote(w.url, w.seller, 5, 100, int(SPEND)), "hello")
        return service.fund(w.url, service.request_offer(w.url, PRICE), "hello", 32, reserve=True)

    before = everything(one, signed)
    for which in payment.FOLDERS:
        with unread(monkeypatch, one.home / which, fault):
            with pytest.raises(Blocked) as no:
                pay()
            assert no.value.code == UNREAD and str(one.home) not in str(no.value)
    assert everything(one, signed) == before and signed == []


@pytest.mark.parametrize("by_use", ["staged", "metered"], indirect=True)
def test_the_key_of_a_payment_that_was_sent(new, signed, silent, monkeypatch):  # noqa: F811
    """The folder goes away while the payment is on its way. Its key is not taken for unused, neither then nor afterwards."""
    one = new("use")
    wish = Wish("hello", max_spend=int(SPEND), max_chars=100, billing="metered", step=ANY_STEP if one.w.rule == "staged" else 0)
    with silent(one.chain):
        job = one.hall.streams.begin("a program", wish)
        asked = until(lambda: one.said("GET", "wallet")["wallet"]["pending"])
        one.said("POST", "wallet/decide", {"id": asked["id"], "mark": asked["mark"], "agreed": True})
        until(lambda: count(one.chain, one.who, "pending") == 1)
        mine(one.chain)
        until(lambda: count(one.chain, one.who, "pending") == 2)
        with unread(monkeypatch, folder_of(one), FAULTS[2], held=True):
            assert job.done.wait(60) and job.trouble
            with pytest.raises((Blocked, UnusableRecord)):
                one.hall.streams.begin("a program", wish)
            with pytest.raises((BuyerError, Problem)):
                one.hall.streams.progress("a program")
        assert signed == ["approve", "fund"] and one.quiet() and one.funded() == 0
    until(lambda: one.chain.order(asked["order"]).state != "None")
    job = one.hall.streams.begin("a program", wish)
    assert job.done.wait(60) and job.order == asked["order"]
    assert signed == ["approve", "fund"] and one.quiet() and one.funded() == 1


def test_what_is_said_of_an_order_with_a_fixed_price(purse, silent, monkeypatch):  # noqa: F811
    """Something else stands in place of the folder. That is no proof that nothing was paid, nor a list without orders."""
    one = purse("fixed")
    with silent(one.chain):
        one.yes(ONE)
        until(lambda: count(one.chain, one.who, "pending") == 1)
        mine(one.chain)
        until(lambda: count(one.chain, one.who, "pending") == 2)
        over(one)
        with unread(monkeypatch, one.home / "orders", FAULTS[2]):
            assert one.said("GET", "orders", status=503)["error"] == UNREAD
            assert one.said("GET", f"orders/{one.order}")["payment"]["charged"] is None
            assert one.said("GET", f"orders/{one.order}/switch", status=409)["error"] == UNREAD
            assert one.said("GET", f"orders/{one.order}/money")["verdict"] == "unknown"
            row = {"listing": one.row["node"], "revision": 1, "budget": str(PRICE), "instead_of": one.order}
            assert one.said("POST", "quotes", row, 409)["error"] == UNREAD


@faults
def test_the_last_look_before_another_seller(purse, fault, monkeypatch):  # noqa: F811
    """Made under the lock of the folder, right before the order is written down. An unread folder does not count as one without orders."""
    one = purse("fixed")
    old_record(one.home / "orders")

    def look():
        failover.guard(one.hall.chain, one.home, "hello", one.w.seller, "0x" + "2" * 64)

    look()
    with unread(monkeypatch, one.home / "orders", fault), pytest.raises(Blocked) as no:
        look()
    assert no.value.code == UNREAD
    look()
