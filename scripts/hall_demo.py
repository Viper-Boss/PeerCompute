"""One command for a complete local market with both pages, until Ctrl+C. 一条命令启动本机演示市场。

  uv run python scripts/hall_demo.py

Starts a test chain, simulated sellers, the buyer's hall and a seller's console on 127.0.0.1, with throwaway keys and
worthless tokens in a temporary folder that is removed at the end. No model runs: every answer is marked as simulated.
The hall passes the sellers' listings on between two simulated network segments, which its page can cut apart.
Measurements, a mistake of the meter and its correction are made up as well, to show how a score is explained.
`--one-card` adds two more sellers whose models share one made-up card and do not fit on it together.
`--strange-text` adds a seller whose listing contains HTML, to see that it is shown as text.
`--linked` lets alice send the buyer a few test coins first, so that the buyer's orders raise her score no more.
`--line` puts a line between the buyer's hall and the test chain that a test can cut, see chain_line.py. --json then names its
control address, which also understands {"do": "restart"}: the hall ends, or is killed with "kill": true, and starts again.
With --wallet its simulated wallet ends and starts with it.
`--second same|copy` starts a second hall for the same wallet: over the same folder, or over one of its own with a copy of the test
key. --json then has its addresses, its folder and, with --line, its own line below "second". `--apart` lets the second one use
another folder for the locks of its wallet, so that the two programs cannot agree, as on two computers.
`--history` puts a long invented past into the buyer's folder and onto the chain first, for the page with the bill: 158 orders of
every kind and end, some with a record that is missing or damaged, see bill_world.py. Because the payment of one of them stays
unknown, this hall refuses every new order, as it should. --json then says below "history" how many there are.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import bill_world
from chain_line import ChainLine
from demo import CLI, answers, free_port, is_open, wait_for

from peercompute.chain import Chain, Deployment
from peercompute.local import load_or_create_key
from peercompute.procs import interrupt_on_termination, kill_tree, spawn, stop

SELLERS = {"alice": ("模拟模型 A", 250_000), "bob": ("模拟模型 B", 180_000), "carol": ("模拟模型 A", 320_000)}
MEASURED = {"bob": "一次误判，已由计量方更正，卖家也登记过异议", "carol": "模拟计量显示产出超过保守产能"}
NODE = """
[node]
id = "node-1"
pool = "{name}-rig"
gpu = "simulated"
gpu_count = 1
vram_gb = 24
engine = "simulated"
pool_concurrency = 2
"""
BY_USE = {"alice": """
[metered]
input_price = 100000  # 每千字符，1000000 = 1 mUSD
output_price = 400000
max_output_chars = 2000

[fleet]
simulated = true  # 三台机器都在这一个程序里，没有真实网络
seats = 2
machines = 3
here = 1  # 点“模拟断网”后，这一侧只剩一台，不到半数
"""}
ONE_CARD = {"dora": ("模拟大模型 C", 210_000, 16), "emil": ("模拟模型 D", 150_000, 12)}
CARD = """
[metered]
input_price = 100000
output_price = 400000
max_output_chars = 2000

[card]
simulated = true  # 显存、模型大小和装载时间都是这里填的数字，不读取真实显卡
folder = "../card"  # 两个程序共用
memory_gb = 24
seats = 2
model_gb = {gb}
load_seconds = 4
stay_seconds = 5
"""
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
    parser.add_argument("--linked", action="store_true")
    parser.add_argument("--one-card", action="store_true", help="two more models that share one simulated card")
    parser.add_argument("--json", type=Path, help="write the two addresses and the buyer's folder into this new file, for a test")
    parser.add_argument("--wallet", action="store_true", help="with --json, too, ask in the simulated wallet before every payment")
    parser.add_argument("--line", action="store_true", help="with a line between the hall and the chain that a test can cut")
    parser.add_argument("--second", choices=("same", "copy"), help="another hall for the same wallet: same folder, or one with a copy of the key")
    parser.add_argument("--apart", action="store_true", help="the second hall cannot agree with the first one about the wallet")
    parser.add_argument("--history", action="store_true", help="with a long invented history of the buyer, for the bill")
    options = parser.parse_args()
    if options.apart and not options.second:
        parser.error("--apart is about the hall of --second")
    sellers = {**SELLERS, **({"mallory": (STRANGE, 100_000)} if options.strange_text else {})}
    if options.one_card:
        sellers |= {name: said[:2] for name, said in ONE_CARD.items()}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        root, processes, halls, changing = Path(name), [], [], threading.RLock()
        os.environ["PEERCOMPUTE_WALLETS"] = str(root / "wallets")  # nothing of this in the folder of the user, also not from here
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1",
               "PEERCOMPUTE_RPC": f"http://127.0.0.1:{(chain_port := free_port())}"}

        def start(node, *command, through=None):
            log = root / f"{len(list(root.glob('*.log')))}.log"
            with open(log, "w", encoding="utf-8") as out:
                processes.append(spawn([*CLI, *map(str, command)], cwd=root / node, env=env | (through or {}), stdout=out, stderr=subprocess.STDOUT))
            return processes[-1], log

        def run(node, *command):
            done = subprocess.run([*CLI, *map(str, command)], cwd=root / node, env=env, capture_output=True,
                                  encoding="utf-8", timeout=60)
            if done.returncode:
                raise SystemExit(f"{' '.join(map(str, command[:2]))}: {done.stderr.strip()[-300:]}")
            return done.stdout.strip()

        def measure():
            """Five hours pass on the test chain, then a made-up meter reports about two sellers."""
            for method, values in (("evm_increaseTime", [5 * 3600]), ("evm_mine", [])):
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": values}).encode()
                asked = urllib.request.Request(env["PEERCOMPUTE_RPC"], body, {"content-type": "application/json"})
                urllib.request.build_opener(urllib.request.ProxyHandler({})).open(asked, timeout=10).close()
            files = {}
            for node in MEASURED:
                listed = json.loads(run("meter", "market", "list", "--unchecked"))["listings"]
                of = next(e for e in listed if e["listing"].startswith(run(node, "provider", "address")))
                files[node] = root / f"{node}.json"
                run("meter", "meter", "simulate", of["node"]["id"], "--times", 2.3, "--out", files[node])
            (root / "bob" / "words.txt").write_text("示例异议正文，只留在卖家本机。", encoding="utf-8")
            run("bob", "market", "object", "--reason", 1, "--text-file", "words.txt", "--evidence", files["bob"], "--out", "objected.json")
            run("meter", "meter", "correct", root / "bob" / "objected.json", "--reason", 1, "--out", root / "corrected.json")
            trust = root / "buyer" / "trust.toml"
            trust.write_text(f'environment = "test"\nmeters = ["{run("meter", "meter", "address")}"]\n', encoding="utf-8")
            return "--verifiers", trust, "--evidence", root / "corrected.json", "--evidence", files["carol"]

        def page(node, *command, port=None, through=None):
            port = port or free_port()
            process, log = start(node, *command, "--port", port, through=through)
            wait_for(lambda: is_open(port), process, "page", time.monotonic() + 60)
            return re.search(r"http://\S+#key=\S+", log.read_text(encoding="utf-8"))[0]

        def hall(node, command, **more):
            """A hall, and with --line a line of its own that can start it again. What a test has to know about it."""
            def restart(kill=False):
                """The hall once more, at the same port and over the same folder. Its page has a new key."""
                with changing:
                    if (old := mine["process"]) in processes:
                        processes.remove(old)
                        kill_tree(old) if kill else stop(old)
                    try:
                        where = page(node, *command, port=int(re.search(r":(\d+)/", told["hall"])[1]), through=through)
                    except Exception:  # it does not start while the line is cut: the next time perhaps
                        stop(processes.pop())
                        raise
                    mine["process"], told["hall"] = processes[-1], where
                return {"hall": where}

            line = ChainLine(env["PEERCOMPUTE_RPC"], {"restart": restart}) if options.line else None
            through, mine = more | ({"PEERCOMPUTE_RPC": line.url} if line else {}), {"line": line}
            halls.append(mine)
            told = {"hall": page(node, *command, through=through), "home": str(root / node / ".peercompute" / "buyer"), "line": line and line.control}
            mine["process"] = processes[-1]
            return told

        try:
            for node in ("operator", "meter", "buyer", *sellers):
                (root / node).mkdir()
            print("正在启动本机模拟链和卖家，大约需要半分钟……", flush=True)
            chain, _ = start("operator", "dev", "chain", "--port", chain_port)
            deployment = root / "operator" / "deployment.json"
            wait_for(deployment.exists, chain, "test chain", time.monotonic() + 60)
            shutil.copy(deployment, root / "meter")
            for node in ("buyer", *sellers):
                shutil.copy(deployment, root / node)
                run("operator", "dev", "faucet", run(node, "buyer" if node == "buyer" else "provider", "address"),
                    "--amount", 5_000_000 if node == "buyer" else 0)
            past = {}
            if options.history:
                world = bill_world.World(env["PEERCOMPUTE_RPC"], Deployment.load(deployment), root / "buyer" / ".peercompute" / "buyer")
                made = world.add(bill_world.wishes())
                past = {"history": {"orders": len(made), "fixed": sum(n.kind == "fixed" for n in made), "by_use": sum(n.kind != "fixed" for n in made)}}
            if options.linked:
                key, to = load_or_create_key(root / "alice" / ".peercompute" / "provider"), run("buyer", "buyer", "address")
                run("operator", "dev", "faucet", key.address, "--amount", 5)
                chain_of_alice = Chain(env["PEERCOMPUTE_RPC"], Deployment.load(deployment), key)
                chain_of_alice._send(chain_of_alice.token.functions.transfer(to, 5))
            ports = {}
            for node, (model, price) in sellers.items():
                ports[node] = public, admin = free_port(), free_port()
                (root / node / "provider.toml").write_text(CONFIG.format(
                    public=public, admin=admin, price=price, model=json.dumps(model, ensure_ascii=False))
                    + (NODE.format(name=node) if node in MEASURED else "") + BY_USE.get(node, "")
                    + (CARD.format(gb=ONE_CARD[node][2]) if node in ONE_CARD else ""), encoding="utf-8")
                if node in MEASURED:
                    run(node, "market", "register", "provider.toml")
                process, _ = start(node, "provider", "run", "provider.toml", "--market")
                wait_for(lambda url=f"http://127.0.0.1:{public}/v0/info": answers(url), process, "seller", time.monotonic() + 60)
                run(node, "market", "publish", "provider.toml", "chat")
            command = ["market", "hall", "--wallet" if options.wallet or not options.json else "--no-wallet", "--simulate-segments", *measure()]
            first, second = hall("buyer", command), None
            if options.second:
                node = "buyer"
                if options.second == "copy":
                    node = "copy"
                    (root / node / ".peercompute" / "buyer").mkdir(parents=True, mode=0o700)
                    shutil.copy(deployment, root / node)
                    shutil.copy(Path(first["home"]) / "test-key", root / node / ".peercompute" / "buyer")
                second = hall(node, command, **({"PEERCOMPUTE_WALLETS": str(root / "other wallets")} if options.apart else {}))
            console = page("alice", "provider", "console", "--admin-port", ports["alice"][1])
            shared = page("dora", "provider", "console", "--admin-port", ports["dora"][1]) if options.one_card else None
            print(f"\n买家交易大厅： {first['hall']}\n" + (f"同一钱包的第二个大厅：{second['hall']}\n" if second else "") + f"卖家控制台：   {console}\n" + (f"共用显卡的卖家：{shared}\n" if shared else "") + "\n在浏览器打开以上完整地址。按 Ctrl+C 结束，所有测试数据会一并删除。"
                  "\n仅限本机模拟链和测试币，回答也是模拟的。", flush=True)
            told = first | {"console": console, "chain": env["PEERCOMPUTE_RPC"], "card": shared, "second": second, "apart": options.apart} | past
            if options.json:
                options.json.write_text(json.dumps(told), encoding="utf-8")
            while True:
                with changing:
                    if any(p.poll() is not None for p in processes):
                        break
                time.sleep(0.5)
            print("有程序意外结束。")
            return 1
        except KeyboardInterrupt:
            return 0
        finally:
            print("正在关闭……", flush=True)
            for process in reversed(processes):
                stop(process)
            for one in halls:
                if one["line"]:
                    one["line"].close()


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
