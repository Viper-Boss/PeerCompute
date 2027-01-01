"""What the page of the buyer's orders says was paid, when programs ask for a fixed price by `market api`: "已付出" in orders.js.

Such an order is on the list of requests, for the budget, and it has a record like every order with a fixed price. The page added both.
The wallet paid once. So what is shown is compared with the wallet here, after every single step."""

import sqlite3

import httpx
from conftest import PRICE
from metered_world import make_world
from test_api import START, Desk, Page
from test_missing_list_orders import copied, leave
from test_paid_out_ui import LIST, NOT_READ, answers, behind, coins, missing, shown
from test_recovery import staged  # noqa: F401
from test_streaming import until

from peercompute.buyer import BuyerService

FIXED = {"max_tokens": 16, "peercompute": {"billing": "fixed", "max_output_chars": None}}


def test_what_the_wallet_paid(staged, tmp_path, monkeypatch):  # noqa: F811
    w, cases, pages, budget = staged, [], 0, 3_000_000
    desk = Desk(w, budget=budget)
    chain, me, home = desk.chain, desk.chain.account.address, w.tmp / "buyer"

    def paid():
        """By the wallet itself. Each page gave it as much again."""
        return (1 + pages) * START - chain.balance(me)

    def look(name, says=None, hint="已扣除退款", source=w):
        nonlocal pages
        said = answers(source)
        pages += 1
        cases.append({"name": name, "says": says or coins(paid()), "hint": hint, **said})
        return said

    def asked(key):
        response = desk.ask(key, "question " + key, **FIXED)
        assert response.status_code == 200, response.text
        return response.json()["peercompute"]["order"]

    # By programs alone. The list has all of it, and so has the wallet.
    orders = {}
    for decision in ("confirm", "reject"):
        orders[decision] = asked(decision)
        chain.close(decision, orders[decision])
        look(decision)
        used = desk.requests.used()
        assert (used["spent"], used["held"], used["left"]) == (str(paid()), "0", str(budget - paid()))
    assert paid() > 0
    by_programs, count = paid(), desk.funded()
    with monkeypatch.context() as broken:
        broken.setattr(w.backend, "generate", lambda *_, **__: 1 / 0)
        assert desk.ask("refund", "question refund", **FIXED).status_code != 200  # it was paid, nothing came, and the seller gave it back
        until(lambda: desk.funded() == count + 1 and paid() == by_programs)
    look("refund")
    assert {o["state"] for o in cases[-1]["orders"]["orders"]} == {"Settled", "Rejected", "Refunded"}
    assert all(o["counted"] is True for o in cases[-1]["orders"]["orders"])

    # The same requests again: no order more, and nothing more is paid.
    count = desk.funded()
    assert asked("confirm") == orders["confirm"] and desk.funded() == count and paid() == by_programs

    # With an order by use, and with one that was bought directly, of which the list knows nothing.
    order = desk.ask("by use", "question by use").json()["peercompute"]["order"]
    assert desk.http.post(f"/v1/orders/{order}/confirm").json()["state"] == "Settled"
    look("by use, too")
    listed = paid()
    assert listed > by_programs and desk.requests.used()["spent"] == str(listed)
    direct = BuyerService(chain, home, client=httpx.Client(trust_env=False))
    for decision in ("reject", "confirm"):
        purchase = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "directly " + decision, 32)
        direct.collect(purchase, wait=30)
        chain.close(decision, purchase.order_id)
        look("directly, too: " + decision)
    used = desk.requests.used()
    assert paid() > listed and (used["spent"], used["left"]) == (str(listed), str(budget - listed))
    leave(desk)
    last = cases[-1]
    assert sorted(o["counted"] for o in last["orders"]["orders"]) == [False] * 2 + [True] * 3

    # A list that cannot be used says nothing, whatever else is known.
    for spoil in (missing, behind):
        spoiled = copied(w, spoil.__name__)
        spoil(spoiled.tmp / "buyer")
        look(f"list {spoil.__name__}", "未知", NOT_READ, spoiled)

    # Only one of the two knows an order: it is counted all the same.
    older = copied(w, "older")
    with sqlite3.connect(older.tmp / "buyer" / LIST) as db:
        assert db.execute("DELETE FROM requests WHERE order_id=?", (orders["confirm"],)).rowcount == 1
    db.close()
    look("not on the list", source=older)
    lost = copied(w, "lost")
    (lost.tmp / "buyer" / "orders" / f"{orders['confirm']}.json").unlink()
    look("without a record", source=lost)
    assert len(cases[-1]["orders"]["orders"]) == len(last["orders"]["orders"]) - 1

    # No contract for paying by use; more orders than the page is given; and a list that fails just now.
    rows = last["orders"]["orders"]
    cases += [{**last, "name": "not offered", "streams": {**last["streams"], "offered": False, "used": None}, "says": coins(sum(
                  int(o["amount"]) - int(o["outcomes"][way]["back"]) for o in rows for state, way in (("Settled", "confirm"), ("Rejected", "reject"))
                  if o["state"] == state))},
              {**last, "name": "below the limit", "orders": {**last["orders"], "orders": [o for o in rows if o["order"] != orders["confirm"]]},
               "hint": "固定价只计最近 4 单"},
              {**last, "name": "not said", "orders": {**last["orders"], "orders": [{**o, "counted": None} for o in rows]}, "says": "未知", "hint": NOT_READ}]
    done = shown(tmp_path, cases)
    assert done.returncode == 0 and int(done.stdout) == len(cases) == 13, done.stderr


def test_equal_prices_on_the_market_and_a_free_direct_route(staged, tmp_path):  # noqa: F811
    """Only one of two equal payments has a row in requests. Neither its price nor its fee identifies it."""
    w, cases = staged, []
    other = make_world(w.rpc, tmp_path / "direct", w.deployment, market=False)
    page = Page(w)  # fund one wallet once, then reuse it for both routes
    desk = Desk(w)
    direct, home = desk.chain.direct(), tmp_path / "buyer"

    def look(name, spent, *, damaged=False):
        orders, streams = page.said("GET", "orders"), page.said("GET", "streams")
        assert desk.spent() == spent
        cases.append({"name": name, "says": "未知" if damaged else coins(spent), "hint": "1 单读不到，不是 0" if damaged else "已扣除退款",
                      "orders": orders, "streams": streams})
        return {o["order"]: o for o in orders["orders"]}

    try:
        market = desk.ask("fixed", "on the market", **FIXED).json()["peercompute"]["order"]
        desk.chain.close("confirm", market)
        assert w.fees() == PRICE // 100
        with httpx.Client(trust_env=False) as client:
            buyer = BuyerService(direct, home, client=client)

            def buy(decision):
                purchase = buyer.fund(other.url, buyer.request_offer(other.url, PRICE), decision, 32)
                if decision == "refund":
                    w.advance(300)
                else:
                    buyer.collect(purchase, wait=30)
                direct.close(decision, purchase.order_id)
                return purchase.order_id

            local = buy("confirm")
            rows = look("same price, different orders", 2 * PRICE)
            assert {i: (o["way"], o["amount"], o["counted"]) for i, o in rows.items()} == {
                market: ("market", str(PRICE), True), local: ("direct", str(PRICE), False)}
            assert desk.requests.counted() == {market} and w.fees() == PRICE // 100

            stream = desk.ask("by use", "metered").json()["peercompute"]["order"]
            assert desk.http.post(f"/v1/orders/{stream}/confirm").json()["state"] == "Settled"
            metered, fees = desk.spent() - 2 * PRICE, w.fees()
            assert metered > 0
            look("including the stream", 2 * PRICE + metered)
            used = cases[-1]["streams"]["used"]
            assert (used["spent"], used["by_use"]["spent"]) == (str(PRICE + metered), str(metered))

            total = 2 * PRICE + metered + PRICE // 2
            for decision in ("reject", "refund"):
                buy(decision)
                look(decision, total)
                assert w.fees() == fees and direct.balance(other.seller) == PRICE + PRICE // 2

        # A damaged record is still on the chain. It must not silently disappear from the sum.
        path = home / "orders" / f"{local}.json"
        saved = path.read_bytes()
        path.write_text("{", encoding="utf-8")
        damaged = look("damaged direct order", total, damaged=True)[local]
        assert damaged["state"] == "unusable" and damaged["payment"]["charged"] == str(PRICE)
        cases[-1]["metered"] = coins(metered) + " 模拟 USDC"
        path.write_bytes(saved)
        look("restored", total)
    finally:
        leave(desk)
        page.hall.close()
        page.hall.streams._db.close()
        other.close()
    done = shown(tmp_path, cases)
    assert done.returncode == 0 and int(done.stdout) == len(cases), done.stderr


def test_a_list_that_fails_does_not_hide_the_orders(staged, monkeypatch):  # noqa: F811
    w = staged
    desk = Desk(w)
    try:
        order = desk.ask("k1", "hello", **FIXED).json()["peercompute"]["order"]
    finally:
        leave(desk)
    page = Page(w)
    try:
        [row] = page.said("GET", "orders")["orders"]
        assert (row["order"], row["state"], row["counted"]) == (order, "Delivered", True)

        def fails(*_):
            raise sqlite3.OperationalError("made up")

        monkeypatch.setattr(page.hall.streams, "_sql", fails)
        [again] = page.said("GET", "orders")["orders"]
        assert again["counted"] is None and (again["order"], again["actions"]) == (order, row["actions"])
    finally:
        page.hall.close()
        page.hall.streams._db.close()
