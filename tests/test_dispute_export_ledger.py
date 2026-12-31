"""Cross-layer reconciliation for pay-by-use dispute/rejection and full refund exports.

Reuses AG22/AG23 helpers directly to verify `staged_market` (confirmed progress protection + reject)
and `metered_market` (odd-delta dispute + overdue full refund classification) across Anvil events,
balances, `Income.view()`, and `#51`'s original `console.js` export.
"""

import threading
import time

import pytest
from conftest import START
from test_income_export_ledger import (
    DELIVERY_HASH,
    WALLET_TIMEOUT,
    _advance,
    _assert_export_matches_and_private,
    _block_as_of,
    _capture_snapshot,
    _export_via_console_js,
    _floor_fee,
    _forbidden_list,
    _WalletBuyer,
)
from test_metered_export_ledger import (
    ACTUAL_INPUT,
    ACTUAL_OUTPUT,
    CONFIRMED_OUTPUT,
    INPUT_PRICE,
    MAX_INPUT,
    MAX_OUTPUT,
    OUTPUT_PRICE,
    _events,
    _make_by_use_offer,
)
from web3.exceptions import ContractLogicError

from peercompute import devchain
from peercompute.chain import Chain
from peercompute.income import Income
from peercompute.local import load_or_create_key
from peercompute.protocol import PRICED_UNITS, Progress, SignedProgress, digest

REFUNDED, REJECTED = 4, 5


def _expected_split():
    cap = (INPUT_PRICE * MAX_INPUT + OUTPUT_PRICE * MAX_OUTPUT) // PRICED_UNITS
    whole = (INPUT_PRICE * ACTUAL_INPUT + OUTPUT_PRICE * ACTUAL_OUTPUT) // PRICED_UNITS
    undisputed = (INPUT_PRICE * ACTUAL_INPUT + OUTPUT_PRICE * CONFIRMED_OUTPUT) // PRICED_UNITS
    delta = whole - undisputed
    assert delta % 2 == 1  # odd disputed unit must go to buyer
    gross = undisputed + delta // 2
    fee = _floor_fee(gross, 100)
    seller_net = gross - fee
    to_buyer = cap - gross
    assert (cap, whole, undisputed, delta, gross, fee, seller_net, to_buyer) == (
        54_380, 12_445, 9_976, 2_469, 11_210, 112, 11_098, 43_170,
    )
    assert gross % 100 == 10  # strictly distinguishes floor fee (112) from ceil (113)
    assert to_buyer + seller_net + fee == cap
    return cap, undisputed, gross, fee, seller_net, to_buyer


def _fund_and_deliver(buyer: _WalletBuyer, buyer_contract: Chain, seller_contract: Chain, seller_key, staged: bool) -> str:
    cap = (INPUT_PRICE * MAX_INPUT + OUTPUT_PRICE * MAX_OUTPUT) // PRICED_UNITS
    offer = _make_by_use_offer(buyer_contract, buyer.address, seller_key, staged)
    order_id = digest(offer.quote, buyer_contract.deployment.escrow)
    buyer.held._ask("pay", offer=offer.model_dump(), patience=None)
    buyer._approve_pending("pay", order_id)
    buyer_contract.approve(cap)
    buyer_contract.fund(offer.quote, offer.signature)
    if staged:
        progress = Progress(orderId=order_id, inputUnits=ACTUAL_INPUT, outputUnits=CONFIRMED_OUTPUT, textDigest=DELIVERY_HASH)
        signed = SignedProgress(progress=progress, signature=buyer.held.sign_typed(progress, buyer_contract.deployment.escrow))
        seller_contract.deliver_use(order_id, DELIVERY_HASH, ACTUAL_INPUT, ACTUAL_OUTPUT, signed)
    else:
        seller_contract.deliver_use(order_id, DELIVERY_HASH, ACTUAL_INPUT, ACTUAL_OUTPUT)
    return order_id


def _run_wallet_dispute(buyer: _WalletBuyer, contract: Chain, order_id: str, input_units: int, output_units: int) -> None:
    errors = []
    done = threading.Event()

    def run():
        try:
            contract.dispute(order_id, input_units, output_units)
        except BaseException as err:  # pragma: no cover - surfaced below
            errors.append(err)
        finally:
            done.set()

    worker = threading.Thread(target=run, name="wallet-dispute")
    worker.start()
    try:
        deadline = time.monotonic() + WALLET_TIMEOUT
        approved = False
        while not done.is_set() and time.monotonic() < deadline:
            pending = buyer.held.view()["pending"]
            if pending is not None and not approved:
                assert pending["order"] == order_id
                assert pending["kind"] == "dispute"
                buyer.held.decide(pending["id"], pending["mark"], True)
                approved = True
            done.wait(0.05)
        worker.join(WALLET_TIMEOUT)
        assert not worker.is_alive(), "wallet dispute hung"
    finally:
        if worker.is_alive():
            worker.join(5)
    assert not errors, f"wallet dispute failed: {errors!r}"


def _assert_disputed_events_and_balances(
    contract: Chain,
    deployment,
    buyer_addr: str,
    seller_addr: str,
    order_id: str,
    expected_split: tuple[int, int, int, int, int, int],
) -> None:
    cap, undisputed, gross, fee, seller_net, to_buyer = expected_split
    disputed_logs = _events(contract, "Disputed", order_id)
    closed_logs = _events(contract, "Closed", order_id)
    fee_logs = _events(contract, "FeePaid", order_id)
    assert len(disputed_logs) == 1
    assert (int(disputed_logs[0]["args"]["inputUnits"]), int(disputed_logs[0]["args"]["outputUnits"])) == (
        ACTUAL_INPUT, CONFIRMED_OUTPUT,
    )
    assert int(disputed_logs[0]["args"]["undisputed"]) == undisputed
    assert len(closed_logs) == 1
    assert int(closed_logs[0]["args"]["state"]) == REJECTED
    assert int(closed_logs[0]["args"]["toBuyer"]) == to_buyer
    assert int(closed_logs[0]["args"]["toSeller"]) == seller_net
    assert len(fee_logs) == 1
    assert int(fee_logs[0]["args"]["gross"]) == gross
    assert int(fee_logs[0]["args"]["fee"]) == fee
    assert contract.balance(buyer_addr) == START - gross
    assert contract.balance(seller_addr) == seller_net
    assert contract.balance(deployment.maintenance) == fee
    assert contract.balance(contract.deployment.escrow) == 0


def test_staged_market_reject_protects_confirmed_progress_and_exports_cleanly(rpc, tmp_path):
    """`staged_market`: cannot dispute below confirmed progress; reject splits odd tail and exports cleanly."""
    split = _expected_split()
    _, _, _, fee, seller_net, _ = split
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    try:
        buyer_contract = buyer.market.staged()
        seller_contract = Chain(rpc, deployment, seller).market().staged()
        order_id = _fund_and_deliver(buyer, buyer_contract, seller_contract, seller, staged=True)

        # Contract must refuse any attempt to claw back already-confirmed output units.
        with pytest.raises(ContractLogicError):
            buyer_contract.escrow.functions.dispute(order_id, ACTUAL_INPUT, CONFIRMED_OUTPUT - 1).call(
                {"from": buyer.address},
            )
        assert buyer_contract.order(order_id).state == "Delivered"

        buyer.close_order(buyer_contract, "reject", order_id)
        _assert_disputed_events_and_balances(buyer_contract, deployment, buyer.address, seller.address, order_id, split)
        assert buyer_contract.w3.eth.get_transaction_count(buyer.address) == 3  # approve, fund, reject

        index = Income(seller_contract, seller.address)
        forbidden = [
            *_forbidden_list(deployment, [seller.address, buyer.address], [order_id]),
            deployment.staged_market,
            deployment.metered_market,
        ]
        sensitive = [seller.address, buyer.address, order_id]
        for reader in (index, index, Income(seller_contract, seller.address)):
            view, low, high = _capture_snapshot(seller_contract, reader)
            at_block = view["block"]
            expected = {
                "block": at_block,
                "as_of": _block_as_of(seller_contract, at_block),
                "earned": {
                    "net": str(seller_net),
                    "last_day": str(seller_net),
                    "fee": str(fee),
                    "kept": "0",
                    "orders": 0,
                    "rejected": 1,
                    "refunded": 0,
                },
                "waiting": {"orders": 0, "net": "0", "claim_from": None},
                "working": {"orders": 0, "at_most": "0"},
            }
            exported = _export_via_console_js(view, sensitive_values=sensitive)
            _assert_export_matches_and_private(exported, view, expected, forbidden, block_range=(low, high))
    finally:
        buyer.close()


def test_metered_market_dispute_and_refund_classification_reconcile_across_export(rpc, tmp_path):
    """`metered_market`: odd-delta dispute counts as rejected; overdue undelivered order counts as refunded only."""
    split = _expected_split()
    cap, _, _, fee, seller_net, _ = split
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    try:
        buyer_contract = buyer.market.metered()
        seller_contract = Chain(rpc, deployment, seller).market().metered()

        # Order A: delivered, then disputed at (ACTUAL_INPUT, CONFIRMED_OUTPUT) with odd tail delta.
        oid_dispute = _fund_and_deliver(buyer, buyer_contract, seller_contract, seller, staged=False)
        _run_wallet_dispute(buyer, buyer_contract, oid_dispute, ACTUAL_INPUT, CONFIRMED_OUTPUT)
        _assert_disputed_events_and_balances(buyer_contract, deployment, buyer.address, seller.address, oid_dispute, split)

        index = Income(seller_contract, seller.address)
        forbidden = [
            *_forbidden_list(deployment, [seller.address, buyer.address], [oid_dispute]),
            deployment.staged_market,
            deployment.metered_market,
        ]
        view_a, low_a, high_a = _capture_snapshot(seller_contract, index)
        at_a = view_a["block"]
        expected_a = {
            "block": at_a,
            "as_of": _block_as_of(seller_contract, at_a),
            "earned": {
                "net": str(seller_net),
                "last_day": str(seller_net),
                "fee": str(fee),
                "kept": "0",
                "orders": 0,
                "rejected": 1,
                "refunded": 0,
            },
            "waiting": {"orders": 0, "net": "0", "claim_from": None},
            "working": {"orders": 0, "at_most": "0"},
        }
        export_a = _export_via_console_js(view_a, sensitive_values=[seller.address, buyer.address, oid_dispute])
        _assert_export_matches_and_private(export_a, view_a, expected_a, forbidden, block_range=(low_a, high_a))

        # Order B: funded, never delivered, full refund after delivery window.
        offer_b = _make_by_use_offer(buyer_contract, buyer.address, seller, staged=False)
        oid_refund = digest(offer_b.quote, buyer_contract.deployment.escrow)
        buyer.held._ask("pay", offer=offer_b.model_dump(), patience=None)
        buyer._approve_pending("pay", oid_refund)
        buyer_contract.approve(cap)
        buyer_contract.fund(offer_b.quote, offer_b.signature)
        _advance(buyer_contract, 65)
        buyer.close_order(buyer_contract, "refund", oid_refund)

        closed_b = _events(buyer_contract, "Closed", oid_refund)
        assert len(closed_b) == 1
        assert int(closed_b[0]["args"]["state"]) == REFUNDED
        assert int(closed_b[0]["args"]["toBuyer"]) == cap
        assert int(closed_b[0]["args"]["toSeller"]) == 0
        assert not _events(buyer_contract, "FeePaid", oid_refund)
        assert buyer_contract.balance(buyer.address) == START - (seller_net + fee)
        assert buyer_contract.balance(seller.address) == seller_net
        assert buyer_contract.balance(deployment.maintenance) == fee
        assert buyer_contract.balance(buyer_contract.deployment.escrow) == 0
        assert buyer_contract.w3.eth.get_transaction_count(buyer.address) == 6  # (approve, fund, dispute) + (approve, fund, refund)

        forbidden_all = [*forbidden, oid_refund]
        sensitive_all = [seller.address, buyer.address, oid_dispute, oid_refund]
        for reader in (index, index, Income(seller_contract, seller.address)):
            view_b, low_b, high_b = _capture_snapshot(seller_contract, reader)
            at_b = view_b["block"]
            expected_b = {
                **expected_a,
                "block": at_b,
                "as_of": _block_as_of(seller_contract, at_b),
                "earned": {**expected_a["earned"], "refunded": 1},
            }
            export_b = _export_via_console_js(view_b, sensitive_values=sensitive_all)
            _assert_export_matches_and_private(export_b, view_b, expected_b, forbidden_all, block_range=(low_b, high_b))
    finally:
        buyer.close()
