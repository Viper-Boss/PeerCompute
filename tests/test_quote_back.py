"""A quote that was not paid is still there after the page was opened anew. It was brought back by one reading at the start only: if that one failed,
the page showed neither the quote nor a word about it, until it was opened once more.

The page is the real one. The program behind it is made up, so that the answers come in exactly the order that a case is about."""

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

CASES = 11
# What is taken out of the page, and one case at least that has to notice it.
FAULTS = {
    "nothing is said": ("trouble.show(); quoteUnread(); throw error;", "trouble.show(); throw error;", "it fails, says so, and the next page brings it"),
    "only once": ("trouble.show(); quoteUnread();", "trouble.show(); quoteUnread(); quoteDue = false;", "it fails, says so, and the next page brings it"),
    "the quote is not read": ("      return quoteUnread();\n", "      return;\n", "it fails, says so, and the next page brings it"),
    "as it was, not as it is": ("    if (quoteOpen(now)) {", "    if (quoteOpen(now = d)) {", "ended, cancelled or paid meanwhile"),
    "ended ones come back": ("if (quoteOpen(now)) {", "if (true) {", "ended, cancelled or paid meanwhile"),
    "over what was chosen": ("  quoteDue = false;  // what is chosen now counts, unless nothing comes of it\n", "", "something else was chosen meanwhile"),
    "gone after a refusal": ("{ quoteDue = due; return refusedDraft", "{ return refusedDraft", "what was chosen is refused"),
    "asked while read only": ("quoteDue && !draft && !linkClosed()", "quoteDue && !draft", "read only: nothing is asked, and the check brings it"),
    "from before the check": ("    if (!waits() || mine.late()) return;\n    if (quoteOpen", "    if (!waits()) return;\n    if (quoteOpen", "from before the check"),
}


def said(web):
    script = Path(__file__).with_suffix(".cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(web)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert len(found) == CASES
    return {name: wrong for name, wrong in found.items() if wrong}


def test_the_quote_comes_back():
    assert said(files("peercompute") / "web") == {}


@pytest.mark.parametrize("fault", FAULTS)
def test_the_faults_are_noticed(tmp_path, fault):
    good, bad, case = FAULTS[fault]
    web = tmp_path / "web"
    shutil.copytree(files("peercompute") / "web", web)
    code = (web / "hall.js").read_text(encoding="utf-8")
    assert code.count(good) == 1
    (web / "hall.js").write_text(code.replace(good, bad), encoding="utf-8")
    assert case in said(web)
