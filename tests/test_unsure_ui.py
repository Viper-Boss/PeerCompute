"""The button "核对并开始" while nobody knows whether the order before was paid, with a browser made of a few lines."""

import shutil
import subprocess
from importlib.resources import files
from pathlib import Path


def run(*more):
    script = Path(__file__).with_name("test_unsure_streams.cjs")
    return subprocess.run([shutil.which("node"), str(script), str(files("peercompute") / "web"), *more], capture_output=True,
                          encoding="utf-8", timeout=60)


def test_the_page_looks_up_the_order_there_is():
    done = run()
    assert done.returncode == 0, done.stderr


def test_the_fault_of_the_earlier_button_is_noticed():
    """It drew the form anew instead of going to the order. Put back into the script, the same test fails, and for this reason."""
    done = run("--old-button")
    assert done.returncode == 1 and "it was looked up, but the order was not shown" in done.stderr
