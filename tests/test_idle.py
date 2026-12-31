"""Selling while the owner is away, with made-up signals: consent, conditions, and what happens when they come back."""

import json
import threading
import time

import pytest
from conftest import CONFIG, PRICE, START
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_market import fair  # noqa: F401
from test_nodes import CARD
from typer.testing import CliRunner

from peercompute import cli, idle, nodes
from peercompute import market as trading
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerError, ProviderRefused
from peercompute.chain import ChainError
from peercompute.config import IdleConfig, ProviderConfig
from peercompute.protocol import fee_on
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

RULES = {"enabled": True, "min_idle_seconds": 600, "min_vram_gb": 8, "max_power_w": 200, "max_temperature_c": 70,
         "settle_seconds": 10, "withdraw_after": 100, "min_change_interval": 50, "listing_lifetime": 1000}
CALM = {"owner_active": False, "idle_seconds": 3600, "other_jobs": 0, "vram_available_gb": 24, "power_w": 50,
        "temperature_c": 40}


def rules(**changes):
    return IdleConfig.model_validate({**RULES, "signals_file": "x", **changes})


def seen(at=1000.0, **changes):
    return idle.Signals(simulated=True, at=at, **{**CALM, **changes})


# -- conditions -------------------------------------------------------------------------------------
@pytest.mark.parametrize("changes, why", [
    ({"owner_active": True}, "owner is active"), ({"idle_seconds": 599}, "not idle for long enough"),
    ({"other_jobs": 1}, "other work on this computer"), ({"vram_available_gb": 7.9}, "too little graphics memory"),
    ({"power_w": 201}, "too much power"), ({"temperature_c": 70.5}, "too hot")])
def test_each_condition_alone_is_enough(changes, why):
    assert idle.obstacles(rules(), seen(), 1000, 0, is_open=True) == []
    assert idle.obstacles(rules(), seen(**changes), 1000, 0, is_open=True) == [why]


def test_no_old_future_or_unreadable_signal_counts(tmp_path):
    for signal in (None, seen(at=994), seen(at=1006)):
        assert idle.obstacles(rules(), signal, 1000, 0, is_open=True) == ["no fresh signal"]
    good = json.loads(seen().model_dump_json())
    for text in ("", "{", json.dumps({**good, "simulated": False}), json.dumps({**good, "owner_active": 0}),
                 json.dumps({**good, "power_w": -1}), json.dumps({**good, "temperature_c": None}),
                 json.dumps({**good, "user": "x"}), '{"simulated":true}', json.dumps({**good, "power_w": float("nan")})):
        (tmp_path / "s").write_text(text, encoding="utf-8")
        assert idle.read_signals(tmp_path / "s") is None, text
    assert idle.read_signals(tmp_path / "none") is None and idle.read_signals(tmp_path) is None


def test_limits_have_a_margin_before_it_opens_again():
    for warm in ({"temperature_c": 65}, {"power_w": 190}):
        assert idle.obstacles(rules(), seen(**warm), 1000, 0, is_open=True) == []
        assert idle.obstacles(rules(), seen(**warm), 1000, 0, is_open=False)


@pytest.mark.parametrize("hours, minute, inside", [
    ([], 0, True), (["22:00-07:00"], 22 * 60, True), (["22:00-07:00"], 419, True), (["22:00-07:00"], 420, False),
    (["12:00-13:00"], 780, False), (["01:00-02:00", "12:00-13:00"], 725, True), (["00:00-00:00"], 5, True)])
def test_hours(hours, minute, inside):
    assert idle.in_hours(hours, minute) is inside
    assert (idle.obstacles(rules(hours=hours), seen(), 1000, minute, is_open=True) == []) is inside


def test_configuration():
    assert ProviderConfig.model_validate(CONFIG).idle is None
    without = {k: v for k, v in RULES.items() if k != "enabled"}
    assert IdleConfig.model_validate({**without, "signals_file": "x"}).enabled is False, "off unless switched on"
    for wrong in ({"hours": ["7-9"]}, {"hours": ["24:00-01:00"]}, {"min_vram_gb": 0}, {"real_device": True}):
        with pytest.raises(ValidationError):
            rules(**wrong)


# -- a provider with a guard ------------------------------------------------------------------------
@pytest.fixture
def home(fair):  # noqa: F811
    """Alice's node sells while she is away. Two clocks that tests move, and a chain that is real."""
    h = fair
    h.clock, h.wall, h.file = 0.0, time.time(), h.tmp / "signals.json"
    h.config = ProviderConfig.model_validate({
        **CONFIG, "node": {**CARD, "pool_folder": str(h.tmp / "card")}, "idle": {**RULES, "signals_file": str(h.file)},
        "server": {"public_port": 9051, "requests_per_minute": 10000}})
    h.key = h.alice.chain.account
    h.node_chain = h.alice.chain.node_market()
    nodes.register(h.node_chain, h.config)
    h.folder, h.backend = h.tmp / "alice", SimulatedBackend()

    def start(allow=True):
        h.service = ProviderService(h.config, h.node_chain, h.backend, Store(h.folder / "idle.sqlite"))
        if allow:
            idle.allow(h.folder, h.config, h.key.address)
        h.guard = idle.IdleGuard(h.service, h.config, h.folder, clock=lambda: h.clock, minute=lambda: 0,
                                 wall=lambda: h.wall + h.clock)
        h.router.apps[9051] = TestClient(public_app(h.service), base_url="http://127.0.0.1")

    def signal(**changes):
        idle.write_signals(h.file, at=h.wall + h.clock, **{**CALM, **changes})

    def after(seconds, **changes):
        h.clock += seconds
        signal(**changes)
        h.guard.tick()
        return h.service.open_by_guard

    def opened():
        after(0)
        assert after(10)

    def stop():
        h.service.store.close()

    from peercompute.buyer import BuyerService

    h.market = h.chain.node_market()
    h.nodes_buyer = BuyerService(h.market, h.home, client=h.router)
    h.url = "http://127.0.0.1:9051"
    h.offer = lambda: h.nodes_buyer.request_offer(h.url, PRICE)
    h.sent = lambda: h.chain.w3.eth.get_transaction_count(h.key.address)
    h.listed = lambda: [e.state for e in h.board()[0] if e.seller == h.key.address]
    h.start, h.signal, h.after, h.opened, h.stop = start, signal, after, opened, stop
    start()
    return h


def refused(home, action):
    with pytest.raises(ProviderRefused, match="paused") as error:
        action()
    text = str(error.value)
    assert not any(word in text for word in ("owner", "idle", "hot", "power", "memory", "signal")), "nobody else's business"


def test_opens_only_after_a_steady_while_and_lists_itself(home):
    assert home.guard.reasons == ["starting"] and not home.after(0) and not home.after(9)
    refused(home, home.offer)
    assert home.listed() == [] and home.after(1)
    assert home.listed() == ["active"] and home.offer()
    assert not home.after(1, other_jobs=1) and not home.after(5) and not home.after(9), "counted from the start again"
    assert home.after(1)


def test_nothing_without_consent_and_only_for_this_configuration(home):
    home.opened()
    assert idle.revoke(home.folder) and not idle.revoke(home.folder)
    refused(home, home.offer)
    home.stop()
    home.start(allow=False)
    assert not home.after(0) and not home.after(100) and "not allowed" in home.guard.reasons[0]
    idle.allow(home.folder, home.config, home.key.address)
    dearer = home.config.model_copy(update={"offer": home.config.offer.model_copy(update={"price": 1})})
    assert idle.allowed(home.folder, home.config, home.key.address)
    assert not idle.allowed(home.folder, dearer, home.key.address)
    assert not idle.allowed(home.folder, home.config, home.bob.address)
    for config in (CONFIG, {**CONFIG, "idle": {**RULES, "enabled": False, "signals_file": "x"}}):
        with pytest.raises(ChainError, match="is off"):
            idle.allow(home.folder, ProviderConfig.model_validate(config), home.key.address)


@pytest.mark.parametrize("lost", ["owner back", "signal gone", "signal old"])
def test_owner_is_served_at_once(home, lost):
    """Without waiting for the next tick: the request itself notices."""
    home.opened()
    offer = home.offer()
    if lost == "owner back":
        home.signal(owner_active=True)
    elif lost == "signal gone":
        home.file.unlink()
    else:
        home.clock += 6
    before = home.sent()
    refused(home, home.offer)
    refused(home, lambda: home.nodes_buyer.reserve(home.url, offer))
    assert home.router.apps[9051].get("/v0/info").json()["accepting"] is False
    assert home.sent() == before, "closing needs no transaction"


def test_unpaid_reservation_ends_and_the_shared_slot_is_free(home):
    home.opened()
    offer = home.offer()
    kept = home.nodes_buyer.reserve(home.url, offer)
    pool = nodes.pool(home.config)
    assert pool.state()[1] == 1
    home.after(1, owner_active=True)
    assert pool.state()[1] == 0 and home.service._slots.reserved == 0
    refused(home, lambda: home.nodes_buyer.reserve(home.url, offer))
    assert home.chain.balance(home.address) == START and kept.expiresAt > time.time()


def test_buyer_does_not_pay_a_computer_that_is_needed_again(home):
    home.opened()
    entry = trading.find(home.board()[0], f"{home.key.address}/idle")
    offer = home.offer()

    def interrupted():
        home.signal(owner_active=True)
        trading.recheck(home.nodes_buyer, entry, offer)

    with pytest.raises(Exception, match="paused"):
        home.nodes_buyer.fund(home.url, offer, "hello", 16, reserve=True, before_payment=interrupted)
    assert home.market.w3.eth.get_transaction_count(home.address) == 0


def test_paid_but_not_started_is_refunded(home):
    home.opened()
    purchase = home.nodes_buyer.fund(home.url, home.offer(), "hello", 16, reserve=True)
    assert home.chain.balance(home.address) == START - PRICE
    home.signal(owner_active=True)
    home.service.sweep()  # nobody asks for the answer, and no tick came yet
    assert home.market.order(purchase.order_id).state == "Refunded" and home.chain.balance(home.address) == START
    assert home.backend is home.service.backend


def test_expired_signal_before_last_check_refuses_funding(home, monkeypatch):
    """After token approval, an actually expired signal must still close the provider and block funding."""
    home.opened()
    offer = home.offer()
    real_approve = home.market.approve
    approved = False

    def approve_then_expire(*args, **kwargs):
        nonlocal approved
        result = real_approve(*args, **kwargs)
        approved = True
        home.clock += 6
        return result

    monkeypatch.setattr(home.market, "approve", approve_then_expire)
    with pytest.raises(BuyerError, match="token approval succeeded, but the last check failed: paused"):
        home.nodes_buyer.fund(home.url, offer, "hello", 16, reserve=True)
    assert approved
    assert home.guard.reasons == ["no fresh signal"]
    assert home.market.balance(home.address) == START
    assert home.market.escrow.events.Funded.get_logs(from_block=0) == []


def test_running_answer_is_finished_and_paid(home, monkeypatch):
    entered, go = threading.Event(), threading.Event()
    real = home.backend.generate
    calls = 0

    def slow(*args):
        nonlocal calls
        calls += 1
        entered.set()
        go.wait(20)
        return real(*args)

    monkeypatch.setattr(home.backend, "generate", slow)
    home.opened()
    parties = (home.address, home.key.address, home.market.maintenance, home.market.deployment.escrow)
    before = tuple(home.market.balance(a) for a in parties)
    purchase = home.nodes_buyer.fund(home.url, home.offer(), "hello", 16, reserve=True)
    result = []
    worker = threading.Thread(target=lambda: result.append(home.nodes_buyer.collect(purchase, wait=15)), daemon=True)
    worker.start()
    try:
        assert entered.wait(10)
        assert not home.after(1, owner_active=True)
        refused(home, home.offer)
    finally:
        go.set()
        worker.join(timeout=15)
    assert not worker.is_alive()
    assert result and result[0].ok and home.market.order(purchase.order_id).state == "Delivered"
    home.nodes_buyer.close("confirm", purchase.order_id)
    assert home.market.order(purchase.order_id).state == "Settled"
    assert calls == 1
    assert len(home.market.escrow.events.Funded.get_logs(argument_filters={"orderId": purchase.order_id}, from_block=0)) == 1
    after = tuple(home.market.balance(a) for a in parties)
    deltas = tuple(now - old for old, now in zip(before, after, strict=True))
    fee = fee_on(PRICE, home.market.fee_bps)
    assert deltas == (-PRICE, PRICE - fee, fee, 0)
    assert sum(deltas) == 0


def test_restart_starts_closed_and_owner_pause_is_respected(home):
    home.opened()
    paid = home.nodes_buyer.fund(home.url, home.offer(), "hello", 16, reserve=True)
    home.stop()
    home.start()
    assert home.service.paused, "whatever was before, it has to see a steady state first"
    home.service.sweep()
    assert home.market.order(paid.order_id).state == "Refunded"
    home.opened()
    home.service.pause()
    assert not home.after(1) and not home.after(1000) and "paused by the owner" in home.guard.reasons[0]
    home.stop()
    home.start()
    assert not home.after(0) and not home.after(1000), "also after a restart"
    home.service.resume()
    assert home.service.paused, "the guard decides when"
    assert home.after(1) and not home.service.paused
    home.after(1, owner_active=True)
    home.service.resume()
    assert home.service.paused, "a resume by hand does not overrule the signals"


def test_waits_for_the_shared_hardware(home):
    other = nodes.pool(home.config)
    lease = other.acquire()
    assert not home.after(0) and not home.after(100) and home.guard.reasons == ["the shared hardware is in use"]
    other.release(lease)
    assert home.after(1)


def test_flapping_causes_few_transactions(home):
    home.opened()
    first = home.sent()
    for _ in range(40):  # on and off all the time, some ten minutes
        home.after(1, owner_active=True)
        home.after(2)
        home.after(12)
    assert home.sent() == first and home.listed() == ["active"], "closed for moments: the listing just stays"


def test_long_absence_withdraws_once_and_a_budget_survives_restarts(home):
    home.wall = (int(home.wall) // idle.DAY) * idle.DAY + 12 * 3600
    home.opened()
    first = home.sent()
    home.after(1, owner_active=True)
    home.after(99, owner_active=True)
    assert home.sent() == first
    for _ in range(5):
        home.after(30, owner_active=True)
    assert home.sent() == first + 1 and home.listed() == ["withdrawn"]
    home.after(0)
    home.after(60)
    assert home.listed() == ["active"] and home.sent() == first + 2
    home.service.store.put("idle_changes", home.config.idle.max_changes_per_day)
    home.stop()
    home.start()
    for _ in range(5):
        home.after(100, owner_active=True)
    home.opened()
    assert home.sent() == first + 2, "no budget: no transaction, but orders are taken or refused as always"


def test_daily_listing_budget_survives_same_day_restart_and_resets_at_utc_midnight(home):
    day = int(home.wall) // idle.DAY
    home.wall = day * idle.DAY + idle.DAY - 350
    home.opened()
    first = home.sent()
    assert home.listed() == ["active"]
    home.service.store.put("idle_changes", home.config.idle.max_changes_per_day)
    home.stop()
    home.start()
    for _ in range(2):
        home.after(100, owner_active=True)
    assert home.sent() == first and home.listed() == ["active"]
    home.opened()
    assert home.sent() == first
    for _ in range(2):
        home.after(100, owner_active=True)
    assert home.sent() == first + 1 and home.listed() == ["withdrawn"]
    for _ in range(3):
        home.after(60, owner_active=True)
    assert home.sent() == first + 1 and home.listed() == ["withdrawn"]
    home.after(0)
    assert home.after(60)
    assert home.sent() == first + 2 and home.listed() == ["active"]
    home.after(60)
    assert home.sent() == first + 2
    assert home.service.store.setting("idle_day") == day + 1
    assert home.service.store.setting("idle_changes") == 2


def test_listing_is_renewed_and_a_failing_chain_is_not_hammered(home, monkeypatch):
    home.opened()
    first = home.sent()
    home.after(700)
    assert home.sent() == first
    home.after(60)
    assert home.sent() == first + 1
    tries = []

    def broken(*_):
        tries.append(1)
        raise ChainError("down")

    monkeypatch.setattr(trading, "publish", broken)
    for _ in range(20):
        home.after(100 if len(tries) == 0 else 1)
    home.after(0)
    assert 1 <= len(tries) <= 2


def test_slow_chain_does_not_keep_the_owner_waiting(home, monkeypatch):
    entered, go = threading.Event(), threading.Event()

    def slow(*_):
        entered.set()
        go.wait(20)
        raise ChainError("late")

    monkeypatch.setattr(trading, "publish", slow)
    home.after(0)
    worker = threading.Thread(target=lambda: home.after(10))
    worker.start()
    assert entered.wait(10)
    home.signal(owner_active=True)
    began = time.monotonic()
    refused(home, home.offer)
    assert time.monotonic() - began < 3 and home.service.paused
    go.set()
    worker.join()


def test_nothing_about_the_owner_gets_out(home, caplog):
    caplog.set_level("INFO")
    home.opened()
    home.after(1, owner_active=True, temperature_c=39.123, power_w=123.456)
    info = home.router.apps[9051].get("/v0/info").text
    listing = b"".join(log["args"]["data"] for log in home.chain.logs(home.chain.height(), home.chain.board.events.Listed))
    for text in (info, listing.decode(), caplog.text):
        assert not any(word in text for word in ("owner_active", "39.123", "123.456", "signals", "temperature", "min_idle"))
    assert home.service.status()["idle"]["reasons"] == ["owner is active"], "only the owner's own command shows it"


def test_commands(home, monkeypatch):
    config = home.tmp / "p.toml"
    config.write_text('[offer]\nprice=250001\n[terms]\nmodel="simulated"\nrevision="none"\nweights_sha256="none"\n'
                      'quantization="none"\nlicense="none"\nbackend="simulated"\nmax_prompt_chars=100\nmax_output_tokens=64\n'
                      f"[idle]\nenabled=true\nsignals_file='{home.file}'\nmin_vram_gb=8\nmax_power_w=200\n"
                      "max_temperature_c=70\n", encoding="utf-8")

    def run(*parts, code=0, **more):
        done = CliRunner().invoke(cli.app, list(map(str, parts)), **more)
        assert done.exit_code == code, done.output
        return done.stdout

    where = ["--home", home.folder]
    run("dev", "idle-signals", home.file, "--seconds", 0.5)
    check = json.loads(run("provider", "idle-check", config, *where))
    assert (check["allowed"], check["obstacles"], check["would_sell"]) == (False, [], False)
    run("provider", "idle-allow", config, *where, input="n\n", code=1)
    assert "SIMULATED" in run("provider", "idle-allow", config, *where, input="y\n")
    assert json.loads(run("provider", "idle-check", config, *where))["would_sell"] is True
    run("dev", "idle-signals", home.file, "--owner-active", "--seconds", 0.5)
    assert json.loads(run("provider", "idle-check", config, *where))["obstacles"] == ["owner is active"]
    assert "revoked" in run("provider", "idle-revoke", *where)
    home.deployment.save(home.tmp / "d.json")
    plain = CliRunner().invoke(cli.app, ["provider", "run", str(config), "--home", str(home.tmp / "other"), "--rpc", home.rpc,
                                         "--deployment", str(home.tmp / "d.json")])
    assert "--market" in str(plain.exception)
