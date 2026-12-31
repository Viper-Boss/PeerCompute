"""What the page of the buyer's orders says was paid: "已付出" in orders.js. Unknown is not zero, and a real zero is not unknown.

The answers are those of the hall itself, over orders that were really made on the simulated chain."""

import json
import shutil
import sqlite3
import subprocess
from importlib.resources import files
from pathlib import Path

import httpx
import pytest
from test_api import START, Desk, Page
from test_missing_list_orders import copied, leave
from test_recovery import staged  # noqa: F401

from peercompute.buyer import BuyerService

LIST = "requests.sqlite"
NOT_READ = "按量花费暂时读不到，不是 0"


def shown(tmp_path, cases, web=None):
    told = tmp_path / "answers.json"
    told.write_text(json.dumps(cases), encoding="utf-8")
    script = Path(__file__).with_name("test_paid_out_ui.cjs")
    return subprocess.run([shutil.which("node"), str(script), str(web or files("peercompute") / "web"), str(told)], capture_output=True,
                          encoding="utf-8", timeout=60)


def coins(units):
    whole, part = divmod(units, 1_000_000)
    return f"{whole}.{part:06}".rstrip("0").rstrip(".")


def answers(w):
    page = Page(w)
    try:
        return {"orders": page.said("GET", "orders"), "streams": page.said("GET", "streams")}
    finally:
        page.hall.close()
        page.hall.streams._db.close()


def missing(home):
    (home / "api-key").write_text("fictional marker, not a key", encoding="utf-8")
    (home / LIST).unlink()


def behind(home):
    db = sqlite3.connect(home / LIST)
    db.execute("DELETE FROM requests")
    db.commit()
    db.close()


def test_what_was_paid(staged, tmp_path):  # noqa: F811
    w, cases, pages = staged, [], 0

    def paid():
        """By the wallet itself. Each page gave it as much again."""
        return (1 + pages) * START - chain.balance(me)

    def look(name, says=None, hint="已扣除退款", source=w):
        nonlocal pages
        said = answers(source)
        pages += 1
        cases.append({"name": name, "says": says or coins(paid()), "hint": hint, **said})

    def without_the_list(name):
        for spoil in (missing, behind):
            spoiled = copied(w, f"{name}-{spoil.__name__}".replace(" ", "-"))
            spoil(spoiled.tmp / "buyer")
            look(f"{name}, list {spoil.__name__}", "未知", NOT_READ, spoiled)
            assert cases[-1]["streams"]["used"] is None

    desk = Desk(w)
    chain, me = desk.chain, desk.chain.account.address
    leave(desk)
    look("first use")
    assert cases[-1]["says"] == "0"
    desk = Desk(w)
    order = desk.ask().json()["peercompute"]["order"]
    assert desk.http.post(f"/v1/orders/{order}/confirm").json()["state"] == "Settled"
    leave(desk)
    by_use = paid()
    assert by_use > 0
    without_the_list("no fixed price")
    look("by use alone")

    direct = BuyerService(chain, w.tmp / "buyer", client=httpx.Client(trust_env=False))
    late = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "refunded", 32)
    w.advance(300)
    chain.close("refund", late.order_id)
    without_the_list("all of it came back")
    assert paid() == by_use
    look("all of it came back")
    for text, decision in (("rejected", "reject"), ("confirmed", "confirm")):
        purchase = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), text, 32)
        direct.collect(purchase, wait=30)
        chain.close(decision, purchase.order_id)
        without_the_list(text)
        look(text)
    assert {o["state"] for o in cases[-1]["orders"]["orders"]} == {"Refunded", "Rejected", "Settled"}

    # A chain without a contract for paying by use: nothing was paid that way. And no answer at all to that question.
    last, first = cases[-1], cases[0]
    never = {**last["streams"], "offered": False, "orders": [], "total": 0, "used": None}
    cases += [{**last, "name": "not offered", "streams": never, "says": coins(paid() - by_use)},
              {**last, "name": "no answer", "streams": None, "says": "未知", "hint": NOT_READ},
              {**first, "name": "no answer, no orders", "streams": None, "says": "未知", "hint": NOT_READ},
              {**first, "name": "not offered, no orders", "streams": never}]
    unread = [{**o, "state": "unknown"} for o in last["orders"]["orders"]]
    cases.append({**last, "name": "the chain is silent", "orders": {**last["orders"], "orders": unread}, "says": "未知", "hint": "3 单读不到，不是 0"})
    done = shown(tmp_path, cases)
    assert done.returncode == 0 and int(done.stdout) == len(cases) == 18, done.stderr


@pytest.mark.parametrize("fault,why", [
    (("unread || byUse == null", "unread || byUse == null && gone.length"), "no fixed price, list missing"),
    (("streams && [streams.offered, streams.used]", "streams && streams.used"), "not offered, no orders")])
def test_the_faults_are_noticed(tmp_path, fault, why):
    """The zero of before; and a page that is not drawn anew when only this changed."""
    web = tmp_path / "web"
    shutil.copytree(files("peercompute") / "web", web)
    code = (web / "orders.js").read_text(encoding="utf-8")
    assert code.count(fault[0]) == 1
    (web / "orders.js").write_text(code.replace(*fault).replace("BigInt(byUse)", "BigInt(byUse || 0)"), encoding="utf-8")
    none = {"orders": [], "total": 0, "allowances": []}
    said = {"offered": True, "orders": [], "total": 0, "used": None, "gas": None, "allowances": []}
    cases = [{"name": "no fixed price, list missing", "orders": none, "streams": said, "says": "未知", "hint": NOT_READ},
             {"name": "not offered, no orders", "orders": none, "streams": {**said, "offered": False}, "says": "0", "hint": "已扣除退款"}]
    assert shown(tmp_path, cases).returncode == 0
    done = shown(tmp_path, cases, web)
    assert done.returncode == 1 and why in done.stderr, done.stderr
