"""The hall without the test chain: it starts and shows the last bill, has no way to sign or to pay, and opens only after a full check."""

import json
import secrets
import threading
import time

import pytest
from chain_line import ChainLine
from demo import free_port
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from test_history import CAP, SECRET, Past

from peercompute import devchain, offline, webui
from peercompute.chain import Chain, ChainError, Deployment, NotSigned
from peercompute.hall import Hall, hall_app
from peercompute.local import load_or_create_key
from peercompute.offline import Door, Held

KEY = "k"
AMOUNTS = ("locked", "back", "kept", "cost", "seller_net", "fee")


class House:
    """A folder with orders, a line to the chain that can be cut, and a hall behind a door that can be started again."""

    def __init__(self, rpc, tmp_path):
        self.deployer = "0x" + secrets.token_hex(20)  # makes the same addresses on every chain
        self.past = Past(rpc, tmp_path, devchain.deploy(rpc, deployer=self.deployer))
        self.home, self.line, self.door, self.made = self.past.home, ChainLine(rpc), None, 0

    def make(self, allowed):
        self.made += 1
        chain = self.chain_of(Held(load_or_create_key(self.home), allowed))
        return Hall(chain, self.home)

    def chain_of(self, account, deployment=None):
        return Chain(self.line.url, deployment or self.past.deployment, account).market()

    def start(self, home=None, deployment=None, make=None):
        self.stop()
        self.door = Door(home or self.home, self.line.url, deployment or self.past.deployment, make or self.make)
        self.door.start()
        self.http = TestClient(webui.protect(self.door, 8811, KEY)[0], base_url="http://127.0.0.1:8811", headers={webui.KEY_HEADER: KEY},
                               raise_server_exceptions=False)
        return self.door.view()

    def stop(self):
        if self.door:
            self.door.close()
            self.door = None

    def get(self, path, code=200, **wanted):
        said = self.http.get("/api/" + path, params=wanted)
        assert said.status_code == code, said.text
        return said.json()

    def post(self, path, code=200, body=None):
        said = self.http.post("/api/" + path, json=body or {})
        assert said.status_code == code, said.text
        return said.json()

    def check(self):
        return self.post("link/check")

    def sent(self):
        return self.past.chain.w3.eth.get_transaction_count(self.past.address, "pending")

    def kept(self):
        [path] = (self.home / "offline").glob("*.json")
        return path


@pytest.fixture
def house(rpc, tmp_path):
    one = House(rpc, tmp_path)
    yield one
    one.stop()
    one.line.close()


def writes():
    """Every address of the hall that is not only looking, with something in place of the names in it."""
    app = hall_app(type("Nobody", (), {})())
    found = [(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"GET", "HEAD"}]
    assert len(found) > 20
    order = "0x" + "ab" * 32
    return [(m, p.replace("{order}", order).replace("{draft}", "d").replace("{what}", "decide").replace("{action}", "confirm")) for m, p in found]


def test_it_starts_without_the_chain_and_shows_the_last_bill(house):
    past = house.past
    over, open_ = past.order(amount=1001), past.order("staged_market", "")
    house.start()
    assert house.get("link")["state"] == "online"
    online = house.get("bill")
    house.stop()
    house.line.cut()
    said = house.start()
    assert (said["state"], said["why"]["code"], house.door.hall, house.made) == ("offline", "unreachable", None, 1), "no hall, no key, no wallet"
    bill, link = house.get("bill"), house.get("link")
    assert bill["orders"] == online["orders"] and bill["sums"] == online["sums"] and bill["block"] >= online["block"]
    assert {r["order"] for r in bill["orders"]} == {over, open_} and bill["sums"]["all"]["settled"]["fee"] == "10"
    assert link["cache"]["old"] == "fresh" and link["cache"]["as_of"] == bill["as_of"] and link["cache"]["chain"] == house.door.genesis
    # Whatever is not here is named as not here, not as nothing.
    for path in ("state", "orders", "streams", "fees", "market", "owed"):
        assert house.get(path, 503)["error"] == "read_only"


def test_nothing_that_was_not_seen_is_a_zero_or_paid(house):
    past = house.past
    unpaid = past.offered(expiresAt=past.chain.block_time() + 500)
    past.write("market", unpaid, sent=False)
    over = past.offered(expiresAt=past.chain.block_time() + 1)
    past.write("market", over, sent=False)
    past.later(5)
    paid = past.order(amount=5000)
    house.start()
    states = {r["order"]: r["state"] for r in house.get("bill")["orders"]}
    assert states == {unpaid.id: "unpaid", over.id: "unpaid", paid: "settled"}
    house.stop()
    # After that: another order was paid, and the answer never came. And a file was damaged.
    lost = past.offered("staged_market")
    past.write("staged_market", lost)
    past.fund("staged_market", lost)
    (house.home / "orders" / f"0x{'cd' * 32}.json").write_text("{", encoding="utf-8")
    house.line.cut()
    house.start()
    bill = house.get("bill")
    rows = {r["order"]: r for r in bill["orders"]}
    assert {i: r["state"] for i, r in rows.items()} == {
        unpaid.id: "unknown", over.id: "unpaid", paid: "settled", lost.id: "unknown", f"0x{'cd' * 32}": "unknown"}
    for row in rows.values():
        if row["state"] == "unknown":
            assert row["why"] == "unreachable" and all(row[name] is None for name in AMOUNTS)
    assert rows[lost.id]["at_most"] == str(CAP)
    assert rows[f"0x{'cd' * 32}"]["at_most"] is None and rows[f"0x{'cd' * 32}"]["record"] == "unreadable"
    assert bill["sums"]["all"]["unknown"]["orders"] == 3 and bill["sums"]["all"]["settled"]["orders"] == 1
    # Back again: the one whose answer was lost is there once, and nothing was sent for it.
    before = house.sent()
    house.line.mend()
    said = house.check()
    assert (said["state"], said["checked"]["passed"], said["checked"]["orders"]["new"]) == ("online", True, 2), "the damaged one, too"
    assert {r["order"]: r["state"] for r in house.get("bill")["orders"]}[lost.id] == "open" and house.sent() == before


def test_without_a_kept_bill_it_says_so(house, monkeypatch):
    house.past.order()
    house.line.cut()
    said = house.start()
    assert said["cache"] is None and said["state"] == "offline"
    trouble = house.get("bill", 503)
    assert trouble["error"] == "no_cache" and "不表示没有订单" in trouble["message"] and "1 单" in trouble["message"] and said["records"] == 1
    with monkeypatch.context() as change:
        change.setattr(offline, "on_record", lambda home: (_ for _ in ()).throw(PermissionError()))
        assert house.get("link")["records"] is None and "读不了" in house.get("bill", 503)["message"], "not none, but unknown"
    house.line.mend()
    assert house.check()["state"] == "online" and house.get("bill")["sums"]["all"]["orders"] == 1


def test_without_a_wallet_there_is_nothing_to_show_and_nothing_is_made(house, tmp_path):
    house.line.cut()
    with pytest.raises(ChainError, match="no wallet yet"):
        house.start(home=tmp_path / "new")
    house.door = None
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("running", [False, True], ids=["started without", "lost while running"])
def test_whatever_has_an_effect_is_refused(house, running, monkeypatch):
    house.past.order(end="deliver")
    house.start()
    if not running:
        house.stop()
    house.line.cut()
    if not running:
        house.start()
    called = []
    if running:  # behind the door nothing is even asked
        real = house.door._behind

        async def behind(scope, receive, send):
            called.append((scope["method"], scope["path"]))
            await real(scope, receive, send)
        monkeypatch.setattr(house.door, "_behind", behind)
    for method, path in writes():
        said = house.http.request(method, path, json={})
        assert (said.status_code, said.json()["error"], said.headers[offline.LINK]) == (503, "read_only", "lost" if running else "offline"), path
        assert "不会自动重试" in said.json()["message"]
    # The chain is there again, but nobody has looked: still closed, for the pages as for the signature.
    house.line.mend()
    before = house.sent()
    for method, path in writes():
        assert house.http.request(method, path, json={}).json()["error"] == "read_only", path
    assert not [c for c in called if c[0] != "GET"] and house.get("link")["state"] == ("lost" if running else "offline")
    if running:
        with pytest.raises(NotSigned, match="not connected and checked"):
            house.door.hall.chain.approve(1)
        with pytest.raises(NotSigned):
            house.door.hall.chain.account.sign_message(None)
        assert webui.explain(NotSigned(offline.CLOSED)).code == "read_only"
    assert house.sent() == before
    assert house.check()["state"] == "online"
    with pytest.raises(NotSigned, match="begun before"):
        house.door.hall.chain.approve(1)
    begun = offline.BEGUN.set(house.door._opening)
    house.door.hall.chain.approve(1)
    offline.BEGUN.reset(begun)
    assert house.sent() == before + 1


@pytest.mark.parametrize("broken", [False, True])
def test_what_was_pressed_before_the_break_does_not_go_on_after_the_check(house, broken, monkeypatch):
    past = house.past
    ordered, other = past.order(end="deliver", amount=1000), past.order(end="deliver")
    house.start()
    hall, here, go, said = house.door.hall, threading.Barrier(3), threading.Event(), {}
    record, before = hall._record, house.sent()

    def slow(order_id):  # in the thread of the request
        found = record(order_id)
        if order_id == ordered and not go.is_set():
            here.wait(20)
            assert go.wait(20)
        return found

    def collect(service, purchase):  # in a thread of the hall
        here.wait(20)
        assert go.wait(20)
        try:
            service.chain.account.allowed()
            said["hall"] = "may"
        except NotSigned as error:
            said["hall"] = webui.explain(error).code

    monkeypatch.setattr(hall, "_record", slow)
    monkeypatch.setattr(hall, "_collect", collect)
    house.post(f"orders/{other}/fetch")
    pressed = threading.Thread(target=lambda: said.update(page=house.http.post(
        f"/api/orders/{ordered}/confirm", json={"amount": "1000", "agreed": True, "without_answer": True})))
    pressed.start()
    here.wait(20)
    if broken:
        house.line.cut()
        assert house.get("link")["state"] == "lost"
        house.line.mend()
        assert house.check()["state"] == "online"
    go.set()
    pressed.join(20)
    hall._pool.shutdown()
    if broken:
        assert said["page"].json()["error"] == said["hall"] == "interrupted" and house.sent() == before
        assert hall.chain.order(ordered).state == "Delivered"
        monkeypatch.setattr(hall, "_record", record)
        house.post(f"orders/{ordered}/confirm", body={"amount": "1000", "agreed": True, "without_answer": True})
    else:
        assert said["page"].status_code == 200 and said["hall"] == "may"
    assert hall.chain.order(ordered).state != "Delivered" and house.sent() == before + 1


def test_a_loss_is_noticed_by_looking_too_and_lasts_until_the_check(house):
    house.past.order()
    house.start()
    house.line.cut()
    said = house.http.get("/api/state")
    assert said.status_code == 503 and said.headers[offline.LINK] == "lost"
    house.line.mend()
    assert house.http.get("/api/state").headers[offline.LINK] == "lost", "looking works, the door stays closed"
    assert house.http.get("/api/state").status_code == 200
    hall = house.door.hall
    for _ in range(4):  # again and again: the same hall, and nothing is sent by it
        before = house.sent()
        house.line.cut()
        assert house.check()["why"]["code"] == "unreachable"
        assert [s["ok"] for s in house.door.checked["steps"]] == [False, None, None, None]
        house.line.mend()
        assert house.check()["state"] == "online" and house.door.hall is hall and house.sent() == before
        house.line.cut()
        assert house.get("link")["state"] == "lost"
    house.line.mend()
    assert house.check()["checked"]["orders"] == {"all": 1, "open": 0, "unknown": 0, "new": 0} and house.made == 1


def test_another_chain_is_not_opened(house, tmp_path):
    past = house.past
    past.order()
    house.start()
    house.stop()
    house.line.cut()
    house.start()
    port = free_port()
    while time.time() < past.chain.w3.eth.get_block(0)["timestamp"] + 2:  # the first block is as old as the chain, in seconds
        time.sleep(0.1)
    other = devchain.start_anvil(port)
    try:
        url = f"http://127.0.0.1:{port}"
        assert devchain.deploy(url, deployer=house.deployer) == past.deployment, "the same number, the same addresses, the same contracts"
        real, house.line.target = house.line.target, f"127.0.0.1:{port}"
        house.line.mend()
        said = house.check()
        assert (said["state"], said["why"]["code"], said["checked"]["passed"]) == ("offline", "other_chain", False) and house.door.hall is None
        assert house.get("bill")["orders"], "the kept bill stays in sight"
        # While running it is noticed before anything is sent.
        house.line.target = real
        assert house.check()["state"] == "online"
        house.line.target = f"127.0.0.1:{port}"
        assert house.post("pick", 503)["error"] == "read_only" and house.door.view()["why"]["code"] == "other_chain"
        assert house.check()["why"]["code"] == "other_chain"
        house.line.target = real
        assert house.check()["state"] == "online"
    finally:
        devchain.stop_anvil(other)


def test_the_bill_of_another_wallet_chain_or_contract_is_never_shown(house, rpc, tmp_path):
    past = house.past
    past.order()
    house.start()
    house.stop()
    house.line.cut()
    stranger = tmp_path / "stranger"
    load_or_create_key(stranger)
    (stranger / "offline").mkdir()
    (stranger / "offline" / house.kept().name).write_bytes(house.kept().read_bytes())
    said = house.start(home=stranger)
    assert said["cache"] is None and said["other_caches"] == 1 and house.get("bill", 503)["error"] == "no_cache"
    changed = Deployment(**vars(past.deployment) | {"market": past.deployment.escrow})
    said = house.start(deployment=changed)
    assert said["cache"] is None and said["other_caches"] == 1
    # Two chains with the same contracts: each has its own, and the newest one is shown and named.
    first, found = json.loads(house.kept().read_text(encoding="utf-8")), offline.Kept(house.home, past.address, past.deployment)
    found.save(offline.Bill([], 1, 1, 0, {}), "0x" + "77" * 32)
    said = house.start()
    assert said["cache"]["chain"] in ("0x" + "77" * 32, first["genesis"]) and said["other_caches"] == 1
    assert len(list((house.home / "offline").iterdir())) == 2


def test_a_damaged_file_is_not_shown(house):
    house.past.order(amount=1000)
    house.start()
    house.stop()
    house.line.cut()
    path = house.kept()
    whole = path.read_text(encoding="utf-8")
    good = json.loads(whole)

    def marked(**changes):
        said = {k: v for k, v in (good | changes).items() if k != "mark"}
        return json.dumps(said | {"mark": offline._mark(said)})

    row = good["rows"][0]
    bad = [whole[:-20], whole.replace('"model": "tiny"', '"model": "other"'), "[]", "{}", "", "[" * 500, marked(version=2), marked(block="1"), marked(more=1),
           marked(rows=[row, row]), marked(rows=[row | {"cost": "0"}]), marked(rows=[row | {"cost": None}]), marked(rows=[row | {"state": "fine"}]),
           marked(rows=[row | {"locked": 1000}]), marked(rows=[row | {"at": float("nan")}]), marked(rows=[{}]), marked(rows=[7])]
    assert whole != bad[1]
    for text in bad:
        path.write_text(text, encoding="utf-8")
        said = house.start()
        assert said["cache"] is None and said["damaged_caches"] == 1, text[:80]
        assert house.get("bill", 503)["error"] == "no_cache"
    path.write_text(marked(), encoding="utf-8")
    assert house.start()["cache"]
    house.line.mend()
    assert house.check()["state"] == "online"


def test_how_old_it_is(house, monkeypatch):
    house.past.order()
    house.start()
    house.stop()
    house.line.cut()
    now = json.loads(house.kept().read_text(encoding="utf-8"))["saved_at"]
    for later, old in ((0, "fresh"), (offline.FRESH, "fresh"), (offline.FRESH + 1, "stale"), (-100, "unclear")):
        monkeypatch.setattr(offline.time, "time", lambda later=later: now + later)
        assert house.start()["cache"]["old"] == old


def test_nothing_private_is_kept(house):
    past = house.past
    past.order()
    past.order("staged_market")
    house.start()
    house.get("bill")
    text = house.kept().read_text(encoding="utf-8")
    key = (house.home / "test-key").read_text(encoding="utf-8").strip().removeprefix("0x")
    assert not any(secret in text for secret in (SECRET, key, "127.0.0.1", "signature", "prompt"))
    assert set(json.loads(text)["rows"][0]) == set(offline.ROW)


def test_with_nothing_to_compare_it_opens_like_a_first_start(house):
    """An order that was paid by its record and that this chain does not know: said, as at any start, and compared from then on."""
    past = house.past
    past.order(amount=700)
    past.write("market", past.offered(), seen="0x" + "ab" * 32)
    house.line.cut()
    assert house.start()["cache"] is None
    house.line.mend()
    said = house.check()
    assert said["state"] == "online" and said["checked"]["orders"] == {"all": 2, "open": 0, "unknown": 1, "new": None}
    assert sorted(str(r["why"]) for r in house.get("bill")["orders"]) == ["None", "not_on_the_chain"]
    house.line.cut()
    assert house.get("link")["state"] == "lost"
    house.line.mend()
    assert house.check()["checked"]["orders"]["new"] == 0


def test_orders_that_contradict_the_kept_bill_keep_it_closed(house):
    past = house.past
    past.order(amount=700)
    mark = past.ask("evm_snapshot")
    past.order(amount=5000)
    house.start()
    house.get("bill")
    house.line.cut()
    assert house.get("link")["state"] == "lost"
    past.ask("evm_revert", mark)  # the same chain, but it went back behind the last order
    house.line.mend()
    said = house.check()
    assert (said["state"], said["why"]["code"]) == ("lost", "orders_differ")
    assert [s["ok"] for s in said["checked"]["steps"]] == [True, True, True, False]
    house.get("bill")  # looked at, but not kept in place of what was checked
    assert house.check()["why"]["code"] == "orders_differ"
    house.stop()
    house.line.cut()
    house.start()
    assert house.get("bill")["sums"]["all"]["orders"] == 2
    house.line.mend()
    assert house.check()["why"]["code"] == "orders_differ" and house.door.hall is None


def test_differences():
    row = {"order": "a", "contract": "c", "seller": "s", "at_is": "paid", "state": "settled", "chain": "Settled", "locked": "9", "cost": "9", "seller_net": "9",
           "fee": "0", "why": None, "back": "0", "kept": "0"}
    differ = offline.differences
    assert not differ([], []) and not differ([row], [row]) and not differ([], [row])
    assert not differ([row | {"kept": "2"}], [row | {"back": "2"}]), "collected meanwhile"
    for change in ({"cost": "8"}, {"chain": "Rejected"}, {"state": "open"}, {"contract": "d"}, {"seller": "t"}, {"at_is": "quote_until"}, {"state": "unknown"}):
        assert differ([row], [row | change]) == ["a"], change
    assert differ([row], []) == ["a"]
    funded = row | {"state": "open", "chain": "Funded", "cost": None}
    delivered = funded | {"chain": "Delivered"}
    assert not differ([funded], [row]) and not differ([funded], [delivered]) and not differ([delivered], [row])
    assert differ([delivered], [funded]) == ["a"] and differ([funded], [funded | {"locked": "8"}]) == ["a"]
    maybe = row | {"at_is": "quote_until", "state": "unknown", "why": "maybe_paid"}
    gone = maybe | {"why": "not_on_the_chain"}
    assert not differ([maybe], []) and not differ([maybe], [row]) and not differ([gone], [gone])
    assert differ([], [gone]) == differ([maybe], [gone]) == ["a"]


def test_other_contracts_and_another_wallet(house, tmp_path):
    past = house.past
    past.order()
    house.start()
    house.stop()
    house.line.cut()
    house.start()
    house.line.mend()
    code = past.ask("eth_getCode", past.deployment.market, "latest")
    past.ask("anvil_setCode", past.deployment.market, "0x6001")
    said = house.check()
    assert (said["why"]["code"], [s["ok"] for s in said["checked"]["steps"]]) == ("other_contracts", [True, False, None, None])
    past.ask("anvil_setCode", past.deployment.market, code)
    key = house.home / "test-key"
    own = key.read_text(encoding="utf-8")
    load_or_create_key(tmp_path / "another")
    key.write_text((tmp_path / "another" / "test-key").read_text(encoding="utf-8"), encoding="utf-8")
    assert house.check()["why"]["code"] == "other_wallet" and house.door.hall is None
    key.write_text(own, encoding="utf-8")
    assert house.check()["state"] == "online"
    # The same while the hall runs on: it still has the old key, but whoever opens this folder now is somebody else.
    house.line.cut()
    assert house.get("link")["state"] == "lost"
    house.line.mend()
    key.write_text("damaged", encoding="utf-8")
    assert house.check()["why"]["code"] == "other_wallet"
    key.write_text((tmp_path / "another" / "test-key").read_text(encoding="utf-8"), encoding="utf-8")
    assert house.check()["why"]["code"] == "other_wallet" and house.door.state == "lost"
    key.write_text(own, encoding="utf-8")
    assert house.check()["state"] == "online"


def test_a_hall_that_is_not_opened_is_ended(house):
    past = house.past
    past.order()
    house.start()
    house.stop()
    house.line.cut()
    made = []

    class Closed(Hall):
        def close(self):
            made.append("closed")
            super().close()

    def make(allowed):
        hall = Closed(house.chain_of(Held(load_or_create_key(house.home), allowed)), house.home)
        hall.address = "0x" + "11" * 20
        return hall

    house.start(make=make)
    house.line.mend()
    assert house.check()["why"]["code"] == "other_wallet" and made == ["closed"] and house.door.hall is None


def test_the_kept_bill_follows_what_is_done(house):
    past = house.past
    order = past.order(end="deliver", amount=1000)
    house.start()

    def state():
        return {r["order"]: r["state"] for r in json.loads(house.kept().read_text(encoding="utf-8"))["rows"]}.get(order)

    stop = time.monotonic() + 15
    while not list((house.home / "offline").glob("*.json")) or state() != "open":
        assert time.monotonic() < stop
        time.sleep(0.05)
    house.post(f"orders/{order}/confirm", body={"amount": "1000", "agreed": True, "without_answer": True})
    while state() != "settled":
        assert time.monotonic() < stop + 15
        time.sleep(0.05)


def test_an_order_of_an_earlier_version(house):
    def old(fields):
        return {k: v for k, v in fields.items() if k not in ("payment_sent", "delivery_ok")}

    past = house.past
    offer = past.offered(amount=3000)
    past.write("market", offer, change=old)
    house.line.cut()
    house.start()
    assert "1 单" in house.get("bill", 503)["message"]
    house.line.mend()
    past.fund("market", offer)
    past.end("market", offer, "deliver confirm")
    assert house.check()["state"] == "online"
    house.stop()
    house.line.cut()
    house.start()
    [row] = house.get("bill")["orders"]
    assert (row["cost"], row["seller_net"], row["fee"], row["record"]) == ("3000", "2970", "30", "kept")
