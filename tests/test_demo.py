"""The whole thing as a user runs it: chain, provider and buyer in separate processes."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_simulated_trade_between_processes():
    done = subprocess.run(
        [sys.executable, ROOT / "scripts/demo.py", ROOT / "config/provider.simulated.toml"],
        capture_output=True, text=True, timeout=90,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    report = json.loads(done.stdout)
    assert report["backend"] == "simulated" and all(report["checks"].values())
