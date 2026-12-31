"""Access to the local test chain. Every other chain is refused."""

import json
import re
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from functools import cached_property
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from eth_utils import keccak
from web3 import HTTPProvider, Web3
from web3.exceptions import (
    BadFunctionCallOutput,
    ContractLogicError,
    TimeExhausted,
    TransactionNotFound,
    Web3Exception,
    Web3RPCError,
)

from . import desk, usdc
from .local import LockedError
from .protocol import CHAIN_ID, FEE_BPS, PRICED_UNITS, STATES, UNIT, Offer, Quote, SignedProgress


class ChainError(RuntimeError):
    pass


class Refused(ChainError):
    """A clear no: this transaction was not sent, was turned away, or stands in a block without any effect."""


class NotSigned(Refused):
    """The account would not sign. This attempt certainly sent nothing."""


class NodeSaid(Refused):
    """The same in the words of the node or of a contract. They may contain anything, so no page draws conclusions from single words."""


class Conflict(Refused):
    """Another program used the same wallet at the same moment. This transaction has no effect and will never have one."""

    code = ""


class NumberTaken(Conflict):
    code = "number_taken"

    def __init__(self):
        super().__init__("another program used the same wallet at the same moment and took this transaction number; this transaction "
                         "was not accepted and has no effect, whatever it was to pay was fine, and it is not sent again by itself")


class Displaced(Conflict):
    code = "displaced"

    def __init__(self):
        super().__init__("another program used the same wallet, and its transaction with the same number stands in a block instead of "
                         "this one; this transaction never took effect and never will, and it is not sent again by itself")


class WalletBusy(Conflict):
    code = "wallet_busy"

    def __init__(self, why: str = "it did not finish in time"):
        super().__init__(f"another program is using the same wallet: {why}; this did not take effect, try again in a moment")


class Unsure(ChainError):
    """A transaction was handed over, and nobody can say yet what became of it. It must not be sent again before that is known."""


class Undecided(Exception):
    """Somebody has to be asked first. `wait` returns once they agreed, and raises NotSigned if they did not."""

    def __init__(self, wait):
        super().__init__("not decided yet")
        self.wait = wait


# Fields of a deployment file that came with each of its formats. A program refuses fields it does not know, so one of
# an earlier version needs a file of its format: `upgrade deployment` writes it. The contracts are the same.
FORMATS = {
    1: ("chain_id", "escrow", "token"),
    2: ("market", "listings", "maintenance"),
    3: ("node_market", "nodes", "attestations"),
    4: ("disputes",),
    5: ("metered", "metered_market"),
    6: ("staged", "staged_market", "staged_disputes"),
}


@dataclass(frozen=True)
class Deployment:
    chain_id: int
    escrow: str  # the contract to settle with; in the file, the one without a fee
    token: str
    # The market. Missing in files of earlier versions, which still work for direct orders.
    market: str | None = None
    listings: str | None = None
    maintenance: str | None = None
    # Orders bound to nodes: a second market contract next to the first, which keeps its orders.
    node_market: str | None = None
    nodes: str | None = None
    attestations: str | None = None
    # Index of appeals. Every contract above works without it.
    disputes: str | None = None
    # Orders paid by use, see streaming.py: without a fee for direct ones, and with it for the market.
    metered: str | None = None
    metered_market: str | None = None
    # The same, confirmed by the buyer in steps, and the index of appeals for these orders.
    staged: str | None = None
    staged_market: str | None = None
    staged_disputes: str | None = None

    @classmethod
    def load(cls, path: Path) -> "Deployment":
        said = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(said, dict) or not set(FORMATS[1]) <= set(said):
            raise ChainError("this is no deployment file")
        if set(said) - {name for names in FORMATS.values() for name in names}:
            raise ChainError("the deployment file is of a newer version of this program; that version can write one for"
                             " this one: `upgrade deployment`")
        return cls(**said)

    def save(self, path: Path, format: int = max(FORMATS)) -> None:
        """In one step, so that nobody waiting for the file reads half of it."""
        names = {name for number, group in FORMATS.items() if number <= format for name in group}
        temporary = Path(f"{path}.tmp")
        temporary.write_text(json.dumps({k: v for k, v in asdict(self).items() if k in names}, indent=2) + "\n",
                             encoding="utf-8")
        temporary.replace(path)


@dataclass(frozen=True)
class Order:
    buyer: str
    seller: str
    amount: int
    deliver_by: int
    review_window: int
    review_by: int
    state: str
    output_digest: str
    fee_bps: int = 0  # part of the seller's proceeds that goes to maintenance


@dataclass(frozen=True)
class MeteredOrder(Order):
    """`amount` is what was locked, the most it can cost."""

    input_units: int = 0  # as the seller reported them
    output_units: int = 0


@dataclass(frozen=True)
class StagedOrder(MeteredOrder):
    step: int = 0
    confirmed_input: int = 0  # by the buyer, as the seller showed it with the delivery
    confirmed_output: int = 0


def load_artifact(name: str) -> dict:
    return json.loads((files("peercompute") / "artifacts" / f"{name}.json").read_text(encoding="utf-8"))


def _error_names() -> dict[str, str]:
    names = {}
    for contract in ("PeerComputeEscrow", "MockUSD", "PeerComputeListings", "PeerComputeNodes", "PeerComputeAttestations",
                     "PeerComputeDisputes", "PeerComputeMetered", "PeerComputeStaged"):
        for item in load_artifact(contract)["abi"]:
            if item["type"] == "error":
                types = ",".join(i["type"] for i in item["inputs"])
                names["0x" + keccak(text=f"{item['name']}({types})")[:4].hex()] = item["name"]
    return names


_ERRORS = _error_names()


# Added to the estimate, which is right only for the chain as it was at that moment. What is not used is not paid.
# Writing into an empty balance costs 17,100 more, and others may empty it before the transaction is mined: the one of the
# contract when an order is paid, those of buyer, seller and maintenance when it ends.
# Storing the time of a configuration is cheaper within the second of the version before, but it may be mined in the next.
SPARE_GAS = {"fund": 20_000, "fundBound": 20_000, "withdraw": 20_000, "configure": 10_000,
             **dict.fromkeys(("confirm", "reject", "claim", "refund", "dispute"), 60_000)}
ENDED = ("Settled", "Rejected", "Refunded")  # nothing is locked any more
UNREACHABLE = (Web3Exception, OSError)  # their messages may quote the RPC url, which can contain an access key


def explain(error: Exception) -> str:
    if isinstance(error, OSError):
        return f"test chain unreachable: {type(error).__name__}"
    text = str(error)
    for selector, name in _ERRORS.items():
        if selector in text:
            return name
    return re.sub(r"\S*://\S*", "(url)", text)[:300]


def refusal(error: Exception) -> Refused:
    """Nothing was sent, or the node did not take it: what it answered, or that it did not answer."""
    return Refused(explain(error)) if isinstance(error, OSError) else NodeSaid(explain(error))


# How nodes say that the number of a transaction was used already, or is about to be used by another one that they keep.
_NUMBER_USED = re.compile(r"nonce too low|nonce is too low|replacement transaction|nonce.* already", re.IGNORECASE)


def connect(rpc_url: str) -> Web3:
    w3 = Web3(HTTPProvider(rpc_url, request_kwargs={"timeout": 10}))
    try:
        actual = w3.eth.chain_id
    except Exception as error:
        parts = urlsplit(rpc_url)
        host = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname
        # The number tells a refused connection from a system that has run out of something. The rest may quote the url.
        number = re.search(r"\[(?:Errno|WinError) \d+\]", str(error))
        why = type(error).__name__ + (" " + number[0] if number else "")
        raise ChainError(f"cannot reach test chain at {host} ({why})") from None
    if actual != CHAIN_ID:
        raise ChainError(f"refusing chain id {actual}: only the local test chain {CHAIN_ID} is allowed")
    return w3


class Chain:
    """One settlement contract on the test chain: here the one without a fee."""

    artifact, fee_bps, bound = "PeerComputeEscrow", 0, False

    def __init__(self, rpc_url: str, deployment: Deployment, account=None):
        self.w3 = connect(rpc_url)
        if deployment.chain_id != CHAIN_ID:
            raise ChainError("deployment file is for another chain")
        self.deployment = deployment
        self.base_escrow = deployment.escrow  # the contract without a fee
        self.account = account
        self._send_lock = threading.Lock()
        self._numbering = threading.Lock()  # shared by all contracts of this account, see _send
        self._rpc_url, self._others = rpc_url, {}
        self.escrow = self.w3.eth.contract(deployment.escrow, abi=load_artifact(self.artifact)["abi"])
        self.token = self.w3.eth.contract(deployment.token, abi=load_artifact("SimulatedUSDC")["abi"])
        try:
            usdc.check_escrow(self.w3, deployment.escrow, self.artifact)
            self.asset = usdc.check_coin(self.w3, deployment.token)
        except usdc.AssetError as error:
            raise ChainError(str(error)) from None
        if self.escrow.functions.token().call() != deployment.token:
            raise ChainError("escrow uses a different token than configured")
        self._first_block = self._origin()

    def market(self) -> "MarketChain":
        return self._other(MarketChain)

    def node_market(self) -> "NodeMarketChain":
        return self._other(NodeMarketChain)

    def _other(self, kind: type) -> "MarketChain":
        if type(self) is kind:
            return self
        if kind not in self._others:
            self._others[kind] = kind(self._rpc_url, self.deployment, self.account)
            self._others[kind].base_escrow, self._others[kind]._numbering = self.base_escrow, self._numbering
        return self._others[kind]

    def markets(self) -> list["MarketChain"]:
        """Every settlement contract of the market that the deployment file names."""
        known = ((self.deployment.market, self.market), (self.deployment.node_market, self.node_market))
        return [get() for address, get in known if address]

    def direct(self) -> "Chain":
        """The contract without a fee."""
        if self.deployment.escrow == self.base_escrow:
            return self
        if Chain not in self._others:
            self._others[Chain] = Chain(self._rpc_url, replace(self.deployment, escrow=self.base_escrow), self.account)
            self._others[Chain]._numbering = self._numbering
        return self._others[Chain]

    def contracts(self) -> list["Chain"]:
        return [self.direct(), *self.markets()]

    def metered(self) -> "MeteredChain | None":
        """The contract for orders paid by use that belongs to this one: with a fee if this one has a fee."""
        kind = MeteredMarketChain if self.fee_bps else MeteredChain
        return self._other(kind) if getattr(self.deployment, kind.field) else None

    def staged(self) -> "StagedChain | None":
        """The same for orders that the buyer confirms in steps."""
        kind = StagedMarketChain if self.fee_bps else StagedChain
        return self._other(kind) if getattr(self.deployment, kind.field) else None

    def staged_contracts(self) -> list["StagedChain"]:
        return [c for c in self.by_use() if isinstance(c, StagedChain)]

    def by_use(self) -> list["MeteredChain"]:
        """Every contract for orders paid by use that the deployment file names."""
        kinds = (MeteredChain, MeteredMarketChain, StagedChain, StagedMarketChain)
        return [self._other(kind) for kind in kinds if getattr(self.deployment, kind.field)]

    def metered_by(self, escrow: str) -> "MeteredChain | None":
        for kind in (MeteredChain, MeteredMarketChain, StagedChain, StagedMarketChain):
            if escrow == getattr(self.deployment, kind.field):
                return self._other(kind)
        return None

    def sending(self) -> bool:
        """Whether a transaction of this account is under way, for example because its answer was lost."""
        if self.account is None:
            return False
        count = self.w3.eth.get_transaction_count
        return count(self.account.address, "pending") != count(self.account.address, "latest")

    def settling(self, escrow: str) -> "Chain | None":
        """The one of the known contracts that has this address."""
        if escrow == self.deployment.escrow:
            return self
        if escrow == self.base_escrow:
            return self.direct()
        return {self.deployment.market: self.market, self.deployment.node_market: self.node_market}.get(
            escrow, lambda: None)()

    # Whoever has to know that the chain went back sets this: called with the number and the hash of each block that something
    # was read from or written to.
    witness: Callable[[int, bytes], None] | None = None

    def _saw(self, *found) -> None:
        if self.witness:
            for entry in found:
                self.witness(entry["blockNumber"], bytes(entry["blockHash"]))

    def block_time(self) -> int:
        """Time of the latest block. A deadline has passed for the contract only once this is beyond it."""
        latest = self.w3.eth.get_block("latest")
        if self.witness:
            self.witness(latest["number"], bytes(latest["hash"]))
        return latest["timestamp"]

    def now(self) -> int:
        """Cautious clock for "is there still time?": the later of this computer's and the chain's."""
        return max(int(time.time()), self.block_time())

    def order(self, order_id: str, block="latest") -> Order:
        raw = self.escrow.functions.getOrder(order_id).call(block_identifier=block)
        # web3 may return a tuple or a named structure; positions are the same.
        buyer, seller, amount, deliver_by, window, review_by, state, output = tuple(raw)
        return Order(
            buyer, seller, amount, deliver_by, window, review_by, STATES[state], "0x" + bytes(output).hex(),
            self.fee_bps,
        )

    def _origin(self) -> bytes:
        return bytes(self.w3.eth.get_block(0)["hash"])

    def require_same_chain(self) -> None:
        """That the address still leads to the chain that was checked at the start. Another test chain has the same number."""
        if self.w3.eth.chain_id != CHAIN_ID or self._origin() != self._first_block:
            raise ChainError("the chain behind this address was exchanged since the start; nothing was sent, start again")

    def balance(self, address: str) -> int:
        return self.token.functions.balanceOf(address).call()

    # -- payments that failed, see contracts/src/Payouts.sol ------------------------------------------
    @cached_property
    def keeps_payments(self) -> bool:
        """Contracts of earlier versions do not: there one payment that fails holds up the whole order until it works again."""
        try:
            return self.escrow.functions.PAYOUTS_VERSION().call() == 1
        except (ContractLogicError, BadFunctionCallOutput):
            return False

    def owed(self, account: str | None = None, block="latest") -> int:
        """What this contract keeps for an account, by default for all of them, because a payment to it failed."""
        if not self.keeps_payments:
            return 0
        there = self.escrow.functions
        return (there.owed(account) if account else there.totalOwed()).call(block_identifier=block)

    def collecting(self, account: str):
        """The call that has it sent to its owner. Anybody may send it."""
        return self.escrow.functions["withdraw"](account)

    def collect(self, account: str | None = None) -> str:
        account = account or self.account.address
        if not self.owed(account, "pending") and self.owed(account):
            raise Unsure("a transaction that collects this is under way")
        return self._send(self.collecting(account))

    def settlement_contracts(self) -> list["Chain"]:
        """Every contract of this deployment that can hold the money of an order."""
        return [*self.contracts(), *self.by_use()]

    def unsigned(self, call) -> dict:
        """The whole transaction, with everything that a signature will cover."""
        if self.account is None:
            raise ChainError("no account configured")
        tx = call.build_transaction(
            {
                "from": self.account.address,
                "nonce": self._next_number(),
                "chainId": CHAIN_ID,
            }
        )
        return {"type": 2, **tx, "gas": tx["gas"] + SPARE_GAS.get(call.fn_name, 0)}

    @contextmanager
    def _numbered(self):
        """From reading the next number of this account until the node has the transaction that uses it: one at a time, in this
        program and in every other one that uses the same wallet here. Nobody is asked and no block is awaited meanwhile."""
        if not self._numbering.acquire(timeout=desk.NUMBER):
            raise WalletBusy()
        try:
            try:
                held = desk.take("number", self.account.address, wait=desk.NUMBER)
            except LockedError:
                raise WalletBusy() from None
            try:
                yield
            finally:
                desk.leave(held)
        finally:
            self._numbering.release()

    def _next_number(self) -> int:
        return self.w3.eth.get_transaction_count(self.account.address, "pending")

    def _send(self, call) -> str:
        """Hands over one transaction and waits for its block. Never a second one: neither with a new number nor with a higher fee."""
        if self.account is None:
            raise ChainError("no account configured")
        mined = raw = None
        while mined is None:
            try:
                with self._send_lock:
                    self.require_same_chain()
                    with self._numbered():
                        written = self.unsigned(call)
                        signed = self.account.sign_transaction(written).raw_transaction
                        if self._next_number() != written["nonce"]:  # by a program that does not line up
                            raise NumberTaken()
                        if may := getattr(self.account, "allowed", None):  # the look at the number may have taken long, see offline.py
                            may()
                        raw = signed
                        sent = self.w3.eth.send_raw_transaction(raw)
                    mined = self.w3.eth.wait_for_transaction_receipt(sent, timeout=30)
            except Undecided as question:  # nobody else waits meanwhile, and it is written anew afterwards
                question.wait()
            except (Web3Exception, ValueError, OSError) as error:
                if raw is None:
                    raise refusal(error) from error
                mined = self._became(raw, written["nonce"], error)
        self._saw(mined)
        if mined["status"] != 1:
            raise NodeSaid("transaction reverted")
        return "0x" + bytes(mined["transactionHash"]).hex()

    def _became(self, raw: bytes, number: int, error: Exception) -> dict:
        """The receipt of a transaction whose answer got lost: its number says what became of it.

        A refusal of the node may only be about a repetition, because web3 sends once more if it hears nothing."""
        sent, eth = self.w3.keccak(raw), self.w3.eth
        try:
            with suppress(TransactionNotFound):
                return eth.get_transaction_receipt(sent)
            try:
                eth.get_transaction(sent)
            except TransactionNotFound:
                if isinstance(error, Web3RPCError):
                    raise (NumberTaken() if _NUMBER_USED.search(str(error)) else refusal(error)) from error  # the node knows nothing of it
                if self._displaced(sent, number):
                    raise Displaced() from error
            else:  # it only has no block yet, which may be a matter of moments
                if not isinstance(error, TimeExhausted):  # else that was waited for
                    with suppress(TimeExhausted):
                        return eth.wait_for_transaction_receipt(sent, timeout=5)
        except UNREACHABLE:
            pass
        raise Unsure(f"no answer about a transaction that was sent ({explain(error)})") from error

    def _displaced(self, sent: bytes, number: int) -> bool:
        """Whether another transaction stands in a block with the number of this one, which the node does not know. Then this one can
        never get into a block. Looked at twice, because a block may come between two questions. As long as the other one has no block
        either, nothing is certain."""
        eth = self.w3.eth
        for again in (False, True):
            if again:
                time.sleep(0.5)
            if eth.get_transaction_count(self.account.address, "latest") <= number:
                return False
            for ask in (eth.get_transaction, eth.get_transaction_receipt):
                with suppress(TransactionNotFound):
                    ask(sent)
                    return False
        return True

    def _state(self, order_id: str, block: str) -> int:
        return tuple(self.escrow.functions.getOrder(order_id).call(block_identifier=block))[6]

    def under_way(self, order_id: str, seen: str | None = None) -> bool:
        """Whether something was sent that changes this order and stands in no block yet. The chain says so, after a restart, too.

        `seen` is the state that is about to be shown: a block that came since then must not make it look final."""
        coming = self._state(order_id, "pending")
        return coming != (self._state(order_id, "latest") if seen is None else STATES.index(seen))

    def require_quiet(self, order_id: str) -> None:
        try:
            busy = self.under_way(order_id)
        except UNREACHABLE as error:
            raise refusal(error) from error
        if busy:
            raise Unsure("a transaction about this order is under way")

    def _end(self, order_id: str, call) -> str:
        self.require_quiet(order_id)
        return self._send(call)

    def approve(self, amount: int) -> str:
        return self._send(self.token.functions.approve(self.deployment.escrow, amount))

    def allowance(self, block="latest") -> int:
        """How much the escrow may still take from this account."""
        return self.token.functions.allowance(self.account.address, self.deployment.escrow).call(block_identifier=block)

    def funding(self, offer: Offer):
        """The call that pays an order, not sent."""
        return self.escrow.functions.fund(tuple(offer.quote.model_dump().values()), offer.signature)

    def fund(self, quote: Quote, signature: str) -> str:
        return self._send(self.escrow.functions.fund(tuple(quote.model_dump().values()), signature))

    def fund_offer(self, offer: Offer) -> str:
        return self.fund(offer.quote, offer.signature)

    def height(self) -> int:
        return self.w3.eth.block_number

    def payments(self, first: int, last: int) -> dict[str, int]:
        """Orders of this seller paid in these blocks, with their delivery deadlines. One query for all of them."""
        logs = self.escrow.events.Funded.get_logs(
            argument_filters={"seller": self.account.address}, from_block=first, to_block=last
        )
        self._saw(*logs[-1:])  # those before it belong to the same chain
        return {"0x" + bytes(entry["args"]["orderId"]).hex(): entry["args"]["deliverBy"] for entry in logs}

    def paid_until(self, block: int) -> set[str]:
        """Orders of this seller paid in or before `block`, all judged by the same moment."""
        return set(self.payments(0, block))

    def require_gas(self, gas: int) -> None:
        """So that nobody locks money and then cannot pay for the decision about it."""
        if self.w3.eth.get_balance(self.account.address) < gas * self.w3.eth.gas_price:
            raise ChainError("insufficient funds for gas")

    def gas_for(self, order_id: str, *sent: str | None) -> int:
        """Wei that this account's own transactions about an order have cost: the one that paid it, and the one that closed it."""
        found = {s for s in sent if s}
        for event in (self.escrow.events.Funded, self.escrow.events.Closed):
            found |= {"0x" + bytes(e["transactionHash"]).hex() for e in event.get_logs(argument_filters={"orderId": order_id}, from_block=0)}
        used = [self.w3.eth.get_transaction_receipt(tx) for tx in found]
        return sum(r["gasUsed"] * r["effectiveGasPrice"] for r in used if r["from"] == self.account.address)

    def paid_in(self, order_id: str) -> int | None:
        """The block with the payment of an order, on the chain as it is now."""
        logs = self.escrow.events.Funded.get_logs(argument_filters={"orderId": order_id}, from_block=0)
        return logs[-1]["blockNumber"] if logs else None

    def find_fund_tx(self, order_id: str) -> str | None:
        """The payment of an order, in case this buyer stopped before writing it down."""
        logs = self.escrow.events.Funded.get_logs(argument_filters={"orderId": order_id}, from_block=0)
        return "0x" + bytes(logs[0]["transactionHash"]).hex() if logs else None

    def deliver(self, order_id: str, output_digest: str) -> str:
        return self._send(self.escrow.functions.deliver(order_id, output_digest))

    def close(self, action: str, order_id: str) -> str:
        if action not in ("confirm", "reject", "claim", "refund"):
            raise ValueError(action)
        return self._end(order_id, self.escrow.functions[action](order_id))


class MarketChain(Chain):
    """The settlement contract of the market, checked against the rules this program knows, and its notice board."""

    artifact, fee_bps, needed = "PeerComputeMarket", FEE_BPS, ("market", "listings", "maintenance")

    def __init__(self, rpc_url: str, deployment: Deployment, account=None):
        if not all(getattr(deployment, name) for name in self.needed):
            raise ChainError("the deployment file names no market of this kind; `dev chain` of this version creates one")
        super().__init__(rpc_url, replace(deployment, escrow=getattr(deployment, self.needed[0])), account)
        self.base_escrow = deployment.escrow
        rules = self.escrow.functions
        try:
            found = (rules.MARKET_VERSION().call(), rules.FEE_BPS().call(), rules.maintenance().call())
        except Web3Exception:
            raise ChainError("the configured market contract is not one with a maintenance fee") from None
        if found != (1, FEE_BPS, deployment.maintenance):
            raise ChainError("the fee rules of the market contract differ from the configured ones")
        self.maintenance = deployment.maintenance
        if account is not None and account.address == self.maintenance:
            raise ChainError("the maintenance address must not trade")
        if not self.w3.eth.get_code(deployment.listings):
            raise ChainError("no notice board at the configured address")
        self.board = self.w3.eth.contract(deployment.listings, abi=load_artifact("PeerComputeListings")["abi"])

    def max_amount(self) -> int:
        return self.escrow.functions.maxOrderAmount().call()

    def logs(self, last: int, *events, **filters) -> list:
        """Entries of these events up to block `last`, in the order in which they happened."""
        found = [entry for event in events
                 for entry in event.get_logs(argument_filters=filters or None, from_block=0, to_block=last)]
        return sorted(found, key=lambda entry: (entry["blockNumber"], entry["logIndex"]))

    def revision(self, service_id: bytes, block="latest") -> int:
        """The last one this account used for a service."""
        return self.board.functions.revisionOf(self.account.address, service_id).call(block_identifier=block)

    def _change(self, service_id: bytes, call) -> str:
        if self.revision(service_id, "pending") != self.revision(service_id):
            raise Unsure("a transaction about this listing is under way")
        return self._send(call)

    def publish(self, service_id: bytes, revision: int, expires_at: int, data: bytes) -> str:
        return self._change(service_id, self.board.functions.publish(service_id, revision, expires_at, data))

    def withdraw(self, service_id: bytes, revision: int) -> str:
        return self._change(service_id, self.board.functions.withdraw(service_id, revision))


@dataclass(frozen=True)
class Node:
    seller: str
    version: int
    since: int
    pool: str


class NodeMarketChain(MarketChain):
    """The market contract that ties every order to a node of the seller and its declared configuration."""

    artifact, bound = "PeerComputeNodeMarket", True
    needed = ("node_market", "listings", "maintenance", "nodes", "attestations")

    def __init__(self, rpc_url: str, deployment: Deployment, account=None):
        super().__init__(rpc_url, deployment, account)
        self.nodes = self.w3.eth.contract(deployment.nodes, abi=load_artifact("PeerComputeNodes")["abi"])
        self.attestations = self.w3.eth.contract(
            deployment.attestations, abi=load_artifact("PeerComputeAttestations")["abi"])
        try:
            same = {c.functions.nodes().call() for c in (self.escrow, self.attestations)} == {deployment.nodes}
        except Web3Exception:
            same = False
        if not same:
            raise ChainError("market, nodes and attestations of the deployment file do not belong together")

    def node_id(self, name: str) -> str:
        return "0x" + bytes(self.nodes.functions.nodeId(self.account.address, keccak(text=name)).call()).hex()

    def node(self, node: str) -> Node | None:
        """Its current version, or None if it was never registered."""
        seller, version, since, pool = tuple(self.nodes.functions.getNode(node).call())
        return Node(seller, version, since, "0x" + bytes(pool).hex()) if version else None

    def configure(self, name: str, pool: str, version: int, data: bytes) -> str:
        return self._send(self.nodes.functions.configure(keccak(text=name), keccak(text=pool), version, data))

    def funding(self, offer: Offer):
        if offer.binding is None:
            raise ChainError("this market takes only orders for a node")
        return self.escrow.functions.fundBound(
            tuple(offer.quote.model_dump().values()), offer.signature, offer.terms.hash(), offer.binding.node,
            offer.binding.version)

    def fund_offer(self, offer: Offer) -> str:
        return self._send(self.funding(offer))

    def attest(self, node: str, environment: int, expires_at: int) -> str:
        return self._send(self.attestations.functions.attest(node, environment, expires_at))

    def revoke(self, node: str) -> str:
        return self._send(self.attestations.functions.revoke(node))


class MeteredChain(Chain):
    """The contract for direct orders that are paid by use. No fee."""

    artifact, field, version, order_type = "PeerComputeMetered", "metered", 1, MeteredOrder

    def __init__(self, rpc_url: str, deployment: Deployment, account=None):
        if not (address := getattr(deployment, self.field)):
            raise ChainError("the deployment file names no contract for orders paid by use")
        super().__init__(rpc_url, replace(deployment, escrow=address), account)
        self.base_escrow = deployment.escrow
        self.maintenance = deployment.maintenance if self.fee_bps else None
        rules, nobody = self.escrow.functions, "0x" + 40 * "0"
        try:
            found = (rules.METERED_VERSION().call(), rules.FEE_BPS().call(), rules.maintenance().call(),
                     rules.PRICED_UNITS().call(), "0x" + bytes(rules.UNIT().call()).hex())
        except Web3Exception:
            raise ChainError("the configured contract is not one for orders paid by use") from None
        if found != (self.version, self.fee_bps, self.maintenance or nobody, PRICED_UNITS, UNIT):
            raise ChainError("the rules of the contract for orders paid by use differ from the ones known here")
        if account is not None and account.address == self.maintenance:
            raise ChainError("the maintenance address must not trade")

    def max_amount(self) -> int:
        return self.escrow.functions.maxOrderAmount().call()

    def order(self, order_id: str, block="latest") -> MeteredOrder:
        raw = tuple(self.escrow.functions.getOrder(order_id).call(block_identifier=block))
        buyer, seller, amount, deliver_by, window, review_by, state, output = raw[:8]
        return self.order_type(buyer, seller, amount, deliver_by, window, review_by, STATES[state], "0x" + bytes(output).hex(),
                               self.fee_bps, *raw[12:])

    def deliver_use(self, order_id: str, output_digest: str, input_units: int, output_units: int) -> str:
        return self._send(self.escrow.functions.deliver(order_id, output_digest, input_units, output_units))

    def dispute(self, order_id: str, input_units: int, output_units: int) -> str:
        return self._end(order_id, self.escrow.functions.dispute(order_id, input_units, output_units))


class MeteredMarketChain(MeteredChain):
    """The same for the market: 1% of what the seller earns goes to maintenance."""

    field, fee_bps = "metered_market", FEE_BPS


class StagedChain(MeteredChain):
    """The contract for direct orders that the buyer confirms in steps. No fee."""

    artifact, field, version, order_type = "PeerComputeStaged", "staged", 2, StagedOrder

    def deliver_use(self, order_id: str, output_digest: str, input_units: int, output_units: int,
                    confirmed: SignedProgress | None = None) -> str:
        said = confirmed and confirmed.progress
        progress = (said.inputUnits, said.outputUnits, said.textDigest) if said else (0, 0, "0x" + 64 * "0")
        return self._send(self.escrow.functions.deliver(order_id, output_digest, input_units, output_units, progress,
                                                        confirmed.signature if confirmed else "0x"))


class StagedMarketChain(StagedChain):
    field, fee_bps = "staged_market", FEE_BPS
