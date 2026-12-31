"""The page while the test chain is away, with a browser made of a few lines and made-up answers. The program behind it: test_offline.py."""

import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

from peercompute import offline

WEB = files("peercompute") / "web"


def test_nothing_is_sent_while_the_door_is_closed_and_a_check_sends_nothing_again():
    script = Path(__file__).with_name("test_offline_ui.cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(WEB)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr


def test_the_page_and_the_program_mean_the_same():
    code = (WEB / "offline.js").read_text(encoding="utf-8")
    assert int(re.search(r"const LINK_FRESH = (\d+);", code)[1]) == offline.FRESH
    named = re.search(r"const LINK_STEPS = \{(.*)\};", code)[1]
    assert tuple(re.findall(r"(\w+): \[", named)) == offline.STEPS
    assert offline.LINK in (WEB / "ui.js").read_text(encoding="utf-8")


def test_its_style_touches_no_other_page_and_the_console_has_no_banner():
    style = re.sub(r"/\*.*?\*/|@media[^{]*\{", "", (WEB / "offline.css").read_text(encoding="utf-8"), flags=re.S)
    commas = re.compile(r",(?![^()]*\))")
    rules = [one.strip() for found in re.findall(r"([^{}]+)\{", style) for one in commas.split(found) if one.strip()]
    assert len(rules) > 30 and all(rule.startswith(("#link-", ".link-")) for rule in rules), rules
    # `link` alone is the class of every button that looks like a link, on all pages.
    assert "offline" not in (WEB / "console.html").read_text(encoding="utf-8")


def test_the_page_never_connects_by_itself():
    """The only place that has everything checked is the button."""
    pages = {p.name: p.read_text(encoding="utf-8") for p in WEB.iterdir() if p.name.endswith(".js")}
    assert [name for name, code in pages.items() if 'api("link/check"' in code] == ["offline.js"]
    calls = re.findall(r"checkLink\(?", pages["offline.js"])
    assert calls == ["checkLink", "checkLink("], "given to the button, and defined"
    assert not any("checkLink" in code for name, code in pages.items() if name != "offline.js")
