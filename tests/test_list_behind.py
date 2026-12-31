"""A list of requests that is there, but is older than the orders or was begun anew: see `Requests._left_out` in api.py.

An order paid by use names its request in its own record. Where the list does not have that pair, the same request would be paid once more
and the budget would look larger than it is. Records that name no request prove nothing: those of the command line and of fixed prices."""

import json
import shutil
import sqlite3
import sys

import httpx
import pytest
from test_accept_again import accept
from test_api import START, TEXT, Desk, Page, world  # noqa: F401
from test_missing_list_orders import copied, leave, signed, start  # noqa: F401

from peercompute.buyer import BuyerService
from peercompute.metered import MeteredBuyer, StagedBuyer
from peercompute.recovery import ACCEPTED

LIST = "requests.sqlite"
FIXED = {"max_tokens": 16, "peercompute": {"billing": "fixed", "max_output_chars": None}}


def begun_anew(home, _early):
    """As an earlier version did when it did not find any."""
    (home / LIST).unlink()
    db = sqlite3.connect(home / LIST)
    db.execute("CREATE TABLE requests (key TEXT PRIMARY KEY, body TEXT NOT NULL, kind TEXT, order_id TEXT, cap INTEGER NOT NULL,"
               " cost INTEGER, at INTEGER NOT NULL)")
    db.commit()
    db.close()


def changed(sql):
    def do(home, _early):
        db = sqlite3.connect(home / LIST)
        assert db.execute(sql).rowcount == 1
        db.commit()
        db.close()
    return do


LAST = "WHERE at=(SELECT max(at) FROM requests) AND rowid=(SELECT max(rowid) FROM requests)"
WRONG = {"begun anew": begun_anew, "older copy": lambda home, early: shutil.copy(early, home / LIST),
         "copy from before the seller was chosen": changed(f"UPDATE requests SET kind=NULL, order_id=NULL {LAST}"),
         "counted as lost, under no key": changed(f"UPDATE requests SET key='lost:' || order_id, body='lost' {LAST}")}


def wallet_of(chain):
    return chain.w3.eth.get_transaction_count(chain.account.address, "pending"), chain.balance(chain.account.address)


@pytest.mark.parametrize("wrong", WRONG)
def test_the_same_request_is_not_paid_again(world, wrong, signed, monkeypatch):  # noqa: F811
    """With both rules of paying by use. There is no marker of `market api` here: it is not needed."""
    w = world()
    desk = Desk(w)
    assert desk.ask("k0", "zero").status_code == 200
    leave(desk)
    early = shutil.copy(w.tmp / "buyer" / LIST, w.tmp / "early")
    desk = Desk(w)
    order = desk.ask("k1", "one").json()["peercompute"]["order"]
    chain = desk.chain
    leave(desk)
    behind = copied(w, "behind")
    home = behind.tmp / "buyer"
    WRONG[wrong](home, early)
    kept, wallet, calls = (home / LIST).read_bytes(), wallet_of(chain), w.backend.calls
    signed.clear()

    desk = Desk(behind)
    try:
        for said in (desk.ask("k1", "one"), desk.ask("k1", "one"), desk.ask("k1", "one", stream=True), desk.ask("k2", "two"),
                     desk.ask("k3", "three", **FIXED), desk.http.get("/v1/usage")):
            assert said.status_code == 409 and said.json()["error"]["code"] == "list_behind", said.text
            assert str(w.tmp) not in said.text and order not in said.text
        listed = desk.http.get("/v1/orders").json()
        assert listed["used"] is None and len(listed["orders"]) == 2, "the budget is not known, and the orders are shown"
        assert (signed, wallet_of(chain), desk.funded(), w.backend.calls) == ([], wallet, 2, calls)
    finally:
        leave(desk)
    said = start(behind, "streams", monkeypatch)
    assert "is not complete" in said.stderr and "save the present file elsewhere" in said.stderr
    assert str(w.tmp) not in said.stderr and order not in said.stderr
    assert (home / LIST).read_bytes() == kept, "nothing is written over or made up"

    # The copy that fits, in one more folder. Twice: the first order, and nothing new.
    back = copied(behind, "back")
    shutil.copy(w.tmp / "buyer" / LIST, back.tmp / "buyer" / LIST)
    assert start(back, "streams", monkeypatch).stderr == ""
    desk = Desk(back)
    try:
        signed.clear()
        for _ in range(2):
            assert desk.ask("k1", "one").json()["peercompute"]["order"] == order
        assert (signed, wallet_of(chain), desk.funded()) == ([], wallet, 2)
        assert desk.ask("k2", "two").status_code == 200 and desk.funded() == 3
        for path in (back.tmp / "buyer" / w.rule.replace("metered", "streams")).glob("0x*.json"):
            assert desk.http.post(f"/v1/orders/{path.stem}/confirm").json()["state"] == "Settled"
        used = desk.requests.used()
        assert (used["held"], int(used["spent"])) == ("0", START - wallet_of(chain)[1])
    finally:
        leave(desk)


def test_the_hall_and_earlier_orders(world, signed, monkeypatch):  # noqa: F811
    w = world()
    desk, orders = Desk(w), []
    for n in range(4):
        with monkeypatch.context() as change:
            if n == 1:  # one more in the seller's report than there was
                change.setattr("peercompute.streaming.units", lambda text: 27 if text == TEXT and sys._getframe(1).f_code.co_name == "_write" else len(text))
            orders.append(desk.ask(str(n), "abcd"[n]).json()["peercompute"]["order"])
    chain = desk.chain
    leave(desk)
    page = Page(w)
    [row] = page.said("POST", "pick", {})["rows"]
    page.hall.close()
    page.hall.streams._db.close()
    buyer = w.buyer()
    late = w.buy(buyer, "late", most=40)
    begun_anew(w.tmp / "buyer", None)
    page = Page(w)
    wallet = wallet_of(chain)
    signed.clear()
    try:
        wanted = {"key": "0123456789abcdef", "listing": row["node"], "prompt": "a", "max_chars": 100, "max_spend": "40500",
                  "step": row["metered"].get("step", 0), "agreed": True}
        assert page.said("POST", "streams", wanted, 409)["error"] == "list_behind"
        assert page.said("GET", "streams/request/0123456789abcdef", None, 409)["error"] == "list_behind"
        assert page.said("POST", "quotes", {"listing": row["node"], "revision": row["revision"], "budget": "1000000"}, 409)["error"] == "list_behind"
        assert page.said("GET", "streams")["used"] is None and (signed, wallet_of(chain)) == ([], wallet)
        for order, (action, state) in zip(orders, (("confirm", "Settled"), ("dispute", "Rejected"), ("reject", "Rejected"))):
            assert page.said("GET", f"streams/{order}/text")["text"] == TEXT
            assert page.said("POST", f"streams/{order}/{action}", {"agreed": True})["state"] == state
        w.advance(300)
        assert page.said("POST", f"streams/{late.order_id}/refund", {"agreed": True})["state"] == "Refunded"
        assert page.said("GET", "streams")["used"] is None, "also once they are over"
    finally:
        page.hall.close()
        page.hall.streams._db.close()


def test_what_proves_nothing_is_not_held_against_anybody(world):  # noqa: F811
    """Orders of the command line and of a library, one of them lost and accepted, and a record that was never paid."""
    w = world()
    home, kept = w.tmp / "buyer", {}
    buyer = w.buyer()
    desk = Desk(w)
    chain = desk.chain
    leave(desk)
    (home / LIST).unlink()
    direct = BuyerService(chain, home, client=httpx.Client(trust_env=False))
    for text in ("lost", "kept"):
        purchase = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), text, 32)
        direct.collect(purchase, wait=30)
        if text == "lost":
            (home / "orders" / f"{purchase.order_id}.json").unlink()
            assert accept(w, "none")[0] == 0 and not (home / LIST).exists()
    assert json.loads((home / ACCEPTED).read_text())
    by_use = (StagedBuyer if w.rule == "staged" else MeteredBuyer)(buyer.chain, home, httpx.Client(trust_env=False))
    by_use.run(w.buy(by_use, "library", most=40), wait=30)

    def cut():
        kept.update({p: p.read_text(encoding="utf-8") for p in (home / by_use.folder).glob("0x*.json")})
        raise RuntimeError("cut")

    with pytest.raises(RuntimeError):
        w.buy(by_use, "never paid", most=40, key="f" * 64, before_payment=cut)
    for path, text in kept.items():
        path.write_text(text, encoding="utf-8")
    assert len(kept) == 2

    desk = Desk(w)
    try:
        assert desk.requests.used()["spent"] == "0" and desk.requests.used()["held"] == "0", "a first use of the list"
        was = desk.funded()
        first = desk.ask("k1", "one").json()["peercompute"]["order"]
        assert desk.ask("k2", "two", **FIXED).status_code == 200 and desk.funded() == was + 2
        assert desk.ask("k1", "one").json()["peercompute"]["order"] == first and desk.funded() == was + 2
    finally:
        leave(desk)
    desk = Desk(w)  # after a restart, too
    try:
        assert desk.ask("k1", "one").json()["peercompute"]["order"] == first and desk.funded() == was + 2
        assert int(desk.requests.used()["held"]) > 0
    finally:
        leave(desk)
