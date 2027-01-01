"""The payment of a quote was sent and not answered, and the quote is still on the page. Its button asked once more whether to pay, and only the yes to
that was refused. Now it does not ask, and leads to the order.

The page is the real one. The program behind it is made up."""

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

CASES = 11
# What is taken out of the page, and one case at least that has to notice it.
FAULTS = {
    "lookup trusts another order": ("hall.js", "if (!o || o.order !== order) return null;", "if (!o) return null;", "missing or unrelated evidence is not proof of nonpayment"),
    "duplicate opens a private result": ("hall.js", "if (reply && !reply.already) open.add", "if (reply) open.add", "another window submitted this quote"),
    "another order decides": ("orders.js", "orders.find(item => item.order === repeatedOrder)", "orders[0]", "another window submitted this quote"),
    "older reply clears a new draft": ("hall.js", "if (draft && draft.id === d.id) {", "if (draft) {", "checking an earlier payment leaves a newer draft intact"),
    "it asks again": ("hall.js", "if (doubts.has(d.order)) {  // perhaps", "if (false) {  // perhaps", "not asked again while nobody knows"),
    "any doubt is enough": ("hall.js", "if (doubts.has(d.order)) {  // perhaps", "if (doubts.size) {  // perhaps", "another quote is not in doubt"),
    "no way to find out": ("hall.js", "        doubts.get(d.order).point();\n", "", "not asked again while nobody knows"),
    "for ever": ("ui.js", "doubts.delete(about); box.remove();", "box.remove();", "it was not paid, and may be"),
    "not told that it is read only": ("hall.js", "        needLink();\n        doubts.get", "        doubts.get", "read only"),
}


def said(web):
    script = Path(__file__).with_suffix(".cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(web)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert len(found) == CASES
    return {name: wrong for name, wrong in found.items() if wrong}


def test_a_quote_in_doubt_is_not_paid_again():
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
