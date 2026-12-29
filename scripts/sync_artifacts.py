"""Copy ABI and bytecode from `forge build` output into the Python package.

Run after changing a contract. `--check` only reports whether the committed copies are current.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "src/peercompute/artifacts"


def render(name: str) -> str:
    raw = json.loads((ROOT / f"contracts/out/{name}.sol/{name}.json").read_text(encoding="utf-8"))
    return json.dumps({"abi": raw["abi"], "bytecode": raw["bytecode"]["object"]}, indent=1) + "\n"


def main() -> int:
    stale = False
    for name in ("PeerComputeEscrow", "MockUSD", "PeerComputeMarket", "PeerComputeListings", "PeerComputeNodes",
                 "PeerComputeNodeMarket", "PeerComputeAttestations", "PeerComputeDisputes",
                 "PeerComputeMetered", "PeerComputeStaged"):
        path, text = TARGET / f"{name}.json", render(name)
        if "--check" in sys.argv:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale = True
                print(f"stale: {path.relative_to(ROOT)}")
        else:
            path.write_text(text, encoding="utf-8", newline="\n")
    return int(stale)


if __name__ == "__main__":
    raise SystemExit(main())
