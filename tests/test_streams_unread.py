"""The list of the orders by use when the folder with their records cannot be read, see `Requests.streams` in api.py.

That is not a list without orders: the page would say of a paid one that nothing was paid. The faults are put in at an exact point, so
nothing waits and no permission is changed. Records that come and go: test_stream_snapshot.py. Orders with a fixed price: test_orders_gone.py."""

import contextlib
import errno
import os
from pathlib import Path

import pytest
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count
from test_payment_states import CAP, ONE, silent  # noqa: F401
from test_retry_wallet import purse  # noqa: F401
from test_stream_snapshot import LONG, ON_ITS_WAY, UNPAID, done, each, short, signed  # noqa: F401
from test_streaming import until

from peercompute.metered import MeteredBuyer

OTHERS = ["0x" + str(n) * 64 for n in range(1, 6)]
FAULTS = {"refused": (0, PermissionError(errno.EACCES, "no")), "fails half-way": (1, OSError(errno.EIO, "disk"))}
faults = pytest.mark.parametrize("fault", FAULTS)


@contextlib.contextmanager
def broken(monkeypatch, folder, fault):
    """This folder gives out so many names and then an error. `glob` hides the error and just ends, as it does in every version."""
    names, error = FAULTS[fault]
    listed, globbed = Path.iterdir, Path.glob

    def iterdir(self):
        if self != folder:
            yield from listed(self)
            return
        yield from [folder / name for name in sorted(os.listdir(folder))[:names]]
        raise OSError(error.errno, error.strerror, str(folder))  # of the right kind, and with the path in it

    with monkeypatch.context() as change:
        change.setattr(Path, "iterdir", iterdir)
        change.setattr(Path, "glob", lambda self, *a, **more: [*globbed(self, *a, **more)][:names if self == folder else None])
        yield


def put(one, *orders):
    """Records that cannot be used, each older than the one before it."""
    one.buyer.orders.mkdir(parents=True, exist_ok=True)
    for age, order in enumerate(orders):
        path = one.buyer.orders / f"{order}.json"
        path.write_text("{")
        os.utime(path, (2e9 - age, 2e9 - age))


def paid(one):
    one.yes(ONE)
    until(lambda: one.chain.order(one.order).state == "Delivered")
    done(one)


def paid_once(one, signed):  # noqa: F811
    for _ in range(3):
        [now] = [o for o in one.said("GET", "streams")["orders"] if o["order"] == one.order]
        assert (now["payment"]["state"], now["payment"]["charged"]) == ("confirmed", CAP) and short(one.look(ONE)) == short(now)
        assert one.said("GET", f"orders/{one.order}/money")["amounts"]["locked"] == CAP
    assert signed == ["approve", "fund"] and one.funded() == 1 and count(one.chain, one.who) == 2 and one.w.backend.calls == 1


def unread(one):
    said = one.said("GET", "streams", status=503)
    assert said["error"] == "records_unread" and "不能判断付款状态" in said["message"] and "orders" not in said
    assert not any(part in str(said) for part in (str(one.home), one.buyer.orders.name, "disk", "Errno"))


@each
def test_no_folder_yet_and_an_empty_one(purse, kind):  # noqa: F811
    one = purse(kind)
    for buyer in one.hall.streams.buyers.values():
        assert not buyer.orders.exists()
    for _ in range(2):
        said = one.said("GET", "streams")
        assert (said["orders"], said["total"], said["offered"]) == ([], 0, True)
        one.buyer.orders.mkdir(parents=True, exist_ok=True)


@faults
@each
def test_the_folder_of_a_paid_order(purse, kind, fault, signed, monkeypatch):  # noqa: F811
    """The list says that it does not know. The request still knows its order, the account of its money waits, and nothing is signed or paid again."""
    one = purse(kind)
    paid(one)
    put(one, OTHERS[0])
    with broken(monkeypatch, one.buyer.orders, fault):
        for _ in range(3):
            unread(one)
        assert one.look(ONE)["payment"]["state"] == "confirmed"
        money = one.said("GET", f"orders/{one.order}/money")
        assert (money["verdict"], money["why"], money["at_most"]) == ("unknown", "not_read", CAP), "it compares with the whole folder"
        assert set(money["amounts"].values()) == {None}
        one.press(ONE)  # the same request again is the same order
        assert one.said("GET", "orders")["orders"] == [], "the other kind has its own folder"
        [row] = one.said("POST", "pick", {})["rows"]
        assert row["node"] == one.row["node"], "the market is there without the speeds that were measured here"
    assert len(one.said("GET", "streams")["orders"]) == 2
    paid_once(one, signed)


@faults
@pytest.mark.parametrize("by_use", ["staged"], indirect=True)
def test_one_of_two_folders(purse, fault, monkeypatch):  # noqa: F811
    """Orders of an earlier rule have their own folder. A part of the list is not given out as the whole one."""
    one = purse("use")
    [other] = [b for b in one.hall.streams.buyers.values() if b is not one.buyer]
    put(one, OTHERS[0])
    assert one.said("GET", "streams")["total"] == 1
    with broken(monkeypatch, other.orders, fault):
        other.orders.mkdir(parents=True, exist_ok=True)
        (other.orders / f"{OTHERS[1]}.json").write_text("{")
        unread(one)
    assert one.said("GET", "streams")["total"] == 2


@faults
@each
def test_while_the_wallet_is_asked_to_allow(purse, kind, fault, signed, monkeypatch):  # noqa: F811
    """The request still says how far it is. Then it is paid, once."""
    one = purse(kind)
    signed.stop = "approve"
    one.yes(ONE)
    assert signed.there.wait(LONG)
    before = one.look(ONE)
    with broken(monkeypatch, one.buyer.orders, fault):
        unread(one)
        now = one.look(ONE)
        assert short(now) == short(before) and not now["over"]
        signed.go.set()
        until(lambda: one.chain.order(one.order).state == "Delivered")
        done(one)
        unread(one)
        assert one.look(ONE)["payment"]["state"] == "confirmed"
    paid_once(one, signed)


@faults
@each
def test_refused_by_the_wallet_meanwhile(purse, kind, fault, signed, monkeypatch):  # noqa: F811
    """Certainly not paid: the request says so, the list does not know. Later there is no such order, as before."""
    one = purse(kind)
    signed.stop, signed.gone = "fund", True
    one.yes(ONE)
    assert signed.there.wait(LONG)
    [now] = one.said("GET", "streams")["orders"]
    assert short(now) == ON_ITS_WAY
    with broken(monkeypatch, one.buyer.orders, fault):
        signed.go.set()
        done(one)
        unread(one)
        assert short(one.look(ONE)) == UNPAID
    said = one.said("GET", "streams")
    assert (said["orders"], said["total"]) == ([], 0) and one.funded() == 0 and signed == ["approve", "fund"] and one.w.backend.calls == 0


@each
def test_the_time_of_one_cannot_be_read(purse, kind, signed, monkeypatch):  # noqa: F811
    """It is there, so it is counted and shown above the limit of the list. The others keep their order."""
    one = purse(kind)
    paid(one)
    put(one, *OTHERS)
    path, real = one.buyer.orders / f"{one.order}.json", Path.stat
    os.utime(path, (1, 1))

    def refuse(self, *args, **more):
        if self == path:
            raise PermissionError
        return real(self, *args, **more)

    assert [o["order"] for o in one.said("GET", "streams")["orders"]] == [*OTHERS, one.order]
    with monkeypatch.context() as change:
        change.setattr(Path, "stat", refuse)
        said = one.said("GET", "streams")
        assert [o["order"] for o in said["orders"]] == [one.order, *OTHERS] and said["total"] == 6
        assert (said["orders"][0]["payment"]["state"], said["orders"][0]["payment"]["charged"]) == ("confirmed", CAP)
        assert all((o["payment"]["state"], o["payment"]["charged"]) == ("unknown", None) for o in said["orders"][1:])
    paid_once(one, signed)


@each
def test_the_newest_fifty_and_only_orders(purse, kind):  # noqa: F811
    one = purse(kind)
    orders = [f"0x{n:064x}" for n in range(51)]
    put(one, *orders)
    for name in ("0x1.json", f"{orders[0]} (copy).json", f".{orders[0]}.json.ab12", "notes.txt"):
        (one.buyer.orders / name).write_text("{")
    said = one.said("GET", "streams")
    assert [o["order"] for o in said["orders"]] == orders[:50] and said["total"] == 51


def test_what_is_no_folder(tmp_path):
    """Something else in its place is not the same as nothing."""
    buyer = MeteredBuyer.__new__(MeteredBuyer)
    buyer.orders = tmp_path / "streams"
    assert buyer.dated() == buyer.ids() == []
    buyer.orders.write_text("")
    with pytest.raises(OSError):
        buyer.dated()
