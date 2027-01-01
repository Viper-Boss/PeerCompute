"""A buyer leaves the orders tab while a fixed-price payment is still in progress."""

import shutil
import subprocess
from importlib.resources import files
from pathlib import Path


def test_balance_after_leaving_orders():
    script = Path(__file__).with_suffix(".cjs")
    subprocess.run([shutil.which("node"), str(script), str(files("peercompute") / "web")], check=True, timeout=60)
