"""Whole trades between the real buyer and provider code, on a real local Anvil."""

import logging
import threading

import httpx
import pytest
from conftest import PRICE, START, URL

from peercompute.backends import BackendError, Generation
from peercompute.buyer import BuyerError, ProviderRefused
from peercompute.chain import ChainError
from peercompute.protocol import ProtocolError, digest, new_salt, salted_digest, sign
from peercompute.provider import Refused

PAID, UNPAID = (START - PRICE, PRICE, 0), (START, 0, 0)


def test_happy_path_pays_once(world):
    purchase = world.buy()
    assert world.balances() == (START - PRICE, 0, PRICE)
    assert world.buyer.order(purchase.order_id).state == "Funded"
    verdict = world.buyer.collect(purchase)
    assert verdict.ok and not verdict.proves_model
    assert purchase.delivery.output.startswith("[SIMULATED")
    assert world.buyer.order(purchase.order_id).state == "Delivered"
    world.buyer.close("confirm", purchase.order_id)
    assert world.balances() == PAID
    for action in ("confirm", "reject", "claim", "refund"):
        with pytest.raises(ChainError, match="WrongState"):
            world.buyer.close(action, purchase.order_id)
    assert world.balances() == PAID


def test_silent_buyer_is_charged_after_review_window(world):
    purchase = world.buy()
    world.buyer.collect(purchase)
    world.provider.sweep()
    assert world.buyer.order(purchase.order_id).state == "Delivered"
    world.advance(61)
    world.provider.sweep()
    assert world.buyer.order(purchase.order_id).state == "Settled"
    assert world.balances() == PAID


def test_rejection_splits_the_price(world):
    purchase = world.buy()
    world.buyer.collect(purchase)
    world.buyer.close("reject", purchase.order_id)
    assert world.balances() == (START - PRICE // 2, PRICE // 2, 0)


def test_seller_that_never_delivers_is_not_paid(world):
    purchase = world.buy()
    with pytest.raises(ChainError, match="TooEarly"):
        world.buyer.close("refund", purchase.order_id)
    world.advance(61)
    world.buyer.close("refund", purchase.order_id)
    assert world.balances() == UNPAID
    with pytest.raises(ProviderRefused, match="not_funded"):
        world.buyer.collect(purchase)
    assert world.backend.calls == 0


def test_order_without_request_is_refunded_by_the_provider(world):
    world.buy()
    world.advance(121)
    world.provider.sweep()
    assert world.balances() == UNPAID


def test_failed_inference_is_refunded_at_once(world):
    def broken(*_):
        raise BackendError("boom")

    world.backend.generate = broken
    purchase = world.buy()
    for _ in range(2):
        with pytest.raises(ProviderRefused, match="inference_failed"):
            world.buyer.collect(purchase)
    assert world.buyer.order(purchase.order_id).state == "Refunded"
    assert world.balances() == UNPAID


def test_lost_response_is_fetched_again_without_a_second_run(world):
    purchase = world.buy()
    real, lost = world.buyer._call, []

    def flaky(*args, **kwargs):
        answer = real(*args, **kwargs)
        if not lost:
            lost.append(answer)
            raise ConnectionError("connection dropped after the provider answered")
        return answer

    world.buyer._call = flaky
    assert world.buyer.collect(purchase).ok
    assert purchase.delivery.output == lost[0]["output"]
    reloaded = world.buyer.load(purchase.order_id)
    assert world.buyer.collect(reloaded).ok
    assert world.backend.calls == 1


def test_simultaneous_requests_run_once(world):
    purchase = world.buy()
    entered, release, real = threading.Event(), threading.Event(), world.backend.generate

    def slow(*args):
        entered.set()
        release.wait(10)
        return real(*args)

    world.backend.generate = slow
    verdicts = []
    first = threading.Thread(target=lambda: verdicts.append(world.buyer.collect(purchase)))
    first.start()
    assert entered.wait(10)
    reply = world.http.post("/v0/inference", json=purchase.sent.model_dump())
    assert (reply.status_code, reply.json()["error"]) == (409, "running")
    # A pause while the order runs must neither refund nor lose it.
    world.provider.paused = True
    world.provider.sweep()
    other = world.buyer.order(purchase.order_id)
    assert other.state == "Funded"
    release.set()
    first.join()
    assert verdicts[0].ok and world.backend.calls == 1


def test_two_requests_past_every_check_still_run_once(world):
    """Both copies see a fresh, funded order at the same moment; only the atomic start separates them."""
    world.provider = world.new_provider(max_concurrency=2)
    purchase, both = world.buy(), threading.Barrier(2, timeout=10)
    real = world.provider._check_funding

    def together(*args):
        real(*args)
        both.wait()

    world.provider._check_funding = together
    outcomes = []

    def attempt():
        try:
            outcomes.append(world.provider.infer(purchase.sent).output)
        except Refused as error:
            outcomes.append(error.code)

    # The quote was journalled by the first provider instance; both share the same database file.
    threads = [threading.Thread(target=attempt) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(outcomes) == 2 and world.backend.calls == 1


def test_concurrency_limit(world):
    one, two = world.buy(), world.buy()
    assert world.provider._slots.acquire(blocking=False)
    reply = world.http.post("/v0/inference", json=one.sent.model_dump())
    assert (reply.status_code, reply.json()["error"]) == (503, "busy")
    world.provider._slots.release()
    assert world.buyer.collect(one).ok and world.buyer.collect(two).ok


def test_confirm_and_claim_race_pays_once(world):
    purchase = world.buy()
    world.buyer.collect(purchase)
    world.advance(61)
    outcomes = []

    def attempt(chain, action):
        try:
            chain.close(action, purchase.order_id)
            outcomes.append("ok")
        except ChainError:
            outcomes.append("refused")

    threads = [
        threading.Thread(target=attempt, args=a)
        for a in ((world.chain, "confirm"), (world.provider.chain, "claim"))
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(outcomes) == ["ok", "refused"]
    assert world.balances() == PAID


def test_expired_quote(world):
    offer = world.buyer.request_offer(URL, PRICE)
    world.advance(61)
    with pytest.raises(ProtocolError, match="expired"):
        world.buyer.check_offer(offer, PRICE)
    with pytest.raises(ChainError, match="InvalidQuote"):
        world.buyer.fund(URL, offer, "hello", 10)
    assert world.balances() == UNPAID


def test_insufficient_balance(world):
    offer = world.buyer.request_offer(URL, PRICE)
    drain = world.chain.token.functions.transfer(world.deployment.token, START - PRICE + 1)
    # The mock token refuses nothing, so sending to its own address simply burns the money.
    world.chain._send(drain)
    with pytest.raises(BuyerError, match="insufficient balance"):
        world.buyer.fund(URL, offer, "hello", 10)
    world.chain.approve(PRICE)
    with pytest.raises(ChainError):
        world.chain.fund(offer.quote, offer.signature)
    assert world.chain.order(digest(offer.quote, world.deployment.escrow)).state == "None"


def test_same_quote_cannot_be_paid_twice(world):
    purchase = world.buy()
    world.chain.approve(PRICE)
    with pytest.raises(ChainError, match="WrongState"):
        world.chain.fund(purchase.offer.quote, purchase.offer.signature)
    assert world.balances() == (START - PRICE, 0, PRICE)


def test_crash_while_running_is_refunded_and_not_repeated(world):
    purchase = world.buy()
    assert world.provider.store.start(purchase.order_id, digest(purchase.sent.request, world.deployment.escrow))
    restarted = world.new_provider()
    restarted.sweep()
    assert world.buyer.order(purchase.order_id).state == "Refunded"
    assert world.backend.calls == 0


def test_crash_after_commit_still_returns_the_result(world):
    purchase = world.buy()
    world.buyer.collect(purchase)
    row = purchase.delivery.model_copy(update={"deliver_tx": None})
    world.provider.store.set_delivery(purchase.order_id, row.model_dump_json())
    assert world.buyer.collect(purchase).ok


def test_chain_outage_before_commit_is_retried(world, monkeypatch):
    purchase = world.buy()

    def down(*_):
        raise ChainError("down")

    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "deliver", down)
        reply = world.http.post("/v0/inference", json=purchase.sent.model_dump())
        assert reply.json()["error"] == "chain_unavailable" and "SIMULATED" not in reply.text
    world.provider.sweep()
    assert world.buyer.order(purchase.order_id).state == "Delivered"
    assert world.buyer.collect(purchase).ok and world.backend.calls == 1


def test_paused_provider_refunds_unstarted_orders(world):
    purchase = world.buy()
    world.provider.paused = True
    with pytest.raises(ProviderRefused, match="paused"):
        world.buyer.request_offer(URL, PRICE)
    with pytest.raises(ProviderRefused, match="refunded"):
        world.buyer.collect(purchase)
    assert world.balances() == UNPAID


def test_late_request_is_refunded_instead_of_started(world):
    purchase = world.buy()
    world.advance(50)
    with pytest.raises(ProviderRefused, match="too_late"):
        world.buyer.collect(purchase)
    assert world.balances() == UNPAID and world.backend.calls == 0


def test_outputs_are_erased_after_retention(world):
    purchase = world.buy()
    world.buyer.collect(purchase)
    world.advance(150)
    world.provider.sweep()
    with pytest.raises(ProviderRefused, match="erased"):
        world.buyer.collect(purchase)


def test_nothing_private_in_logs_or_on_chain(world, caplog):
    secret, answer = "my-secret-prompt", "my-secret-answer"
    world.backend.generate = lambda *_: Generation(answer, 1, 1)
    with caplog.at_level(logging.DEBUG):
        purchase = world.buy(secret)
        world.buyer.collect(purchase)
        bad = purchase.sent.model_dump()
        bad["extra"] = secret
        assert secret not in world.http.post("/v0/inference", json=bad).text
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("peercompute"))
    assert "delivered" in text
    keys = [(world.tmp / who / "test-key").read_text()[2:] for who in ("seller", "buyer")]
    for private in (secret, answer, *keys):
        assert private not in caplog.text
    eth = world.chain.w3.eth
    for number in range(eth.block_number + 1):
        for tx in eth.get_block(number, full_transactions=True)["transactions"]:
            assert secret.encode() not in bytes(tx["input"]) and answer.encode() not in bytes(tx["input"])
    assert secret.encode() not in (world.tmp / "seller/orders.sqlite").read_bytes()


def test_private_files_have_private_permissions(world):
    purchase = world.buy()
    for path in ("seller/test-key", "seller/orders.sqlite", "buyer/test-key", f"buyer/orders/{purchase.order_id}.json"):
        assert (world.tmp / path).stat().st_mode & 0o077 == 0


def test_unreachable_provider(world):
    world.buyer.http = httpx.Client(trust_env=False)
    with pytest.raises(ConnectionError):
        world.buyer.info("http://127.0.0.1:1")


# -- hostile peers ----------------------------------------------------------------------------------
def test_stolen_order_id_is_useless(world):
    purchase = world.buy()
    from eth_account import Account

    thief = Account.create()
    escrow = world.deployment.escrow
    salt = new_salt()
    request = purchase.sent.request.model_copy(update={"promptDigest": salted_digest(salt, "mine")})
    stolen = {
        "request": request.model_dump(), "prompt": "mine", "prompt_salt": salt,
        "signature": sign(request, escrow, thief),
    }
    assert world.http.post("/v0/inference", json=stolen).status_code == 401
    world.buyer.collect(purchase)
    from peercompute.protocol import ResultFetch

    fetch = ResultFetch(orderId=purchase.order_id, issuedAt=world.chain.now())
    reply = world.http.post("/v0/result", json={"fetch": fetch.model_dump(), "signature": sign(fetch, escrow, thief)})
    assert reply.status_code == 401 and "SIMULATED" not in reply.text
    old = ResultFetch(orderId=purchase.order_id, issuedAt=world.chain.now() - 500)
    signed = {"fetch": old.model_dump(), "signature": sign(old, escrow, world.chain.account)}
    assert world.http.post("/v0/result", json=signed).json()["error"] == "stale"


def test_changed_prompt_or_second_request_is_refused(world):
    purchase = world.buy()
    changed = {**purchase.sent.model_dump(), "prompt": "something else"}
    assert world.http.post("/v0/inference", json=changed).json()["error"] == "bad_prompt"
    world.buyer.collect(purchase)
    request = purchase.sent.request.model_copy(update={"seed": 99})
    second = purchase.sent.model_dump() | {
        "request": request.model_dump(),
        "signature": sign(request, world.deployment.escrow, world.chain.account),
    }
    assert world.http.post("/v0/inference", json=second).json()["error"] == "order_used"
    assert world.backend.calls == 1


def test_unfunded_order_does_no_work(world):
    purchase = world.buy()
    offer = world.buyer.request_offer(URL, PRICE)
    request = purchase.sent.request.model_copy(update={"orderId": digest(offer.quote, world.deployment.escrow)})
    unpaid = purchase.sent.model_dump() | {
        "request": request.model_dump(),
        "signature": sign(request, world.deployment.escrow, world.chain.account),
    }
    assert world.http.post("/v0/inference", json=unpaid).status_code == 402
    assert world.backend.calls == 0


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"quote": {"amount": 1}}, "not signed by"),
        ({"quote": {"amount": PRICE + 1}}, "above the limit"),
        ({"quote": {"token": "0x" + "11" * 20}}, "unknown token"),
        ({"quote": {"buyer": "0x" + "11" * 20}}, "another buyer"),
        ({"quote": {"reviewWindow": 604800}}, "not signed by"),
        ({"escrow": "0x" + "11" * 20}, "unknown escrow"),
        ({"chain_id": 1}, "another chain"),
        ({"terms": {"model": "better-model"}}, "terms do not match"),
    ],
)
def test_tampered_offers_are_refused_before_paying(world, change, problem):
    raw = world.http.post(f"/v0/quotes/{world.buyer_address}").json()
    for key, value in change.items():
        raw[key] = {**raw[key], **value} if isinstance(value, dict) else value
    world.buyer._call = lambda *a, **k: raw
    with pytest.raises(ProtocolError, match=problem):
        world.buyer.request_offer(URL, PRICE)
    assert world.balances() == UNPAID


def test_pinned_seller_and_weights(world):
    with pytest.raises(ProtocolError, match="unexpected seller"):
        world.buyer.request_offer(URL, PRICE, seller=world.buyer_address)
    with pytest.raises(ProtocolError, match="weights"):
        world.buyer.request_offer(URL, PRICE, weights="0" * 64)


def test_swapped_output_is_noticed(world):
    purchase, real = world.buy(), world.buyer._call
    world.buyer._call = lambda *a, **k: {**real(*a, **k), "output": "something else"}
    verdict = world.buyer.collect(purchase)
    assert not verdict.ok and "output digest does not match" in verdict.problems
