"""Extra acceptance tests for PeerCompute main cce147c. Run from PeerCompute:

    python -m pytest -q -p conftest ../review/test_acceptance.py

Add src and tests to PYTHONPATH first. All payments are worthless test tokens.
"""
import time
import pytest
from fastapi.testclient import TestClient
from conftest import PRICE, START, URL
from peercompute.backends import Generation
from peercompute.chain import ChainError
from peercompute.provider import admin_app


def test_idle_chain_deadlines_without_manual_mining(world):
    """Use real time. The only post-deadline writes should be refund and claim."""
    world.provider.config.offer.review_window = 30
    world.provider.config.offer.delivery_window = 30
    delivered = world.buy()
    assert world.buyer.collect(delivered).ok
    waiting = world.buy()
    end = max(world.chain.order(delivered.order_id).review_by,
              world.chain.order(waiting.order_id).deliver_by)
    height = world.chain.w3.eth.block_number
    time.sleep(max(0, end - time.time() + 3))
    late = time.monotonic() + 15  # a busy computer mines its blocks some seconds late
    while world.chain.block_time() <= end:
        assert time.monotonic() < late, "the chain has stopped on its own"
        time.sleep(0.2)
    print("block heights before and after idle wait", height, world.chain.w3.eth.block_number)
    try:
        world.buyer.close("refund", waiting.order_id)
    except ChainError as error:
        print("refund error", error)
    world.provider.sweep()
    states = (world.chain.order(waiting.order_id).state, world.chain.order(delivered.order_id).state)
    assert states == ("Refunded", "Settled")
    assert world.balances() == (START - PRICE, PRICE, 0)


def test_duplicate_fund_preserves_original_record(world):
    p = world.buy("original")
    assert world.buyer.collect(p).ok
    record = world.buyer_home / "orders" / (p.order_id + ".json")
    before = record.read_bytes()
    try:
        world.buyer.fund(URL, p.offer, "second", 32)
    except (ChainError, ValueError, RuntimeError, FileExistsError):
        pass
    assert world.balances() == (START - PRICE, 0, PRICE)
    assert record.read_bytes() == before, "duplicate funding replaced the paid order"
    assert world.buyer.collect(world.buyer.load(p.order_id)).ok
    assert world.backend.calls == 1


def test_delayed_commit_keeps_result_until_review_ends(world, monkeypatch):
    world.provider.config.offer.result_ttl = 60  # equal to the review window
    p = world.buy()
    def offline(*args):
        raise ChainError("temporary outage")
    with monkeypatch.context() as patch:
        patch.setattr(world.provider.chain, "deliver", offline)
        response = world.http.post("/v0/inference", json=p.sent.model_dump())
        assert response.json()["error"] == "chain_unavailable"
    world.advance(30)
    world.provider.sweep()
    world.advance(35)
    world.provider.sweep()
    order = world.chain.order(p.order_id)
    assert order.state == "Delivered" and world.chain.now() < order.review_by
    assert world.provider.store.get(p.order_id)["delivery"] is not None, "erased during review"
    assert world.buyer.collect(p).ok and world.backend.calls == 1


def test_pause_refunds_funded_without_another_buyer_request(world):
    p = world.buy()
    admin = TestClient(admin_app(world.provider, "local-test"))
    assert admin.post("/pause", headers={"Authorization": "Bearer local-test"}).json()["paused"]
    world.provider.sweep()
    assert world.chain.order(p.order_id).state == "Refunded", "still funded after pause and sweep"
    assert world.balances() == (START, 0, 0) and world.backend.calls == 0


def test_over_limit_usage_never_becomes_payable(world):
    p = world.buy(max_tokens=2)
    world.backend.generate = lambda *_: Generation("one two three", 1, 3)
    world.http.post("/v0/inference", json=p.sent.model_dump())
    world.advance(65)
    world.provider.sweep()
    assert world.chain.order(p.order_id).state == "Refunded", "invalid delivery became payable"
    assert world.balances() == (START, 0, 0)
