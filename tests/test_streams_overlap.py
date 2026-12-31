"""Two readings of the page of the orders by use can be under way at once: the timer's, and one after a click. An old answer that came last put
an order that was settled back to "wait for your decision", with its buttons, and an answer that was complete back to "being received" for good.

The page is the real one. The program behind it is made up, so that the answers come in exactly the order that a case is about."""

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

CASES = 14
LATE = "  if (mine.late()) return;\n  mine.show();\n  redraw("
# What is taken out of the page, and one case at least that has to notice it.
FAULTS = {
    "an old list is shown": (LATE, "  mine.show();\n  redraw(", "the list, an old answer comes late"),
    "an old failure of the list is told": ("if (mine.late()) return; throw error;", "throw error;", "the list, an old failure comes late"),
    "an old failure of the page is told": ("if (!mine.late()) { mine.show(); failed(", "{ mine.show(); failed(", "somebody comes back, and that fails late"),
    "an old answer is shown": ('if (late()) return; root.said = said;', "root.said = said;", "the answer is over, an old one comes late"),
    "an old failure of the answer is told": ("    if (late()) return;\n    mine.show();\n", "    mine.show();\n", "the answer is over, an old failure comes late"),
    "over, and read on": ("late = () => mine.late() || watching !== key;", "late = () => mine.late();", "another question is read by now"),
    "two timers": ("pause => { clearTimeout(streamTimer); if", "pause => { if", "the answer, in the right order"),
    "from before the check": (" || turn !== linkTurn, show()", ", show()", "from before the check of the connection"),
    "only the newest counts": ("late: () => mine < shown", "late: () => mine < asked", "the list, asked for again before every answer"),
}


def said(web):
    script = Path(__file__).with_suffix(".cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(web)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert len(found) == CASES
    return {name: wrong for name, wrong in found.items() if wrong}


def test_the_newest_answer_stays():
    assert said(files("peercompute") / "web") == {}


@pytest.mark.parametrize("fault", FAULTS)
def test_the_faults_are_noticed(tmp_path, fault):
    good, bad, case = FAULTS[fault]
    web = tmp_path / "web"
    shutil.copytree(files("peercompute") / "web", web)
    code = (web / "stream.js").read_text(encoding="utf-8")
    assert code.count(good) == 1
    (web / "stream.js").write_text(code.replace(good, bad), encoding="utf-8")
    assert case in said(web)
