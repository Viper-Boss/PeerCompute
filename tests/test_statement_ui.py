"""The statement of one order in the page, with a browser made of a few lines and made-up answers. The program behind it: statement.py."""

import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

from peercompute import statement

WEB = files("peercompute") / "web"


def test_a_statement_never_takes_what_is_not_known_for_zero_or_for_checked():
    script = Path(__file__).with_name("test_statement_ui.cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(WEB)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr


def test_the_page_has_words_for_everything_that_the_program_says():
    code = (WEB / "statement.js").read_text(encoding="utf-8")

    def named(constant):
        return set(re.findall(r"(\w+): \[", re.search(rf"const {constant} = \{{(.*?)\}};", code, re.S)[1]))

    assert named("MONEY_CHECKS") == set(statement.CHECKS)
    assert {"authorised", "allowance_left", *re.findall(r'\["(\w+)", \[', re.search(r"const MONEY_PARTS = .*", code)[0])} == set(statement.AMOUNTS)
    assert named("MONEY_EVENTS") == {*statement.NAMES, "Approval", "Withdrawn", "Transfer"}
    assert named("MONEY_WORDS") == {name for parts in statement.PARTS.values() for name, _ in parts}
    said = set(re.findall(r'"(agrees|open|unpaid|unknown|differs|unverified)"', (files("peercompute") / "statement.py").read_text(encoding="utf-8")))
    assert named("MONEY_VERDICTS") == said and len(said) == 6


def test_its_style_touches_nothing_else():
    style = re.sub(r"/\*.*?\*/|@media[^{]*\{", "", (WEB / "statement.css").read_text(encoding="utf-8"), flags=re.S)
    commas = re.compile(r",(?![^()]*\))")
    rules = [one.strip() for found in re.findall(r"([^{}]+)\{", style) for one in commas.split(found) if one.strip()]
    assert len(rules) > 60 and all(".money-" in rule for rule in rules), [rule for rule in rules if ".money-" not in rule]
    others = {p.name for p in WEB.iterdir() if "money-" in p.read_text(encoding="utf-8")}
    assert others == {"statement.js", "statement.css"}


def test_the_statement_only_reads():
    code = (WEB / "statement.js").read_text(encoding="utf-8")
    assert re.findall(r"\bapi\([^\n]*", code) == ['api("orders/" + one.order + "/money"); } catch (error) { trouble = error; }'], "one question, without a body"
    assert not re.search(r"\b(change|ask|setTimeout|setInterval|checkLink|fetch|show|parseFloat|Number|parseInt|innerHTML|outerHTML|insertAdjacentHTML)\(?\b", re.sub(r"//.*|/\*.*?\*/|\"[^\"\n]*\"", "", code, flags=re.S))
    html = (WEB / "hall.html").read_text(encoding="utf-8")
    assert re.search(r"bill\.css.*statement\.css", html, re.S) and re.search(r"offline\.js.*bill\.js.*statement\.js.*stream\.js", html, re.S)
    assert "statement" not in (WEB / "console.html").read_text(encoding="utf-8")
