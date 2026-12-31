"""The whole thing as a user runs it: chain, provider and buyer in separate processes.

Every run gets its own temporary folder. That it is empty afterwards shows on Windows that no program still
held a file; the script itself reports ports left open and programs it had to kill as a failure.
"""

import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import demo as ports
import pytest

from peercompute.procs import kill_tree, spawn, stop

ROOT = Path(__file__).resolve().parent.parent
SIMULATED = ROOT / "config/provider.simulated.toml"


def demo(tmp_path, *args) -> tuple[int, str, str]:
    place = {name: str(tmp_path) for name in ("TMPDIR", "TEMP", "TMP")}
    process = spawn([sys.executable, str(ROOT / "scripts/demo.py"), *map(str, args)], stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, encoding="utf-8", env={**os.environ, **place, "PYTHONUTF8": "1"})
    try:
        out, err = process.communicate(timeout=100)
    except subprocess.TimeoutExpired:
        stop(process)
        raise
    print(out, err)
    assert "cleanup problem" not in err and "Traceback" not in err
    assert not list(tmp_path.iterdir()), "files were left behind"
    return process.returncode, out, err


@pytest.mark.parametrize("run", [1, 2])
def test_simulated_trade_between_processes(tmp_path, run):
    code, out, _ = demo(tmp_path, SIMULATED)
    report = json.loads(out)
    assert code == 0 and report["backend"] == "simulated" and all(report["checks"].values())


def test_failing_trade_is_refunded_and_cleaned_up(tmp_path):
    config = tmp_path.parent / f"{tmp_path.name}.toml"
    text = (ROOT / "config/provider.qwen.toml").read_text(encoding="utf-8")
    changed = re.sub(r'^url\s*=.*$', 'url = "http://127.0.0.1:9/v1"', text, flags=re.M)
    assert changed != text
    config.write_text(changed, encoding="utf-8")
    code, _, err = demo(tmp_path, config)
    final = json.loads(err.split("final state and balances: ")[1])
    assert code == 1 and "inference_failed" in err
    assert list(final[0].values()) == ["Refunded"]
    assert final[1] == {"buyer": 5_000_000, "seller": 0, "escrow": 0}


@pytest.mark.parametrize("limit", [0.5, 4])
def test_timeout_is_cleaned_up(tmp_path, limit):
    code, _, err = demo(tmp_path, SIMULATED, "--timeout", limit)
    assert code == 1 and re.search("did not start|was not done after", err)


def test_a_lost_interrupt_is_sent_again():
    """As it happens now and then to a program that is still importing its modules."""
    program = ("import signal, sys, time\n"
               "from peercompute.procs import interrupt_on_termination\n"
               "interrupt_on_termination()\n"
               "def drop(*_): signal.signal(signal.SIGINT, signal.default_int_handler)\n"
               "signal.signal(signal.SIGINT, drop)\n"
               "print('up', flush=True)\n"
               "try:\n"
               "    while True: time.sleep(0.1)\n"
               "except KeyboardInterrupt: print('cleaned up', flush=True)")
    process = spawn([sys.executable, "-c", program], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "up"
        assert stop(process, grace=6) is True
        assert process.communicate(timeout=10)[0].strip() == "cleaned up"
    finally:
        kill_tree(process)


def test_kill_tree_takes_children_too(tmp_path):
    child = "import time; print('up', flush=True); time.sleep(60)"
    # Ignores polite requests, and its child holds the output pipe open for as long as it lives.
    parent = ("import signal, subprocess, sys, time\n"
              "for n in ('SIGINT', 'SIGBREAK'):\n"
              "    if hasattr(signal, n): signal.signal(getattr(signal, n), signal.SIG_IGN)\n"
              f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(60)")
    process = spawn([sys.executable, "-c", parent], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "up"
        assert stop(process, grace=1) is False
        assert process.communicate(timeout=10)[0] == ""
    finally:
        if process.poll() is None:
            kill_tree(process)


def test_two_runs_side_by_side_never_have_the_same_port(monkeypatch):
    """Else the port of one that has ended looks as if its program were still there, because the other run is using it now."""
    other = subprocess.Popen([sys.executable, "-c", "import demo; print(demo.free_port(), flush=True); input()"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True, cwd=Path(ports.__file__).parent)
    try:
        theirs = int(other.stdout.readline())
        assert not ports.is_open(theirs), "nothing runs there"
        free = next(p for p in range(20000, 32000) if p != theirs and p not in ports._given)
        drawn = iter([theirs, theirs, free, *range(free + 1, 32000)])
        monkeypatch.setattr(ports.random, "randrange", lambda *_: next(drawn))
        ours = ports.free_port()
        assert ours != theirs
        with socket.socket() as program:  # the number itself is free for the program that is started there
            program.bind(("127.0.0.1", ours))
            program.listen()
            assert ports.is_open(ours)
        assert not ports.is_open(ours)
    finally:
        other.communicate("\n", timeout=10)
    monkeypatch.setattr(ports.random, "randrange", lambda *_: theirs)
    assert ports.free_port() == theirs, "whoever has ended holds nothing any more"
