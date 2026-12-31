"""The page of the buyer's orders asks for the orders and then for the money. A reading that was under way when the connection to the test chain
was lost went on when the chain was back, although the page was read only until somebody has it checked.

The page is the real one. The program behind it is made up, so that every answer comes exactly when a case says so. In a real browser:
offline_browser.cjs."""

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

CASES = 15
# What is taken out of the page, and one case at least that has to notice it.
FAULTS = {
    "the money after the orders, always": ("once = shut() ? money() : null", "once = null", "asked for while read only, answered when the chain is back"),
    "the money although it is lost": (": shut() ? null : await money()", ": await money()", "lost while the orders are read"),
    "read again although it is lost": ('    if (shut()) return [said, streams, apart && "shut"];\n', "", "lost with the answer that is not of one moment"),
    "the older one is not noticed": (" || once && over(o) && open.includes(o.order)", "", "an order ends between the two while read only"),
    "one from before the check counts": (" || turn !== linkTurn;\n  let pace", ";\n  let pace", "one from before the check comes first"),
    "an old one asks on": ("shut = () => linkClosed() || turn !== linkTurn", "shut = linkClosed", "one from before the check comes first"),
    "a cancelled retry is still promised": ("  for (const hint of partHints) hint.textContent = partWords();\n", "", "a retry that is cancelled is not promised any more"),
    "the words do not follow the connection": ("const partWords = () => linkClosed() ?", "const partWords = () => false ?", "a retry that is cancelled is not promised any more"),
    "the words of a cut with the connection": ("const partWords = () => linkClosed() ?", "const partWords = () => true ?", "with the connection the retry is still announced"),
    "a timer while read only": ("if (!root.hidden && !linkClosed()) orderTimer", "if (!root.hidden) orderTimer", "lost while the orders are read"),
}


def said(web):
    script = Path(__file__).with_suffix(".cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(web)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert len(found) == CASES
    return {name: wrong for name, wrong in found.items() if wrong}


def test_a_page_that_is_read_only_asks_for_nothing_by_itself():
    assert said(files("peercompute") / "web") == {}


@pytest.mark.parametrize("fault", FAULTS)
def test_the_faults_are_noticed(tmp_path, fault):
    good, bad, case = FAULTS[fault]
    web = tmp_path / "web"
    shutil.copytree(files("peercompute") / "web", web)
    code = (web / "orders.js").read_text(encoding="utf-8")
    assert code.count(good) == 1
    (web / "orders.js").write_text(code.replace(good, bad), encoding="utf-8")
    assert case in said(web)
