"""Exact 24-hour block-timestamp boundary and refund ledger export tests.

Reuses the local Anvil chain, simulated wallet (`WalletAccount`), raw event reconciliation,
and unmodified `console.js` Node VM export helpers from `test_income_export_ledger.py` and
`test_ledger_rounding_export.py`, while locking Anvil to pure automine (no interval mining)
so every close and snapshot block lands on an exact asserted timestamp.
"""

from datetime import datetime, timezone

from test_income_export_ledger import (
    _assert_export_matches_and_private,
    _capture_snapshot,
    _export_via_console_js,
    _floor_fee,
    _forbidden_list,
    _reconcile_chain_events,
    _WalletBuyer,
)
from test_ledger_rounding_export import (
    _assert_balance_conservation,
    _assert_order_events_exact,
    _expected_outcome,
)

from peercompute import devchain
from peercompute.chain import Chain
from peercompute.income import DAY, Income
from peercompute.local import load_or_create_key


def _lock_manual_clock(chain: Chain) -> None:
    """Disable Anvil's background 1s empty blocks so every timestamp is exact and deterministic."""
    make_request = chain.w3.provider.make_request
    for method, params in (("evm_setIntervalMining", [0]), ("evm_setAutomine", [True])):
        resp = make_request(method, params)
        assert "error" not in resp, f"{method} failed: {resp['error']}"


def _set_next_timestamp(chain: Chain, timestamp: int) -> None:
    resp = chain.w3.provider.make_request("evm_setNextBlockTimestamp", [timestamp])
    assert "error" not in resp, f"evm_setNextBlockTimestamp({timestamp}) failed: {resp['error']}"


def _mine_at(chain: Chain, timestamp: int) -> int:
    """Mine one empty block at exactly `timestamp` and return its block number."""
    _set_next_timestamp(chain, timestamp)
    resp = chain.w3.provider.make_request("evm_mine", [])
    assert "error" not in resp, f"evm_mine failed: {resp['error']}"
    block = chain.w3.eth.get_block("latest")
    assert int(block["timestamp"]) == timestamp, f"expected block ts {timestamp}, got {block['timestamp']}"
    return int(block["number"])


def _close_at(
    buyer: _WalletBuyer,
    contract: Chain,
    order_id: str,
    action: str,
    timestamp: int,
) -> tuple[int, int]:
    """Close `order_id` in a block stamped with exact `timestamp`; return `(block_number, block_timestamp)`."""
    _set_next_timestamp(contract, timestamp)
    buyer.close_order(contract, action, order_id)
    logs = list(contract.escrow.events.Closed.get_logs(argument_filters={"orderId": order_id}, from_block=0, to_block="latest"))
    assert len(logs) == 1, f"expected 1 Closed log for {order_id}, got {len(logs)}"
    block_num = int(logs[0]["blockNumber"])
    block_ts = int(contract.w3.eth.get_block(block_num)["timestamp"])
    assert block_ts == timestamp, f"expected close block ts {timestamp}, got {block_ts}"
    return block_num, block_ts


def _verify_snapshot_pair(
    seller_chain: Chain,
    incremental: Income,
    deployment,
    seller_addr: str,
    buyer_addr: str,
    order_ids: list[str],
    records: list[tuple[Chain, str, dict, int, int]],
    *,
    expected_as_of: int,
    expected_earned: dict,
    expected_deltas_by_order: dict[str, int],
) -> tuple[int, dict]:
    """Verify incremental and fresh `Income.view()`, exact `as_of - close_ts` deltas, raw logs, and export."""
    forbidden = _forbidden_list(deployment, [seller_addr, buyer_addr], order_ids)
    sensitive = [seller_addr, buyer_addr, *order_ids]

    for _, oid, _, _, close_ts in records:
        assert expected_as_of - close_ts == expected_deltas_by_order[oid], (
            f"unexpected age delta for {oid}: {expected_as_of - close_ts} != {expected_deltas_by_order[oid]}"
        )

    views = []
    for reader in (incremental, Income(seller_chain, seller_addr)):
        view, low, high = _capture_snapshot(seller_chain, reader)
        assert low == view["block"] == high, f"unexpected block drift: [{low}, {view['block']}, {high}]"
        assert view["as_of"] == expected_as_of, f"expected as_of {expected_as_of}, got {view['as_of']}"
        at_block = view["block"]

        for contract, oid, exp, _, _ in records:
            _assert_order_events_exact(contract, deployment, oid, exp, at_block=at_block)

        expected = _reconcile_chain_events(seller_chain, seller_addr, at_block=at_block)
        assert expected["earned"] == expected_earned
        assert expected["waiting"] == {"orders": 0, "net": "0", "claim_from": None}
        assert expected["working"] == {"orders": 0, "at_most": "0"}

        exported = _export_via_console_js(view, sensitive_values=sensitive)
        _assert_export_matches_and_private(exported, view, expected, forbidden, block_range=(low, high))

        expected_iso = datetime.fromtimestamp(expected_as_of, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        snap = exported["downloaded"]["snapshot"]
        assert snap == {"as_of_unix": expected_as_of, "as_of_iso": expected_iso, "block": at_block}
        views.append(view)

    assert views[0] == views[1], "incremental and fresh Income views diverged"
    return views[0]["block"], views[0]


def test_day_boundary_exact_seconds_and_duplicate_timestamp_leftmost_search(rpc, tmp_path):
    """Exact -1s/0s/+1s 24h boundary across Market (1% floor) and Direct (0%), including two blocks stamped T0."""
    assert DAY == 86_400
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    try:
        seller_market = Chain(rpc, deployment, seller).market()
        _lock_manual_clock(seller_market)

        # Fund and deliver all 6 orders strictly before T0 - 1.
        plan = (
            ("mkt_before", buyer.market, 10_005),  # fee=100, net=9_905
            ("dir_before", buyer.direct, 2_003),   # fee=0,   net=2_003
            ("mkt_at_a", buyer.market, 30_199),    # fee=301, net=29_898 (Block A at T0)
            ("dir_at_b", buyer.direct, 4_007),     # fee=0,   net=4_007  (Block B at T0)
            ("mkt_after", buyer.market, 50_250),   # fee=502, net=49_748
            ("dir_after", buyer.direct, 6_011),    # fee=0,   net=6_011
        )
        prepared: dict[str, tuple[Chain, str, dict]] = {}
        order_ids: list[str] = []
        for label, contract, amount in plan:
            oid, _ = buyer.pay_order(contract, seller, amount)
            buyer.deliver_order(contract, seller, oid)
            prepared[label] = (contract, oid, _expected_outcome(amount, contract.fee_bps, "confirm"))
            order_ids.append(oid)

        latest_ts = seller_market.block_time()
        t0 = latest_ts + 100
        assert latest_ts < t0 - 1

        close_times = {
            "mkt_before": t0 - 1,
            "dir_before": t0 - 1,
            "mkt_at_a": t0,
            "dir_at_b": t0,
            "mkt_after": t0 + 1,
            "dir_after": t0 + 1,
        }
        records: list[tuple[Chain, str, dict, int, int]] = []
        closed_by_label: dict[str, tuple[int, int]] = {}
        for label, _, _ in plan:
            contract, oid, exp = prepared[label]
            block_num, block_ts = _close_at(buyer, contract, oid, "confirm", close_times[label])
            records.append((contract, oid, exp, block_num, block_ts))
            closed_by_label[label] = (block_num, block_ts)

        # Verify two distinct consecutive blocks share exact timestamp T0.
        block_a, ts_a = closed_by_label["mkt_at_a"]
        block_b, ts_b = closed_by_label["dir_at_b"]
        assert ts_a == t0 and ts_b == t0
        assert block_b == block_a + 1, f"expected consecutive blocks at T0, got {block_a} and {block_b}"

        # Per-order floor fee sum (100+301+502 = 903) strictly differs from combined floor (90_454 // 100 = 904).
        mkt_gross = 10_005 + 30_199 + 50_250
        assert mkt_gross == 90_454
        assert sum(exp["fee"] for _, _, exp, _, _ in records if exp["fee_bps"] == 100) == 903
        assert _floor_fee(mkt_gross, 100) == 904

        total_net = 9_905 + 2_003 + 29_898 + 4_007 + 49_748 + 6_011
        assert total_net == 101_572
        _assert_balance_conservation(
            seller_market, deployment, buyer.address, seller.address, [exp for _, _, exp, _, _ in records],
        )

        incremental = Income(seller_market, seller.address)
        oid_by_label = {label: oid for label, (_, oid, _) in prepared.items()}

        # Snapshot 1 at exact T0 + 86400: T0 - 1 excluded (86401s), BOTH T0 blocks included (86400s), T0 + 1 included (86399s).
        snap1_as_of = t0 + DAY
        _mine_at(seller_market, snap1_as_of)
        snap1_block, _ = _verify_snapshot_pair(
            seller_market,
            incremental,
            deployment,
            seller.address,
            buyer.address,
            order_ids,
            records,
            expected_as_of=snap1_as_of,
            expected_earned={
                "net": "101572",
                "last_day": str(29_898 + 4_007 + 49_748 + 6_011),  # 89664
                "fee": "903",
                "kept": "0",
                "orders": 6,
                "rejected": 0,
                "refunded": 0,
            },
            expected_deltas_by_order={
                oid_by_label["mkt_before"]: 86_401,
                oid_by_label["dir_before"]: 86_401,
                oid_by_label["mkt_at_a"]: 86_400,
                oid_by_label["dir_at_b"]: 86_400,
                oid_by_label["mkt_after"]: 86_399,
                oid_by_label["dir_after"]: 86_399,
            },
        )
        # Direct proof that binary search returns the leftmost block with timestamp >= T0.
        assert incremental._since(snap1_block, t0) == block_a

        # Snapshot 2 at exact T0 + 86401: BOTH T0 blocks drop out (86401s); only T0 + 1 remains (86400s).
        snap2_as_of = t0 + DAY + 1
        _mine_at(seller_market, snap2_as_of)
        _verify_snapshot_pair(
            seller_market,
            incremental,
            deployment,
            seller.address,
            buyer.address,
            order_ids,
            records,
            expected_as_of=snap2_as_of,
            expected_earned={
                "net": "101572",
                "last_day": str(49_748 + 6_011),  # 55759
                "fee": "903",
                "kept": "0",
                "orders": 6,
                "rejected": 0,
                "refunded": 0,
            },
            expected_deltas_by_order={
                oid_by_label["mkt_before"]: 86_402,
                oid_by_label["dir_before"]: 86_402,
                oid_by_label["mkt_at_a"]: 86_401,
                oid_by_label["dir_at_b"]: 86_401,
                oid_by_label["mkt_after"]: 86_400,
                oid_by_label["dir_after"]: 86_400,
            },
        )

        # Snapshot 3 at exact T0 + 86402: last_day drops to "0" while cumulative totals remain unchanged.
        snap3_as_of = t0 + DAY + 2
        _mine_at(seller_market, snap3_as_of)
        _verify_snapshot_pair(
            seller_market,
            incremental,
            deployment,
            seller.address,
            buyer.address,
            order_ids,
            records,
            expected_as_of=snap3_as_of,
            expected_earned={
                "net": "101572",
                "last_day": "0",
                "fee": "903",
                "kept": "0",
                "orders": 6,
                "rejected": 0,
                "refunded": 0,
            },
            expected_deltas_by_order={
                oid_by_label["mkt_before"]: 86_403,
                oid_by_label["dir_before"]: 86_403,
                oid_by_label["mkt_at_a"]: 86_402,
                oid_by_label["dir_at_b"]: 86_402,
                oid_by_label["mkt_after"]: 86_401,
                oid_by_label["dir_after"]: 86_401,
            },
        )
    finally:
        buyer.close()


def test_refund_and_partial_reject_day_boundary_exact_seconds_export(rpc, tmp_path):
    """Full refunds and odd-unit partial refunds (`reject`) across exact -1s/0s/+1s 24h boundary."""
    assert DAY == 86_400
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    try:
        seller_market = Chain(rpc, deployment, seller).market()
        _lock_manual_clock(seller_market)

        # Stage 1: fund the two full-refund orders at t_base (deliverBy ~ t_base + 60).
        t_base = seller_market.block_time() + 10
        _set_next_timestamp(seller_market, t_base)
        prepared: dict[str, tuple[Chain, str, dict, str]] = {}
        order_ids: list[str] = []
        max_deliver_by = 0
        for label, contract, amount in (
            ("mkt_full_before", buyer.market, 7_777),
            ("dir_full_at", buyer.direct, 3_333),
        ):
            oid, _ = buyer.pay_order(contract, seller, amount)
            max_deliver_by = max(max_deliver_by, int(contract.order(oid).deliver_by))
            prepared[label] = (contract, oid, _expected_outcome(amount, contract.fee_bps, "refund"), "refund")
            order_ids.append(oid)

        # Stage 2: jump past deliverBy, then fund and deliver the four partial-refund (`reject`) orders.
        t_reject_setup = max_deliver_by + 5
        _set_next_timestamp(seller_market, t_reject_setup)
        min_review_by = None
        for label, contract, amount in (
            ("mkt_rej_before", buyer.market, 20_399),  # toBuyer=10_200, gross=10_199, fee=101, toSeller=10_098
            ("mkt_rej_at", buyer.market, 40_201),      # toBuyer=20_101, gross=20_100, fee=201, toSeller=19_899
            ("dir_rej_after", buyer.direct, 8_005),    # toBuyer=4_003,  gross=4_002,  fee=0,   toSeller=4_002
            ("mkt_rej_min", buyer.market, 1),          # toBuyer=1,      gross=0,      fee=0,   toSeller=0 (no FeePaid)
        ):
            oid, _ = buyer.pay_order(contract, seller, amount)
            buyer.deliver_order(contract, seller, oid)
            review_by = int(contract.order(oid).review_by)
            min_review_by = review_by if min_review_by is None else min(min_review_by, review_by)
            prepared[label] = (contract, oid, _expected_outcome(amount, contract.fee_bps, "reject"), "reject")
            order_ids.append(oid)

        # Pick T1 strictly after max(deliverBy, setup_ts) and strictly before min(reviewBy).
        latest_ts = seller_market.block_time()
        t1 = max(max_deliver_by, latest_ts) + 10
        assert max_deliver_by < t1 - 1
        assert latest_ts < t1 - 1
        assert t1 + 1 <= min_review_by, f"T1+1 ({t1 + 1}) exceeds min reviewBy ({min_review_by})"

        # Verify exact odd-unit buyer-favoring splits and FeePaid omission for gross==0.
        assert (prepared["mkt_rej_before"][2]["to_buyer"], prepared["mkt_rej_before"][2]["gross"],
                prepared["mkt_rej_before"][2]["fee"], prepared["mkt_rej_before"][2]["to_seller"]) == (10_200, 10_199, 101, 10_098)
        assert (prepared["mkt_full_before"][2]["to_buyer"], prepared["mkt_full_before"][2]["to_seller"],
                prepared["mkt_full_before"][2]["expect_fee_event"]) == (7_777, 0, False)
        assert (prepared["mkt_rej_at"][2]["to_buyer"], prepared["mkt_rej_at"][2]["gross"],
                prepared["mkt_rej_at"][2]["fee"], prepared["mkt_rej_at"][2]["to_seller"]) == (20_101, 20_100, 201, 19_899)
        assert (prepared["dir_full_at"][2]["to_buyer"], prepared["dir_full_at"][2]["to_seller"],
                prepared["dir_full_at"][2]["expect_fee_event"]) == (3_333, 0, False)
        assert (prepared["dir_rej_after"][2]["to_buyer"], prepared["dir_rej_after"][2]["gross"],
                prepared["dir_rej_after"][2]["fee"], prepared["dir_rej_after"][2]["to_seller"]) == (4_003, 4_002, 0, 4_002)
        assert (prepared["mkt_rej_min"][2]["to_buyer"], prepared["mkt_rej_min"][2]["gross"],
                prepared["mkt_rej_min"][2]["to_seller"], prepared["mkt_rej_min"][2]["expect_fee_event"]) == (1, 0, 0, False)

        close_plan = (
            ("mkt_rej_before", t1 - 1),
            ("mkt_full_before", t1 - 1),
            ("mkt_rej_at", t1),
            ("dir_full_at", t1),
            ("dir_rej_after", t1 + 1),
            ("mkt_rej_min", t1 + 1),
        )
        records: list[tuple[Chain, str, dict, int, int]] = []
        for label, close_ts in close_plan:
            contract, oid, exp, action = prepared[label]
            block_num, actual_ts = _close_at(buyer, contract, oid, action, close_ts)
            records.append((contract, oid, exp, block_num, actual_ts))

        all_exps = [exp for _, _, exp, _, _ in records]
        assert sum(e["to_seller"] for e in all_exps) == 33_999
        assert sum(e["fee"] for e in all_exps) == 302
        _assert_balance_conservation(seller_market, deployment, buyer.address, seller.address, all_exps)

        incremental = Income(seller_market, seller.address)
        oid_by_label = {label: oid for label, (_, oid, _, _) in prepared.items()}

        # Snapshot 1 at exact T1 + 86400: T1 - 1 excluded, T1 & T1 + 1 included.
        snap1_as_of = t1 + DAY
        _mine_at(seller_market, snap1_as_of)
        _verify_snapshot_pair(
            seller_market,
            incremental,
            deployment,
            seller.address,
            buyer.address,
            order_ids,
            records,
            expected_as_of=snap1_as_of,
            expected_earned={
                "net": "33999",
                "last_day": str(19_899 + 4_002),  # 23901
                "fee": "302",
                "kept": "0",
                "orders": 0,
                "rejected": 4,
                "refunded": 2,
            },
            expected_deltas_by_order={
                oid_by_label["mkt_rej_before"]: 86_401,
                oid_by_label["mkt_full_before"]: 86_401,
                oid_by_label["mkt_rej_at"]: 86_400,
                oid_by_label["dir_full_at"]: 86_400,
                oid_by_label["dir_rej_after"]: 86_399,
                oid_by_label["mkt_rej_min"]: 86_399,
            },
        )

        # Snapshot 2 at exact T1 + 86401: T1 drops out; only T1 + 1 remains.
        snap2_as_of = t1 + DAY + 1
        _mine_at(seller_market, snap2_as_of)
        _verify_snapshot_pair(
            seller_market,
            incremental,
            deployment,
            seller.address,
            buyer.address,
            order_ids,
            records,
            expected_as_of=snap2_as_of,
            expected_earned={
                "net": "33999",
                "last_day": "4002",
                "fee": "302",
                "kept": "0",
                "orders": 0,
                "rejected": 4,
                "refunded": 2,
            },
            expected_deltas_by_order={
                oid_by_label["mkt_rej_before"]: 86_402,
                oid_by_label["mkt_full_before"]: 86_402,
                oid_by_label["mkt_rej_at"]: 86_401,
                oid_by_label["dir_full_at"]: 86_401,
                oid_by_label["dir_rej_after"]: 86_400,
                oid_by_label["mkt_rej_min"]: 86_400,
            },
        )

        # Snapshot 3 at exact T1 + 86402: last_day drops to "0", cumulative totals unchanged.
        snap3_as_of = t1 + DAY + 2
        _mine_at(seller_market, snap3_as_of)
        _verify_snapshot_pair(
            seller_market,
            incremental,
            deployment,
            seller.address,
            buyer.address,
            order_ids,
            records,
            expected_as_of=snap3_as_of,
            expected_earned={
                "net": "33999",
                "last_day": "0",
                "fee": "302",
                "kept": "0",
                "orders": 0,
                "rejected": 4,
                "refunded": 2,
            },
            expected_deltas_by_order={
                oid_by_label["mkt_rej_before"]: 86_403,
                oid_by_label["mkt_full_before"]: 86_403,
                oid_by_label["mkt_rej_at"]: 86_402,
                oid_by_label["dir_full_at"]: 86_402,
                oid_by_label["dir_rej_after"]: 86_401,
                oid_by_label["mkt_rej_min"]: 86_401,
            },
        )
    finally:
        buyer.close()
