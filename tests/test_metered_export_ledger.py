"""Three-stage cross-layer reconciliation for pay-by-use market orders (`staged_market` and `metered_market`).

Reuses AG22's simulated-wallet helper, Node VM runner for `#51`'s original `console.js`,
and strict allowlist/privacy assertions without duplicating fixtures or editing existing files.
"""

import secrets

import pytest
from conftest import START
from test_income_export_ledger import (
    DELIVERY_HASH,
    TERMS,
    _assert_export_matches_and_private,
    _block_as_of,
    _capture_snapshot,
    _export_via_console_js,
    _floor_fee,
    _forbidden_list,
    _WalletBuyer,
)

from peercompute import devchain
from peercompute.chain import Chain
from peercompute.income import Income
from peercompute.local import load_or_create_key
from peercompute.protocol import (
    CHAIN_ID,
    PRICED_UNITS,
    UNIT,
    MeteredOffer,
    MeteredQuote,
    Progress,
    SignedProgress,
    StagedOffer,
    StagedQuote,
    digest,
    sign,
)

SETTLED = 3
INPUT_PRICE, OUTPUT_PRICE = 1_000, 2_469
MAX_INPUT, MAX_OUTPUT = 5_000, 20_000
ACTUAL_INPUT, ACTUAL_OUTPUT = 100, 5_000
CONFIRMED_OUTPUT, STEP, PATIENCE = 4_000, 2_000, 30
NODE_ZERO = "0x" + "00" * 32


def _zero_stage(block: int, as_of: int, *, working_at_most: int = 0, waiting_net: int = 0, claim_from=None) -> dict:
    return {
        "block": block,
        "as_of": as_of,
        "earned": {
            "net": "0", "last_day": "0", "fee": "0", "kept": "0",
            "orders": 0, "rejected": 0, "refunded": 0,
        },
        "waiting": {"orders": int(waiting_net > 0), "net": str(waiting_net), "claim_from": claim_from},
        "working": {"orders": int(working_at_most > 0), "at_most": str(working_at_most)},
    }


def _make_by_use_offer(contract: Chain, buyer_addr: str, seller_key, staged: bool):
    fields = {
        "buyer": buyer_addr,
        "seller": seller_key.address,
        "token": contract.deployment.token,
        "unit": UNIT,
        "inputPrice": INPUT_PRICE,
        "outputPrice": OUTPUT_PRICE,
        "maxInput": MAX_INPUT,
        "maxOutput": MAX_OUTPUT,
        "termsHash": TERMS.hash(),
        "expiresAt": contract.block_time() + 120,
        "deliveryWindow": 60,
        "reviewWindow": 60,
        "nonce": "0x" + secrets.token_hex(32),
    }
    if staged:
        quote = StagedQuote(**fields, step=STEP, patience=PATIENCE, node=NODE_ZERO)
        offer_cls = StagedOffer
    else:
        quote = MeteredQuote(**fields)
        offer_cls = MeteredOffer
    sig = sign(quote, contract.deployment.escrow, seller_key)
    return offer_cls(chain_id=CHAIN_ID, escrow=contract.deployment.escrow, quote=quote, terms=TERMS, signature=sig)


def _events(contract: Chain, name: str, order_id: str, *, to_block: int | str = "latest") -> list:
    return list(contract.escrow.events[name].get_logs(argument_filters={"orderId": order_id}, from_block=0, to_block=to_block))


@pytest.mark.parametrize("staged", [True, False], ids=["staged_market", "metered_market"])
def test_by_use_market_order_reconciles_across_three_stages_and_export(rpc, tmp_path, staged):
    """Cap >> actual charge: verify Anvil events/balances, `Income.view()`, and `console.js` export at every stage."""
    # Independent integer arithmetic (floor rounding on both charge and 1% fee).
    cap = (INPUT_PRICE * MAX_INPUT + OUTPUT_PRICE * MAX_OUTPUT) // PRICED_UNITS
    cap_fee = _floor_fee(cap, 100)
    working_at_most = cap - cap_fee
    actual_charge = (INPUT_PRICE * ACTUAL_INPUT + OUTPUT_PRICE * ACTUAL_OUTPUT) // PRICED_UNITS
    fee = _floor_fee(actual_charge, 100)
    seller_net = actual_charge - fee
    buyer_refund = cap - actual_charge

    assert (cap, cap_fee, working_at_most) == (54_380, 543, 53_837)
    assert (actual_charge, fee, seller_net, buyer_refund) == (12_445, 124, 12_321, 41_935)
    assert cap % 100 == 80 and actual_charge % 100 == 45  # strictly distinguishes floor from ceil
    assert seller_net + fee + buyer_refund == cap

    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    try:
        buyer_contract = buyer.market.staged() if staged else buyer.market.metered()
        seller_base = Chain(rpc, deployment, seller).market()
        seller_contract = seller_base.staged() if staged else seller_base.metered()
        escrow_addr = buyer_contract.deployment.escrow

        # Fund cap through the real simulated wallet.
        offer = _make_by_use_offer(buyer_contract, buyer.address, seller, staged)
        order_id = digest(offer.quote, escrow_addr)
        buyer.held._ask("pay", offer=offer.model_dump(), patience=None)
        buyer._approve_pending("pay", order_id)
        buyer_contract.approve(cap)
        buyer_contract.fund(offer.quote, offer.signature)

        index = Income(seller_contract, seller.address)
        forbidden = [
            *_forbidden_list(deployment, [seller.address, buyer.address], [order_id]),
            deployment.staged_market,
            deployment.metered_market,
        ]
        sensitive = [seller.address, buyer.address, order_id]

        # Stage 1: Working (funded at cap, before delivery).
        view1, low1, high1 = _capture_snapshot(seller_contract, index)
        at1 = view1["block"]
        funded_logs = _events(buyer_contract, "Funded", order_id, to_block=at1)
        assert len(funded_logs) == 1 and int(funded_logs[0]["args"]["amount"]) == cap
        assert not _events(buyer_contract, "Delivered", order_id, to_block=at1)
        assert not _events(buyer_contract, "Used", order_id, to_block=at1)
        assert not _events(buyer_contract, "Closed", order_id, to_block=at1)
        assert not _events(buyer_contract, "FeePaid", order_id, to_block=at1)
        assert buyer_contract.balance(buyer.address) == START - cap
        assert buyer_contract.balance(seller.address) == 0
        assert buyer_contract.balance(deployment.maintenance) == 0
        assert buyer_contract.balance(escrow_addr) == cap

        expected1 = _zero_stage(at1, _block_as_of(seller_contract, at1), working_at_most=working_at_most)
        export1 = _export_via_console_js(view1, sensitive_values=sensitive)
        _assert_export_matches_and_private(export1, view1, expected1, forbidden, block_range=(low1, high1))

        # Stage 2: Waiting (delivered with actual usage charge << cap, before buyer confirms).
        if staged:
            progress = Progress(orderId=order_id, inputUnits=ACTUAL_INPUT, outputUnits=CONFIRMED_OUTPUT, textDigest=DELIVERY_HASH)
            signed = SignedProgress(progress=progress, signature=buyer.held.sign_typed(progress, escrow_addr))
            seller_contract.deliver_use(order_id, DELIVERY_HASH, ACTUAL_INPUT, ACTUAL_OUTPUT, signed)
        else:
            seller_contract.deliver_use(order_id, DELIVERY_HASH, ACTUAL_INPUT, ACTUAL_OUTPUT)

        view2, low2, high2 = _capture_snapshot(seller_contract, index)
        at2 = view2["block"]
        delivered_logs = _events(buyer_contract, "Delivered", order_id, to_block=at2)
        used_logs = _events(buyer_contract, "Used", order_id, to_block=at2)
        assert len(delivered_logs) == 1 and len(used_logs) == 1
        review_by = int(delivered_logs[0]["args"]["reviewBy"])
        assert (int(used_logs[0]["args"]["inputUnits"]), int(used_logs[0]["args"]["outputUnits"])) == (ACTUAL_INPUT, ACTUAL_OUTPUT)
        assert int(used_logs[0]["args"]["charge"]) == actual_charge
        assert not _events(buyer_contract, "Closed", order_id, to_block=at2)
        assert not _events(buyer_contract, "FeePaid", order_id, to_block=at2)
        assert buyer_contract.balance(buyer.address) == START - cap
        assert buyer_contract.balance(seller.address) == 0
        assert buyer_contract.balance(deployment.maintenance) == 0
        assert buyer_contract.balance(escrow_addr) == cap

        expected2 = _zero_stage(at2, _block_as_of(seller_contract, at2), waiting_net=seller_net, claim_from=review_by)
        export2 = _export_via_console_js(view2, sensitive_values=sensitive)
        _assert_export_matches_and_private(export2, view2, expected2, forbidden, block_range=(low2, high2))

        # Stage 3: Settled (buyer confirms; unused difference refunded to buyer, never counted as seller income).
        buyer.close_order(buyer_contract, "confirm", order_id)

        closed_logs = _events(buyer_contract, "Closed", order_id)
        fee_logs = _events(buyer_contract, "FeePaid", order_id)
        assert len(closed_logs) == 1 and len(fee_logs) == 1
        assert int(closed_logs[0]["args"]["state"]) == SETTLED
        assert int(closed_logs[0]["args"]["toBuyer"]) == buyer_refund
        assert int(closed_logs[0]["args"]["toSeller"]) == seller_net
        assert int(fee_logs[0]["args"]["gross"]) == actual_charge
        assert int(fee_logs[0]["args"]["fee"]) == fee
        assert buyer_contract.balance(buyer.address) == START - actual_charge
        assert buyer_contract.balance(seller.address) == seller_net
        assert buyer_contract.balance(deployment.maintenance) == fee
        assert buyer_contract.balance(escrow_addr) == 0
        assert buyer_contract.w3.eth.get_transaction_count(buyer.address) == 3  # approve, fund, confirm

        # Incremental index, repeated read, and fresh index must all agree without double-counting.
        for reader in (index, index, Income(seller_contract, seller.address)):
            view3, low3, high3 = _capture_snapshot(seller_contract, reader)
            at3 = view3["block"]
            expected3 = {
                "block": at3,
                "as_of": _block_as_of(seller_contract, at3),
                "earned": {
                    "net": str(seller_net),
                    "last_day": str(seller_net),
                    "fee": str(fee),
                    "kept": "0",
                    "orders": 1,
                    "rejected": 0,
                    "refunded": 0,
                },
                "waiting": {"orders": 0, "net": "0", "claim_from": None},
                "working": {"orders": 0, "at_most": "0"},
            }
            export3 = _export_via_console_js(view3, sensitive_values=sensitive)
            _assert_export_matches_and_private(export3, view3, expected3, forbidden, block_range=(low3, high3))
    finally:
        buyer.close()
