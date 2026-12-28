"""Access to the local test chain. Every other chain is refused."""

import json
import re
import threading
import time
from dataclasses import asdict, dataclass, replace
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from eth_utils import keccak
from web3 import HTTPProvider, Web3
from web3.exceptions import Web3Exception

from .protocol import CHAIN_ID, FEE_BPS, STATES, Quote


class ChainError(RuntimeError):
    pass


@dataclass(frozen=True)
class Deployment:
    chain_id: int
    escrow: str  # the contract to settle with; in the file, the one without a fee
    token: str
    # The market. Missing in files of earlier versions, which still work for direct orders.
    market: str | None = None
    listings: str | None = None
    maintenance: str | None = None

    @classmethod
    def load(cls, path: Path) -> "Deployment":
        return cls(**json.loads(Path(path).read_text(encoding="utf-8")))

    def save(self, path: Path) -> None:
        """In one step, so that nobody waiting for the file reads half of it."""
        temporary = Path(f"{path}.tmp")
        temporary.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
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


def load_artifact(name: str) -> dict:
    return json.loads((files("peercompute") / "artifacts" / f"{name}.json").read_text(encoding="utf-8"))


def _error_names() -> dict[str, str]:
    names = {}
    for contract in ("PeerComputeEscrow", "MockUSD", "PeerComputeListings"):
        for item in load_artifact(contract)["abi"]:
            if item["type"] == "error":
                types = ",".join(i["type"] for i in item["inputs"])
                names["0x" + keccak(text=f"{item['name']}({types})")[:4].hex()] = item["name"]
    return names


_ERRORS = _error_names()


UNREACHABLE = (Web3Exception, OSError)  # their messages may quote the RPC url, which can contain an access key


def explain(error: Exception) -> str:
    if isinstance(error, OSError):
        return f"test chain unreachable: {type(error).__name__}"
    text = str(error)
    for selector, name in _ERRORS.items():
        if selector in text:
            return name
    return re.sub(r"\S*://\S*", "(url)", text)[:300]


def connect(rpc_url: str) -> Web3:
    w3 = Web3(HTTPProvider(rpc_url, request_kwargs={"timeout": 10}))
    try:
        actual = w3.eth.chain_id
    except Exception as error:
        parts = urlsplit(rpc_url)
        host = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname
        raise ChainError(f"cannot reach test chain at {host}") from None
    if actual != CHAIN_ID:
        raise ChainError(f"refusing chain id {actual}: only the local test chain {CHAIN_ID} is allowed")
    return w3


class Chain:
    """One settlement contract on the test chain: here the one without a fee."""

    artifact, fee_bps = "PeerComputeEscrow", 0

    def __init__(self, rpc_url: str, deployment: Deployment, account=None):
        self.w3 = connect(rpc_url)
        if deployment.chain_id != CHAIN_ID:
            raise ChainError("deployment file is for another chain")
        self.deployment = deployment
        self.base_escrow = deployment.escrow  # the contract without a fee
        self.account = account
        self._send_lock = threading.Lock()
        self._rpc_url, self._market = rpc_url, None
        self.escrow = self.w3.eth.contract(deployment.escrow, abi=load_artifact(self.artifact)["abi"])
        self.token = self.w3.eth.contract(deployment.token, abi=load_artifact("MockUSD")["abi"])
        if not self.w3.eth.get_code(deployment.escrow):
            raise ChainError("no escrow contract at the configured address")
        if self.escrow.functions.token().call() != deployment.token:
            raise ChainError("escrow uses a different token than configured")

    def market(self) -> "MarketChain":
        if self._market is None:
            self._market = MarketChain(self._rpc_url, self.deployment, self.account)
        return self._market

    def block_time(self) -> int:
        """Time of the latest block. A deadline has passed for the contract only once this is beyond it."""
        return self.w3.eth.get_block("latest")["timestamp"]

    def now(self) -> int:
        """Cautious clock for "is there still time?": the later of this computer's and the chain's."""
        return max(int(time.time()), self.block_time())

    def order(self, order_id: str) -> Order:
        raw = self.escrow.functions.getOrder(order_id).call()
        # web3 may return a tuple or a named structure; positions are the same.
        buyer, seller, amount, deliver_by, window, review_by, state, output = tuple(raw)
        return Order(
            buyer, seller, amount, deliver_by, window, review_by, STATES[state], "0x" + bytes(output).hex(),
            self.fee_bps,
        )

    def balance(self, address: str) -> int:
        return self.token.functions.balanceOf(address).call()

    def _send(self, call) -> str:
        if self.account is None:
            raise ChainError("no account configured")
        try:
            with self._send_lock:
                tx = call.build_transaction(
                    {
                        "from": self.account.address,
                        "nonce": self.w3.eth.get_transaction_count(self.account.address, "pending"),
                        "chainId": CHAIN_ID,
                    }
                )
                sent = self.w3.eth.send_raw_transaction(self.account.sign_transaction(tx).raw_transaction)
                mined = self.w3.eth.wait_for_transaction_receipt(sent, timeout=30)
        except (Web3Exception, ValueError, OSError) as error:
            raise ChainError(explain(error)) from error
        if mined["status"] != 1:
            raise ChainError("transaction reverted")
        return "0x" + bytes(sent).hex()

    def approve(self, amount: int) -> str:
        return self._send(self.token.functions.approve(self.deployment.escrow, amount))

    def allowance(self) -> int:
        """How much the escrow may still take from this account."""
        return self.token.functions.allowance(self.account.address, self.deployment.escrow).call()

    def fund(self, quote: Quote, signature: str) -> str:
        return self._send(self.escrow.functions.fund(tuple(quote.model_dump().values()), signature))

    def height(self) -> int:
        return self.w3.eth.block_number

    def payments(self, first: int, last: int) -> dict[str, int]:
        """Orders of this seller paid in these blocks, with their delivery deadlines. One query for all of them."""
        logs = self.escrow.events.Funded.get_logs(
            argument_filters={"seller": self.account.address}, from_block=first, to_block=last
        )
        return {"0x" + bytes(entry["args"]["orderId"]).hex(): entry["args"]["deliverBy"] for entry in logs}

    def paid_until(self, block: int) -> set[str]:
        """Orders of this seller paid in or before `block`, all judged by the same moment."""
        return set(self.payments(0, block))

    def find_fund_tx(self, order_id: str) -> str | None:
        """The payment of an order, in case this buyer stopped before writing it down."""
        logs = self.escrow.events.Funded.get_logs(argument_filters={"orderId": order_id}, from_block=0)
        return "0x" + bytes(logs[0]["transactionHash"]).hex() if logs else None

    def deliver(self, order_id: str, output_digest: str) -> str:
        return self._send(self.escrow.functions.deliver(order_id, output_digest))

    def close(self, action: str, order_id: str) -> str:
        if action not in ("confirm", "reject", "claim", "refund"):
            raise ValueError(action)
        return self._send(self.escrow.functions[action](order_id))


class MarketChain(Chain):
    """The settlement contract of the market, checked against the rules this program knows, and its notice board."""

    artifact, fee_bps = "PeerComputeMarket", FEE_BPS

    def __init__(self, rpc_url: str, deployment: Deployment, account=None):
        if not (deployment.market and deployment.listings and deployment.maintenance):
            raise ChainError("the deployment file names no market; `dev chain` of this version creates one")
        super().__init__(rpc_url, replace(deployment, escrow=deployment.market), account)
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

    def revision(self, service_id: bytes) -> int:
        """The last one this account used for a service."""
        return self.board.functions.revisionOf(self.account.address, service_id).call()

    def publish(self, service_id: bytes, revision: int, expires_at: int, data: bytes) -> str:
        return self._send(self.board.functions.publish(service_id, revision, expires_at, data))

    def withdraw(self, service_id: bytes, revision: int) -> str:
        return self._send(self.board.functions.withdraw(service_id, revision))
