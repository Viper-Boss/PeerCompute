"""Regression tests for seller income receipts and Owed/Withdrawn reconciliation.

Five tests run directly against the local Anvil test chain with simulated USDC and
fictional accounts, driving the real unmodified ``peercompute.income.Income`` reader.
One explicitly marked test uses an isolated in-memory synthetic event double for
scenarios that cannot be produced directly through standard Anvil transactions
(same-block Closed+Owed+Withdrawn log ordering, redundant Withdrawn with kept==0,
and same-height block-hash replacement reorgs).
"""

from __future__ import annotations

from dataclasses import replace

from conftest import START
from test_settlement import issuer
from test_usdc import Offered, contract_of

from peercompute import devchain, settlement
from peercompute.chain import Chain
from peercompute.income import DAY, Income
from peercompute.local import load_or_create_key

ZERO_DIGEST = "0x" + "22" * 32


def _rpc(chain: Chain, method: str, *params):
    return chain.w3.provider.make_request(method, list(params))["result"]


def _fee_floor(gross: int, market: bool) -> int:
    return (gross * 100 // 10_000) if market else 0


def _strip_head(view: dict) -> dict:
    return {k: v for k, v in view.items() if k not in ("block", "as_of")}


def _deploy_and_fund(rpc: str, tmp_path, names: tuple[str, ...]):
    deployment = devchain.deploy(rpc)
    accounts = {}
    for name in names:
        acct = load_or_create_key(tmp_path / name)
        devchain.faucet(rpc, deployment, acct.address, START if name != "seller" else 0)
        accounts[name] = acct
    return deployment, accounts


def _fund_and_deliver_fixed(chain: Chain, field: str, buyer_acct, seller_acct, amount: int):
    target = contract_of(Chain(chain._rpc_url, chain.deployment, buyer_acct), field)
    offer = Offered(target, field, buyer_acct.address, seller_acct, amount=amount)
    target.approve(offer.quote.amount)
    target.fund(offer.quote, offer.signature)
    seller_target = contract_of(Chain(chain._rpc_url, chain.deployment, seller_acct), field)
    seller_target.deliver(offer.id, ZERO_DIGEST)
    return target, offer


def _fund_and_deliver_by_use(
    rpc: str,
    deployment,
    field: str,
    buyer_acct,
    seller_acct,
    *,
    input_price: int,
    output_price: int,
    input_units: int,
    output_units: int,
):
    buyer_target = contract_of(Chain(rpc, deployment, buyer_acct), field)
    max_in, max_out = max(input_units, 1), max(output_units, 1)
    cap = (input_price * max_in + output_price * max_out) // 1000
    offer = Offered(
        buyer_target,
        field,
        buyer_acct.address,
        seller_acct,
        inputPrice=input_price,
        outputPrice=output_price,
        maxInput=max_in,
        maxOutput=max_out,
    )
    buyer_target.approve(cap)
    buyer_target.fund(offer.quote, offer.signature)
    seller_target = contract_of(Chain(rpc, deployment, seller_acct), field)
    seller_target.deliver_use(offer.id, ZERO_DIGEST, input_units, output_units)
    return buyer_target, offer


def _withdraw_one(contract_chain: Chain, account: str) -> None:
    contract_chain._send(contract_chain.escrow.functions.withdraw(account))


# -- real local Anvil chain regressions -------------------------------------------------------------


def test_failed_payout_owed_is_not_counted_as_arrived_and_later_withdraw_counts_once(rpc, tmp_path):
    """Failed payouts emit Owed and stay out of net/last_day until a later independent withdrawal."""
    deployment, accts = _deploy_and_fund(rpc, tmp_path, ("buyer", "seller"))
    buyer, seller = accts["buyer"], accts["seller"]
    base = Chain(rpc, deployment, buyer)
    market = base.market()
    index = Income(Chain(rpc, deployment, seller).market(), seller.address)

    # Three market orders:
    #   20_000 -> confirm -> fee 200, net 19_800
    #      199 -> confirm -> fee   1, net    198
    #   20_001 -> reject  -> toBuyer 10_001, gross 10_000, fee 100, net 9_900
    _, o1 = _fund_and_deliver_fixed(base, "market", buyer, seller, 20_000)
    _, o2 = _fund_and_deliver_fixed(base, "market", buyer, seller, 199)
    _, o3 = _fund_and_deliver_fixed(base, "market", buyer, seller, 20_001)

    expected_fee = _fee_floor(20_000, True) + _fee_floor(199, True) + _fee_floor(10_000, True)
    expected_net = (20_000 - 200) + (199 - 1) + (10_000 - 100)
    assert (expected_fee, expected_net) == (301, 29_898)

    issuer(base, "pause")
    market.close("confirm", o1.id)
    market.close("confirm", o2.id)
    market.close("reject", o3.id)

    before = index.view()
    assert before["earned"]["orders"] == 2
    assert before["earned"]["rejected"] == 1
    assert before["earned"]["refunded"] == 0
    assert before["earned"]["net"] == "0"
    assert before["earned"]["last_day"] == "0"
    assert before["earned"]["kept"] == str(expected_net)
    assert before["earned"]["fee"] == str(expected_fee)
    assert base.balance(seller.address) == 0
    assert market.escrow.functions.owed(seller.address).call() == expected_net

    # Unpause and collect buyer + maintenance only; seller's Owed must remain unarrived.
    issuer(base, "unpause")
    settlement.collect(market, buyer.address)
    settlement.collect(market, deployment.maintenance)
    still_waiting = index.view()
    assert still_waiting["earned"]["net"] == "0"
    assert still_waiting["earned"]["last_day"] == "0"
    assert still_waiting["earned"]["kept"] == str(expected_net)
    assert base.balance(seller.address) == 0

    # Independent later block: withdraw seller's owed balance once.
    collected = settlement.collect(market, seller.address)
    assert len(collected) == 1
    after = index.view()
    assert after["earned"]["net"] == str(expected_net)
    assert after["earned"]["kept"] == "0"
    assert after["earned"]["last_day"] == str(expected_net)
    assert after["earned"]["fee"] == str(expected_fee)
    assert base.balance(seller.address) == expected_net

    # Re-reading on same block, later blocks, and fresh index must count withdrawal exactly once.
    assert index.view() == after
    _rpc(base, "evm_mine")
    _rpc(base, "evm_mine")
    later = index.view()
    fresh = Income(Chain(rpc, deployment, seller).market(), seller.address).view()
    assert _strip_head(later) == _strip_head(after) == _strip_head(fresh)
    assert later["earned"]["net"] == str(expected_net)


def test_same_address_buyer_refund_is_never_mixed_into_seller_income(rpc, tmp_path):
    """When one address is both buyer and seller on the same contract, buyer refunds stay out of income."""
    deployment, accts = _deploy_and_fund(rpc, tmp_path, ("customer", "dual", "other_seller"))
    customer, dual, other_seller = accts["customer"], accts["dual"], accts["other_seller"]
    base = Chain(rpc, deployment, customer)
    index = Income(Chain(rpc, deployment, dual).market(), dual.address)

    # 1. Normal buyer refund received by `dual`.
    b1_offer = Offered(base.market(), "market", dual.address, other_seller, amount=50_000)
    dual_market = Chain(rpc, deployment, dual).market()
    dual_market.approve(50_000)
    dual_market.fund(b1_offer.quote, b1_offer.signature)
    Chain(rpc, deployment, other_seller).market().close("refund", b1_offer.id)

    v1 = index.view()
    assert (v1["earned"]["net"], v1["earned"]["kept"], v1["earned"]["orders"], v1["earned"]["refunded"]) == ("0", "0", 0, 0)

    # 2. Combined seller Owed (19_800) + buyer refund Owed (30_000) withdrawn together as 49_800.
    cust_market, s1 = _fund_and_deliver_fixed(base, "market", customer, dual, 20_000)
    b2_offer = Offered(base.market(), "market", dual.address, other_seller, amount=30_000)
    dual_market.approve(30_000)
    dual_market.fund(b2_offer.quote, b2_offer.signature)

    issuer(base, "blacklist", dual.address)
    cust_market.close("confirm", s1.id)
    Chain(rpc, deployment, other_seller).market().close("refund", b2_offer.id)
    assert cust_market.escrow.functions.owed(dual.address).call() == 19_800 + 30_000

    v2_owed = index.view()
    assert v2_owed["earned"]["net"] == "0"
    assert v2_owed["earned"]["kept"] == "19800"
    assert v2_owed["earned"]["fee"] == "200"
    assert v2_owed["earned"]["orders"] == 1
    assert v2_owed["earned"]["refunded"] == 0

    issuer(base, "unBlacklist", dual.address)
    settlement.collect(cust_market, dual.address)
    v2_paid = index.view()
    assert v2_paid["earned"]["net"] == "19800"
    assert v2_paid["earned"]["kept"] == "0"
    assert v2_paid["earned"]["last_day"] == "19800"
    assert v2_paid["earned"]["fee"] == "200"
    assert v2_paid["earned"]["orders"] == 1
    assert v2_paid["earned"]["refunded"] == 0

    # 3. Normal seller settlement + buyer-only refund Owed/Withdrawn when seller has kept == 0.
    cust_market2, s2 = _fund_and_deliver_fixed(base, "market", customer, dual, 10_000)
    cust_market2.close("confirm", s2.id)
    assert index.view()["earned"]["net"] == "29700"
    assert index.view()["earned"]["kept"] == "0"

    b3_offer = Offered(base.market(), "market", dual.address, other_seller, amount=40_000)
    dual_market.approve(40_000)
    dual_market.fund(b3_offer.quote, b3_offer.signature)
    issuer(base, "blacklist", dual.address)
    Chain(rpc, deployment, other_seller).market().close("refund", b3_offer.id)
    issuer(base, "unBlacklist", dual.address)
    settlement.collect(cust_market, dual.address)

    v3 = index.view()
    fresh = Income(Chain(rpc, deployment, dual).market(), dual.address).view()
    assert _strip_head(v3) == _strip_head(fresh)
    assert v3["earned"]["net"] == "29700"
    assert v3["earned"]["kept"] == "0"
    assert v3["earned"]["last_day"] == "29700"
    assert v3["earned"]["fee"] == "300"
    assert v3["earned"]["orders"] == 2
    assert v3["earned"]["refunded"] == 0


def test_cross_contract_isolation_and_per_order_fee_rounding(rpc, tmp_path):
    """Per-contract Owed/Withdrawn stay isolated across market, direct, staged_market, and metered."""
    deployment, accts = _deploy_and_fund(rpc, tmp_path, ("buyer", "seller"))
    buyer, seller = accts["buyer"], accts["seller"]
    base = Chain(rpc, deployment, buyer)
    index = Income(Chain(rpc, deployment, seller).market(), seller.address)

    # market (1% per-order floor): 99 + 99 -> fee 0 + 0 (NOT combined 1); 100 -> fee 1; 199 -> fee 1 (owed)
    m_chain, m99_a = _fund_and_deliver_fixed(base, "market", buyer, seller, 99)
    _, m99_b = _fund_and_deliver_fixed(base, "market", buyer, seller, 99)
    _, m100 = _fund_and_deliver_fixed(base, "market", buyer, seller, 100)
    _, m199 = _fund_and_deliver_fixed(base, "market", buyer, seller, 199)
    m_chain.close("confirm", m99_a.id)
    m_chain.close("confirm", m99_b.id)
    m_chain.close("confirm", m100.id)

    # direct (0% fee): 10_000 settled + 15_000 owed
    d_chain, d10k = _fund_and_deliver_fixed(base, "escrow", buyer, seller, 10_000)
    _, d15k = _fund_and_deliver_fixed(base, "escrow", buyer, seller, 15_000)
    d_chain.close("confirm", d10k.id)

    # staged_market (1% floor): (10 * 10_000 + 9 * 11_000) // 1000 = 199 -> fee 1, net 198 (owed)
    sm_chain, sm_offer = _fund_and_deliver_by_use(
        rpc, deployment, "staged_market", buyer, seller,
        input_price=10_000, output_price=11_000, input_units=10, output_units=9,
    )

    # metered direct (0% fee): (5 * 200_000 + 10 * 400_000) // 1000 = 5_000 -> fee 0, net 5_000 (settled)
    md_chain, md_offer = _fund_and_deliver_by_use(
        rpc, deployment, "metered", buyer, seller,
        input_price=200_000, output_price=400_000, input_units=5, output_units=10,
    )
    md_chain.close("confirm", md_offer.id)

    # Blacklist seller and settle the remaining 3 orders across 3 distinct contracts.
    issuer(base, "blacklist", seller.address)
    m_chain.close("confirm", m199.id)
    d_chain.close("confirm", d15k.id)
    sm_chain.close("confirm", sm_offer.id)

    expected_fee = (
        _fee_floor(99, True)
        + _fee_floor(99, True)
        + _fee_floor(100, True)
        + _fee_floor(199, True)
        + _fee_floor(10_000, False)
        + _fee_floor(15_000, False)
        + _fee_floor(199, True)
        + _fee_floor(5_000, False)
    )
    assert expected_fee == 3

    before = index.view()
    assert before["earned"]["net"] == str(99 + 99 + 99 + 10_000 + 5_000)
    assert before["earned"]["kept"] == str(198 + 15_000 + 198)
    assert before["earned"]["fee"] == "3"
    assert before["earned"]["orders"] == 8

    issuer(base, "unBlacklist", seller.address)

    # Withdraw market only -> direct (15_000) and staged_market (198) stay kept.
    _withdraw_one(m_chain, seller.address)
    after_m = index.view()
    assert after_m["earned"]["net"] == str(15_297 + 198)
    assert after_m["earned"]["kept"] == str(15_000 + 198)

    # Withdraw direct only -> staged_market (198) stays kept.
    _withdraw_one(d_chain, seller.address)
    after_d = index.view()
    assert after_d["earned"]["net"] == str(15_495 + 15_000)
    assert after_d["earned"]["kept"] == "198"

    # Withdraw staged_market -> all settled, matches balances and fresh index.
    _withdraw_one(sm_chain, seller.address)
    after_all = index.view()
    fresh = Income(Chain(rpc, deployment, seller).market(), seller.address).view()
    assert _strip_head(after_all) == _strip_head(fresh)
    assert after_all["earned"]["net"] == "30693"
    assert after_all["earned"]["kept"] == "0"
    assert after_all["earned"]["fee"] == "3"
    assert base.balance(seller.address) == 30_693
    assert base.balance(deployment.maintenance) == 3


def test_last_day_24h_exact_boundary_including_delayed_withdrawal(rpc, tmp_path):
    """Exact 86400s inclusive / 86401s exclusive boundary for both settlement and delayed withdrawal."""
    deployment, accts = _deploy_and_fund(rpc, tmp_path, ("buyer", "seller"))
    buyer, seller = accts["buyer"], accts["seller"]
    base = Chain(rpc, deployment, buyer)
    index = Income(Chain(rpc, deployment, seller).market(), seller.address)

    m_chain, o1 = _fund_and_deliver_fixed(base, "market", buyer, seller, 20_000)
    _, o2 = _fund_and_deliver_fixed(base, "market", buyer, seller, 10_000)

    t1 = base.block_time() + 10
    _rpc(base, "evm_setNextBlockTimestamp", t1)
    m_chain.close("confirm", o1.id)
    assert base.block_time() == t1

    # Blacklist and close o2 at t2 = t1 + 10 -> Owed(9_900).
    issuer(base, "blacklist", seller.address)
    t2 = t1 + 10
    _rpc(base, "evm_setNextBlockTimestamp", t2)
    m_chain.close("confirm", o2.id)
    assert base.block_time() == t2

    # Exactly 24h after o1: still included.
    _rpc(base, "evm_setNextBlockTimestamp", t1 + DAY)
    _rpc(base, "evm_mine")
    at_boundary = index.view()
    assert at_boundary["earned"]["last_day"] == "19800"
    assert at_boundary["earned"]["net"] == "19800"
    assert at_boundary["earned"]["kept"] == "9900"

    # 24h + 1s after o1: excluded.
    _rpc(base, "evm_setNextBlockTimestamp", t1 + DAY + 1)
    _rpc(base, "evm_mine")
    past_boundary = index.view()
    assert past_boundary["earned"]["last_day"] == "0"
    assert past_boundary["earned"]["net"] == "19800"
    assert past_boundary["earned"]["kept"] == "9900"

    # Delayed withdrawal at t3 (> 24h after o2's Closed+Owed at t2).
    _rpc(base, "evm_setNextBlockTimestamp", t2 + DAY + 10)
    issuer(base, "unBlacklist", seller.address)
    t3 = t2 + DAY + 20
    _rpc(base, "evm_setNextBlockTimestamp", t3)
    _withdraw_one(m_chain, seller.address)
    assert base.block_time() == t3

    at_withdraw = index.view()
    assert at_withdraw["earned"]["net"] == "29700"
    assert at_withdraw["earned"]["kept"] == "0"
    assert at_withdraw["earned"]["last_day"] == "9900"

    # Exactly 24h after delayed withdrawal: still included.
    _rpc(base, "evm_setNextBlockTimestamp", t3 + DAY)
    _rpc(base, "evm_mine")
    assert index.view()["earned"]["last_day"] == "9900"

    # 24h + 1s after delayed withdrawal: excluded, matches fresh index.
    _rpc(base, "evm_setNextBlockTimestamp", t3 + DAY + 1)
    _rpc(base, "evm_mine")
    after_all = index.view()
    fresh = Income(Chain(rpc, deployment, seller).market(), seller.address).view()
    assert _strip_head(after_all) == _strip_head(fresh)
    assert after_all["earned"]["last_day"] == "0"
    assert after_all["earned"]["net"] == "29700"


def test_rollback_with_owed_and_withdrawn_matches_fresh_index(rpc, tmp_path):
    """After rollbacks across Delivered, Owed, and Withdrawn states, incremental Income matches a fresh index."""
    deployment, accts = _deploy_and_fund(rpc, tmp_path, ("buyer", "seller"))
    buyer, seller = accts["buyer"], accts["seller"]
    base = Chain(rpc, deployment, buyer)
    index = Income(Chain(rpc, deployment, seller).market(), seller.address)

    m_chain, o1 = _fund_and_deliver_fixed(base, "market", buyer, seller, 20_000)
    delivered_view = index.view()
    assert delivered_view["waiting"]["orders"] == 1
    assert delivered_view["waiting"]["net"] == "19800"
    snap_delivered = _rpc(base, "evm_snapshot")

    issuer(base, "blacklist", seller.address)
    m_chain.close("confirm", o1.id)
    owed_view = index.view()
    assert owed_view["earned"]["net"] == "0"
    assert owed_view["earned"]["kept"] == "19800"
    snap_owed = _rpc(base, "evm_snapshot")

    issuer(base, "unBlacklist", seller.address)
    _withdraw_one(m_chain, seller.address)
    paid_view = index.view()
    assert paid_view["earned"]["net"] == "19800"
    assert paid_view["earned"]["kept"] == "0"

    # Rollback #1: back to Owed before withdrawal.
    assert _rpc(base, "evm_revert", snap_owed)
    _rpc(base, "evm_mine")
    after_rb1 = index.view()
    fresh_rb1 = Income(Chain(rpc, deployment, seller).market(), seller.address).view()
    assert index.rollbacks == 1
    assert _strip_head(after_rb1) == _strip_head(fresh_rb1)
    assert after_rb1["earned"]["net"] == "0"
    assert after_rb1["earned"]["kept"] == "19800"
    assert after_rb1["earned"]["last_day"] == "0"

    # Replay withdrawal on the new fork.
    issuer(base, "unBlacklist", seller.address)
    _withdraw_one(m_chain, seller.address)
    assert _strip_head(index.view()) == _strip_head(
        Income(Chain(rpc, deployment, seller).market(), seller.address).view()
    )

    # Rollback #2: back to Delivered and reject instead (gross = 10_000, fee = 100, net = 9_900).
    assert _rpc(base, "evm_revert", snap_delivered)
    _rpc(base, "evm_mine")
    m_chain.close("reject", o1.id)
    after_rb2 = index.view()
    fresh_rb2 = Income(Chain(rpc, deployment, seller).market(), seller.address).view()
    assert index.rollbacks == 2
    assert _strip_head(after_rb2) == _strip_head(fresh_rb2)
    assert after_rb2["earned"]["net"] == "9900"
    assert after_rb2["earned"]["kept"] == "0"
    assert after_rb2["earned"]["orders"] == 0
    assert after_rb2["earned"]["rejected"] == 1
    assert after_rb2["earned"]["fee"] == "100"


# -- isolated synthetic event double (non-standard chain shapes) -----------------------------------


class _SyntheticEventLog:
    def __init__(self, logs_fn, name: str):
        self._logs_fn = logs_fn
        self._name = name

    def get_logs(self, argument_filters=None, from_block: int = 0, to_block: int | None = None):
        out = []
        for entry in self._logs_fn(self._name):
            if entry["blockNumber"] < from_block:
                continue
            if to_block is not None and entry["blockNumber"] > to_block:
                continue
            if argument_filters and any(entry["args"].get(k) != v for k, v in argument_filters.items()):
                continue
            out.append(entry)
        return out


class _SyntheticEvents:
    def __init__(self, logs_fn):
        self._logs_fn = logs_fn

    def __getattr__(self, name: str):
        return _SyntheticEventLog(self._logs_fn, name)

    def __getitem__(self, name: str):
        return _SyntheticEventLog(self._logs_fn, name)


class _SyntheticContractChain:
    def __init__(self, address: str, fee_bps: int, logs_by_name: dict[str, list[dict]]):
        self.deployment = replace(_DUMMY_DEPLOYMENT, escrow=address)
        self.fee_bps = fee_bps
        self._logs_by_name = logs_by_name
        self.escrow = type("Escrow", (), {"events": _SyntheticEvents(lambda n: self._logs_by_name.get(n, []))})()


class _SyntheticEth:
    def __init__(self, blocks: dict[int, dict]):
        self._blocks = blocks

    def get_block(self, number: int) -> dict:
        return self._blocks[number]


class _SyntheticChain:
    """Isolated event double for same-block ordering, zero-kept Withdrawn, and same-height reorgs."""

    def __init__(self, blocks: dict[int, dict], contract_chains: list[_SyntheticContractChain]):
        self._blocks = blocks
        self._contract_chains = contract_chains
        self.w3 = type("W3", (), {"eth": _SyntheticEth(blocks)})()

    def height(self) -> int:
        return max(self._blocks)

    def contracts(self) -> list[_SyntheticContractChain]:
        return list(self._contract_chains)

    def by_use(self) -> list[_SyntheticContractChain]:
        return []


_DUMMY_DEPLOYMENT = devchain.Deployment(chain_id=31337, escrow="0x" + "0" * 40, token="0x" + "0" * 40)


def _mk_log(block: int, index: int, block_hash: bytes, event: str, args: dict) -> dict:
    return {
        "blockNumber": block,
        "logIndex": index,
        "blockHash": block_hash,
        "event": event,
        "args": args,
    }


def test_isolated_event_double_same_block_ordering_and_same_height_reorg():
    """Synthetic event double: same-block Closed+Owed+Withdrawn, redundant Withdrawn, and same-height reorg."""
    seller = "0x" + "a1" * 20
    buyer = "0x" + "b2" * 20
    market_addr = "0x" + "c3" * 20
    direct_addr = "0x" + "d4" * 20
    order_id = bytes.fromhex("11" * 32)
    h0, h1, h2a, h2b, h3 = (bytes([i]) * 32 for i in (0, 1, 2, 0x2B, 3))
    base_ts = 1_700_000_000

    market_logs: dict[str, list[dict]] = {
        "Funded": [_mk_log(1, 0, h1, "Funded", {"orderId": order_id, "buyer": buyer, "seller": seller, "amount": 101})],
        "Delivered": [_mk_log(1, 1, h1, "Delivered", {"orderId": order_id, "reviewBy": base_ts + 600})],
        "Closed": [_mk_log(2, 1, h2a, "Closed", {"orderId": order_id, "state": 3, "toBuyer": 0, "toSeller": 100})],
        "FeePaid": [_mk_log(2, 2, h2a, "FeePaid", {"orderId": order_id, "gross": 101, "fee": 1})],
        "Owed": [_mk_log(2, 3, h2a, "Owed", {"orderId": order_id, "account": seller, "amount": 100})],
        "Withdrawn": [
            _mk_log(2, 4, h2a, "Withdrawn", {"account": seller, "amount": 100}),
            # Redundant Withdrawn in block 3 when kept is already 0 (e.g., buyer-only withdrawal).
            _mk_log(3, 0, h3, "Withdrawn", {"account": seller, "amount": 55}),
        ],
    }
    direct_logs: dict[str, list[dict]] = {}
    blocks = {
        0: {"hash": h0, "timestamp": base_ts},
        1: {"hash": h1, "timestamp": base_ts + 10},
        2: {"hash": h2a, "timestamp": base_ts + 20},
        3: {"hash": h3, "timestamp": base_ts + 30},
    }
    fake_chain = _SyntheticChain(
        blocks,
        [
            _SyntheticContractChain(direct_addr, 0, direct_logs),
            _SyntheticContractChain(market_addr, 100, market_logs),
        ],
    )
    index = Income(fake_chain, seller)
    v1 = index.view()
    assert v1["earned"]["net"] == "100"
    assert v1["earned"]["kept"] == "0"
    assert v1["earned"]["fee"] == "1"
    assert v1["earned"]["orders"] == 1

    # Same-height reorg at block 2 (h2a -> h2b): drop block 3, replace Withdrawn with uncollected Owed(100).
    blocks.pop(3)
    blocks[2] = {"hash": h2b, "timestamp": base_ts + 25}
    market_logs["Closed"] = [_mk_log(2, 0, h2b, "Closed", {"orderId": order_id, "state": 3, "toBuyer": 0, "toSeller": 100})]
    market_logs["FeePaid"] = [_mk_log(2, 1, h2b, "FeePaid", {"orderId": order_id, "gross": 101, "fee": 1})]
    market_logs["Owed"] = [_mk_log(2, 2, h2b, "Owed", {"orderId": order_id, "account": seller, "amount": 100})]
    market_logs["Withdrawn"] = []

    v2 = index.view()
    fresh_v2 = Income(fake_chain, seller).view()
    assert index.rollbacks == 1
    assert v2 == fresh_v2
    assert v2["earned"]["net"] == "0"
    assert v2["earned"]["kept"] == "100"
    assert v2["earned"]["fee"] == "1"

    # Reorg from block 1 onward (h1 -> h1b, h2b -> h2c): move settlement to direct (fee 0, net 101).
    h1b, h2c = bytes([0x1B]) * 32, bytes([0x2C]) * 32
    blocks[1] = {"hash": h1b, "timestamp": base_ts + 11}
    blocks[2] = {"hash": h2c, "timestamp": base_ts + 26}
    market_logs["Funded"] = []
    market_logs["Delivered"] = []
    market_logs["Closed"] = []
    market_logs["FeePaid"] = []
    market_logs["Owed"] = []
    direct_logs["Funded"] = [_mk_log(1, 0, h1b, "Funded", {"orderId": order_id, "buyer": buyer, "seller": seller, "amount": 101})]
    direct_logs["Delivered"] = [_mk_log(1, 1, h1b, "Delivered", {"orderId": order_id, "reviewBy": base_ts + 600})]
    direct_logs["Closed"] = [_mk_log(2, 0, h2c, "Closed", {"orderId": order_id, "state": 3, "toBuyer": 0, "toSeller": 101})]
    direct_logs["Owed"] = []
    direct_logs["Withdrawn"] = []

    v3 = index.view()
    fresh_v3 = Income(fake_chain, seller).view()
    assert index.rollbacks == 2
    assert v3 == fresh_v3
    assert v3["earned"]["net"] == "101"
    assert v3["earned"]["kept"] == "0"
    assert v3["earned"]["fee"] == "0"
