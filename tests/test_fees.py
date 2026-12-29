"""The account of the maintenance fee: every end of an order, rollbacks, repeated events, and money without a purpose."""

import json
from dataclasses import replace

import pytest
from conftest import CONFIG, PRICE
from fastapi.testclient import TestClient
from test_market import FEE, fair  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli
from peercompute.buyer import BuyerService
from peercompute.chain import Chain, ChainError, MarketChain
from peercompute.config import ProviderConfig
from peercompute.fees import FeeIndex
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

HALF_FEE = PRICE // 2 // 100  # 1% of the seller's half, rounded down


def rpc(fair, method, *params):
    return fair.chain.w3.provider.make_request(method, list(params))


@pytest.fixture(autouse=True)
def only_wanted_blocks(fair):
    """The test chain adds a block every second. Here two readings are compared to the block, so it must not."""
    rpc(fair, "anvil_setIntervalMining", 0)
    rpc(fair, "anvil_setAutomine", True)


def bought(fair, ref=None):
    entry = next(e for e in fair.board()[0] if e.seller == (ref or fair.alice).address)
    purchase = fair.buy(entry)
    assert fair.buyer.collect(purchase, wait=20).ok
    return purchase.order_id


def spend(fair, to, amount):
    box = fair.chain.maintenance
    rpc(fair, "anvil_impersonateAccount", box)
    rpc(fair, "anvil_setBalance", box, hex(10**18))
    tx = fair.chain.token.functions.transfer(to, amount).transact({"from": box})
    fair.chain.w3.eth.wait_for_transaction_receipt(tx)


@pytest.fixture
def ended(fair):
    """One order of each kind, and one that is still open."""
    fair.alice.publish()
    fair.buyer.close("confirm", bought(fair))
    fair.buyer.close("reject", bought(fair))
    entry = fair.board()[0][0]
    offer = fair.buyer.request_offer(entry.listing.url, PRICE, entry.seller)
    fair.chain.approve(PRICE)
    fair.chain.fund_offer(offer)
    fair.advance(61)
    fair.buyer.close("refund", fair.alice.service.chain.payments(0, fair.chain.height()).popitem()[0])
    fair.open = bought(fair)
    return fair


def test_every_end_is_counted_once_and_kept_apart(ended):
    index = FeeIndex(ended.chain)
    view = index.view()
    assert view["booked"] == str(FEE + HALF_FEE) == view["balance"] == str(ended.chain.balance(ended.chain.maintenance))
    assert (view["locked"], view["estimate_if_settled"], view["estimate_if_rejected"]) == (str(PRICE), str(FEE), str(HALF_FEE))
    assert view["books_agree"] and view["orders"] == {"Settled": 1, "Rejected": 1, "Refunded": 1, "Delivered": 1}
    rows = {r["state"]: r for r in view["rows"]}
    assert {s: (r["locked"], r["estimate"], r["booked"]) for s, r in rows.items()} == {
        "Settled": (None, None, str(FEE)), "Rejected": (None, None, str(HALF_FEE)), "Refunded": (None, None, "0"),
        "Delivered": (str(PRICE), str(FEE), None)}
    for state, row in rows.items():  # refund + seller + fee = what was locked
        if state != "Delivered":
            assert int(row["back_to_buyer"]) + int(row["seller_net"]) + int(row["booked"]) == PRICE
    assert index.view() == view == FeeIndex(ended.chain).view(), "reading again, or anew, gives the same"
    assert "buyer" not in rows["Settled"] and ended.address not in json.dumps(view), "no list of customers"


def test_events_read_twice_or_out_of_order_change_nothing(ended, monkeypatch):
    expected, read = FeeIndex(ended.chain).view(), FeeIndex._read
    monkeypatch.setattr(FeeIndex, "_read", lambda self, *span: [e for e in reversed(read(self, *span)) for _ in range(3)])
    assert FeeIndex(ended.chain).view() == expected


def test_a_rollback_takes_back_what_did_not_happen(fair):
    fair.alice.publish()
    first = bought(fair)
    index, snapshot = FeeIndex(fair.chain), rpc(fair, "evm_snapshot")["result"]
    before = index.view()
    fair.buyer.close("confirm", first)
    assert index.view()["booked"] == str(FEE)
    assert rpc(fair, "evm_revert", snapshot)["result"]
    assert index.view() == {**before, "rollbacks_seen": 1}, "shorter chain"
    snapshot = rpc(fair, "evm_snapshot")["result"]
    fair.buyer.close("confirm", first)
    height = index.view()["block"]
    rpc(fair, "evm_revert", snapshot)
    fair.buyer.close("reject", first)  # another block of the same height
    for _ in range(3):
        rpc(fair, "evm_mine")
    after = index.view()
    assert after["block"] > height and after["rollbacks_seen"] == 2
    assert (after["booked"], after["locked"], after["orders"]) == (str(HALF_FEE), "0", {"Rejected": 1})
    assert {**after, "rollbacks_seen": 0} == FeeIndex(fair.chain).view()


def test_only_new_blocks_are_read(ended, monkeypatch):
    index, spans, read = FeeIndex(ended.chain), [], FeeIndex._read
    monkeypatch.setattr(FeeIndex, "_read", lambda self, *span: spans.append(span) or read(self, *span))
    head = index.view()["block"]
    index.view()
    rpc(ended, "evm_mine")
    index.view()
    assert spans == [(0, head), (head + 1, head + 1)]


def test_payments_out_of_the_address_have_no_known_purpose(ended):
    ended.chain._send(ended.chain.token.functions.transfer(ended.chain.maintenance, 7))
    spend(ended, ended.bob.address, 1000)
    view = FeeIndex(ended.chain).view()
    assert view["booked"] == str(FEE + HALF_FEE), "a gift is no fee"
    assert (view["other_income"]["total"], view["spending"]["total"]) == ("7", "1000")
    [paid] = view["spending"]["entries"]
    assert (paid["to"], paid["amount"], paid["purpose"], paid["purpose_status"]) == (ended.bob.address, "1000", None, "unverified")
    assert view["balance"] == str(FEE + HALF_FEE + 7 - 1000) and view["books_agree"]


def test_the_same_amount_as_a_fee_is_not_taken_for_one(ended):
    ended.chain._send(ended.chain.token.functions.transfer(ended.chain.maintenance, FEE))
    view = FeeIndex(ended.chain).view()
    assert view["booked"] == str(FEE + HALF_FEE) and view["other_income"]["total"] == str(FEE)


@pytest.mark.parametrize("what", ["no transfer", "no event", "other fee"])
def test_a_fee_counts_only_if_event_and_transfer_agree(ended, monkeypatch, what):
    read = FeeIndex._read

    def tampered(self, *span):
        found = read(self, *span)
        target = next(e for e in found if e.kind == "FeePaid")
        if what == "no event":
            return [e for e in found if e is not target]
        if what == "other fee":
            return [replace(e, args={**e.args, "fee": e.args["fee"] + 1}) if e is target else e for e in found]
        return [e for e in found if not (e.kind == "Transfer" and e.tx == target.tx)]

    monkeypatch.setattr(FeeIndex, "_read", tampered)
    view = FeeIndex(ended.chain).view()
    assert not view["books_agree"] and len(view["orders_that_do_not_add_up"]) == 1
    assert view["booked"] == str(HALF_FEE)


def test_direct_orders_are_free(fair, tmp_path):
    fair.alice.publish()
    key = fair.bob.chain.account
    plain = Chain(fair.rpc, fair.deployment, key)
    service = ProviderService(ProviderConfig.model_validate(CONFIG), plain, fair.bob.backend, Store(tmp_path / "direct.sqlite"))
    buyer = BuyerService(Chain(fair.rpc, fair.deployment, fair.chain.account), fair.home,
                         client=TestClient(public_app(service), base_url="http://127.0.0.1"))
    purchase = buyer.fund("http://127.0.0.1", buyer.request_offer("http://127.0.0.1", PRICE), "hello", 32)
    assert buyer.collect(purchase, wait=20).ok
    buyer.close("confirm", purchase.order_id)
    view = FeeIndex(fair.chain).view()
    assert view["direct"] == {"orders": 1, "volume": str(PRICE), "fee": "0"}
    assert (view["booked"], view["locked"], view["estimate_if_settled"], view["balance"]) == ("0", "0", "0", "0")
    assert view["books_agree"] and [(r["way"], r["booked"]) for r in view["rows"]] == [("direct", "0")]


@pytest.mark.parametrize("price, fee, half_fee", [(1, 0, 0), (99, 0, 0), (100, 1, 0), (199, 1, 0), (200, 2, 1), (250_001, 2500, 1250)])
def test_one_percent_is_rounded_down(fair, price, fee, half_fee):
    seller = fair.seller("carol", 9003, price=price)
    from peercompute import devchain

    devchain.faucet(fair.rpc, fair.deployment, seller.address, 0)
    seller.publish(price=price)
    fair.buyer.close("confirm", bought(fair, seller))
    fair.buyer.close("reject", bought(fair, seller))
    view = FeeIndex(fair.chain).view()
    assert {r["state"]: r["booked"] for r in view["rows"]} == {"Settled": str(fee), "Rejected": str(half_fee)}
    assert view["books_agree"] and view["booked"] == str(fee + half_fee)


def test_a_chain_that_never_rests_gives_no_mixed_picture(ended, monkeypatch):
    index, balance = FeeIndex(ended.chain), MarketChain.balance

    def busy(self, address):
        rpc(ended, "evm_mine")
        return balance(self, address)

    monkeypatch.setattr(MarketChain, "balance", busy)
    with pytest.raises(ChainError, match="too busy"):
        index.view()


def test_command(ended, tmp_path):
    (tmp_path / "deployment.json").write_text(json.dumps(ended.deployment.__dict__), encoding="utf-8")
    ran = CliRunner().invoke(cli.app, ["market", "fees", "--rpc", ended.rpc, "--deployment", str(tmp_path / "deployment.json")])
    assert ran.exit_code == 0 and json.loads(ran.stdout)["booked"] == str(FEE + HALF_FEE)
