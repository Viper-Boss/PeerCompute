"""The coin that orders are settled in: which chain, which contract, and whole numbers only.

A coin is its chain and its address. Name, symbol and decimals are what a contract says about itself, so anybody can
make one that says "USDC". The address has to be the configured one, and the code at the addresses has to be code this
project knows: that of the simulated coin, and that of the settlement contracts.

Here only a SIMULATED coin on the local test chain can be used. The public test networks below are written down with
Circle's addresses for later and are switched off: nothing in this program connects to them, and no setting turns them on.
"""

import json
import re
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

from eth_utils import keccak

from .protocol import CHAIN_ID

DECIMALS = 6
ONE = 10**DECIMALS
LARGEST = 2**256 - 1
SOURCE = "https://developers.circle.com/stablecoins/usdc-contract-addresses"  # read on 2026-12-29


class AssetError(RuntimeError):
    """The coin, the chain or a contract is not the one that was agreed on. Nothing was sent."""


@dataclass(frozen=True)
class Asset:
    chain_id: int
    address: str | None  # None: created anew with each local test chain, so it stands in the deployment file
    label: str
    symbol: str
    simulated: bool
    enabled: bool = False

    def view(self) -> dict:
        return {"chain_id": self.chain_id, "address": self.address, "label": self.label, "symbol": self.symbol,
                "decimals": DECIMALS, "simulated": self.simulated}


# The coins whose code this program accepts, by the name of the contract.
LOCAL = {
    "SimulatedUSDC": Asset(CHAIN_ID, None, "模拟 USDC（仅本机测试链，没有价值）", "simUSDC", True, True),
    "MockUSD": Asset(CHAIN_ID, None, "测试币 mUSD（旧测试链，没有价值）", "mUSD", True, True),  # chains of earlier versions
}
# Native USDC on public test networks: addresses from SOURCE; chain ids from https://chainid.network. Switched off.
TESTNETS = {
    name: Asset(chain_id, address, f"USDC（{name} 测试网，未启用）", "USDC", False)
    for name, chain_id, address in (
        ("Ethereum Sepolia", 11155111, "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238"),
        ("Base Sepolia", 84532, "0x036CbD53842c5426634e7929541eC2318f3dCF7e"),
        ("Arbitrum Sepolia", 421614, "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d"),
        ("OP Sepolia", 11155420, "0x5fd84259d66Cd46123540766Be93DFE6D43130D7"),
        ("Polygon PoS Amoy", 80002, "0x41E94Eb019C0762f9Bfcf9Fb1E58725BfB0e7582"),
        ("Avalanche Fuji", 43113, "0x5425890298aed601595a70AB815c96711a31Bc65"),
    )
}


# -- amounts ------------------------------------------------------------------------------------------
def parse(text: str) -> int:
    """An amount as people write it, in base units. One spelling only, and never through a float."""
    if not isinstance(text, str) or not re.fullmatch(r"(0|[1-9][0-9]{0,30})(\.[0-9]{1,6})?", text):
        raise AssetError("an amount is written like 12 or 12.345678, with at most 6 decimals")
    whole, _, part = text.partition(".")
    return int(whole) * ONE + int(part.ljust(DECIMALS, "0"))


def show(amount: int) -> str:
    amount = whole(amount)
    text = f"{amount // ONE}.{amount % ONE:06d}".rstrip("0")
    return text.rstrip(".")


def whole(amount) -> int:
    """Base units: a whole number that fits the contract. `True` and 1.0 are none."""
    if type(amount) is not int or not 0 <= amount <= LARGEST:
        raise AssetError("an amount in base units is a whole number that is not negative")
    return amount


# -- contracts ----------------------------------------------------------------------------------------
@cache
def _known() -> dict:
    return json.loads((files("peercompute") / "artifacts" / "known_code.json").read_text(encoding="utf-8"))


def code_digest(code: bytes, holes: list) -> str:
    """Of the code without the values that its constructor wrote into it, such as the address of the coin."""
    code = bytearray(code)
    for start, length in holes:
        code[start:start + length] = bytes(length)
    return "0x" + keccak(bytes(code)).hex()


def recognise(code: bytes, names) -> str | None:
    """Which of these contracts this is the code of. All versions this project ever deployed count."""
    for name in names:
        for known in _known()[name]:
            if len(code) == known["length"] and code_digest(code, known["holes"]) == known["digest"]:
                return name
    return None


def check_coin(w3, address: str) -> Asset:
    """That the coin at this address is one of the local simulated ones."""
    code = bytes(w3.eth.get_code(address))
    if not code:
        raise AssetError("there is no coin at the configured address")
    if (name := recognise(code, LOCAL)) is None:
        raise AssetError("the coin at the configured address is not the simulated one of this project;"
                         " its name and symbol prove nothing")
    kind = LOCAL[name]
    return Asset(kind.chain_id, address, kind.label, kind.symbol, kind.simulated, kind.enabled)


def check_escrow(w3, address: str, name: str) -> None:
    code = bytes(w3.eth.get_code(address))
    if not code:
        raise AssetError("no escrow contract at the configured address")
    if recognise(code, (name,)) is None:
        raise AssetError(f"the code at the configured address is not that of {name}; no money goes there")
