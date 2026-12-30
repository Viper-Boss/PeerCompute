"""The card that says whether an order was paid, with a browser made of a few lines."""

import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

from peercompute.webui import CONFLICTS


def test_what_is_unknown_is_neither_zero_nor_a_failure():
    script = Path(__file__).with_name("test_payment_ui.cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(files("peercompute") / "web")], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr


def test_no_two_scripts_of_the_hall_use_the_same_name():
    """They share one scope: the second one would not run at all, and its part of the page would stay empty."""
    web = files("peercompute") / "web"
    scripts = re.findall(r"/static/([\w-]+\.js)", (web / "hall.html").read_text(encoding="utf-8"))
    names = [name for script in scripts
             for name in re.findall(r"^(?:const|let|class|function|async function) +(\w+)", (web / script).read_text(encoding="utf-8"), re.M)]
    assert "payment.js" in scripts and sorted(names) == sorted(set(names))


def test_the_pages_have_words_for_every_conflict_about_a_shared_wallet():
    text = (files("peercompute") / "web" / "ui.js").read_text(encoding="utf-8")
    block = text[text.index("const SHARED = {"):]
    assert set(re.findall(r"(\w+): \[", block[:block.index("};")])) == set(CONFLICTS)
