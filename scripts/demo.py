"""Run one complete trade with separate processes and print a report.

  uv run python scripts/demo.py config/provider.simulated.toml
  uv run python scripts/demo.py config/provider.qwen.toml      # needs a running model server

Starts its own test chain on a free port and its own provider, using throwaway keys in a temporary
folder. Exits with 0 only if the trade settled and every balance adds up.
"""

import argparse
import json
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from peercompute.chain import Chain, Deployment
from peercompute.config import ProviderConfig

CLI = [sys.executable, "-c", "from peercompute.cli import main; main()"]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_for(ready, process: subprocess.Popen, what: str):
    for _ in range(300):
        if process.poll() is not None:
            raise SystemExit(f"{what} exited with code {process.returncode}")
        if ready():
            return
        time.sleep(0.1)
    raise SystemExit(f"{what} did not start")


def answers(url: str) -> bool:
    try:
        return httpx.get(url, trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", type=Path)
    parser.add_argument("--prompt", default="In one short sentence, what does a GPU do?")
    parser.add_argument("--max-tokens", type=int, default=48)
    args = parser.parse_args()
    price = ProviderConfig.load(args.config).offer.price
    chain_port, public_port, admin_port = free_port(), free_port(), free_port()
    rpc, processes, start = f"http://127.0.0.1:{chain_port}", [], 5_000_000

    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        deployment, homes = tmp / "deployment.json", {r: tmp / r for r in ("provider", "buyer")}
        common = ["--rpc", rpc, "--deployment", str(deployment)]
        text = args.config.read_text()
        for name, port in (("public_port", public_port), ("admin_port", admin_port)):
            text = re.sub(rf"^{name}\s*=.*\n", "", text, flags=re.M)
        ports = f"[server]\npublic_port = {public_port}\nadmin_port = {admin_port}\n"
        config = tmp / "provider.toml"
        config.write_text(text.replace("[server]\n", ports) if "[server]\n" in text else ports + text)

        def cli(*parts, home=None) -> str:
            command = [*CLI, *map(str, parts), *(["--home", str(homes[home])] if home else [])]
            done = subprocess.run(command, capture_output=True, text=True)
            if done.returncode:
                raise SystemExit(f"{' '.join(map(str, parts[:2]))} failed: {done.stdout}{done.stderr}")
            return done.stdout

        log = open(tmp / "provider.log", "w+")
        try:
            processes.append(subprocess.Popen(
                [*CLI, "dev", "chain", "--port", str(chain_port), "--deployment", str(deployment)], stdout=log))
            wait_for(deployment.exists, processes[0], "test chain")
            seller = cli("provider", "address", home="provider").strip()
            buyer = cli("buyer", "address", home="buyer").strip()
            cli("dev", "faucet", seller, "--amount", 0, *common)
            cli("dev", "faucet", buyer, "--amount", start, *common)
            processes.append(subprocess.Popen(
                [*CLI, "provider", "run", str(config), *common, "--home", str(homes["provider"])],
                stdout=log, stderr=subprocess.STDOUT))
            url = f"http://127.0.0.1:{public_port}"
            wait_for(lambda: answers(url + "/v0/info"), processes[1], "provider")

            prompt = tmp / "prompt.txt"
            prompt.write_text(args.prompt)
            began = time.monotonic()
            output = cli("buyer", "buy", url, "--max-spend", price, "--prompt-file", prompt, "--max-tokens",
                         args.max_tokens, "--seller", seller, "--yes", *common, home="buyer")
            elapsed = time.monotonic() - began

            order_id = re.search(r"^order (0x\w{64})$", output, re.M)[1]
            record = json.loads((homes["buyer"] / f"orders/{order_id}.json").read_text())
            chain = Chain(rpc, Deployment.load(deployment))
            balances = {"buyer": chain.balance(buyer), "seller": chain.balance(seller),
                        "escrow": chain.balance(chain.deployment.escrow)}
            state = chain.order(order_id).state
            log.flush()
            journal = (tmp / "provider.log").read_text()
            checks = {
                "order settled": state == "Settled",
                "balances add up": balances == {"buyer": start - price, "seller": price, "escrow": 0},
                "consistency checks passed": "consistency checks: passed" in output,
                "prompt and output not in provider log":
                    args.prompt not in journal and record["delivery"]["output"] not in journal,
            }
            receipt = record["delivery"]["receipt"]
            print(json.dumps({
                "backend": record["offer"]["terms"]["backend"],
                "model": record["offer"]["terms"]["model"],
                "order": order_id,
                "state": state,
                "price": price,
                "balances": balances,
                "transactions": {
                    "fund": record["fund_tx"],
                    "deliver": record["delivery"]["deliver_tx"],
                    "settle": re.search(r"^settled in (0x\w{64})$", output, re.M)[1],
                },
                "usage": {"prompt": receipt["promptTokens"], "completion": receipt["completionTokens"]},
                "seconds": round(elapsed, 2),
                "output": record["delivery"]["output"],
                "checks": checks,
            }, indent=2, ensure_ascii=False))
            return 0 if all(checks.values()) else 1
        finally:
            for process in reversed(processes):
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(15)
                except subprocess.TimeoutExpired:
                    process.kill()
            log.close()


if __name__ == "__main__":
    raise SystemExit(main())
