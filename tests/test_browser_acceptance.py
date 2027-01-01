"""The command that accepts the page in a browser, without a browser: what it believes, and that it cleans up only what is its own."""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import browser_acceptance as acceptance
import pytest
from test_two_nodes import start

from peercompute.procs import WINDOWS, kill_tree, spawn

STAND_INS = Path(__file__).with_name("acceptance_stand_ins.py")
CLEAN = {"programs_left": 0, "ports_still_open": 0, "folder_removed": True}
linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="looks into /proc")


def begin(tmp_path, how: str = "", *options, tools: str = "self.node = [sys.executable, stand_ins, 'browser']", reset_sighup: bool = False):
    """The command itself, with the stand-ins in place of the demo and of node."""
    (inside := tmp_path / "tmp").mkdir(exist_ok=True)
    sighup = "import signal\nif hasattr(signal, 'SIGHUP'): signal.signal(signal.SIGHUP, signal.SIG_DFL)\n" if reset_sighup else ""
    code = (f"import sys, browser_acceptance as a\n{sighup}stand_ins = {str(STAND_INS)!r}\na.DEMO = [sys.executable, stand_ins, 'demo']\na.PATIENCE = 3\n"
            f"def tools(self, folder): {tools}\na.Acceptance.tools = tools\nsys.exit(a.main())")
    os.environ["STAND_IN"] = how
    try:
        return start(inside, "-c", code, "--json", *options)
    finally:
        del os.environ["STAND_IN"]


def end(process, tmp_path, code: int, killed: int | None = 0) -> dict:
    try:
        out, err = process.communicate(timeout=100)
    finally:
        if process.poll() is None:
            kill_tree(process)
    assert process.returncode == code, out + err
    report = json.loads(out)
    assert (report["passed"], report["result"]) == {0: (True, "passed"), 1: (False, "failed"), 2: (False, "could not be checked")}[code]
    assert killed is None or report["cleanup"].pop("programs_killed") == killed, report
    report["cleanup"].pop("programs_killed", None)
    assert report["cleanup"] == CLEAN, report
    assert not list((tmp_path / "tmp").iterdir()), "something of it was left behind"
    # No address, key, number of an order, question or place on this computer.
    assert not re.search(r"[0-9a-fA-F]{40}|虚构账单|secret-of-the-page", out) and str(tmp_path) not in out and str(tmp_path) not in err
    return report


@pytest.fixture
def stranger(tmp_path):
    """Somebody else's program: the same name, a port of its own, and files next to ours."""
    script = tmp_path / "hall_demo.py"
    script.write_text("import socket, time\ns = socket.create_server(('127.0.0.1', 0))\nprint(s.getsockname()[1], flush=True)\ntime.sleep(300)", encoding="utf-8")
    process = spawn([sys.executable, str(script), "--json", "urls.json"], stdout=subprocess.PIPE, encoding="utf-8")
    port = int(process.stdout.readline())
    yield process
    try:
        assert process.poll() is None, "a program of somebody else was ended"
        with socket.create_connection(("127.0.0.1", port), 5):
            pass
        assert script.exists()
    finally:
        kill_tree(process)
        process.stdout.close()


def test_a_run_that_agrees_with_the_chain(tmp_path, stranger):
    report = end(begin(tmp_path, "", "--width", 1280, "--width", 390), tmp_path, 0)
    assert [p["name"] for p in report["parts"]] == ["1280", "390"] and report["error"] is None
    for part in report["parts"]:
        assert part["chain"]["payments"] == 4 and part["chain"]["transactions"] == part["steps"][-1]["sent"] and all(part["chain_agrees"].values())
        over = [o for o in part["orders"] if o["state"] == "settled"]
        assert part["chain"]["maintenance_got"] == sum(int(o["fee"]) for o in over) > 0
        assert part["chain"]["sellers_got"] == sum(int(o["seller_net"]) for o in over)
        assert part["sockets"] == {"looked_at": sys.platform.startswith("linux"), "looks": part["sockets"]["looks"], "to_other_computers": {}}
        assert part["recovery_path"] == "manual_lookup"
        assert not any("id" in o for o in part["orders"])


@pytest.mark.parametrize(("how", "expected"), [("recovery auto", "auto_confirmed"), ("recovery omitted", None)])
def test_recovery_path_valid_and_legacy(tmp_path, how, expected):
    report = end(begin(tmp_path, how, "--width", 390), tmp_path, 0)
    assert report["parts"][0]["recovery_path"] == expected


@pytest.mark.parametrize("how", ["recovery unknown", "recovery null", "recovery non-string"])
def test_recovery_path_invalid_fails_without_echo(tmp_path, how):
    process = begin(tmp_path, how, "--width", 390)
    try:
        out, err = process.communicate(timeout=100)
    finally:
        if process.poll() is None:
            kill_tree(process)
    assert process.returncode == 1, out + err
    report = json.loads(out)
    assert (report["passed"], report["result"]) == (False, "failed")
    assert report["cleanup"].pop("programs_killed") == 0
    assert report["cleanup"] == CLEAN
    assert not list((tmp_path / "tmp").iterdir()), "something of it was left behind"
    assert report["error"]["step"] == "the report of the browser"
    assert report["error"]["expected"] == "a known recovery path"
    assert report["error"]["came"] == "unknown recovery path"
    assert report["error"]["at"] == "390"
    for sentinel in ("SENTINEL_BAD_RECOVERY", "SENTINEL_PROMPT", "/fake/secret/path"):
        assert sentinel not in out and sentinel not in err
    assert not re.search(r"0x[0-9a-fA-F]{40}", out) and not re.search(r"0x[0-9a-fA-F]{40}", err)
    assert "123" not in json.dumps({k: v for k, v in report["error"].items() if k != "last_lines"})
    assert str(tmp_path) not in out and str(tmp_path) not in err


@pytest.mark.parametrize(
    ("how", "expected_step"),
    [
        ("early fails", "4. check: <hex> of <hex> in …/a.json"),
        ("early fails null", "4. check: <hex> of <hex> in …/a.json"),
        ("early fails unknown", "4. check: <hex> of <hex> in …/a.json"),
        ("asks outside null", "requests of the browser"),
        ("asks outside unknown", "requests of the browser"),
    ],
)
def test_failure_precedence_over_recovery_path(tmp_path, how, expected_step):
    process = begin(tmp_path, how, "--width", 390)
    try:
        out, err = process.communicate(timeout=100)
    finally:
        if process.poll() is None:
            kill_tree(process)
    assert process.returncode == 1, out + err
    report = json.loads(out)
    assert (report["passed"], report["result"]) == (False, "failed")
    assert report["cleanup"].pop("programs_killed") == 0
    assert report["cleanup"] == CLEAN
    assert not list((tmp_path / "tmp").iterdir()), "something of it was left behind"
    assert report["error"]["step"] == expected_step
    assert report["error"]["step"] != "the report of the browser"
    assert report["error"]["at"] == "390"
    assert "recovery_path" not in report["parts"][0]
    for sentinel in ("SENTINEL_BAD_RECOVERY", "SENTINEL_PROMPT", "/fake/secret/path"):
        assert sentinel not in out and sentinel not in err
    assert not re.search(r"0x[0-9a-fA-F]{40}", out) and not re.search(r"0x[0-9a-fA-F]{40}", err)
    assert str(tmp_path) not in out and str(tmp_path) not in err


WRONG = {"fails": "4. check: <hex> of <hex> in …/a.json", "crashes": "the report of the browser", "asks outside": "requests of the browser",
         "says another number": "the page against the chain", "says another amount": "the page against the chain", "pays once more": "the page against the chain",
         "no demo": "the start of the demo"}


@pytest.mark.parametrize("how", WRONG)
def test_what_is_wrong_is_told_and_cleaned_up(tmp_path, how):
    report = end(begin(tmp_path, how, "--width", 390), tmp_path, 1)
    assert report["error"]["step"] == WRONG[how] and report["error"]["at"] == "390", report["error"]
    assert report["error"]["last_lines"]["demo" if how == "no demo" else "browser"], "the last words of the program"
    if how == "fails":
        assert "<text>" in str(report["error"]["last_lines"]), "the question is not repeated"


def test_a_browser_that_never_ends(tmp_path, stranger):
    report = end(begin(tmp_path, "never ends", "--width", 390, "--timeout", 12), tmp_path, 1, None)
    assert (report["error"]["step"], report["error"]["came"]) == ("the browser", "still not done")


@pytest.mark.parametrize("sign", ["SIGBREAK"] if WINDOWS else ["SIGINT", "SIGTERM", "SIGHUP"])
def test_interrupted(tmp_path, stranger, sign):
    process, until = begin(tmp_path, "never ends", "--width", 390, reset_sighup=sign == "SIGHUP"), time.monotonic() + 60
    try:
        while not any("up" in p.read_text(encoding="utf-8") for p in (tmp_path / "tmp").glob("*/width-390/browser.log")):
            assert process.poll() is None and time.monotonic() < until
            time.sleep(0.1)
        for _ in range(1 if WINDOWS else 3):  # somebody is impatient
            process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else getattr(signal, sign))
            time.sleep(0.1)
    except BaseException:
        kill_tree(process)
        raise
    assert end(process, tmp_path, 2, None)["error"] == {"category": "interrupted"}


@linux
def test_a_demo_that_dies_or_does_not_listen(tmp_path, stranger):
    """What it had started is found all the same, and only that."""
    report = end(begin(tmp_path, "demo dies", "--width", 390), tmp_path, 1, None)
    assert (report["error"]["step"], report["error"]["came"]) == ("the demo", "it ended with -9")
    end(begin(tmp_path, "stubborn", "--width", 390), tmp_path, 0, None)


@linux
def test_a_connection_to_another_computer_is_noticed(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            pytest.skip("this computer has no way out at all")
    report = end(begin(tmp_path, "elsewhere", "--width", 390), tmp_path, 1)
    assert (report["error"]["step"], list(report["error"]["came"])) == ("connections of the programs", ["udp port 9"])


def test_what_is_missing_is_named(tmp_path, monkeypatch):
    (tmp_path / "node_modules/playwright").mkdir(parents=True)
    places = f"a.TESTS, a.ROOT = a.Path({str(tmp_path)!r}), a.Path({str(tmp_path)!r}) / 'none'\n"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("NODE_PATH", raising=False)
    monkeypatch.setenv("STAND_IN", "")

    def run(which: str) -> dict:
        (tmp_path / "tmp").mkdir(exist_ok=True)
        code = f"import sys, browser_acceptance as a\n{places}a.shutil.which = lambda name: {which}\nsys.exit(a.main())"
        return end(start(tmp_path / "tmp", "-c", code, "--json"), tmp_path, 2)["error"]

    assert run("None") == {"category": "node"}
    node = "sys.executable if name == 'node' else None"
    assert run(node) == {"category": "tests"}
    (tmp_path / "flow_browser.cjs").write_text("", encoding="utf-8")
    assert run(node) == {"category": "playwright"}
    monkeypatch.setenv("NODE_PATH", str(tmp_path / "node_modules"))
    assert run(node) == {"category": "browser"}, "Python does not start a browser"
    assert acceptance.MISSING.keys() == {"node", "tests", "playwright", "browser"}


def test_a_folder_of_a_killed_run_is_named_and_left_alone(tmp_path):
    old, other = (tmp_path / "tmp" / (acceptance.PREFIX + name) for name in ("old", "other"))
    for folder in (old, other):
        folder.mkdir(parents=True)
    (old / acceptance.LOCK).write_text("", encoding="utf-8")  # the other one has none, so it is not one of ours
    process = begin(tmp_path, "", tools="raise a.Unchecked('node')")
    out, err = process.communicate(timeout=60)
    assert process.returncode == 2 and json.loads(out)["folders_of_earlier_runs"] == 1
    assert str(old) in err and str(other) not in err and old.exists() and other.exists() and len(list((tmp_path / "tmp").iterdir())) == 2


def test_a_number_that_was_given_to_somebody_else_is_not_ours(stranger):
    own = acceptance.Own("nobody")
    own.known[stranger.pid] = "another time"
    assert own.end() == {"programs_killed": 0, "programs_left": 0, "ports_still_open": 0}


def test_pictures_only_into_an_empty_folder(tmp_path, capsys, monkeypatch):
    (tmp_path / "mine.txt").write_text("mine", encoding="utf-8")
    for more in (["--pictures", str(tmp_path)], ["--pictures", str(tmp_path / "mine.txt")], ["--width", "10"]):
        monkeypatch.setattr(sys, "argv", ["browser_acceptance.py", *more])
        with pytest.raises(SystemExit) as ended:
            acceptance.main()
        assert ended.value.code == 2
    assert [p.name for p in tmp_path.iterdir()] == ["mine.txt"] and "nothing is overwritten" in capsys.readouterr().err


def test_what_is_told_has_no_place_and_no_key():
    said = acceptance.Acceptance(SimpleNamespace(timeout=1))
    said.private = {"什么是\n账本？"}
    home = str(Path.home())
    for text, told in {
        "at /srv/somebody/pc/tests/flow_browser.cjs:12:3": "at …/flow_browser.cjs:12:3",
        "D:\\work\\pc\\x.py and D:/work/pc/x.py": "…/x.py and …/x.py",
        "file:///srv/a/b.png": "…/b.png",
        f"in {home}{os.sep}a{os.sep}b.json": "in …/b.json",
        json.dumps({"in": os.path.join(home, "a", "b.json")}): '{"in": "…/b.json"}',
        "http://127.0.0.1:2000/#key=ab_c-d /static/ui.js": "http://127.0.0.1:2000/#key=<key> …/ui.js",
        "0x" + "aB" * 32 + " and " + "c" * 64: "<hex> and <hex>",
        'asked "什么是\\n账本？"': 'asked "<text>"'}.items():
        assert said.clean(text) == told


def test_asked_listen_preserves_ignored_sighup(tmp_path):
    if WINDOWS:
        assert not hasattr(signal, "SIGHUP")
        return
    code = ("import signal, browser_acceptance as a\n"
            "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
            "asked = a.Asked()\n"
            "asked.listen()\n"
            "assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN\n"
            "signal.raise_signal(signal.SIGHUP)\n"
            "assert not asked.to_stop\n")
    process = start(tmp_path, "-c", code)
    try:
        out, err = process.communicate(timeout=15)
    finally:
        if process.poll() is None:
            kill_tree(process)
    assert process.returncode == 0, out + err


def test_everybody_degrades_cleanly_without_path_ps(monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(acceptance.shutil, "which", lambda name: None)
    if not sys.platform.startswith("linux") and not WINDOWS:
        table = acceptance.everybody()
        assert table is None or (isinstance(table, dict) and os.getpid() in table)
    monkeypatch.setattr(acceptance.sys, "platform", "darwin")
    monkeypatch.setattr(acceptance, "WINDOWS", False)
    monkeypatch.setattr(acceptance.os, "access", lambda path, mode: False)
    assert acceptance.everybody() is None
    monkeypatch.setattr(acceptance.os, "access", lambda path, mode: path == "/bin/ps")

    def fail_os(*args, **kwargs):
        raise OSError("missing")

    monkeypatch.setattr(acceptance.subprocess, "run", fail_os)
    assert acceptance.everybody() is None
    monkeypatch.setattr(acceptance.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""))
    assert acceptance.everybody() is None
    sample = "bad line\nnotnum 1 S Mon Jan 1 00:00:00 2026\n20 1 Z Mon Jan 1 00:00:00 2026\n10 1 S Mon Jan 1 00:00:00 2026\n"
    monkeypatch.setattr(acceptance.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=sample))
    assert acceptance.everybody() == {10: (1, "Mon Jan 1 00:00:00 2026")}
