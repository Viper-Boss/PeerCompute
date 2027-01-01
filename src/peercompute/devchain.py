"""Start Anvil, deploy the contracts and hand out test money. Uses Anvil's unlocked accounts, so no
deployer key exists anywhere in this project."""

import re
import secrets
import shutil
import subprocess
import threading
from pathlib import Path

from eth_utils import to_checksum_address

from .chain import Chain, ChainError, Deployment, connect, load_artifact
from .protocol import CHAIN_ID

MAX_ORDER = 10_000_000  # 10 mUSD; there is no arbitration, so orders stay small


def find_anvil() -> str:
    packages = Path(__file__).resolve().parents[2] / "contracts/node_modules/@foundry-rs"
    for candidate in packages.glob("anvil-*/bin/anvil*"):
        return str(candidate)
    if found := shutil.which("anvil"):
        return found
    raise ChainError("anvil not found: run `npm ci` in contracts/")


class Anvil(subprocess.Popen):
    rpc_url: str = ""
    reader: threading.Thread | None = None

    def read_output(self, ready: threading.Event) -> None:
        # Never print or store Anvil's banner (it contains test keys). Keep draining the pipe
        # after startup, otherwise a busy node can block when the pipe fills with RPC logs.
        with self.stdout as lines:
            for line in lines:
                if match := re.fullmatch(rb"Listening on 127\.0\.0\.1:(\d{1,5})", line.strip()):
                    port = int(match[1])
                    if 1 <= port <= 65535:
                        self.rpc_url = f"http://127.0.0.1:{port}"
                    break
            ready.set()  # also on EOF, e.g. when the requested port is already taken
            while lines.read(65536):
                pass


def start_anvil(port: int | None = None) -> Anvil:
    """Let Anvil bind a free port itself unless a particular one was requested. Read process.rpc_url.

    Transactions are mined at once, and an empty block follows every second.

    Without the empty blocks an idle chain's clock stands still: Anvil judges a transaction by the latest
    block, so refunds and claims would be refused as too early until something else happened to be mined.
    Old states are dropped instead of piling up on disk. `--prune-history` would do that too, but keeps only
    the newest state, so any read that coincides with a new block fails with BlockOutOfRangeError.
    """
    if port is not None and not 1 <= port <= 65535:
        raise ChainError("invalid anvil port")
    ready = threading.Event()
    process = Anvil(
        [find_anvil(), "--host", "127.0.0.1", "--port", str(port or 0), "--chain-id", str(CHAIN_ID),
         "--color", "never", "--block-time", "1", "--mixed-mining", "--max-persisted-states", "1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,  # keep test keys and RPC logs out of captured output
    )
    try:
        # A successful RPC probe alone can come from another node already on that port.
        process.reader = threading.Thread(target=process.read_output, args=(ready,), daemon=True)
        process.reader.start()
        if not ready.wait(10):
            raise ChainError("anvil did not announce its listening port")
        if not process.rpc_url or process.poll() is not None:
            try:
                code = process.wait(1)  # EOF can just precede process exit
            except subprocess.TimeoutExpired:
                raise ChainError("anvil did not report a valid listening port") from None
            raise ChainError(f"anvil exited with code {code} before listening on port {port or 'auto'}")
        if port is not None and process.rpc_url != f"http://127.0.0.1:{port}":
            raise ChainError("anvil did not bind the requested port")
        connect(process.rpc_url)
        if process.poll() is not None:
            raise ChainError(f"anvil exited with code {process.returncode}")
        return process
    except BaseException:  # Ctrl+C included: never leave it running unattended
        stop_anvil(process)
        raise


def stop_anvil(process: Anvil) -> None:
    process.terminate()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    if process.reader and process.reader.ident is not None:
        process.reader.join()
    else:
        process.stdout.close()


def deploy(rpc_url: str, maintenance: str | None = None, deployer: str | None = None) -> Deployment:
    """`maintenance` receives the market's fee. By default one of Anvil's own accounts, used for nothing else."""
    w3 = connect(rpc_url)
    return _complete(w3, None, to_checksum_address(maintenance or w3.eth.accounts[-1]), deployer)


def extend(rpc_url: str, deployment: Deployment, maintenance: str | None = None) -> Deployment:
    """Add the contracts that a deployment of an earlier version lacks. Those it has stay as they are, with all orders."""
    chain = Chain(rpc_url, deployment)  # checks that they are really there
    if deployment.maintenance and maintenance and to_checksum_address(maintenance) != deployment.maintenance:
        raise ChainError("the maintenance address of a market never changes")
    return _complete(chain.w3, deployment, to_checksum_address(deployment.maintenance or maintenance or chain.w3.eth.accounts[-1]))


def _complete(w3, old: Deployment | None, maintenance: str, deployer: str | None = None) -> Deployment:
    # A new account each time. The address of a contract follows from the account that creates it, so with a fixed one
    # every test chain would have the same contracts, and a quote signed for one market would be valid in all others.
    deployer = to_checksum_address(deployer or "0x" + secrets.token_hex(20))
    for method, values in (("anvil_setBalance", [deployer, hex(10**18)]), ("anvil_impersonateAccount", [deployer])):
        if "error" in (said := w3.provider.make_request(method, values)):
            raise ChainError(f"the test chain refuses {method}: {str(said['error'])[:100]}")

    def create(name: str, *args) -> str:
        artifact = load_artifact(name)
        contract = w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])
        tx = contract.constructor(*args).transact({"from": deployer})
        return w3.eth.wait_for_transaction_receipt(tx)["contractAddress"]

    def keep(name: str, *made) -> str:
        return old and getattr(old, name) or create(*made)

    token = keep("token", "SimulatedUSDC")  # an earlier chain keeps its coin
    escrow = keep("escrow", "PeerComputeEscrow", token, MAX_ORDER)
    market = keep("market", "PeerComputeMarket", token, MAX_ORDER, maintenance)
    listings, nodes = keep("listings", "PeerComputeListings"), keep("nodes", "PeerComputeNodes")
    node_market = keep("node_market", "PeerComputeNodeMarket", token, MAX_ORDER, maintenance, nodes)
    return Deployment(
        CHAIN_ID, escrow, token, market, listings, maintenance, node_market, nodes,
        keep("attestations", "PeerComputeAttestations", nodes),
        keep("disputes", "PeerComputeDisputes", [escrow, market, node_market]),
        keep("metered", "PeerComputeMetered", token, MAX_ORDER, "0x" + 40 * "0"),
        keep("metered_market", "PeerComputeMetered", token, MAX_ORDER, maintenance),
        *(staged := [keep("staged", "PeerComputeStaged", token, MAX_ORDER, "0x" + 40 * "0"),
                     keep("staged_market", "PeerComputeStaged", token, MAX_ORDER, maintenance)]),
        # A register knows its contracts for good, so these have one of their own.
        keep("staged_disputes", "PeerComputeDisputes", staged),
    )


def faucet(rpc_url: str, deployment: Deployment, address: str, amount: int) -> None:
    """Give `address` 1 test ETH for gas and `amount` base units of its simulated coin."""
    w3 = connect(rpc_url)
    address = to_checksum_address(address)  # other programs may write it in small letters
    sender = w3.eth.accounts[0]
    token = w3.eth.contract(deployment.token, abi=load_artifact("SimulatedUSDC")["abi"])
    for tx in (
        w3.eth.send_transaction({"from": sender, "to": address, "value": 10**18}),
        token.functions.mint(address, amount).transact({"from": sender}),
    ):
        w3.eth.wait_for_transaction_receipt(tx)
