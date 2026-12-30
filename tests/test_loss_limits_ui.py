"""The own limit on the buyer's page, with a browser made of a few lines."""

import shutil
import subprocess
from importlib.resources import files
from pathlib import Path


def test_a_late_answer_does_not_count_and_a_refusal_promises_nothing():
    script = Path(__file__).with_name("test_loss_limits_ui.cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(files("peercompute") / "web")], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
