"""Start Anvil, deploy the contracts and hand out test money. Uses Anvil's unlocked accounts, so no
deployer key exists anywhere in this project."""

import shutil
import subprocess
import time
from pathlib import Path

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
    process = subprocess.Popen(
        [find_anvil(), "--host", "127.0.0.1", "--port", str(port), "--chain-id", str(CHAIN_ID), "--silent"]
    )
    for _ in range(100):
        if process.poll() is not None:
            raise ChainError(f"anvil exited with code {process.returncode} (is port {port} in use?)")
        try:
            connect(f"http://127.0.0.1:{port}")
            return process
        except ChainError:
            time.sleep(0.1)
    process.terminate()
    raise ChainError("anvil did not start")


def deploy(rpc_url: str) -> Deployment:
    w3 = connect(rpc_url)
    deployer = w3.eth.accounts[0]

    def create(name: str, *args) -> str:
        artifact = load_artifact(name)
        contract = w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])
        tx = contract.constructor(*args).transact({"from": deployer})
        return w3.eth.wait_for_transaction_receipt(tx)["contractAddress"]

    token = create("MockUSD")
    return Deployment(CHAIN_ID, create("PeerComputeEscrow", token, MAX_ORDER), token)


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
