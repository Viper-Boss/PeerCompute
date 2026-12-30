"""Checks for the seller console income summary export helper and script namespace."""

import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path


def test_income_summary_validation_and_privacy():
    script = Path(__file__).with_name("test_income_export.cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(files("peercompute") / "web")],
                          capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr


def test_no_two_scripts_of_the_console_use_the_same_name():
    """They share one scope: a collision would stop the console script from running at all."""
    web = files("peercompute") / "web"
    scripts = re.findall(r"/static/([\w-]+\.js)", (web / "console.html").read_text(encoding="utf-8"))
    names = [name for script in scripts
             for name in re.findall(r"^(?:const|let|class|function|async function) +(\w+)",
                                    (web / script).read_text(encoding="utf-8"), re.M)]
    assert "console.js" in scripts and sorted(names) == sorted(set(names))
