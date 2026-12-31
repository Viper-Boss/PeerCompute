"""Reorg and same-height replacement-block reconciliation tests for `Income` and `console.js` export.

Locks Anvil to pure automine (no interval mining) and exercises `evm_snapshot` / `evm_revert`
(remembering that Anvil consumes each snapshot on `evm_revert`) across:
1. Multi-block Fork A replaced by Fork B on top of a mixed Market/Direct baseline, verifying
   immediate post-revert rollback, zero Fork A residue or double-counting, incremental == fresh
   `Income.view()`, per-order vs combined 1% floor fee sum, zero-sum balance conservation, and
   unmodified `console.js` export with strict allowlist and sentinel privacy redaction.
2. Same-height block-hash replacement for one Market order (odd amount `25_199`):
   - At `H0+1` (`Funded` state): `refund` replaced directly by `deliver` (no intermediate read).
   - At `H1+1` (`Delivered` state): `confirm` (Fork A) reverted to `H1`, replaced by `reject`
     (Fork B), then replaced directly by `claim` after `reviewBy` (Fork C, no intermediate read),
     yielding three distinct block hashes at exact height `H1+1`.
   (Per `PeerComputeEscrow.sol`, `refund()` is only callable in `State.Funded`; once `Delivered`,
   the valid terminal transitions are `confirm`, `reject`, and `claim` after `reviewBy`.)
"""

from datetime import datetime, timezone

from conftest import START
from test_income_export_ledger import (
    _assert_export_matches_and_private,
    _capture_snapshot,
    _export_via_console_js,
    _floor_fee,
    _forbidden_list,
    _reconcile_chain_events,
    _WalletBuyer,
)
from test_ledger_day_boundary_export import _lock_manual_clock, _mine_at, _set_next_timestamp
from test_ledger_rounding_export import (
    _assert_balance_conservation,
    _assert_order_events_exact,
    _expected_outcome,
)

from peercompute import devchain
from peercompute.chain import Chain
from peercompute.income import Income
from peercompute.local import load_or_create_key


def _snapshot(chain: Chain) -> str:
    resp = chain.w3.provider.make_request("evm_snapshot", [])
    assert "error" not in resp, f"evm_snapshot failed: {resp['error']}"
    snap_id = resp["result"]
    assert isinstance(snap_id, str) and snap_id
    return snap_id


def _revert(chain: Chain, snap_id: str) -> None:
    resp = chain.w3.provider.make_request("evm_revert", [snap_id])
    assert "error" not in resp, f"evm_revert({snap_id}) failed: {resp['error']}"
    assert resp["result"] is True, f"evm_revert({snap_id}) returned {resp['result']!r}"


def _block_hash(chain: Chain, block_num: int) -> str:
    return "0x" + bytes(chain.w3.eth.get_block(block_num)["hash"]).hex()


def _block_ts(chain: Chain, block_num: int) -> int:
    return int(chain.w3.eth.get_block(block_num)["timestamp"])


def _send_close_with_gas(chain: Chain, action: str, order_id: str, *, gas: int = 300_000) -> str:
    """Build, sign, and broadcast a close tx with explicit gas so `evm_setNextBlockTimestamp` works without mining."""
    call = chain.escrow.functions[action](order_id)
    w3 = chain.w3
    base_fee = int(w3.eth.get_block("latest")["baseFeePerGas"])
    priority = w3.eth.max_priority_fee
    sender = chain.account.address
    tx = call.build_transaction({
        "chainId": w3.eth.chain_id,
        "from": sender,
        "nonce": w3.eth.get_transaction_count(sender, "pending"),
        "gas": gas,
        "maxPriorityFeePerGas": priority,
        "maxFeePerGas": base_fee * 2 + priority,
    })
    raw = chain.account.sign_transaction(tx).raw_transaction
    tx_hash = w3.eth.send_raw_transaction(raw)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    assert receipt["status"] == 1, f"{action} tx reverted"
    return "0x" + bytes(tx_hash).hex()


def _execute_settled_order(
    buyer: _WalletBuyer,
    contract: Chain,
    seller_key,
    amount: int,
    action: str,
) -> tuple[str, dict]:
    oid, _ = buyer.pay_order(contract, seller_key, amount)
    if action == "refund":
        deliver_by = int(contract.order(oid).deliver_by)
        _mine_at(contract, deliver_by + 5)
        buyer.close_order(contract, "refund", oid)
    else:
        buyer.deliver_order(contract, seller_key, oid)
        buyer.close_order(contract, action, oid)
    return oid, _expected_outcome(amount, contract.fee_bps, action)


def _assert_no_order_logs(contract: Chain, order_id: str, *, at_block: int) -> None:
    events = contract.escrow.events
    names = ("Funded", "Delivered", "Closed", *(("FeePaid",) if contract.fee_bps else ()))
    for name in names:
        logs = list(events[name].get_logs(argument_filters={"orderId": order_id}, from_block=0, to_block=at_block))
        assert logs == [], f"reorged order {order_id} leaked {len(logs)} {name} log(s)"


def _assert_open_balance_conservation(
    chain: Chain,
    deployment,
    buyer_addr: str,
    seller_addr: str,
    *,
    market_locked: int,
    direct_locked: int = 0,
) -> None:
    buyer_delta = chain.balance(buyer_addr) - START
    seller_delta = chain.balance(seller_addr)
    maint_delta = chain.balance(deployment.maintenance)
    market_delta = chain.balance(deployment.market)
    direct_delta = chain.balance(deployment.escrow)

    assert market_delta == market_locked
    assert direct_delta == direct_locked
    assert seller_delta == 0
    assert maint_delta == 0
    assert buyer_delta == -(market_locked + direct_locked)
    assert buyer_delta + seller_delta + maint_delta + market_delta + direct_delta == 0


def _verify_reconciled_export(
    seller_chain: Chain,
    incremental: Income,
    deployment,
    seller_addr: str,
    buyer_addr: str,
    sensitive_orders: list[str],
    live_records: list[tuple[Chain, str, dict]],
    *,
    expected_block: int,
    expected_as_of: int,
    expected_earned: dict,
    expected_waiting: dict,
    expected_working: dict,
    expected_rollbacks: int,
    gone_records: list[tuple[Chain, str]] = (),
) -> dict:
    """Assert incremental == fresh `Income.view()`, raw logs, exact block/as_of, and `console.js` export."""
    forbidden = _forbidden_list(deployment, [seller_addr, buyer_addr], sensitive_orders)
    sensitive = [seller_addr, buyer_addr, *sensitive_orders]

    views = []
    for reader in (incremental, Income(seller_chain, seller_addr)):
        view, low, high = _capture_snapshot(seller_chain, reader)
        assert low == view["block"] == high == expected_block, (
            f"expected exact block {expected_block}, got bracket [{low}, {view['block']}, {high}]"
        )
        assert view["as_of"] == expected_as_of, f"expected as_of {expected_as_of}, got {view['as_of']}"

        for contract, oid, exp in live_records:
            _assert_order_events_exact(contract, deployment, oid, exp, at_block=expected_block)
        for contract, oid in gone_records:
            _assert_no_order_logs(contract, oid, at_block=expected_block)

        expected = _reconcile_chain_events(seller_chain, seller_addr, at_block=expected_block)
        assert expected["earned"] == expected_earned
        assert expected["waiting"] == expected_waiting
        assert expected["working"] == expected_working

        exported = _export_via_console_js(view, sensitive_values=sensitive)
        _assert_export_matches_and_private(exported, view, expected, forbidden, block_range=(low, high))

        expected_iso = datetime.fromtimestamp(expected_as_of, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        assert exported["downloaded"]["snapshot"] == {
            "as_of_unix": expected_as_of,
            "as_of_iso": expected_iso,
            "block": expected_block,
        }
        views.append(view)

    assert incremental.rollbacks == expected_rollbacks
    assert views[0] == views[1], "incremental and fresh Income views diverged across all fields"
    return views[0]


def test_income_reorg_fork_a_replaced_by_fork_b_orders_and_export(rpc, tmp_path):
    """Multi-block Fork A is reverted cleanly and replaced by Fork B without stale income or double-counting."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    try:
        seller_market = Chain(rpc, deployment, seller).market()
        _lock_manual_clock(seller_market)
        index = Income(seller_market, seller.address)

        empty_waiting = {"orders": 0, "net": "0", "claim_from": None}
        empty_working = {"orders": 0, "at_most": "0"}

        # Pre-snapshot baseline: Market settled 10_199 (fee=101, net=10_098) + Direct settled 2_003.
        base_records: list[tuple[Chain, str, dict]] = []
        base_ids: list[str] = []
        for contract, amount, action in (
            (buyer.market, 10_199, "confirm"),
            (buyer.direct, 2_003, "confirm"),
        ):
            oid, exp = _execute_settled_order(buyer, contract, seller, amount, action)
            base_records.append((contract, oid, exp))
            base_ids.append(oid)

        base_block = seller_market.height()
        base_hash = _block_hash(seller_market, base_block)
        base_as_of = _block_ts(seller_market, base_block)
        base_earned = {
            "net": "12101",
            "last_day": "12101",
            "fee": "101",
            "kept": "0",
            "orders": 2,
            "rejected": 0,
            "refunded": 0,
        }
        _assert_balance_conservation(
            seller_market, deployment, buyer.address, seller.address, [e for _, _, e in base_records],
        )
        base_view = _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            base_ids, base_records,
            expected_block=base_block, expected_as_of=base_as_of,
            expected_earned=base_earned, expected_waiting=empty_waiting, expected_working=empty_working,
            expected_rollbacks=0,
        )

        snap1 = _snapshot(seller_market)

        # Fork A: Market settled 50_350 (fee=503, net=49_847) + Direct settled 8_005.
        fork_a_records: list[tuple[Chain, str, dict]] = []
        fork_a_ids: list[str] = []
        for contract, amount, action in (
            (buyer.market, 50_350, "confirm"),
            (buyer.direct, 8_005, "confirm"),
        ):
            oid, exp = _execute_settled_order(buyer, contract, seller, amount, action)
            fork_a_records.append((contract, oid, exp))
            fork_a_ids.append(oid)

        fork_a_block = seller_market.height()
        assert fork_a_block > base_block
        fork_a_as_of = _block_ts(seller_market, fork_a_block)
        all_a = base_records + fork_a_records
        _assert_balance_conservation(
            seller_market, deployment, buyer.address, seller.address, [e for _, _, e in all_a],
        )
        _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            base_ids + fork_a_ids, all_a,
            expected_block=fork_a_block, expected_as_of=fork_a_as_of,
            expected_earned={
                "net": "69953",
                "last_day": "69953",
                "fee": "604",
                "kept": "0",
                "orders": 4,
                "rejected": 0,
                "refunded": 0,
            },
            expected_waiting=empty_waiting, expected_working=empty_working,
            expected_rollbacks=0,
        )

        # Revert to snap1: immediate read must match pre-snapshot baseline with Fork A 100% gone.
        _revert(seller_market, snap1)
        assert seller_market.height() == base_block
        assert _block_hash(seller_market, base_block) == base_hash
        gone_a = [(c, oid) for c, oid, _ in fork_a_records]
        _assert_balance_conservation(
            seller_market, deployment, buyer.address, seller.address, [e for _, _, e in base_records],
        )
        reverted_view = _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            base_ids + fork_a_ids, base_records,
            expected_block=base_block, expected_as_of=base_as_of,
            expected_earned=base_earned, expected_waiting=empty_waiting, expected_working=empty_working,
            expected_rollbacks=1,
            gone_records=gone_a,
        )
        assert reverted_view == base_view

        # Fork B (replacement blocks on top of snap1):
        # - Market confirm 30_299 (fee=302, net=29_997)
        # - Market reject  20_201 (toBuyer=10_101, gross=10_100, fee=101, toSeller=9_999)
        # - Direct refund   4_444 (toBuyer=4_444, gross=0, fee=0, toSeller=0)
        fork_b_records: list[tuple[Chain, str, dict]] = []
        fork_b_ids: list[str] = []
        for contract, amount, action in (
            (buyer.market, 30_299, "confirm"),
            (buyer.market, 20_201, "reject"),
            (buyer.direct, 4_444, "refund"),
        ):
            oid, exp = _execute_settled_order(buyer, contract, seller, amount, action)
            fork_b_records.append((contract, oid, exp))
            fork_b_ids.append(oid)

        fork_b_block = seller_market.height()
        assert fork_b_block > base_block
        fork_b_as_of = _block_ts(seller_market, fork_b_block)

        all_b = base_records + fork_b_records
        all_b_exps = [e for _, _, e in all_b]
        mkt_gross = sum(e["gross"] for e in all_b_exps if e["fee_bps"] == 100)
        mkt_fee = sum(e["fee"] for e in all_b_exps if e["fee_bps"] == 100)
        assert mkt_gross == 10_199 + 30_299 + 10_100 == 50_598
        assert mkt_fee == 101 + 302 + 101 == 504
        assert mkt_fee != _floor_fee(mkt_gross, 100)  # 504 != 505
        assert sum(e["fee"] for e in all_b_exps if e["fee_bps"] == 0) == 0

        _assert_balance_conservation(seller_market, deployment, buyer.address, seller.address, all_b_exps)
        _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            base_ids + fork_a_ids + fork_b_ids, all_b,
            expected_block=fork_b_block, expected_as_of=fork_b_as_of,
            expected_earned={
                "net": "52097",
                "last_day": "52097",
                "fee": "504",
                "kept": "0",
                "orders": 3,
                "rejected": 1,
                "refunded": 1,
            },
            expected_waiting=empty_waiting, expected_working=empty_working,
            expected_rollbacks=1,
            gone_records=gone_a,
        )
    finally:
        buyer.close()


def test_income_reorg_same_height_confirm_reject_refund_export(rpc, tmp_path):
    """Same-height block-hash replacements across `refund`/`deliver` (H0+1) and `confirm`/`reject`/`claim` (H1+1)."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    try:
        seller_market = Chain(rpc, deployment, seller).market()
        _lock_manual_clock(seller_market)
        index = Income(seller_market, seller.address)

        empty_earned = {
            "net": "0", "last_day": "0", "fee": "0", "kept": "0",
            "orders": 0, "rejected": 0, "refunded": 0,
        }
        empty_waiting = {"orders": 0, "net": "0", "claim_from": None}
        empty_working = {"orders": 0, "at_most": "0"}

        # Pre-snapshot Funded Market order (odd amount 25_199 -> fee=251, net=24_948 if settled).
        oid, _ = buyer.pay_order(buyer.market, seller, 25_199)
        h0 = seller_market.height()
        h0_as_of = _block_ts(seller_market, h0)
        deliver_by = int(buyer.market.order(oid).deliver_by)

        _assert_open_balance_conservation(
            seller_market, deployment, buyer.address, seller.address, market_locked=25_199,
        )
        _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            [oid], [],
            expected_block=h0, expected_as_of=h0_as_of,
            expected_earned=empty_earned, expected_waiting=empty_waiting,
            expected_working={"orders": 1, "at_most": "24948"},
            expected_rollbacks=0,
        )

        # Stage 1 (Funded height H0): Fork R executes `refund` at H0+1, then revert directly
        # and execute `deliver` at exact same height H0+1 with no intermediate read.
        snap_funded = _snapshot(seller_market)
        _set_next_timestamp(buyer.market, deliver_by + 5)
        seller_market.close("refund", oid)
        h_refund_num = seller_market.height()
        assert h_refund_num == h0 + 1
        h_refund_hash = _block_hash(seller_market, h_refund_num)
        refund_exp = _expected_outcome(25_199, 100, "refund")
        assert (refund_exp["to_buyer"], refund_exp["gross"], refund_exp["fee"], refund_exp["to_seller"]) == (25_199, 0, 0, 0)
        _assert_balance_conservation(seller_market, deployment, buyer.address, seller.address, [refund_exp])
        _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            [oid], [(buyer.market, oid, refund_exp)],
            expected_block=h0 + 1, expected_as_of=_block_ts(seller_market, h0 + 1),
            expected_earned={**empty_earned, "refunded": 1},
            expected_waiting=empty_waiting, expected_working=empty_working,
            expected_rollbacks=0,
        )

        _revert(seller_market, snap_funded)
        buyer.deliver_order(buyer.market, seller, oid)
        h1 = seller_market.height()
        assert h1 == h0 + 1
        h1_hash = _block_hash(seller_market, h1)
        assert h1_hash != h_refund_hash, "expected distinct block hash at H0+1 for deliver vs refund"
        h1_as_of = _block_ts(seller_market, h1)
        review_by = int(buyer.market.order(oid).review_by)
        waiting_view = {"orders": 1, "net": "24948", "claim_from": review_by}

        _assert_open_balance_conservation(
            seller_market, deployment, buyer.address, seller.address, market_locked=25_199,
        )
        delivered_view = _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            [oid], [],
            expected_block=h1, expected_as_of=h1_as_of,
            expected_earned=empty_earned, expected_waiting=waiting_view, expected_working=empty_working,
            expected_rollbacks=1,
        )

        # Stage 2 (Delivered height H1): three distinct terminal outcomes at exact same height H1+1.
        # Fork A at H1+1: confirm (fee=251, net=24_948).
        snap_a = _snapshot(seller_market)
        buyer.close_order(buyer.market, "confirm", oid)
        assert seller_market.height() == h1 + 1
        hash_a = _block_hash(seller_market, h1 + 1)
        confirm_exp = _expected_outcome(25_199, 100, "confirm")
        assert (confirm_exp["fee"], confirm_exp["to_seller"]) == (251, 24_948)
        _assert_balance_conservation(seller_market, deployment, buyer.address, seller.address, [confirm_exp])
        _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            [oid], [(buyer.market, oid, confirm_exp)],
            expected_block=h1 + 1, expected_as_of=_block_ts(seller_market, h1 + 1),
            expected_earned={
                "net": "24948", "last_day": "24948", "fee": "251", "kept": "0",
                "orders": 1, "rejected": 0, "refunded": 0,
            },
            expected_waiting=empty_waiting, expected_working=empty_working,
            expected_rollbacks=1,
        )

        # Revert to H1 and verify immediate rollback before taking fresh snap_b.
        _revert(seller_market, snap_a)
        assert seller_market.height() == h1
        assert _block_hash(seller_market, h1) == h1_hash
        _assert_open_balance_conservation(
            seller_market, deployment, buyer.address, seller.address, market_locked=25_199,
        )
        reverted_delivered = _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            [oid], [],
            expected_block=h1, expected_as_of=h1_as_of,
            expected_earned=empty_earned, expected_waiting=waiting_view, expected_working=empty_working,
            expected_rollbacks=2,
        )
        assert reverted_delivered == delivered_view

        # Fork B at replacement height H1+1: reject (toBuyer=12_600, gross=12_599, fee=125, toSeller=12_474).
        snap_b = _snapshot(seller_market)
        buyer.close_order(buyer.market, "reject", oid)
        assert seller_market.height() == h1 + 1
        hash_b = _block_hash(seller_market, h1 + 1)
        assert hash_b != hash_a, "expected distinct block hash at H1+1 for reject vs confirm"
        reject_exp = _expected_outcome(25_199, 100, "reject")
        assert (reject_exp["to_buyer"], reject_exp["gross"], reject_exp["fee"], reject_exp["to_seller"]) == (
            12_600, 12_599, 125, 12_474,
        )
        _assert_balance_conservation(seller_market, deployment, buyer.address, seller.address, [reject_exp])
        _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            [oid], [(buyer.market, oid, reject_exp)],
            expected_block=h1 + 1, expected_as_of=_block_ts(seller_market, h1 + 1),
            expected_earned={
                "net": "12474", "last_day": "12474", "fee": "125", "kept": "0",
                "orders": 0, "rejected": 1, "refunded": 0,
            },
            expected_waiting=empty_waiting, expected_working=empty_working,
            expected_rollbacks=2,
        )

        # Revert to H1 and replace height H1+1 DIRECTLY with `claim` at review_by + 5 (no intermediate read),
        # verifying direct same-height block-hash replacement detection increments rollbacks to 3.
        # Uses explicit gas so `eth_estimateGas` does not evaluate `block.timestamp` against pre-claim H1.
        _revert(seller_market, snap_b)
        claim_ts = review_by + 5
        _set_next_timestamp(seller_market, claim_ts)
        _send_close_with_gas(seller_market, "claim", oid)
        assert seller_market.height() == h1 + 1
        hash_c = _block_hash(seller_market, h1 + 1)
        assert hash_c not in (hash_a, hash_b), "expected three distinct block hashes at exact height H1+1"
        assert _block_ts(seller_market, h1 + 1) == claim_ts

        _assert_balance_conservation(seller_market, deployment, buyer.address, seller.address, [confirm_exp])
        _verify_reconciled_export(
            seller_market, index, deployment, seller.address, buyer.address,
            [oid], [(buyer.market, oid, confirm_exp)],
            expected_block=h1 + 1, expected_as_of=claim_ts,
            expected_earned={
                "net": "24948", "last_day": "24948", "fee": "251", "kept": "0",
                "orders": 1, "rejected": 0, "refunded": 0,
            },
            expected_waiting=empty_waiting, expected_working=empty_working,
            expected_rollbacks=3,
        )
    finally:
        buyer.close()
