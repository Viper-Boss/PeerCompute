"""Transactions about orders: written without a key, and read again before anything is signed.

`build` writes every field of a transaction and asks the chain what it costs. `read` goes the other way: from the raw
fields alone it says what a transaction does, and refuses whatever is not one of the few things this market needs. Who
signs should show what `read` says, not what the builder claims.

`WalletAccount` stands in for a key in a program that has none: it asks the simulated wallet, see simwallet.py.
"""

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace

from eth_utils import keccak, to_checksum_address
from web3 import Web3
from web3.exceptions import Web3Exception

from . import payment, usdc
from .chain import UNREACHABLE, Chain, ChainError, Conflict, Deployment, NotSigned, Undecided, load_artifact, refusal
from .local import LockedError, file_lock
from .procs import spawn, stop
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
# Entries in the registers of appeals. They hold digests only and move no money.
NOTES = ("appeal", "answer", "review", "correctReview", "withdrawAppeal", "withdrawRejection")


class WalletError(NotSigned):
    """Nothing was signed."""


@dataclass(frozen=True)
class Meaning:
    """What a transaction does, from its own fields. Amounts in base units, gas in wei of the test coin."""

    action: str  # approve, fund, confirm, reject, claim, refund, dispute, withdraw or note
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
    note: str | None = None  # which entry in the register of appeals
    digest: str | None = None  # and what it names
    most_gas: int = 0

    def view(self) -> dict:
        said = asdict(self)
        return {k: str(v) if k in ("amount", "most_fee", "most_gas") and v is not None else v for k, v in said.items()}


def build(chain: Chain, action: str, *args) -> dict:
    """An unsigned transaction of this account with every field, checked by reading it again.

    approve(amount) · fund(offer) · confirm, reject, claim, refund(order id) · dispute(order id, input, output) · withdraw()
    """
    escrow = chain.escrow.functions
    if action == "approve":
        call = chain.token.functions.approve(chain.deployment.escrow, usdc.whole(args[0]))
    elif action == "fund":
        call = chain.funding(args[0])
    elif action == "withdraw":
        call = chain.collecting(chain.account.address)
    elif action in ENDS:
        call = escrow[action](*args)
    else:
        raise WalletError(f"no such transaction: {action}")
    try:
        chain.require_same_chain()
        tx = chain.unsigned(call)
    except UNREACHABLE as error:
        raise refusal(error) from None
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
    if register := {deployment.disputes: "disputes", deployment.staged_disputes: "staged_disputes"}.get(to):
        function, values = _decoded("PeerComputeDisputes", to, data)
        if function not in NOTES or values.get("escrow", to) not in (to, *pinned):
            raise WalletError("the transaction calls something this wallet does not know")
        return Meaning("note", register, to, order_id="0x" + values["orderId"].hex(), note=function, digest="0x" + values["digest"].hex(), **common)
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
    if function == "withdraw":
        if values["account"] != sender:
            raise WalletError("the transaction collects for another account")
        return Meaning("withdraw", field, to, **common)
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


# -- the wallet as a program of its own ---------------------------------------------------------------
class WalletAccount:
    """What a program that has no key uses in place of one. Everything is asked of the wallet, see simwallet.py."""

    # Set by a program that may not sign at all times, see offline.py: raises NotSigned if this is not the moment.
    allowed: Callable[[], None] = staticmethod(lambda: None)

    def __init__(self, process: subprocess.Popen, rpc: str):
        self._process = process
        self._lock = threading.Lock()
        self.address = self._ask("hello", rpc=rpc)["address"]

    @classmethod
    def open(cls, home: Path, rpc: str, deployment: Path, patience: float | None = None) -> "WalletAccount":
        # The pipe is the only way in: no port, and nobody but this program holds its other end.
        process = spawn([sys.executable, "-m", "peercompute.simwallet", "--home", str(home), "--deployment", str(deployment),
                         *(["--patience", str(patience)] if patience else [])],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
        try:
            return cls(process, rpc)
        except BaseException:
            process.stdin.close()
            stop(process)
            raise

    def close(self) -> None:
        with suppress(OSError):
            self._process.stdin.close()  # it ends with its input
        try:
            self._process.wait(5)
        except subprocess.TimeoutExpired:
            stop(self._process)
        self._process.stdout.close()

    def _ask(self, do: str, **more) -> dict:
        with self._lock:
            try:
                self._process.stdin.write(json.dumps({"do": do, **more}) + "\n")
                self._process.stdin.flush()
                answer = json.loads(self._process.stdout.readline())
            except (OSError, ValueError):
                raise WalletError("the wallet is gone; nothing was signed") from None
        if "error" in answer:
            raise WalletError(answer["error"])
        return answer["ok"]

    def _decision(self, plan: str) -> None:
        """Waits for the person in front of the wallet. No answer is a no: the wallet forgets the question after a while."""
        while (state := self._ask("status", id=plan)["state"]) in ("waiting", "changed"):
            self.allowed()  # nobody has to answer what is over
            time.sleep(0.15)
        self.allowed()
        if state != "agreed":
            raise WalletError("refused in the wallet" if state == "refused" else "nobody answered in the wallet in time")

    # -- in place of a key --------------------------------------------------------------------------
    def agree(self, offer, patience: float | None = None) -> None:
        """Have the payment of this order agreed to, before anything is prepared for it."""
        self.allowed()
        self._decision(self._ask("pay", offer=offer.model_dump(), patience=patience)["plan"])

    def drop(self, order: str) -> None:
        self._ask("drop", order=order)

    def sign_transaction(self, tx: dict) -> SimpleNamespace:
        self.allowed()
        said = self._ask("sign_transaction", tx=dict(tx))
        if "plan" in said:
            raise Undecided(lambda: self._decision(said["plan"]))
        return SimpleNamespace(raw_transaction=bytes.fromhex(said["raw"][2:]))

    def sign_typed(self, message, escrow: str) -> str:
        self.allowed()
        return self._ask("sign_message", name=type(message).__name__, fields=message.model_dump(), escrow=escrow)["signature"]

    # -- for the page -------------------------------------------------------------------------------
    def view(self) -> dict:
        return self._ask("view")

    def decide(self, id: str, mark: str, agreed: bool) -> None:
        self.allowed()
        self._ask("decide", id=id, mark=mark, agreed=agreed)

    def switch(self, account: int | None = None, chain: int | None = None) -> None:
        self._ask("switch", account=account, chain=chain)

    def again(self, id: str) -> None:
        self._ask("again", id=id)

    def forget(self) -> None:
        """Whatever was asked before, or agreed to and not used, counts no more and is not shown again."""
        self._ask("switch")  # to where it is, which ends every agreement
        while asked := self._ask("view")["pending"]:
            self._ask("decide", id=asked["id"], mark=asked["mark"], agreed=False)


def agree(chain: Chain, offer, lock: Path, patience: float | None = None) -> None:
    """Before an order is prepared: with a wallet, somebody agrees to it there. A plain key needs no question.

    It waits outside every lock, because people take their time. An allowance left by an order that failed goes first."""
    if isinstance(chain.account, WalletAccount):
        take_back(chain, lock)
        chain.account.agree(offer, patience)


def take_back(chain: Chain, lock: Path, order: str | None = None, after: BaseException | None = None) -> None:
    """After an order that was not paid. If the wallet will not sign now, the next order does it. While the payment of any order
    is unknown, every allowance stays as it is: the payment may still need it. One that this folder did not make stays, too: another
    program with the same wallet may need it.

    after: why it was not paid. If another program was in the way, it is still at work, so this one does not send the next transaction."""
    if not isinstance(chain.account, WalletAccount):
        return
    with suppress(ChainError, LockedError, *UNREACHABLE):
        if order:
            chain.account.drop(order)
        if isinstance(after, Conflict):
            return
        home = lock.parent.parent
        with file_lock(lock, wait=60), payment.turn(chain, 5):
            left = chain.allowance()
            if left and chain.allowance("pending") == left and payment.made_here(home, chain) and payment.unclear(chain, home) is None:
                chain.approve(0)
