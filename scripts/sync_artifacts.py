"""Copy ABI and bytecode from `forge build` output into the Python package.

Run after changing a contract. `--check` only reports whether the committed copies are current.
"""

import json
import sys
from pathlib import Path

from eth_utils import keccak

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "src/peercompute/artifacts"


def render(name: str) -> str:
    raw = json.loads((ROOT / f"contracts/out/{name}.sol/{name}.json").read_text(encoding="utf-8"))
    return json.dumps({"abi": raw["abi"], "bytecode": raw["bytecode"]["object"]}, indent=1) + "\n"


MONEY = ("MockUSD", "SimulatedUSDC", "PeerComputeEscrow", "PeerComputeMarket", "PeerComputeNodeMarket", "PeerComputeMetered",
         "PeerComputeStaged")


def code_of(name: str) -> dict:
    """How to recognise a deployed contract that holds or is money: its code without what the constructor wrote into it."""
    raw = json.loads((ROOT / f"contracts/out/{name}.sol/{name}.json").read_text(encoding="utf-8"))["deployedBytecode"]
    code, holes = bytearray.fromhex(raw["object"][2:]), sorted(
        [place["start"], place["length"]] for places in raw.get("immutableReferences", {}).values() for place in places)
    for start, length in holes:
        code[start:start + length] = bytes(length)
    return {"digest": "0x" + keccak(bytes(code)).hex(), "length": len(code), "holes": holes}


def known_code() -> str:
    """Adds what is new. What was there stays: chains of earlier versions run that code, and their orders must be settled."""
    path = TARGET / "known_code.json"
    known = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for name in MONEY:
        versions = known.setdefault(name, [])
        if (now := code_of(name)) not in versions:
            versions.append(now)
    return json.dumps(known, sort_keys=True) + "\n"


def main() -> int:
    stale = False
    names = ("PeerComputeEscrow", "MockUSD", "SimulatedUSDC", "PeerComputeMarket", "PeerComputeListings", "PeerComputeNodes",
             "PeerComputeNodeMarket", "PeerComputeAttestations", "PeerComputeDisputes",
             "PeerComputeMetered", "PeerComputeStaged")
    for path, text in [*((TARGET / f"{name}.json", render(name)) for name in names), (TARGET / "known_code.json", known_code())]:
        if "--check" in sys.argv:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale = True
                print(f"stale: {path.relative_to(ROOT)}")
        else:
            path.write_text(text, encoding="utf-8", newline="\n")
    return int(stale)


if __name__ == "__main__":
    raise SystemExit(main())
