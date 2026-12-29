"""Start Anvil, deploy the contracts and hand out test money. Uses Anvil's unlocked accounts, so no
deployer key exists anywhere in this project."""

import shutil
import subprocess
import time
from pathlib import Path

from eth_utils import to_checksum_address

from .chain import ChainError, Deployment, connect, load_artifact
from .protocol import CHAIN_ID

MAX_ORDER = 10_000_000  # 10 mUSD; there is no arbitration, so orders stay small


def find_anvil() -> str:
    packages = Path(__file__).resolve().parents[2] / "contracts/node_modules/@foundry-rs"
    for candidate in packages.glob("anvil-*/bin/anvil*"):
        return str(candidate)
    if found := shutil.which("anvil"):
        return found
    raise ChainError("anvil not found: run `npm ci` in contracts/")


def start_anvil(port: int) -> subprocess.Popen:
    """Transactions are mined at once, and an empty block follows every second.

    Without the empty blocks an idle chain's clock stands still: Anvil judges a transaction by the latest
    block, so refunds and claims would be refused as too early until something else happened to be mined.
    Old states are dropped instead of piling up on disk. `--prune-history` would do that too, but keeps only
    the newest state, so any read that coincides with a new block fails with BlockOutOfRangeError.
    """
    process = subprocess.Popen(
        [find_anvil(), "--host", "127.0.0.1", "--port", str(port), "--chain-id", str(CHAIN_ID), "--silent",
         "--block-time", "1", "--mixed-mining", "--max-persisted-states", "1"]
    )
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise ChainError(f"anvil exited with code {process.returncode} (is port {port} in use?)")
            try:
                connect(f"http://127.0.0.1:{port}")
                return process
            except ChainError:
                time.sleep(0.1)
        raise ChainError("anvil did not start")
    except BaseException:  # Ctrl+C included: never leave it running unattended
        stop_anvil(process)
        raise


def stop_anvil(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def deploy(rpc_url: str, maintenance: str | None = None) -> Deployment:
    """`maintenance` receives the market's fee. By default one of Anvil's own accounts, used for nothing else."""
    w3 = connect(rpc_url)
    maintenance = to_checksum_address(maintenance or w3.eth.accounts[-1])
    deployer = w3.eth.accounts[0]

    def create(name: str, *args) -> str:
        artifact = load_artifact(name)
        contract = w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])
        tx = contract.constructor(*args).transact({"from": deployer})
        return w3.eth.wait_for_transaction_receipt(tx)["contractAddress"]

    token = create("MockUSD")
    escrow = create("PeerComputeEscrow", token, MAX_ORDER)
    market = create("PeerComputeMarket", token, MAX_ORDER, maintenance)
    listings, nodes = create("PeerComputeListings"), create("PeerComputeNodes")
    node_market = create("PeerComputeNodeMarket", token, MAX_ORDER, maintenance, nodes)
    return Deployment(
        CHAIN_ID, escrow, token, market, listings, maintenance, node_market, nodes,
        create("PeerComputeAttestations", nodes), create("PeerComputeDisputes", [escrow, market, node_market]),
        create("PeerComputeMetered", token, MAX_ORDER, "0x" + 40 * "0"), create("PeerComputeMetered", token, MAX_ORDER, maintenance),
    )


def faucet(rpc_url: str, deployment: Deployment, address: str, amount: int) -> None:
    """Give `address` 1 test ETH for gas and `amount` base units of mUSD."""
    w3 = connect(rpc_url)
    sender = w3.eth.accounts[0]
    token = w3.eth.contract(deployment.token, abi=load_artifact("MockUSD")["abi"])
    for tx in (
        w3.eth.send_transaction({"from": sender, "to": address, "value": 10**18}),
        token.functions.mint(address, amount).transact({"from": sender}),
    ):
        w3.eth.wait_for_transaction_receipt(tx)
