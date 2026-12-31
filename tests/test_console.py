"""The seller's console: what the owner changes takes effect, survives a restart, and never surprises a buyer."""

import json
import re
import shutil
import tomllib
from pathlib import Path

import pytest
from conftest import PRICE
from fastapi.testclient import TestClient
from test_market import ALICE, fair  # noqa: F401

from peercompute import idle, webui
from peercompute import market as trading
from peercompute.config import ProviderConfig
from peercompute.console import Console, console_app
from peercompute.local import load_or_create_token
from peercompute.negotiation import request_priced
from peercompute.owner import Owner, edit
from peercompute.pricing import PriceRule
from peercompute.provider import ProviderService, admin_app
from peercompute.store import Store
from peercompute.tape import Tape

PORT, KEY = 8812, "key"
CONFIGS = Path(__file__).parents[1] / "config"
IDLE = {"enabled": True, "min_idle_seconds": 0, "min_vram_gb": 8, "max_power_w": 200, "max_temperature_c": 70,
        "settle_seconds": 0, "hours": []}
CALM = {"owner_active": False, "idle_seconds": 9, "other_jobs": 0, "vram_available_gb": 24, "power_w": 50, "temperature_c": 40}


class Desk:
    """A seller who runs from a file, and the page in front of it."""

    def __init__(self, fair, name="provider.toml", change=lambda text: text):
        self.fair, self.home, self.path = fair, fair.alice.home, fair.tmp / "provider.toml"
        text = (CONFIGS / name).read_text(encoding="utf-8")
        text = change(text).replace('"idle-signals.json"', json.dumps((fair.tmp / "signals").as_posix()))
        assert "[server]" not in text
        self.path.write_text(re.sub(r"(?m)^\[offer\]", f"[server]\npublic_port = {ALICE}\n[offer]", text), encoding="utf-8")
        fair.alice.service.store.close()
        self.start()

    def start(self):
        from conftest import CountingBackend

        from peercompute.provider import public_app

        config = ProviderConfig.load(self.path)
        self.service = ProviderService(config, self.fair.alice.chain, CountingBackend(), Store(self.home / f"orders-{ALICE}.sqlite"))
        if config.idle and config.idle.enabled:
            idle.IdleGuard(self.service, config, self.home)
        self.fair.router.apps[ALICE] = TestClient(public_app(self.service), base_url="http://127.0.0.1")
        self.admin = TestClient(admin_app(self.service, load_or_create_token(self.home), Owner(self.service, self.path, self.home)),
                                base_url="http://127.0.0.1:8701")
        self.console = Console(self.home, 8701, client=self.admin)
        self.http = TestClient(webui.protect(console_app(self.console), PORT, KEY)[0], base_url=f"http://127.0.0.1:{PORT}",
                               headers={webui.KEY_HEADER: KEY})

    def restart(self):
        self.service.store.close()
        self.start()

    def state(self):
        response = self.http.get("/api/state")
        assert response.status_code == 200, response.text
        return response.json()

    def post(self, path, body=None, status=200):
        response = self.http.post("/api/" + path, json=body or {})
        assert response.status_code == status, response.text
        return response.json()

    def price(self, price, status=200):
        return self.post("price", {"version": self.state()["owner"]["version"], "price": str(price)}, status)

    def rules(self, status=200, **changes):
        return self.post("idle", {**IDLE, "version": self.state()["owner"]["version"], **changes}, status)

    def entry(self):
        return trading.find(trading.read_board(self.fair.chain)[0], f"{self.fair.alice.address}/chat")


@pytest.fixture
def desk(fair):
    return Desk(fair, "provider.simulated.toml")


# -- the file ---------------------------------------------------------------------------------------
def test_edit_changes_only_the_values():
    text = '# top\n[offer]\nprice = 5   # mine\nname="a#b" # c\n[idle] # x\nhours = ["22:00-08:00"] # night\nenabled = false\n'
    assert edit(text, "offer", {"price": 7}) == text.replace("price = 5 ", "price = 7 ")
    assert edit(text, "offer", {"name": "z"}) == text.replace('"a#b"', '"z"')
    done = edit(text, "idle", {"hours": ["01:00-02:00", "03:00-04:00"], "enabled": True, "extra": 1.5})
    assert tomllib.loads(done)["idle"] == {"hours": ["01:00-02:00", "03:00-04:00"], "enabled": True, "extra": 1.5}
    assert "# night" in done and "# top" in done
    assert "price" not in edit(text, "offer", {"price": None})
    windows = text.replace("\n", "\r\n")
    assert edit(windows, "offer", {"price": 7, "new": 1}).count("\n") == edit(windows, "offer", {"price": 7, "new": 1}).count("\r\n")


@pytest.mark.parametrize("text", [
    "[offer]\nprice = [\n1,\n2]\n", "offer = {price = 1}\n", "[offer]\n\"price\" = 1\n", "[other]\nprice = 1\n",
    '[offer]\nnote = """\nprice = 3\n"""\nprice = 1\n'])
def test_edit_refuses_what_it_cannot_do_safely(text):
    with pytest.raises(ValueError):
        edit(text, "offer", {"price": 9})


@pytest.mark.parametrize("name", [p.name for p in CONFIGS.glob("provider*.toml")])
def test_every_example_can_be_edited(name):
    text = (CONFIGS / name).read_text(encoding="utf-8")
    said = tomllib.loads(text)
    section, changes = ("pricing", {"floor": 12345}) if "pricing" in said else ("offer", {"price": 12345})
    assert len(edit(text, section, changes).splitlines()) == len(text.splitlines())


# -- price ------------------------------------------------------------------------------------------
def test_new_price_for_new_quotes_and_the_listing_only(desk, fair):
    desk.post("publish", {"name": "chat"})
    old_price = desk.service.config.offer.price
    before, expires = desk.entry(), desk.entry().expires_at
    old = fair.buyer.request_offer(before.listing.url, old_price, fair.alice.address)
    assert desk.price(old_price + 5)["listings"] == [{"name": "chat", "updated": True}]
    now = desk.entry()
    assert (now.listing.price, now.revision) == (old_price + 5, before.revision + 1) and abs(now.expires_at - expires) <= 5
    assert fair.buyer.request_offer(now.listing.url, old_price + 5, fair.alice.address).quote.amount == old_price + 5
    purchase = fair.buyer.fund(now.listing.url, old, "hello", 32)  # signed before
    assert fair.buyer.collect(purchase, wait=20).ok
    desk.restart()
    assert desk.service.config.offer.price == old_price + 5 and desk.state()["owner"]["listings"][0]["up_to_date"]


@pytest.mark.parametrize("price", ["0", "-1", "1.5", "", "x", "1" * 40])
def test_bad_prices_change_nothing(desk, price):
    before = desk.path.read_bytes()
    assert desk.price(price, 422)["error"] == "bad_settings"
    assert desk.price(10**30, 409)["error"] == "bad_settings"
    assert desk.path.read_bytes() == before and desk.fair.alice.chain.height() >= 0


def test_settings_changed_elsewhere_are_not_overwritten(desk):
    version = desk.state()["owner"]["version"]
    desk.price(7)
    assert desk.post("price", {"version": version, "price": "8"}, 409)["error"] == "settings_changed"
    desk.path.write_text(desk.path.read_text(encoding="utf-8").replace("price = 7", "price = 9"), encoding="utf-8")
    assert desk.price(8, 409)["error"] == "restart_needed"
    assert "price = 9" in desk.path.read_text(encoding="utf-8") and desk.service.config.offer.price == 7


def test_listing_that_could_not_be_changed_is_reported(desk, fair, monkeypatch):
    from peercompute.chain import ChainError

    desk.post("publish", {"name": "chat"})
    old = desk.service.config.offer.price
    monkeypatch.setattr(trading, "publish", lambda *_: (_ for _ in ()).throw(ChainError("down")))
    assert desk.price(old + 1)["listings"] == [{"name": "chat", "updated": False}]
    assert desk.state()["owner"]["listings"][0]["up_to_date"] is False
    assert trading.availability(fair.buyer, desk.entry()) == "differs from listing", "buyers are safe meanwhile"
    monkeypatch.undo()
    desk.post("publish", {"name": "chat"})
    assert desk.state()["owner"]["listings"][0]["up_to_date"] is True


def test_moving_price(fair):
    desk = Desk(fair, "provider.pricing.toml")
    said = desk.state()["owner"]["pricing"]
    wanted = {**said, "mode": "anchor", "anchor": "200000", "floor": "100000", "cap": "300000", "up_bps": 0, "down_bps": 0, "negotiate_bps": 100}
    version = desk.state()["owner"]["version"]
    assert desk.post("price", {"version": version, "price": "5"}, 409)["error"] == "other_mode"
    assert desk.post("price", {"version": version, "pricing": {**wanted, "floor": "250000"}}, 409)["error"] == "bad_settings"
    desk.post("publish", {"name": "chat"})
    desk.post("price", {"version": version, "pricing": wanted})
    assert desk.service.rule == PriceRule(mode="anchor", anchor=200000, floor=100000, cap=300000, negotiable=True)
    entry = desk.entry()
    entry = trading.at_revision(fair.chain, entry.ref, entry.revision)
    assert request_priced(fair.buyer, entry, 300000, Tape(fair.buyer.chain)).tag.amount == 200000
    desk.restart()
    assert desk.state()["status"]["price"]["price"] == "200000"
    desk.post("price", {"version": desk.state()["owner"]["version"], "pricing": {**wanted, "mode": "market", "anchor": None}})
    assert ProviderConfig.load(desk.path).pricing.anchor is None
    follow = {**wanted, "mode": "market", "anchor": None}
    desk.post("price", {"version": desk.state()["owner"]["version"], "pricing": {**follow, "guarded": True, "fallback": "150000"}})
    kept = {k: v for k, v in follow.items() if k not in ("guarded", "fallback")}  # as a page that knows neither says it
    desk.post("price", {"version": desk.state()["owner"]["version"], "pricing": {**kept, "floor": "120000"}})
    assert desk.service.rule.model_dump()["fallback"] == 150000 and desk.entry().listing.pricing.floor == 120000
    assert desk.state()["status"]["price"]["source"] == "fallback"
    desk.post("price", {"version": desk.state()["owner"]["version"], "pricing": {**follow, "guarded": False, "fallback": None}})
    assert desk.service.rule.rule == 1 and desk.service.preview()["price"] is None


# -- idle -------------------------------------------------------------------------------------------
def test_idle_rules_need_a_new_yes_after_every_change(fair):
    desk, now = Desk(fair, "provider.idle.toml"), __import__("time").time
    signals = fair.tmp / "signals"
    assert desk.state()["owner"]["idle"]["enabled"] is False and desk.state()["status"]["quotes"]["open"]
    desk.rules()
    assert desk.service.guard and desk.service.paused, "closed until allowed"

    def tick():
        idle.write_signals(signals, at=now(), **CALM)
        desk.service.guard.tick()
        return desk.service.open_by_guard

    assert not tick()
    version = desk.state()["owner"]["version"]
    assert desk.post("idle-allow", {"version": "old", "agreed": True}, 409)["error"] == "settings_changed"
    desk.post("idle-allow", {"version": version, "agreed": False}, 422)
    desk.post("idle-allow", {"version": version, "agreed": 1}, 422)
    assert not tick()
    desk.post("idle-allow", {"version": version, "agreed": True})
    assert tick()
    desk.rules(max_power_w=150)
    assert not tick() and desk.state()["owner"]["idle"]["allowed"] is False
    desk.rules()  # back to what had been allowed once
    assert not tick(), "the old yes does not come back"
    desk.post("idle-allow", {"version": desk.state()["owner"]["version"], "agreed": True})
    assert tick()
    desk.post("idle-revoke")
    assert desk.service.paused and not tick()
    desk.rules(enabled=False)
    assert desk.service.guard is None and desk.service.paused, "the owner has to open it"
    assert desk.post("resume") == {"paused": False} and desk.state()["status"]["quotes"]["open"]


@pytest.mark.parametrize("changes", [{"hours": ["25:00-26:00"]}, {"min_vram_gb": 0.0}, {"settle_seconds": -1}, {"max_temperature_c": 500.0}])
def test_bad_idle_rules_change_nothing(fair, changes):
    desk = Desk(fair, "provider.idle.toml")
    before = desk.path.read_bytes()
    assert desk.rules(409, **changes)["error"] == "bad_settings"
    assert desk.path.read_bytes() == before and desk.service.guard is None


def test_no_idle_section(desk):
    assert desk.rules(409)["error"] == "no_idle_section"


# -- orders, pause, listing -------------------------------------------------------------------------
def test_orders_in_flight_pause_and_refund(desk, fair):
    desk.post("publish", {"name": "chat"})
    entry, price = desk.entry(), desk.service.config.offer.price
    offer = fair.buyer.request_offer(entry.listing.url, price, entry.seller)
    [row] = desk.state()["owner"]["orders"]
    assert (row["state"], row["amount"], row["buyer"]) == ("quoted", str(price), fair.address[:8])
    fair.buyer.reserve(entry.listing.url, offer)
    assert desk.state()["owner"]["orders"][0]["state"] == "reserved"
    fair.chain.approve(price)
    fair.chain.fund_offer(offer)
    desk.service.sweep()
    [row] = desk.state()["owner"]["orders"]
    assert row["state"] == "paid" and int(row["net"]) + int(row["fee"]) == price
    assert desk.post("pause") == {"paused": True} and desk.post("pause") == {"paused": True}
    desk.service.sweep()
    desk.service.sweep()
    assert fair.chain.order(row["order"]).state == "Refunded" and desk.state()["owner"]["orders"] == []
    desk.restart()
    assert desk.state()["status"]["paused"] is True, "a pause survives a restart"
    assert desk.post("resume") == {"paused": False}


def test_withdraw(desk):
    desk.post("publish", {"name": "chat"})
    assert desk.post("withdraw", {"name": "chat"}) == {"withdrawn": "chat"}
    assert desk.post("withdraw", {"name": "chat"}, 409)["error"] == "not_listed"
    desk.post("publish", {"name": "Bad Name"}, 422)


# -- who may do that --------------------------------------------------------------------------------
def test_token_and_private_things_never_reach_the_page(desk, fair, caplog):
    caplog.set_level("DEBUG")
    desk.post("publish", {"name": "chat"})
    entry = desk.entry()
    purchase = fair.buyer.fund(entry.listing.url, fair.buyer.request_offer(entry.listing.url, PRICE * 9, entry.seller), "a private question", 32)
    assert fair.buyer.collect(purchase, wait=20).ok
    token, secret = load_or_create_token(desk.home), (desk.home / "test-key").read_text(encoding="utf-8").strip()
    shown = json.dumps(desk.state()) + json.dumps(desk.price(4)) + desk.http.get("/").text + desk.http.get("/static/console.js").text
    for private in (token, secret, "a private question", purchase.delivery.output, str(fair.tmp)):
        assert private not in shown and private not in caplog.text
    for path in ("/api/state", "/api/pause", "/api/price"):
        assert desk.http.request("GET" if path == "/api/state" else "POST", path, headers={webui.KEY_HEADER: "no"}).status_code == 401
        assert desk.http.request("GET" if path == "/api/state" else "POST", path, headers={"origin": "http://evil.example"}).status_code == 403


def test_every_admin_address_needs_the_token(desk):
    for route in desk.admin.app.routes:
        for method in route.methods - {"HEAD"}:
            assert desk.admin.request(method, route.path, json={}).status_code == 401, route.path
    public = {r.path for r in desk.fair.router.apps[ALICE].app.routes}
    assert not any("owner" in path for path in public)


def test_provider_not_running_or_another_folder(desk, tmp_path):
    import httpx

    def refuse(*_, **__):
        raise httpx.ConnectError("no")

    desk.console._http = type("Down", (), {"request": staticmethod(refuse)})
    assert desk.http.get("/api/state").json()["error"] == "provider_down"
    desk.console._http, desk.console._home = desk.admin, tmp_path / "other"
    assert desk.http.get("/api/state").json()["error"] == "wrong_folder"
    shutil.rmtree(tmp_path / "other")


def test_seller_program_that_broke_is_not_a_refusal(desk):
    """A refusal says that nothing was done. After an error nobody knows, so the page must not say so."""
    import httpx

    def answers(status, **body):
        return httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, **body)))

    for endpoint, status, body, code, shown in (("pause", 500, {"text": "Internal Server Error"}, "provider_failed", 502),
                                                ("resume", 503, {"json": {"error": "still_paused"}}, "still_paused", 409),
                                                ("pause", 409, {"json": {"error": "settings_changed"}}, "settings_changed", 409),
                                                ("pause", 418, {"json": {"error": "not known here"}}, "refused", 409)):
        desk.console._http = answers(status, **body)
        assert desk.post(endpoint, {}, shown)["error"] == code
