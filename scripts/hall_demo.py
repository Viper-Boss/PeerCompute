"""One command for a complete local market with both pages, until Ctrl+C. 一条命令启动本机演示市场。

  uv run python scripts/hall_demo.py

Starts a test chain, simulated sellers, the buyer's hall and a seller's console on 127.0.0.1, with throwaway keys and
worthless tokens in a temporary folder that is removed at the end. No model runs: every answer is marked as simulated.
`--strange-text` adds a seller whose listing contains HTML, to see that it is shown as text.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from demo import CLI, answers, free_port, is_open, wait_for

from peercompute.procs import interrupt_on_termination, spawn, stop

SELLERS = {"alice": ("模拟模型 A", 250_000), "bob": ("模拟模型 B", 180_000), "carol": ("模拟模型 A", 320_000)}
STRANGE = "<img src=x onerror=document.title='broken'><b>模型</b>" + "长" * 60
CONFIG = """[server]
public_port = {public}
admin_port = {admin}
publish_load = true

[offer]
price = {price}  # 每次请求的总价，1000000 = 1 mUSD
quote_ttl = 300
reservation_ttl = 120
max_concurrency = 2

[terms]
model = {model}
revision = "none"
weights_sha256 = "none"
quantization = "none"
license = "none"
backend = "simulated"
max_prompt_chars = 4000
max_output_tokens = 512

[idle]
enabled = false
signals_file = "signals.json"  # 只读模拟信号
min_idle_seconds = 600
min_vram_gb = 16
max_power_w = 200
max_temperature_c = 70
hours = ["22:00-08:00"]
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--strange-text", action="store_true")
    parser.add_argument("--json", type=Path, help="write the two addresses into this new file, for a test")
    options = parser.parse_args()
    sellers = {**SELLERS, **({"mallory": (STRANGE, 100_000)} if options.strange_text else {})}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        root, processes = Path(name), []
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "PEERCOMPUTE_RPC": f"http://127.0.0.1:{(chain_port := free_port())}"}

        def start(node, *command):
            log = open(root / f"{len(processes)}.log", "w", encoding="utf-8")
            with log:
                processes.append(spawn([*CLI, *map(str, command)], cwd=root / node, env=env, stdout=log, stderr=subprocess.STDOUT))
            return processes[-1], root / f"{len(processes) - 1}.log"

        def run(node, *command):
            return subprocess.run([*CLI, *map(str, command)], cwd=root / node, env=env, check=True, capture_output=True,
                                  encoding="utf-8", timeout=60).stdout.strip()

        def page(node, *command):
            port = free_port()
            process, log = start(node, *command, "--port", port)
            wait_for(lambda: is_open(port), process, "page", time.monotonic() + 60)
            return re.search(r"http://\S+#key=\S+", log.read_text(encoding="utf-8"))[0]

        try:
            for node in ("operator", "buyer", *sellers):
                (root / node).mkdir()
            print("正在启动本机模拟链和卖家，大约需要半分钟……", flush=True)
            chain, _ = start("operator", "dev", "chain", "--port", chain_port)
            deployment = root / "operator" / "deployment.json"
            wait_for(deployment.exists, chain, "test chain", time.monotonic() + 60)
            for node in ("buyer", *sellers):
                shutil.copy(deployment, root / node)
                run("operator", "dev", "faucet", run(node, "buyer" if node == "buyer" else "provider", "address"),
                    "--amount", 5_000_000 if node == "buyer" else 0)
            ports = {}
            for node, (model, price) in sellers.items():
                ports[node] = public, admin = free_port(), free_port()
                (root / node / "provider.toml").write_text(CONFIG.format(
                    public=public, admin=admin, price=price, model=json.dumps(model, ensure_ascii=False)), encoding="utf-8")
                process, _ = start(node, "provider", "run", "provider.toml", "--market")
                wait_for(lambda url=f"http://127.0.0.1:{public}/v0/info": answers(url), process, "seller", time.monotonic() + 60)
                run(node, "market", "publish", "provider.toml", "chat")
            hall = page("buyer", "market", "hall")
            console = page("alice", "provider", "console", "--admin-port", ports["alice"][1])
            print(f"\n买家交易大厅： {hall}\n卖家控制台：   {console}\n\n在浏览器打开以上完整地址。按 Ctrl+C 结束，所有测试数据会一并删除。"
                  "\n仅限本机模拟链和测试币，回答也是模拟的。", flush=True)
            if options.json:
                options.json.write_text(json.dumps({"hall": hall, "console": console, "chain": env["PEERCOMPUTE_RPC"]}), encoding="utf-8")
            while all(p.poll() is None for p in processes):
                time.sleep(0.5)
            print("有程序意外结束。")
            return 1
        except KeyboardInterrupt:
            return 0
        finally:
            print("正在关闭……", flush=True)
            for process in reversed(processes):
                stop(process)


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
