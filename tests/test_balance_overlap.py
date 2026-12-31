"""The balance at the top of the page is read with every page and after every payment. Two of these can be under way at once, and an old answer
that came last put the balance from before the payment back, until the next page was opened.

The page is the real one. The program behind it is made up, so that the answers come in exactly the order that a case is about."""

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

CASES = 9
# What is taken out of the page, and one case at least that has to notice it.
FAULTS = {
    "an old balance is shown": ("hall.js", "  if (mine.late()) return said;\n", "", "paid, an old balance comes late"),
    "an old failure is told": ("hall.js", "if (trouble.late()) return null; trouble.show(); quoteUnread(); throw error;", "throw error;", "an old failure comes late"),
    "no failure is told": ("hall.js", "if (trouble.late()) return null; trouble.show(); quoteUnread(); throw error;", "return null;", "a failure that is the newest is told"),
    "an old failure after a later one": ("hall.js", "trouble.show(); quoteUnread(); throw error;", "throw error;", "both fail, and the later one is told"),
    "an old failure after a later balance": ("hall.js", "  if (!trouble.late()) trouble.show();\n", "", "an old failure comes late"),
    "it does not say that it is from before": ("hall.js", "  if (!closed && linkClosed()) linkTabs();\n", "", "lost meanwhile: it is from before that at once"),
    "from before the check": ("stream.js", " || turn !== linkTurn, show()", ", show()", "from before the check, first or last"),
    "only the newest counts": ("stream.js", "late: () => mine < shown", "late: () => mine < asked", "asked again before every answer"),
}


def said(web):
    script = Path(__file__).with_suffix(".cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(web)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert len(found) == CASES
    return {name: wrong for name, wrong in found.items() if wrong}


def test_the_newest_balance_stays():
    assert said(files("peercompute") / "web") == {}


@pytest.mark.parametrize("fault", FAULTS)
def test_the_faults_are_noticed(tmp_path, fault):
    name, good, bad, case = FAULTS[fault]
    web = tmp_path / "web"
    shutil.copytree(files("peercompute") / "web", web)
    code = (web / name).read_text(encoding="utf-8")
    assert code.count(good) == 1
    (web / name).write_text(code.replace(good, bad), encoding="utf-8")
    assert case in said(web)
