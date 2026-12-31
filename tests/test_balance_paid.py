"""A payment at a fixed price goes on after the page of the buyer's orders was opened. The balance at the top was read with that page, so before the
payment, and stayed like that until another page was opened.

The page is the real one. The program behind it is made up, so that the answers come in exactly the order that a case is about."""

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

CASES = 10
# What is taken out of the page, and one case at least that has to notice it.
FAULTS = {
    "it does not follow": ("orders.js", "    balanceAfter(said.orders);\n", "", "it follows, with one reading"),
    "read again and again": ("orders.js", "paid = paying.delete(order) || paid;", "paid ||= paying.has(order);", "it follows, with one reading"),
    "read though nothing was paid": ("orders.js", "else if (state !== UNREAD) paying.delete(order);", "else paid = paying.delete(order) || paid;", "nothing was paid here"),
    "only one that was at work": ("orders.js", 'if (phase === "paying" || unclear({payment}))', 'if (phase === "paying")', "a payment that was not certain"),
    "unknown while read only": ("orders.js", "if (!locked.has(order)) paying.add(order);", "paying.add(order);", "read only: asked for after the check"),
    "an old one passes as new": ("orders.js", "Math.max(paidCounted, counted)", "paidSeen", "an old balance comes before the new one"),
    "asked while read only": ("orders.js", "  if (linkClosed()) return;  // it comes with the check\n", "", "read only: asked for after the check"),
    "nothing is said": ("orders.js", "  if (balanceOld() && !linkClosed()) balanceNote();\n", "", "it cannot be read: paid all the same"),
    "the notice stays": ("orders.js", "{ balanceBox.remove(); balanceBox = null; }", "{ }", "the next page reads it, too"),
    "counted when it came": ("hall.js", "  balanceRead(counted);", "  balanceRead(paidSeen);", "a second payment"),
}


def said(web):
    script = Path(__file__).with_suffix(".cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(web)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert len(found) == CASES
    return {name: wrong for name, wrong in found.items() if wrong}


def test_the_balance_follows_the_payment():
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
