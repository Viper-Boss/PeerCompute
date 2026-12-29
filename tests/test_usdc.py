"""The coin: one chain, one address, code this project knows, whole numbers, and transactions that say what they do."""

import json
import secrets
import socket
import time
from dataclasses import replace

import pytest
from conftest import START

from peercompute import devchain, usdc, wallet
from peercompute.chain import Chain, ChainError, Deployment, load_artifact
from peercompute.local import load_or_create_key
from peercompute.protocol import CHAIN_ID, UNIT, MeteredQuote, Quote, StagedQuote, digest, fee_on, sign
from peercompute.usdc import AssetError, parse, show

AMOUNT = 1_234_567
FIELDS = [f for f in wallet.CONTRACTS if f != "node_market"]


# -- amounts ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,units", [
    ("0", 0), ("0.000001", 1), ("1", 10**6), ("1.0", 10**6), ("12.345678", 12_345_678), ("0.1", 100_000),
    ("9007199254.740993", 9007199254740993), ("115792089237316195423570985", 115792089237316195423570985 * 10**6),
])
def test_amounts_are_exact(text, units):
    assert parse(text) == units and parse(show(units)) == units


@pytest.mark.parametrize("text", [
    "", " 1", "1 ", "1.", ".5", "01", "00.1", "+1", "-1", "1e3", "1E-3", "1,5", "1_000", "0x10", "NaN", "inf", "1.0000001",
    "１", "1.５", "٣", "1\n", "1" * 40, 1, 1.5, None, True, b"1",
])
def test_no_other_spelling_is_an_amount(text):
    with pytest.raises(AssetError):
        parse(text)


@pytest.mark.parametrize("units", [1.0, True, -1, 2**256, "1", None, float("nan")])
def test_base_units_are_whole_numbers(units):
    with pytest.raises(AssetError):
        show(units)


def test_every_amount_survives_writing_and_reading():
    for units in [*range(2_000), *(secrets.randbelow(10**k) for k in range(1, 30) for _ in range(50))]:
        assert parse(show(units)) == units


# -- the coin and the contracts ---------------------------------------------------------------------
def test_public_networks_are_written_down_and_switched_off():
    assert not any(a.enabled for a in usdc.TESTNETS.values()) and all(a.simulated for a in usdc.LOCAL.values())
    assert len({(a.chain_id, a.address) for a in usdc.TESTNETS.values()}) == len(usdc.TESTNETS)
    from eth_utils import is_checksum_address
    assert all(is_checksum_address(a.address) and a.chain_id != CHAIN_ID for a in usdc.TESTNETS.values())


def created(rpc, bytecode, *args, abi="SimulatedUSDC"):
    w3 = devchain.connect(rpc)
    contract = w3.eth.contract(abi=load_artifact(abi)["abi"], bytecode=bytecode)
    tx = contract.constructor(*args).transact({"from": w3.eth.accounts[0]})
    return w3.eth.wait_for_transaction_receipt(tx)["contractAddress"]


def test_only_the_configured_coin_and_contracts(rpc):
    d = devchain.deploy(rpc)
    chain = Chain(rpc, d)
    assert chain.asset.address == d.token and chain.asset.symbol == "simUSDC" and chain.asset.simulated
    code = load_artifact("SimulatedUSDC")["bytecode"]
    # The same name, symbol and decimals, but other code: whoever wrote it decides what `transfer` really does.
    assert (changed := code.replace(b"simulated-1".hex(), b"simulated-9".hex())) != code
    fake = created(rpc, changed)
    named = chain.w3.eth.contract(fake, abi=load_artifact("SimulatedUSDC")["abi"]).functions
    assert (named.name().call(), named.symbol().call(), named.decimals().call()) == (
        "Simulated USDC (no value)", "simUSDC", 6)
    escrow = load_artifact("PeerComputeEscrow")["bytecode"]
    assert (changed := escrow.replace("62093a80", "62093a81")) != escrow
    loose = created(rpc, changed, d.token, 10**7, abi="PeerComputeEscrow")  # allows a longer window
    for wrong, reason in (
        (replace(d, token=fake), "name and symbol prove nothing"),
        (replace(d, token=created(rpc, code)), "a different token than configured"),  # genuine code at another address
        (replace(d, token=load_or_create_address()), "no coin"),
        (replace(d, token=d.escrow), "name and symbol prove nothing"),
        (replace(d, escrow=load_or_create_address()), "no escrow contract"),
        (replace(d, escrow=loose), "not that of PeerComputeEscrow"),
        (replace(d, escrow=d.market), "not that of PeerComputeEscrow"),  # it takes a fee, the direct one must not
        (replace(d, chain_id=84532), "another chain"),
    ):
        with pytest.raises(ChainError, match=reason):
            Chain(rpc, wrong)
    with pytest.raises(ChainError, match="not that of PeerComputeMetered"):
        Chain(rpc, replace(d, metered=d.staged)).metered()


def load_or_create_address():
    from eth_account import Account
    return Account.create().address


def test_a_chain_of_an_earlier_version_keeps_its_coin(rpc):
    w3 = devchain.connect(rpc)
    old = created(rpc, load_artifact("MockUSD")["bytecode"], abi="MockUSD")
    escrow = created(rpc, load_artifact("PeerComputeEscrow")["bytecode"], old, 10**7, abi="PeerComputeEscrow")
    made = devchain.extend(rpc, Deployment(CHAIN_ID, escrow, old), w3.eth.accounts[-1])
    chain = Chain(rpc, made)
    assert made.token == old and chain.asset.symbol == "mUSD" and chain.market().asset.address == old


def test_another_chain_behind_the_same_address(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    rpc, deployer, key = f"http://127.0.0.1:{port}", "0x" + "de" * 20, load_or_create_key(tmp_path)
    process = devchain.start_anvil(port)
    try:
        d = devchain.deploy(rpc, deployer=deployer)
        devchain.faucet(rpc, d, key.address, START)
        chain = Chain(rpc, d, key)
        chain.approve(5)
        chain.w3.provider.make_request("anvil_setChainId", [84532])
        for send in (lambda: chain.approve(6), lambda: wallet.build(chain, "approve", 6)):
            with pytest.raises(ChainError, match="exchanged"):
                send()
        with pytest.raises(ChainError, match="refusing chain id 84532"):
            Chain(rpc, d, key)
    finally:
        devchain.stop_anvil(process)
    time.sleep(1.1)  # the first block is as old as the chain, in seconds
    process = devchain.start_anvil(port)
    try:  # the same number, the same addresses, the same coin: but none of the orders
        assert devchain.deploy(rpc, deployer=deployer) == d
        devchain.faucet(rpc, d, key.address, START)
        with pytest.raises(ChainError, match="exchanged"):
            chain.approve(6)
        assert Chain(rpc, d, key).allowance() == 0
    finally:
        devchain.stop_anvil(process)


# -- transactions -----------------------------------------------------------------------------------
@pytest.fixture
def pair(rpc, tmp_path):
    d = devchain.deploy(rpc)
    buyer, seller = load_or_create_key(tmp_path / "b"), load_or_create_key(tmp_path / "s")
    devchain.faucet(rpc, d, buyer.address, START)
    devchain.faucet(rpc, d, seller.address, 0)
    return Chain(rpc, d, buyer), seller


def contract_of(chain, field):
    return {"escrow": chain.direct, "market": chain.market, "node_market": chain.node_market}.get(
        field, lambda: chain.metered_by(getattr(chain.deployment, field)))()


class Offered:
    """A signed quote for any of the contracts."""

    def __init__(self, chain, field, buyer, seller, **changes):
        kind, now = wallet.CONTRACTS[field][1], chain.block_time()
        said = {"buyer": buyer, "seller": seller.address, "token": chain.deployment.token, "termsHash": "0x" + "11" * 32,
                "expiresAt": now + 60, "deliveryWindow": 60, "reviewWindow": 60, "nonce": "0x" + secrets.token_hex(32)}
        by_use = {"unit": UNIT, "inputPrice": 1000, "outputPrice": 2469, "maxInput": 97, "maxOutput": 462}
        steps = {"step": 100, "patience": 30, "node": "0x" + "00" * 32}
        said |= {Quote: {"amount": AMOUNT}, MeteredQuote: by_use, StagedQuote: by_use | steps}[kind] | changes
        self.quote = kind(**said)
        self.id = digest(self.quote, chain.deployment.escrow)
        self.signature = sign(self.quote, chain.deployment.escrow, seller)


def sent(chain, tx):
    raw = chain.account.sign_transaction(tx).raw_transaction
    return chain.w3.eth.wait_for_transaction_receipt(chain.w3.eth.send_raw_transaction(raw))


@pytest.mark.parametrize("field", FIELDS)
def test_transactions_do_what_they_say(pair, field):
    chain, seller = contract_of(pair[0], field), pair[1]
    offer = Offered(chain, field, chain.account.address, seller)
    by_use = not isinstance(offer.quote, Quote)
    amount = (1000 * 97 + 2469 * 462) // 1000 if by_use else AMOUNT
    tx = wallet.build(chain, "approve", amount)
    said = wallet.read(tx, chain.deployment)
    assert (said.action, said.contract, said.escrow, said.coin, said.amount) == (
        "approve", field, chain.deployment.escrow, chain.deployment.token, amount)
    receipt = sent(chain, tx)
    assert chain.allowance() == amount and receipt["gasUsed"] * receipt["effectiveGasPrice"] <= said.most_gas

    said = wallet.read(tx := wallet.build(chain, "fund", offer), chain.deployment)
    assert (said.action, said.contract, said.order_id, said.seller, said.amount) == (
        "fund", field, offer.id, seller.address, amount)
    assert (said.fee_bps, said.most_fee) == (chain.fee_bps, fee_on(amount, chain.fee_bps))
    assert wallet.fingerprint(tx) == wallet.fingerprint(dict(tx)) != wallet.fingerprint(tx | {"nonce": 9})
    before = chain.balance(chain.account.address)
    sent(chain, tx)
    assert before - chain.balance(chain.account.address) == amount and chain.allowance() == 0
    order = chain.order(offer.id)
    assert (order.state, order.amount, order.seller) == ("Funded", amount, seller.address)

    chain.w3.provider.make_request("evm_increaseTime", [61])
    chain.w3.provider.make_request("evm_mine", [])
    said = wallet.read(tx := wallet.build(chain, "refund", offer.id), chain.deployment)
    assert (said.action, said.contract, said.order_id, said.amount) == ("refund", field, offer.id, None)
    sent(chain, tx)
    assert chain.balance(chain.account.address) == before


def test_whatever_else_is_refused(pair):
    chain, seller = pair[0].market(), pair[1]
    d, me = chain.deployment, chain.account.address
    offer = Offered(chain, "market", me, seller)
    approval, stranger = wallet.build(chain, "approve", AMOUNT), load_or_create_address()
    chain.approve(AMOUNT)
    paying = wallet.build(chain, "fund", offer)
    token, escrow = chain.token, chain.escrow
    for tx, reason in (
        (paying | {"chainId": 1}, "chain 1;"),
        (paying | {"value": 1}, "sends coins of the chain"),
        (paying | {"gas": 10**7}, "far too much gas"),
        (paying | {"to": stranger}, "neither the configured coin"),
        (paying | {"to": d.listings}, "neither the configured coin"),
        (paying | {"from": stranger}, "for another account"),
        (paying | {"data": paying["data"] + "00" * 32}, "does not know"),
        (paying | {"data": "0x12345678"}, "does not know"),
        (paying | {"data": "0x"}, "does not know"),
        (paying | {"data": "nothing"}, "unusual fields"),
        (paying | {"accessList": []}, "unusual fields"),
        (paying | {"gas": 1.5}, "unusual fields"),
        (paying | {"nonce": True}, "unusual fields"),
        (paying | {"type": 4}, "unusual fields"),
        ({k: v for k, v in paying.items() if k != "gas"}, "unusual fields"),
        (approval | {"data": token.encode_abi("approve", [stranger, 5])}, "unknown address"),
        (approval | {"data": token.encode_abi("transfer", [stranger, 5])}, "past the contracts"),
        (approval | {"data": token.encode_abi("mint", [stranger, 5])}, "past the contracts"),
        (paying | {"data": escrow.encode_abi("deliver", ["0x" + "11" * 32, "0x" + "22" * 32])}, "does not know"),
        (paying | {"data": escrow.encode_abi("fund", [
            tuple(offer.quote.model_copy(update={"token": stranger}).model_dump().values()), offer.signature])}, "another coin"),
    ):
        with pytest.raises(wallet.WalletError, match=reason):
            wallet.read(tx, d)
    with pytest.raises(wallet.WalletError, match="chain"):
        wallet.read(paying, replace(d, chain_id=84532))
    with pytest.raises(AssetError):
        wallet.build(chain, "approve", 1.5)
    with pytest.raises(wallet.WalletError):
        wallet.build(chain, "transfer", 1)
    assert chain.order(offer.id).state == "None"


def test_the_issuer_can_stop_the_coin(pair, rpc):
    """As with real USDC. Paying is impossible then, and nothing is lost by trying."""
    chain, w3 = pair[0], pair[0].w3
    issuer = chain.token.functions.issuer().call()
    chain.approve(AMOUNT)
    w3.eth.wait_for_transaction_receipt(chain.token.functions.pause().transact({"from": issuer}))
    offer = Offered(chain, "escrow", chain.account.address, pair[1])
    with pytest.raises(ChainError, match="paused"):
        chain.fund(offer.quote, offer.signature)
    assert chain.order(offer.id).state == "None" and chain.balance(chain.account.address) == START
    w3.eth.wait_for_transaction_receipt(chain.token.functions.unpause().transact({"from": issuer}))
    chain.fund(offer.quote, offer.signature)
    assert chain.order(offer.id).state == "Funded"


def test_the_command_names_every_pinned_address(rpc, tmp_path):
    from typer.testing import CliRunner

    from peercompute.cli import app
    d = devchain.deploy(rpc)
    d.save(tmp_path / "d.json")
    done = CliRunner().invoke(app, ["dev", "coin", "--rpc", rpc, "--deployment", str(tmp_path / "d.json")])
    said = json.loads(done.output)
    assert said["coin"]["address"] == d.token and said["coin"]["simulated"] is True
    assert said["settlement_contracts"] == {field: getattr(d, field) for field in wallet.CONTRACTS}
    assert said["public_test_networks"]["enabled"] is False and said["public_test_networks"]["source"].startswith("https://developers.circle.com/")


def test_a_paused_coin_is_told_in_plain_words():
    from peercompute.webui import explain
    assert explain(ChainError("execution reverted: Pausable: paused")).code == "coin_paused"
    assert explain(ChainError("the chain behind this address was exchanged since the start; nothing was sent")).code == "other_chain"
