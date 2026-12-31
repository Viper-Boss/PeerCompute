"""The programs of a buyer whose list of requests is gone although `market api` was used: see `Requests.missing` in api.py.

They used to begin an empty list. Then the same request was paid once more, the budget began at zero, and `buyer reconcile --accept` no
longer noticed that anything was missing. The marker is a file with fictional words: only its being there is looked at."""

import json
import shutil
import sys
from types import SimpleNamespace

import httpx
import pytest
from eth_account.signers.local import LocalAccount
from test_accept_again import accept, seen
from test_api import START, Desk, Page
from test_recovery import staged  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli
from peercompute.buyer import BuyerService
from peercompute.recovery import ACCEPTED

LIST = "requests.sqlite"
SPENDING = ["--max-spend", "1000000", "--budget", "1000000"]
STARTS = {"hall": ["market", "hall", "--no-wallet"], "api": ["market", "api", *SPENDING], "streams": ["market", "streams"]}


@pytest.fixture
def signed(monkeypatch):
    """How often any key signed something."""
    made = []
    for name in ("sign_message", "sign_transaction", "unsafe_sign_hash", "sign_typed_data"):
        def sign(self, *more, _real=getattr(LocalAccount, name), _name=name, **others):
            made.append(_name)
            return _real(self, *more, **others)

        monkeypatch.setattr(LocalAccount, name, sign)
    return made


def start(w, which, monkeypatch):
    """The command itself, but for the page, which nobody asks for anything."""
    w.deployment.save(w.tmp / "deployment.json")
    with monkeypatch.context() as change:
        change.setattr(cli.webui, "serve", lambda *_, **__: None)
        done = CliRunner().invoke(cli.app, [*STARTS[which], "--rpc", w.rpc, "--deployment", str(w.tmp / "deployment.json"), "--home", str(w.tmp / "buyer")])
    assert done.exit_code == 0, done.output
    return done


def copied(w, name):
    """In a new folder; the first one is not touched."""
    shutil.copytree(w.tmp / "buyer", w.tmp / name / "buyer")
    return SimpleNamespace(**{**vars(w), "tmp": w.tmp / name})


def leave(desk):
    desk.close()
    desk.requests._db.close()


def bought(w):
    """One request of a program, "k1", in a folder with the marker."""
    desk = Desk(w)
    try:
        assert desk.ask().status_code == 200 and desk.funded() == 1
    finally:
        leave(desk)
    (w.tmp / "buyer" / "api-key").write_text("fictional marker, not a key", encoding="utf-8")
    [record] = (w.tmp / "buyer" / "staged").glob("0x*.json")
    return desk.chain, record.stem


@pytest.mark.parametrize("which", STARTS)
def test_a_program_first_and_then_the_reconciliation(staged, which, signed, monkeypatch):  # noqa: F811
    w = staged
    chain, order = bought(w)
    (w.tmp / "buyer" / "staged" / f"{order}.json").unlink()
    whole, gone = copied(w, "whole"), copied(w, "gone")
    (gone.tmp / "buyer" / LIST).unlink()
    signed.clear()

    def count():
        return chain.w3.eth.get_transaction_count(chain.account.address, "pending"), chain.balance(chain.account.address)

    wallet = count()

    said = start(gone, which, monkeypatch)
    assert "The list of requests (requests.sqlite) is missing" in said.stderr and "put back a copy" in said.stderr
    assert str(w.tmp) not in said.stderr and order not in said.stderr and "Traceback" not in said.output
    assert not (gone.tmp / "buyer" / LIST).exists(), "no empty list is begun"
    for _ in range(2):
        code, out, err = accept(gone, "none")
        assert (code, out) == (1, "") and err.startswith("error: the list of requests (requests.sqlite) is missing"), err
    assert not (gone.tmp / "buyer" / ACCEPTED).exists() and (signed, count()) == ([], wallet)

    # With the list everything goes on as before, and so it does after the list was put back.
    assert start(whole, which, monkeypatch).stderr == ""
    shutil.copy(w.tmp / "buyer" / LIST, gone.tmp / "buyer" / LIST)
    assert start(gone, which, monkeypatch).stderr == ""
    for folder in (whole, gone):
        for found in ([order], []):
            code, out, _ = accept(folder, "none")
            assert (code, json.loads(out)["accepted"]) == (0, found)
    assert seen(whole) == seen(gone) and seen(gone)[0] == [order] and seen(gone)[1] == START - wallet[1]
    assert (signed, count()) == ([], wallet)


def test_nothing_new_is_paid_without_the_list(staged, signed):  # noqa: F811
    w = staged
    chain, order = bought(w)
    gone = copied(w, "gone")
    (gone.tmp / "buyer" / LIST).unlink()

    def count():
        return chain.w3.eth.get_transaction_count(chain.account.address, "pending"), chain.balance(chain.account.address)

    wallet, calls, signed[:] = count(), w.backend.calls, []

    desk = Desk(gone)
    try:
        for said in (desk.ask(), desk.ask(), desk.ask("another key", "another question"), desk.ask(stream=True), desk.http.get("/v1/usage")):
            assert said.status_code == 409 and said.json()["error"]["code"] == "list_missing", said.text
            assert "requests.sqlite" in said.text and str(w.tmp) not in said.text and order not in said.text
        listed = desk.http.get("/v1/orders").json()
        assert listed["used"] is None, "not zero: nobody knows"
        assert [(o["order"], o["state"]) for o in listed["orders"]] == [(order, "Delivered")]
        assert (signed, count(), desk.funded(), w.backend.calls) == ([], wallet, 1, calls)
    finally:
        leave(desk)

    page = Page(gone)  # gives test coins to the wallet
    wallet, signed[:] = count(), []
    try:
        [row] = page.said("POST", "pick", {})["rows"]
        wanted = {"key": "0123456789abcdef", "listing": row["node"], "prompt": "another question", "max_chars": 100, "max_spend": "40500",
                  "step": row["metered"]["step"], "agreed": True}
        assert page.said("POST", "streams", wanted, 409)["error"] == "list_missing"
        # The page would show "no record" as "not paid", which is not known.
        assert page.said("GET", "streams/request/0123456789abcdef", None, 409)["error"] == "list_missing"
        fixed = {"listing": row["node"], "revision": row["revision"], "budget": "1000000"}
        assert page.said("POST", "quotes", fixed, 409)["error"] == "list_missing"
        assert page.said("GET", "streams")["used"] is None
        assert (signed, count(), w.backend.calls) == ([], wallet, calls)
    finally:
        page.hall.close()
        page.hall.streams._db.close()
    assert not (gone.tmp / "buyer" / LIST).exists()

    back = copied(w, "back")
    shutil.copy(w.tmp / "buyer" / LIST, back.tmp / "buyer" / LIST)
    desk = Desk(back)
    try:
        for _ in range(2):
            assert desk.ask().json()["peercompute"]["order"] == order and desk.funded() == 1, "the same order, and no other"
        assert desk.ask("another key", "another question").status_code == 200 and desk.funded() == 2
        w.advance(300)
        w.service.sweep()
        used = desk.requests.used()
        paid = 2 * START - chain.balance(chain.account.address)  # the page gave the wallet as much again
        assert (used["held"], int(used["spent"])) == ("0", paid) and paid > 0
    finally:
        leave(desk)


def test_earlier_orders_are_decided_without_the_list(staged, monkeypatch):  # noqa: F811
    w, home = staged, staged.tmp / "buyer"
    chain, first = bought(w)
    buyer = w.buyer()
    rejected = w.buy(buyer, "rejected", most=40)
    buyer.run(rejected, wait=30)
    with monkeypatch.context() as change:  # one more in the seller's report than there was
        change.setattr("peercompute.streaming.units", lambda text: len(text) + (len(text) == 40 and sys._getframe(1).f_code.co_name == "_write"))
        second = w.buy(buyer, "second", most=50)
        buyer.run(second, wait=30)
    assert second.count_differs
    direct = BuyerService(chain, home, client=httpx.Client(trust_env=False))
    fixed = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "fixed", 32)
    fixed, amount = fixed.order_id, str(fixed.offer.quote.amount)
    late = w.buy(buyer, "late", most=40)
    (home / LIST).unlink()
    desk, page = Desk(w), Page(w)
    try:
        assert desk.requests.missing and page.hall.streams.missing
        assert desk.http.post(f"/v1/orders/{first}/confirm").json()["state"] == "Settled"
        assert page.said("POST", f"streams/{second.order_id}/dispute", {"agreed": True})["state"] == "Rejected"
        assert page.said("POST", f"streams/{rejected.order_id}/reject", {"agreed": True})["state"] == "Rejected"
        assert page.said("GET", f"streams/{second.order_id}/text")["text"]
        w.advance(300)
        assert page.said("POST", f"streams/{late.order_id}/refund", {"agreed": True})["state"] == "Refunded"
        assert page.said("POST", f"orders/{fixed}/refund", {"agreed": True, "amount": amount})["state"] == "Refunded"
        assert desk.funded() == 5 and not (home / LIST).exists()
    finally:
        page.hall.close()
        page.hall.streams._db.close()
        leave(desk)


def test_a_folder_without_the_marker_begins_a_list(staged, monkeypatch):  # noqa: F811
    """First use, by any program. And an earlier folder that has no list: nobody can tell whether it had one, so nothing is guessed."""
    for which in STARTS:
        first = SimpleNamespace(**{**vars(staged), "tmp": staged.tmp / which})
        first.tmp.mkdir()
        said = start(first, which, monkeypatch)
        assert "missing" not in said.stderr and (first.tmp / "buyer" / LIST).exists()
        assert "missing" not in start(first, which, monkeypatch).stderr, "nor at the second start"
