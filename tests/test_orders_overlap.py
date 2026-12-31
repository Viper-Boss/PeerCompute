"""Two readings of the page of the buyer's orders can be under way at once: the timer's, and one after a click. An old answer that came last
took the place of the newer orders and sums, an old failure said that nothing could be read, and either of them left a second timer.

The page is the real one. The program behind it is made up, so that the answers come in exactly the order that a case is about."""

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

UPDATED = "the new one is being updated, an old "
CASES = 12
FAULTS = {
    "an old answer is shown": ("    if (late()) return;\n    ordersShown = mine;\n    recovered(root);", "    ordersShown = mine;\n    recovered(root);",
                               {"an old answer comes late", "an old answer comes late, earlier program", "an old answer comes after a new failure",
                                UPDATED + "answer comes late", "nothing is asked for on another page"}),
    "an old failure is shown": ("    if (late()) return;\n    ordersShown = mine;\n    failed(", "    ordersShown = mine;\n    failed(",
                                {"an old failure comes late", UPDATED + "failure comes late"}),
    "an old answer sets the pace": ("if (!late()) {", "if (true) {", {UPDATED + "answer comes late", UPDATED + "failure comes late"}),
    "two timers": ("      clearTimeout(orderTimer);  // of one that was asked for before\n", "",
                   {"in the right order", "the old one was being updated, the new one is right"}),
    "only the newest counts": ("late = () => mine < ordersShown", "late = () => mine < ordersAsked", {
        "in the right order", "the old one was being updated, the new one is right", "asked again before every answer"}),
    "a click is lost": ("if (redrawDue || text !== lastOrders)", "if (force || text !== lastOrders)", {"a click is not lost with its answer"}),
}


def said(web):
    script = Path(__file__).with_suffix(".cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(web)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_newest_answer_stays():
    found = said(files("peercompute") / "web")
    assert len(found) == CASES and {name: wrong for name, wrong in found.items() if wrong} == {}


@pytest.mark.parametrize("fault", FAULTS)
def test_the_faults_are_noticed(tmp_path, fault):
    good, bad, wrong = FAULTS[fault]
    web = tmp_path / "web"
    shutil.copytree(files("peercompute") / "web", web)
    code = (web / "orders.js").read_text(encoding="utf-8")
    assert code.count(good) == 1
    (web / "orders.js").write_text(code.replace(good, bad), encoding="utf-8")
    found = said(web)
    assert len(found) == CASES and {name for name, why in found.items() if why} == wrong
