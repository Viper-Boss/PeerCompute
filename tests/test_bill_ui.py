"""The page 账单 Bill, with a browser made of a few lines and made-up answers. The program behind it: test_history.py and test_bill.py."""

import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

WEB = files("peercompute") / "web"


def test_unknown_is_never_a_zero_and_the_three_sums_keep_their_names():
    script = Path(__file__).with_name("test_bill_ui.cjs")
    done = subprocess.run([shutil.which("node"), str(script), str(WEB)], capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr


def test_every_tab_has_its_part_of_the_page_and_every_file_is_served():
    html, code = (WEB / "hall.html").read_text(encoding="utf-8"), (WEB / "hall.js").read_text(encoding="utf-8")
    tabs = re.findall(r'id="tab-(\w+)" aria-controls="(\w+)"', html)
    assert ("bill", "bill") in tabs and all(a == b and f'<section id="{a}" role="tabpanel"' in html for a, b in tabs)
    lists = re.findall(r'of \[("market"[^\]]*)\]', code)
    assert len(lists) == 2 and all(re.findall(r"\w+", names) == [name for name, _ in tabs] for names in lists)
    served = (files("peercompute") / "hall.py").read_text(encoding="utf-8")
    assert all(f'"/static/{name}": "{name}"' in served for name in re.findall(r"/static/([\w.-]+)", html))


def test_the_style_of_the_bill_touches_no_other_page():
    """The market calls a row of its table "sum" too. A rule for every .sum once took that table apart."""
    style = re.sub(r"/\*.*?\*/|@media[^{]*\{", "", (WEB / "bill.css").read_text(encoding="utf-8"), flags=re.S)
    commas = re.compile(r",(?![^()]*\))")
    rules = {one.strip() for found in re.findall(r"([^{}]+)\{", style) for one in commas.split(found)}
    first = {re.match(r":where\(#bill\) |#[\w-]+|(?:table)?\.[\w-]+|", rule)[0] for rule in rules}
    own = {name.removeprefix("table") for name in first if "." in name}
    assert own == {".sums", ".bill", ".pager"} and all(name.startswith((":where(#bill) ", "#b")) for name in first if "." not in name), first
    others = "".join(p.read_text(encoding="utf-8") for p in WEB.iterdir() if p.name.endswith((".js", ".html")) and p.name != "bill.js")
    assert not re.search(r'["\' ](sums|bill|pager)["\' ][^)]*, null', others)
