"""Independent reconciliation tests for min-unit rounding, partial/full refunds, and mixed ledgers.

Covers exact Solidity integer math (`PeerComputeEscrow` / `PeerComputeMarket`) across:
- Minimum pricing unit (`1` micro-unit) and 1% floor-fee boundaries on both Market and Direct.
- Per-order fee sums strictly differing from combined-gross `floor(sum * 100 / 10000)`.
- Partial refunds (`reject`, where odd units go to buyer: `toBuyer = amount - amount // 2`,
  and `FeePaid` is omitted when seller `gross == 0`) plus full refunds (`refund`) on both contracts.
- Raw `Funded` / `Closed` / `FeePaid` events, balance conservation (`sum(deltas) == 0`),
  bracketed `Income.view()` (`low <= block <= high`), and unmodified `console.js` export with
  exact `as_of_unix` / `as_of_iso` and recursive allowlist / sentinel redaction checks.
"""

from datetime import datetime, timezone

from conftest import START
from test_income_export_ledger import (
    REFUNDED,
    REJECTED,
    SETTLED,
    _advance,
    _assert_export_matches_and_private,
    _capture_snapshot,
    _export_via_console_js,
    _floor_fee,
    _forbidden_list,
    _reconcile_chain_events,
    _WalletBuyer,
)

from peercompute import devchain
from peercompute.chain import Chain
from peercompute.income import Income
from peercompute.local import load_or_create_key

MARKET_BOUNDARY_AMOUNTS = (1, 2, 50, 99, 100, 101, 199, 200, 201, 299, 300)
MARKET_REJECT_AMOUNTS = (1, 199, 200, 201, 399, 400)
DIRECT_REJECT_AMOUNTS = (1, 199, 200, 201)
FULL_REFUND_AMOUNTS = (1, 250)


def _expected_outcome(amount: int, fee_bps: int, action: str) -> dict:
    """Independently compute exact Solidity integer outcomes for confirm / reject / refund."""
    if action == "confirm":
        state, to_buyer = SETTLED, 0
    elif action == "reject":
        state, to_buyer = REJECTED, amount - (amount // 2)
    elif action == "refund":
        state, to_buyer = REFUNDED, amount
    else:
        raise AssertionError(f"unsupported action: {action}")

    gross = amount - to_buyer
    fee = _floor_fee(gross, fee_bps)
    to_seller = gross - fee
    assert to_buyer + to_seller + fee == amount
    return {
        "amount": amount,
        "fee_bps": fee_bps,
        "action": action,
        "state": state,
        "gross": gross,
        "fee": fee,
        "to_buyer": to_buyer,
        "to_seller": to_seller,
        "expect_fee_event": fee_bps > 0 and gross > 0,
    }


def _assert_order_events_exact(
    contract: Chain,
    deployment,
    order_id: str,
    exp: dict,
    *,
    at_block: int,
) -> None:
    """Assert raw Funded / Closed / FeePaid logs match independent expectations for one order."""
    events = contract.escrow.events
    funded = list(events.Funded.get_logs(argument_filters={"orderId": order_id}, from_block=0, to_block=at_block))
    closed = list(events.Closed.get_logs(argument_filters={"orderId": order_id}, from_block=0, to_block=at_block))

    assert len(funded) == 1, f"expected 1 Funded log for {order_id}, got {len(funded)}"
    assert int(funded[0]["args"]["amount"]) == exp["amount"]

    assert len(closed) == 1, f"expected 1 Closed log for {order_id}, got {len(closed)}"
    c_args = closed[0]["args"]
    assert int(c_args["state"]) == exp["state"]
    assert int(c_args["toBuyer"]) == exp["to_buyer"]
    assert int(c_args["toSeller"]) == exp["to_seller"]

    if exp["fee_bps"]:
        fee_logs = list(
            events.FeePaid.get_logs(argument_filters={"orderId": order_id}, from_block=0, to_block=at_block),
        )
        if exp["expect_fee_event"]:
            assert len(fee_logs) == 1, (
                f"expected 1 FeePaid log for gross={exp['gross']} amount={exp['amount']}, got {len(fee_logs)}"
            )
            f_args = fee_logs[0]["args"]
            assert f_args["maintenance"] == deployment.maintenance
            assert int(f_args["gross"]) == exp["gross"]
            assert int(f_args["fee"]) == exp["fee"]
        else:
            assert fee_logs == [], (
                f"FeePaid must be absent when gross==0 (amount={exp['amount']}, action={exp['action']})"
            )

    # Per-order conservation of funds.
    assert int(c_args["toBuyer"]) + int(c_args["toSeller"]) + exp["fee"] == int(funded[0]["args"]["amount"])


def _assert_balance_conservation(
    chain: Chain,
    deployment,
    buyer_addr: str,
    seller_addr: str,
    records: list[dict],
) -> None:
    """Verify exact final balances and zero-sum balance deltas across all accounts."""
    total_to_buyer = sum(r["to_buyer"] for r in records)
    total_amount = sum(r["amount"] for r in records)
    total_seller = sum(r["to_seller"] for r in records)
    total_fee = sum(r["fee"] for r in records)

    buyer_bal = chain.balance(buyer_addr)
    seller_bal = chain.balance(seller_addr)
    maint_bal = chain.balance(deployment.maintenance)
    market_escrow_bal = chain.balance(deployment.market)
    direct_escrow_bal = chain.balance(deployment.escrow)

    buyer_delta = buyer_bal - START
    seller_delta = seller_bal - 0
    maint_delta = maint_bal - 0
    market_escrow_delta = market_escrow_bal - 0
    direct_escrow_delta = direct_escrow_bal - 0

    assert buyer_delta == total_to_buyer - total_amount
    assert seller_delta == total_seller
    assert maint_delta == total_fee
    assert market_escrow_delta == 0
    assert direct_escrow_delta == 0
    assert buyer_delta + seller_delta + maint_delta + market_escrow_delta + direct_escrow_delta == 0


def _assert_snapshot_and_export(
    seller_chain: Chain,
    deployment,
    seller_addr: str,
    buyer_addr: str,
    order_ids: list[str],
    records: list[tuple[Chain, str, dict]],
    expected_earned: dict,
) -> None:
    """Verify every order's raw logs, bracketed Income.view(), and console.js export."""
    forbidden = _forbidden_list(deployment, [seller_addr, buyer_addr], order_ids)
    sensitive = [seller_addr, buyer_addr, *order_ids]

    index = Income(seller_chain, seller_addr)
    view, low, high = _capture_snapshot(seller_chain, index)
    at_block = view["block"]

    for contract, oid, exp in records:
        _assert_order_events_exact(contract, deployment, oid, exp, at_block=at_block)

    expected = _reconcile_chain_events(seller_chain, seller_addr, at_block=at_block)
    assert expected["earned"] == expected_earned
    assert expected["waiting"] == {"orders": 0, "net": "0", "claim_from": None}
    assert expected["working"] == {"orders": 0, "at_most": "0"}

    exported = _export_via_console_js(view, sensitive_values=sensitive)
    _assert_export_matches_and_private(exported, view, expected, forbidden, block_range=(low, high))

    # Explicitly assert snapshot timestamp fields match the exact block timestamp.
    block_ts = int(seller_chain.w3.eth.get_block(at_block)["timestamp"])
    expected_iso = datetime.fromtimestamp(block_ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    snap = exported["downloaded"]["snapshot"]
    assert snap == {"as_of_unix": block_ts, "as_of_iso": expected_iso, "block": at_block}


def _execute_order(buyer: _WalletBuyer, contract: Chain, seller_key, amount: int, action: str) -> tuple[str, dict]:
    oid, _ = buyer.pay_order(contract, seller_key, amount)
    if action == "refund":
        _advance(contract, 65)
        buyer.close_order(contract, "refund", oid)
    else:
        buyer.deliver_order(contract, seller_key, oid)
        buyer.close_order(contract, action, oid)
    return oid, _expected_outcome(amount, contract.fee_bps, action)


def test_min_unit_and_rounding_boundaries_market_and_direct_reconcile_export(rpc, tmp_path):
    """Min-unit (`1`) and 1% fee boundaries on Market vs Direct (0%) prove per-order != combined floor."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    records: list[tuple[Chain, str, dict]] = []
    order_ids: list[str] = []
    try:
        for amount in MARKET_BOUNDARY_AMOUNTS:
            oid, exp = _execute_order(buyer, buyer.market, seller, amount, "confirm")
            records.append((buyer.market, oid, exp))
            order_ids.append(oid)

        for amount in MARKET_BOUNDARY_AMOUNTS:
            oid, exp = _execute_order(buyer, buyer.direct, seller, amount, "confirm")
            records.append((buyer.direct, oid, exp))
            order_ids.append(oid)

        market_exps = [exp for _, _, exp in records if exp["fee_bps"] == 100]
        direct_exps = [exp for _, _, exp in records if exp["fee_bps"] == 0]
        market_gross = sum(e["gross"] for e in market_exps)
        per_order_fee_sum = sum(e["fee"] for e in market_exps)
        combined_gross_fee = _floor_fee(market_gross, 100)

        assert market_gross == 1_552
        assert per_order_fee_sum == 12
        assert combined_gross_fee == 15
        assert per_order_fee_sum != combined_gross_fee
        assert sum(e["fee"] for e in direct_exps) == 0

        # Confirm individual boundary pairs directly.
        by_market_amt = {e["amount"]: e["fee"] for e in market_exps}
        assert by_market_amt == {
            1: 0, 2: 0, 50: 0, 99: 0,
            100: 1, 101: 1, 199: 1,
            200: 2, 201: 2, 299: 2,
            300: 3,
        }

        all_exps = [exp for _, _, exp in records]
        expected_net = sum(e["to_seller"] for e in all_exps)
        assert expected_net == 1_540 + 1_552 == 3_092

        seller_market = Chain(rpc, deployment, seller).market()
        _assert_balance_conservation(seller_market, deployment, buyer.address, seller.address, all_exps)
        _assert_snapshot_and_export(
            seller_market,
            deployment,
            seller.address,
            buyer.address,
            order_ids,
            records,
            {
                "net": "3092",
                "last_day": "3092",
                "fee": "12",
                "kept": "0",
                "orders": 22,
                "rejected": 0,
                "refunded": 0,
            },
        )
    finally:
        buyer.close()


def test_partial_and_full_refunds_market_and_direct_reconcile_export(rpc, tmp_path):
    """Partial refunds (`reject`) across odd/boundary amounts and full refunds (`refund`) on Market & Direct."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    records: list[tuple[Chain, str, dict]] = []
    order_ids: list[str] = []
    try:
        for amount in MARKET_REJECT_AMOUNTS:
            oid, exp = _execute_order(buyer, buyer.market, seller, amount, "reject")
            records.append((buyer.market, oid, exp))
            order_ids.append(oid)

        for amount in DIRECT_REJECT_AMOUNTS:
            oid, exp = _execute_order(buyer, buyer.direct, seller, amount, "reject")
            records.append((buyer.direct, oid, exp))
            order_ids.append(oid)

        for amount in FULL_REFUND_AMOUNTS:
            oid_m, exp_m = _execute_order(buyer, buyer.market, seller, amount, "refund")
            records.append((buyer.market, oid_m, exp_m))
            order_ids.append(oid_m)

            oid_d, exp_d = _execute_order(buyer, buyer.direct, seller, amount, "refund")
            records.append((buyer.direct, oid_d, exp_d))
            order_ids.append(oid_d)

        mkt_reject = [e for _, _, e in records if e["fee_bps"] == 100 and e["action"] == "reject"]
        mkt_reject_gross = sum(e["gross"] for e in mkt_reject)
        mkt_reject_fee = sum(e["fee"] for e in mkt_reject)
        assert mkt_reject_gross == 698
        assert mkt_reject_fee == 5
        assert mkt_reject_fee != _floor_fee(mkt_reject_gross, 100)  # 5 != 6

        # Explicitly check odd-unit buyer preference and FeePaid omission when gross==0.
        by_mkt_rej = {e["amount"]: (e["to_buyer"], e["gross"], e["fee"], e["to_seller"], e["expect_fee_event"]) for e in mkt_reject}
        assert by_mkt_rej == {
            1: (1, 0, 0, 0, False),
            199: (100, 99, 0, 99, True),
            200: (100, 100, 1, 99, True),
            201: (101, 100, 1, 99, True),
            399: (200, 199, 1, 198, True),
            400: (200, 200, 2, 198, True),
        }

        dir_reject = [e for _, _, e in records if e["fee_bps"] == 0 and e["action"] == "reject"]
        assert {e["amount"]: (e["to_buyer"], e["to_seller"], e["fee"]) for e in dir_reject} == {
            1: (1, 0, 0),
            199: (100, 99, 0),
            200: (100, 100, 0),
            201: (101, 100, 0),
        }

        all_exps = [exp for _, _, exp in records]
        assert sum(e["to_seller"] for e in all_exps) == 693 + 299 == 992
        assert sum(e["fee"] for e in all_exps) == 5

        seller_base = Chain(rpc, deployment, seller)
        _assert_balance_conservation(seller_base.market(), deployment, buyer.address, seller.address, all_exps)
        expected_earned = {
            "net": "992",
            "last_day": "992",
            "fee": "5",
            "kept": "0",
            "orders": 0,
            "rejected": 10,
            "refunded": 4,
        }
        # Reading from either market or direct entry point must produce the exact same reconciled ledger.
        for seller_chain in (seller_base.market(), seller_base.direct()):
            _assert_snapshot_and_export(
                seller_chain,
                deployment,
                seller.address,
                buyer.address,
                order_ids,
                records,
                expected_earned,
            )
    finally:
        buyer.close()


def test_mixed_market_and_direct_settled_rejected_refunded_ledger_export(rpc, tmp_path):
    """Combined ledger with settled, partially refunded, and fully refunded orders on Market and Direct."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    records: list[tuple[Chain, str, dict]] = []
    order_ids: list[str] = []
    plan = (
        (buyer.market, 1, "confirm"),    # fee 0, net 1
        (buyer.market, 99, "confirm"),   # fee 0, net 99
        (buyer.market, 100, "confirm"),  # fee 1, net 99
        (buyer.market, 1, "reject"),     # buyer 1, gross 0, fee 0, net 0, no FeePaid
        (buyer.market, 201, "reject"),   # buyer 101, gross 100, fee 1, net 99
        (buyer.market, 199, "refund"),   # buyer 199, fee 0, net 0, no FeePaid
        (buyer.direct, 1, "confirm"),    # fee 0, net 1
        (buyer.direct, 100, "confirm"),  # fee 0, net 100
        (buyer.direct, 199, "reject"),   # buyer 100, gross 99, fee 0, net 99
        (buyer.direct, 1, "refund"),     # buyer 1, fee 0, net 0
    )
    try:
        for contract, amount, action in plan:
            oid, exp = _execute_order(buyer, contract, seller, amount, action)
            records.append((contract, oid, exp))
            order_ids.append(oid)

        all_exps = [exp for _, _, exp in records]
        mkt_gross = sum(e["gross"] for e in all_exps if e["fee_bps"] == 100)
        mkt_fee = sum(e["fee"] for e in all_exps if e["fee_bps"] == 100)
        assert mkt_gross == 1 + 99 + 100 + 0 + 100 + 0 == 300
        assert mkt_fee == 2  # per-order (0+0+1+0+1+0) vs combined floor (300 // 100 = 3)
        assert mkt_fee != _floor_fee(mkt_gross, 100)
        assert sum(e["to_seller"] for e in all_exps) == 1 + 99 + 99 + 0 + 99 + 0 + 1 + 100 + 99 + 0 == 498

        seller_market = Chain(rpc, deployment, seller).market()
        _assert_balance_conservation(seller_market, deployment, buyer.address, seller.address, all_exps)
        _assert_snapshot_and_export(
            seller_market,
            deployment,
            seller.address,
            buyer.address,
            order_ids,
            records,
            {
                "net": "498",
                "last_day": "498",
                "fee": "2",
                "kept": "0",
                "orders": 5,
                "rejected": 3,
                "refunded": 2,
            },
        )
    finally:
        buyer.close()
