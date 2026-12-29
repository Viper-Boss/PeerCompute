"""The commands of docs/walkthrough.zh-CN.md, taken from the document and run in its order with the real programs."""

import json
import os
import re
import subprocess
import time
from pathlib import Path

from demo import CLI, answers, free_port, wait_for

from peercompute.procs import spawn, stop

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "walkthrough.zh-CN.md"
SELLER = "config/provider.simulated.toml"


def commands() -> list[str]:
    found = re.findall(r"^```bash\nuv run peercompute (.+)\n```$", GUIDE.read_text(encoding="utf-8"), re.MULTILINE)
    assert len(found) == GUIDE.read_text(encoding="utf-8").count("uv run peercompute ")
    return found


def test_every_command_of_the_guide(tmp_path):
    public, admin, chain = free_port(), free_port(), free_port()
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "PEERCOMPUTE_RPC": f"http://127.0.0.1:{chain}"}
    (tmp_path / "config").mkdir()
    text = (ROOT / SELLER).read_text(encoding="utf-8")
    (tmp_path / SELLER).write_text(f"[server]\npublic_port = {public}\nadmin_port = {admin}\n{text}", encoding="utf-8")
    for name, words in (("question.txt", "example question"), ("reason.txt", "example reason"), ("reply.txt", "example reply")):
        (tmp_path / name).write_text(words, encoding="utf-8")
    known, running = {}, {}  # what stands for the words in the commands; the programs that go on

    def start(command: str, ready) -> None:
        with open(tmp_path / "programs.log", "a", encoding="utf-8") as log:
            process = running[command.split()[0]] = spawn([*CLI, *command.split()], cwd=tmp_path, env=env, stdout=log, stderr=log)
        wait_for(ready, process, command, time.monotonic() + 60)

    def run(command: str, typed: str = "") -> str:
        for word, value in known.items():
            command = command.replace(word, value)
        assert command.isascii(), command
        done = subprocess.run([*CLI, *command.split()], cwd=tmp_path, env=env, input=typed, capture_output=True, encoding="utf-8", timeout=60)
        assert done.returncode == 0, f"{command}\n{done.stdout}\n{done.stderr}"
        return done.stdout

    def seller_runs(wanted: bool) -> None:
        if wanted and "provider" not in running:
            start(f"provider run {SELLER} --market", lambda: answers(f"http://127.0.0.1:{public}/v0/info"))
        elif not wanted and "provider" in running:
            stop(running.pop("provider"))

    said, todo = [], commands()
    try:
        for command in todo:
            if command == "dev chain":
                start(f"dev chain --port {chain}", (tmp_path / "deployment.json").exists)
                continue
            if command.startswith("provider run"):
                assert command == f"provider run {SELLER} --market"
                seller_runs(True)
                continue
            if command.startswith("buyer reject"):  # the guide: buy again, and do not accept
                assert "[y/N]" in run(buy, "y\nn\n")
                known["订单号"] = next(o["order"] for o in json.loads(run("buyer orders")) if o["state"] == "Delivered")
            if command.startswith("upgrade"):
                seller_runs(False)
            elif command.startswith("market withdraw"):
                seller_runs(True)
            if command.startswith("market buy"):
                buy = command
            said.append((command, run(command, "y\ny\n" if command.startswith("market buy") else "")))
            if command in ("provider address", "buyer address"):
                known["卖家地址" if command.startswith("provider") else "买家地址"] = said[-1][1].strip()
    finally:
        for process in reversed(running.values()):
            stop(process)
    told = dict(said)  # of a command that stands there twice, the last time
    assert {o["state"] for o in json.loads(told["buyer orders"])} == {"Settled"}
    assert json.loads(told["dispute show 订单号"])["status"] == "appealed"
    assert json.loads(told["upgrade rollback .peercompute/provider deployment-old.json --format 5"]) and (tmp_path / "deployment-old.json").exists()
    assert json.loads(told["upgrade check .peercompute/provider"])["unfinished"] == 0
