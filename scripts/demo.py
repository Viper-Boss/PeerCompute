"""Run one complete trade with separate processes and print a report.

  uv run python scripts/demo.py config/provider.simulated.toml
  uv run python scripts/demo.py config/provider.qwen.toml      # needs a running model server

Starts its own test chain on a free port and its own provider, using throwaway keys in a temporary
folder. Exits with 0 only if the trade settled, every balance adds up, and everything it started is gone:
programs, ports and files.
"""

import argparse
import json
import os
import random
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from peercompute.chain import Chain, Deployment
from peercompute.config import ProviderConfig
from peercompute.procs import interrupt_on_termination, spawn, stop

CLI = [sys.executable, "-c", "from peercompute.cli import main; main()"]


_given: dict[int, socket.socket] = {}


def free_port() -> int:
    """For a program that is started later. So it is none of those that the system gives to outgoing connections, which may
    take it meanwhile, and none that was given out here before.

    Several runs may go on side by side and each draws from the same numbers. So this one holds the UDP port of the same number, which
    nobody needs, as long as it lives: another run then takes a different one, also after the program here has ended. Else it looks to
    this run as if its own program were still there."""
    while True:
        port = random.randrange(20000, 32000)
        if port in _given:
            continue
        mark = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if os.name == "nt":  # else two programs may have the same one there
                mark.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            mark.bind(("127.0.0.1", port))
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
        except OSError:
            mark.close()
            continue
        _given[port] = mark
        return port


def is_open(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def wait_for(ready, process: subprocess.Popen, what: str, stop_at: float):
    while time.monotonic() < stop_at:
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
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the trade is abandoned")
    args = parser.parse_args()
    interrupt_on_termination()
    stop_at = time.monotonic() + args.timeout
    utf8 = {**os.environ, "PYTHONUTF8": "1"}
    price = ProviderConfig.load(args.config).offer.price
    chain_port, public_port, admin_port = free_port(), free_port(), free_port()
    rpc, processes, start = f"http://127.0.0.1:{chain_port}", [], 5_000_000
    code, stubborn = 1, []

    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        deployment, homes = tmp / "deployment.json", {r: tmp / r for r in ("provider", "buyer")}
        common = ["--rpc", rpc, "--deployment", str(deployment)]
        text = args.config.read_text(encoding="utf-8-sig")
        for name, port in (("public_port", public_port), ("admin_port", admin_port)):
            text = re.sub(rf"^{name}\s*=.*\n", "", text, flags=re.M)
        ports = f"[server]\npublic_port = {public_port}\nadmin_port = {admin_port}\n"
        config = tmp / "provider.toml"
        config.write_text(text.replace("[server]\n", ports) if "[server]\n" in text else ports + text,
                          encoding="utf-8")

        def cli(*parts, home=None, on_failure=lambda: "") -> str:
            command = [*CLI, *map(str, parts), *(["--home", str(homes[home])] if home else [])]
            name = " ".join(map(str, parts[:2]))
            try:
                done = subprocess.run(command, capture_output=True, encoding="utf-8", env=utf8,
                                      timeout=max(0.1, stop_at - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise SystemExit(f"{name} was not done after {args.timeout:g} seconds in total") from None
            if done.returncode:
                raise SystemExit(f"{name} failed: {done.stdout}{done.stderr}{on_failure()}")
            return done.stdout

        def standing(addresses: dict) -> tuple[dict, dict]:
            chain = Chain(rpc, Deployment.load(deployment))
            orders = [p.stem for p in (homes["buyer"] / "orders").glob("0x*.json")]
            return ({i: chain.order(i).state for i in orders},
                    {who: chain.balance(a) for who, a in (*addresses.items(), ("escrow", chain.deployment.escrow))})

        log = open(tmp / "provider.log", "w+", encoding="utf-8")
        try:
            processes.append(spawn(
                [*CLI, "dev", "chain", "--port", str(chain_port), "--deployment", str(deployment)],
                stdout=log, stderr=subprocess.STDOUT, env=utf8))
            wait_for(deployment.exists, processes[0], "test chain", stop_at)
            seller = cli("provider", "address", home="provider").strip()
            buyer = cli("buyer", "address", home="buyer").strip()
            cli("dev", "faucet", seller, "--amount", 0, *common)
            cli("dev", "faucet", buyer, "--amount", start, *common)
            who = {"buyer": buyer, "seller": seller}
            processes.append(spawn(
                [*CLI, "provider", "run", str(config), *common, "--home", str(homes["provider"])],
                stdout=log, stderr=subprocess.STDOUT, env=utf8))
            url = f"http://127.0.0.1:{public_port}"
            wait_for(lambda: answers(url + "/v0/info"), processes[1], "provider", stop_at)

            prompt = tmp / "prompt.txt"
            prompt.write_text(args.prompt, encoding="utf-8")
            began = time.monotonic()
            output = cli("buyer", "buy", url, "--max-spend", price, "--prompt-file", prompt, "--max-tokens",
                         args.max_tokens, "--seller", seller, "--yes", *common, home="buyer",
                         on_failure=lambda: "final state and balances: " + json.dumps(standing(who)))
            elapsed = time.monotonic() - began

            order_id = re.search(r"^order (0x\w{64})$", output, re.M)[1]
            record = json.loads((homes["buyer"] / f"orders/{order_id}.json").read_text(encoding="utf-8"))
            states, balances = standing(who)
            state = states[order_id]
            log.flush()
            journal = (tmp / "provider.log").read_text(encoding="utf-8")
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
            code = 0 if all(checks.values()) else 1
        finally:
            stubborn = [p.pid for p in reversed(processes) if not stop(p)]
            log.close()
            left = [port for port in (chain_port, public_port, admin_port) if is_open(port)]
            if stubborn or left:
                print(f"cleanup problem: had to kill {stubborn}, ports still open {left}", file=sys.stderr)
    # Leaving the block deleted the folder; that fails loudly if any program still holds a file in it.
    return code or int(bool(stubborn or left))


if __name__ == "__main__":
    raise SystemExit(main())
