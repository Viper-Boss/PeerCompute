"""Transactions about orders: written without a key, and read again before anything is signed.

`build` writes every field of a transaction and asks the chain what it costs. `read` goes the other way: from the raw
fields alone it says what a transaction does, and refuses whatever is not one of the few things this market needs. Who
signs should show what `read` says, not what the builder claims.
"""

from dataclasses import asdict, dataclass

from eth_utils import keccak, to_checksum_address
from web3 import Web3
from web3.exceptions import Web3Exception

from . import usdc
from .chain import UNREACHABLE, Chain, ChainError, Deployment, explain, load_artifact
from .protocol import (
    CHAIN_ID, FEE_BPS, PRICED_UNITS, UNIT, MeteredQuote, Quote, StagedQuote, digest, fee_on,
)

FIELDS = {"type", "chainId", "nonce", "from", "to", "value", "data", "gas", "maxFeePerGas", "maxPriorityFeePerGas"}
MOST_GAS = 1_500_000  # far more than any of these needs
# Every contract that may get money, by its field in the deployment file, with the quote that belongs to it.
CONTRACTS = {
    "escrow": ("PeerComputeEscrow", Quote, 0), "market": ("PeerComputeMarket", Quote, FEE_BPS),
    "node_market": ("PeerComputeNodeMarket", Quote, FEE_BPS), "metered": ("PeerComputeMetered", MeteredQuote, 0),
    "metered_market": ("PeerComputeMetered", MeteredQuote, FEE_BPS), "staged": ("PeerComputeStaged", StagedQuote, 0),
    "staged_market": ("PeerComputeStaged", StagedQuote, FEE_BPS),
}
ENDS = ("confirm", "reject", "claim", "refund", "dispute")


class WalletError(RuntimeError):
    """Nothing was signed."""


@dataclass(frozen=True)
class Meaning:
    """What a transaction does, from its own fields. Amounts in base units, gas in wei of the test coin."""

    action: str  # approve, fund, confirm, reject, claim, refund or dispute
    contract: str  # field of the deployment file: the one that gets the call, or may take the money of an approval
    escrow: str
    sender: str
    chain_id: int
    nonce: int
    coin: str | None = None
    amount: int | None = None  # allowed, or locked
    order_id: str | None = None
    seller: str | None = None
    fee_bps: int = 0  # comes out of what the seller earns, never on top
    most_fee: int | None = None
    counted: tuple[int, int] | None = None  # by the buyer, for a dispute
    most_gas: int = 0

    def view(self) -> dict:
        said = asdict(self)
        return {k: str(v) if k in ("amount", "most_fee", "most_gas") and v is not None else v for k, v in said.items()}


def build(chain: Chain, action: str, *args) -> dict:
    """An unsigned transaction of this account with every field, checked by reading it again.

    approve(amount) · fund(offer) · confirm, reject, claim, refund(order id) · dispute(order id, input, output)
    """
    escrow = chain.escrow.functions
    if action == "approve":
        call = chain.token.functions.approve(chain.deployment.escrow, usdc.whole(args[0]))
    elif action == "fund":
        call = chain.funding(args[0])
    elif action in ENDS:
        call = escrow[action](*args)
    else:
        raise WalletError(f"no such transaction: {action}")
    try:
        chain.require_same_chain()
        tx = chain.unsigned(call)
    except UNREACHABLE as error:
        raise ChainError(explain(error)) from None
    read(tx, chain.deployment)
    return tx


def _decoded(name: str, address: str, data: bytes) -> tuple[str, dict]:
    """The function and its values. Written again they must give the very same bytes, so nothing can hide behind them."""
    contract = Web3().eth.contract(address, abi=load_artifact(name)["abi"])
    try:
        function, values = contract.decode_function_input(data)
        same = bytes.fromhex(contract.encode_abi(function.fn_name, args=list(values.values()))[2:]) == data
    except (ValueError, TypeError, Web3Exception):
        same = False
    if not same:
        raise WalletError("the transaction calls something this wallet does not know")
    return function.fn_name, values


def read(tx: dict, deployment: Deployment) -> Meaning:
    """What it does, or an error. Only the configured coin and contracts, only the local test chain, only exact amounts."""
    if set(tx) != FIELDS or any(type(tx[k]) is not int or tx[k] < 0 for k in FIELDS - {"from", "to", "data", "type"}):
        raise WalletError("the transaction has unusual fields")
    if tx["type"] not in (2, "0x2"):
        raise WalletError("the transaction has unusual fields")
    if tx["chainId"] != CHAIN_ID or deployment.chain_id != CHAIN_ID:
        raise WalletError(f"the transaction is for chain {tx['chainId']}; only the local test chain {CHAIN_ID} is allowed")
    if tx["value"]:
        raise WalletError("the transaction sends coins of the chain; orders never do")
    if tx["gas"] > MOST_GAS:
        raise WalletError("the transaction asks for far too much gas")
    try:
        data = bytes.fromhex(tx["data"].removeprefix("0x"))
        sender, to = to_checksum_address(tx["from"]), to_checksum_address(tx["to"])
    except (AttributeError, ValueError, TypeError):
        raise WalletError("the transaction has unusual fields") from None
    pinned = {address: field for field in CONTRACTS if (address := getattr(deployment, field))}
    common = {"sender": sender, "chain_id": CHAIN_ID, "nonce": tx["nonce"], "most_gas": tx["gas"] * tx["maxFeePerGas"]}
    if to == deployment.token:
        function, values = _decoded("SimulatedUSDC", to, data)
        if function != "approve":
            raise WalletError("the transaction moves coins past the contracts of the orders")
        if (field := pinned.get(values["spender"])) is None:
            raise WalletError("the transaction lets an unknown address take coins")
        return Meaning("approve", field, values["spender"], coin=to, amount=values["value"], **common)
    if (field := pinned.get(to)) is None:
        raise WalletError("the transaction goes to an address that is neither the configured coin nor one of its contracts")
    artifact, kind, fee_bps = CONTRACTS[field]
    function, values = _decoded(artifact, to, data)
    if function in ("fund", "fundBound"):
        q = values["q"]
        quote = kind(**{k: "0x" + v.hex() if isinstance(v, bytes) else v for k, v in q.items()})
        if quote.token != deployment.token:
            raise WalletError("the order is in another coin than the configured one")
        if quote.buyer != sender:
            raise WalletError("the order is for another account than the one that pays")
        amount = quote.amount if kind is Quote else most_charge(quote)
        return Meaning("fund", field, to, coin=quote.token, amount=amount, order_id=digest(quote, to), seller=quote.seller,
                       fee_bps=fee_bps, most_fee=fee_on(amount, fee_bps), **common)
    if function not in ENDS:
        raise WalletError("the transaction calls something this wallet does not know")
    counted = (values["inputUnits"], values["outputUnits"]) if function == "dispute" else None
    return Meaning(function, field, to, order_id="0x" + values["orderId"].hex(), fee_bps=fee_bps, counted=counted, **common)


def most_charge(quote: MeteredQuote | StagedQuote) -> int:
    if quote.unit != UNIT:
        raise WalletError("the order counts in an unknown unit")
    return (quote.inputPrice * quote.maxInput + quote.outputPrice * quote.maxOutput) // PRICED_UNITS


def fingerprint(tx: dict) -> str:
    """Names one exact transaction, so that what was shown and what is signed can be compared."""
    return "0x" + keccak(repr(sorted((k, tx[k]) for k in FIELDS)).encode()).hex()
