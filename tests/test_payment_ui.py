"""The card that says whether an order was paid, with a browser made of a few lines."""

import shutil
import subprocess
from importlib.resources import files
from pathlib import Path


def test_what_is_unknown_is_neither_zero_nor_a_failure():
    script = Path(__file__).with_name("test_payment_ui.cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(files("peercompute") / "web")], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
