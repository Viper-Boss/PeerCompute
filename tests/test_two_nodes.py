"""The acceptance run of two nodes as a user starts it, and that it fails and cleans up when it should."""

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import two_nodes

from peercompute.procs import WINDOWS, spawn, stop

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/two_nodes.py"
WHOLE_RUN = 400  # seconds


def start(tmp_path, *command) -> subprocess.Popen:
    place = {name: str(tmp_path) for name in ("TMPDIR", "TEMP", "TMP")}
    paths = os.pathsep.join([str(SCRIPT.parent), os.environ.get("PYTHONPATH", "")])
    # A caller's own settings must not lead the nodes to other keys or another chain.
    foreign = {"PEERCOMPUTE_RPC": "http://127.0.0.1:9", "PEERCOMPUTE_DEPLOYMENT": "missing.json"}
    return spawn([sys.executable, *map(str, command)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                 encoding="utf-8", env={**os.environ, **place, **foreign, "PYTHONUTF8": "1", "PYTHONPATH": paths})


def finish(process, tmp_path, seconds, cleaned=True) -> dict:
    try:
        out, err = process.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        stop(process)
        raise
    print(out)
    whole_run = process.args[1:] == [str(SCRIPT)]
    if whole_run and seconds == WHOLE_RUN and (path := os.environ.get("TWO_NODES_REPORT")):
        Path(path).write_text(out, encoding="utf-8")  # shown by the CI, also after a failure
    # What a program says must not get into the CI log either. So only how long it is, and of a traceback the names of functions and errors.
    unexpected = len(err), re.findall(r"^  File .*, line (\d+), in (\w+)$", err, re.M), re.findall(r"^(?:\w+\.)*(\w*(?:Error|Exception|Warning|Interrupt))\b", err, re.M)
    assert unexpected == (0, [], []), "everything there is to say belongs in the report"
    report = json.loads(out)
    assert process.returncode == (0 if report["passed"] else 1)
    if cleaned:
        assert report["cleanup"] == {"programs_that_had_to_be_killed": 0, "ports_still_open": 0,
                                     "temporary_folder_removed": True}
    assert not list(tmp_path.iterdir()), "files were left behind"
    assert two_nodes.PROMPT not in out and two_nodes.ANSWER not in out
    return report


def changed(tmp_path, change: str, cleaned=True) -> dict:
    """The same run with one thing altered, so that it has to fail."""
    code = f"import sys, two_nodes\nfrom two_nodes import *\n{change}\nsys.exit(two_nodes.main())"
    return finish(start(tmp_path, "-c", code), tmp_path, 100, cleaned)


def test_two_nodes_trade_and_recover(tmp_path):
    report = finish(start(tmp_path, SCRIPT), tmp_path, WHOLE_RUN)
    assert report["passed"] and report["nodes_are_separate"] and report["seller_log_is_clean"]
    price = two_nodes.PRICE
    paid, unchanged = (-price, price, 0), (0, 0, 0)
    assert [(r["name"], r["state"], tuple(r["balance_changes"].values()), r["payments"], r["inferences"],
             r["closings"]) for r in report["scenarios"]] == [
        ("purchase", "Settled", paid, 1, 1, 1),
        ("wrong seller", None, unchanged, 0, 0, 0),
        ("limit below the price", None, unchanged, 0, 0, 0),
        ("buyer killed during inference", "Settled", paid, 1, 1, 1),
        ("seller killed during inference", "Refunded", unchanged, 1, 1, 1),
        ("purchase after the seller's restart", "Settled", paid, 1, 1, 1),
    ]


def test_wrong_balance_fails_the_run(tmp_path):
    report = changed(tmp_path, "two_nodes.PAID = {**PAID, 'seller': PRICE - 1}")
    assert not report["passed"] and report["error"] == {
        "scenario": "purchase", "category": "check failed", "step": "balance changes"}
    assert [r["passed"] for r in report["scenarios"]] == [False]


LEAKS = {
    # An exception during inference, a program that prints private data and fails, and an error while cleaning up.
    "exception": ("""
def broken(self, check, new_order):
    self.model.hold()
    buyer = self.start("buyer", *self.buy())
    self.wait_for(buyer, self.model.entered.is_set, "buyer")
    raise RuntimeError(private(self))
Run.purchase = broken""", {"scenario": "purchase", "category": "unexpected error"}),
    "program": ("""
def broken(self, check, new_order):
    code = f"import sys; print({private(self)!r}); sys.exit({private(self)!r})"
    two_nodes.CLI[:] = [sys.executable, "-c", code]
    try:
        self.cli("buyer", "buyer", "buy")
    finally:
        two_nodes.CLI[:] = real
real = list(two_nodes.CLI)
Run.purchase = broken""", {"scenario": "purchase", "category": "wrong exit code", "step": "buyer buy",
                           "exit_code": 1, "expected": 0, "reason": "not known"}),
    "cleanup": ("""
stop_all, Run.run_all = Run.stop_all, Run.set_up
def broken(self):
    stop_all(self)
    raise RuntimeError(private(self))
Run.stop_all = broken""", {"category": "unexpected error"}),
}


@pytest.mark.parametrize("source", LEAKS)
def test_private_data_in_an_error_never_reaches_the_output(tmp_path, capfd, source):
    change, expected = LEAKS[source]
    copy = tmp_path.parent / f"{tmp_path.name}.private"
    report = changed(tmp_path, f"""
def private(run):
    found = run.secrets()
    Path({str(copy)!r}).write_text("\\n".join(found), encoding="utf-8")
    return " ".join(found)
{change}""", cleaned=source != "cleanup")
    error = report["error"]
    assert isinstance(error.pop("line", 1), int) and error == expected
    private = copy.read_text(encoding="utf-8").splitlines()
    copy.unlink()
    assert len(private) == 5 and all(len(value) > 20 for value in private)
    printed = "".join(capfd.readouterr())  # `finish` repeats all output of the run
    assert '"passed": false' in printed and not any(value in printed for value in private)
    if source == "exception":
        assert report["scenarios"][0]["payments"] == 1


DIAGNOSTIC = "made-up diagnostic text 5e81"


@pytest.mark.parametrize(("change", "expected"), [
    (f"""
def broken(self):
    raise OSError(2, {DIAGNOSTIC!r}, {DIAGNOSTIC!r})
Run.run_all = broken""", {"scenario": None, "category": "unexpected error"}),
    (f"""
def broken(self):
    self.set_up()
    two_nodes.CLI[:] = [sys.executable, "-c", "import sys; print({DIAGNOSTIC!r}); "
                        "print({DIAGNOSTIC!r}, file=sys.stderr); sys.exit(7)"]
    self.buyer_orders()
Run.run_all = broken""", {"scenario": None, "category": "wrong exit code", "step": "buyer orders",
                          "exit_code": 7, "expected": 0, "reason": "not known"}),
], ids=["OSError in run_all", "buyer orders fails"])
def test_diagnostic_text_is_not_repeated(tmp_path, capfd, change, expected):
    report = changed(tmp_path, change)  # also checks the exit code, an empty stderr and the cleanup
    error = report["error"]
    assert not report["passed"]
    assert DIAGNOSTIC not in "".join(capfd.readouterr())
    assert isinstance(error.pop("line", 1), int) and error == expected


def test_missing_scenario_fails_the_run(tmp_path):
    report = changed(tmp_path, "Run.run_all = lambda self: self.set_up()")
    assert report["error"] is None and report["scenarios"] == [] and not report["passed"]


@pytest.mark.parametrize("limit", [0.5, 6])
def test_timeout_fails_the_run(tmp_path, limit):
    report = finish(start(tmp_path, SCRIPT, "--timeout", limit), tmp_path, 100)
    assert not report["passed"] and report["error"]["category"] == "timeout"


def test_interrupted_run_is_cleaned_up(tmp_path):
    process = start(tmp_path, SCRIPT)
    stop_at = time.monotonic() + 60
    while not list(tmp_path.glob("*/operator/deployment.json")):  # the test chain is up
        assert process.poll() is None and time.monotonic() < stop_at
        time.sleep(0.1)
    if WINDOWS:
        import signal

        process.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        process.terminate()
    assert finish(process, tmp_path, 60)["error"] == {"scenario": None, "category": "interrupted"}


def test_a_seller_is_ready_once_its_owner_reaches_it(tmp_path, monkeypatch):
    """Its two ports open in threads of their own. Seen in the CI: the public one was first, and the next question went to the other."""
    run = two_nodes.Run(tmp_path, 20)
    monkeypatch.setattr(two_nodes, "answers", lambda url: True)
    monkeypatch.setattr(run, "start", lambda *_: SimpleNamespace(poll=lambda: None))
    with socket.socket() as owner:
        later = threading.Timer(0.5, lambda: (owner.bind(("127.0.0.1", run.admin)), owner.listen()))
        later.start()
        try:
            run.start_seller()
            assert two_nodes.is_open(run.admin)
        finally:
            later.join()
            run.model.close()


@pytest.mark.parametrize(("said", "told"), [
    ("error: provider unreachable: ReadTimeout", "provider unreachable: ReadTimeout"),
    ("error: provider is busy; no order was funded", "provider is"),
    ("error: the listing changed before payment; look again with market quote", "the listing changed before payment; look again with market quote"),
    (f"error: {DIAGNOSTIC}", "not known"),
    (f"error: provider unreachable: {DIAGNOSTIC}", "provider unreachable:"),
    (DIAGNOSTIC, "not known"),
    ("", "not known"),
])
def test_a_refusal_is_told_only_in_words_of_the_program(said, told):
    assert two_nodes.reason(f"something before\n{said}\n") == told


@pytest.mark.parametrize(("said", "record", "started", "bought"), [
    (["provider unreachable: ReadTimeout"], False, 2, True),  # it was only slow
    (["provider unreachable: ReadTimeout"] * 5, False, 3, False),
    (["provider unreachable: ReadTimeout"], True, 1, False),  # there is a record, so perhaps something was paid
    (["the listing changed before payment;"], False, 1, False),
])
def test_a_buyer_in_the_background_orders_again_only_if_nothing_was_paid(tmp_path, monkeypatch, said, record, started, bought):
    folder, programs = tmp_path / ".peercompute" / "buyer" / "orders", []
    folder.mkdir(parents=True)

    def start(self, node, *parts):
        self.logs.append(tmp_path / f"{len(programs)}.log")
        refused = len(programs) < len(said)
        self.logs[-1].write_text(f"error: {said[len(programs)]}\n" if refused else "", encoding="utf-8")
        if record:
            (folder / f"0x{len(programs):064x}.json").write_text("{}", encoding="utf-8")
        programs.append(SimpleNamespace(poll=lambda: 1 if refused else None, returncode=1))
        return programs[-1]

    monkeypatch.setattr(two_nodes.Run, "start", start)
    run = object.__new__(two_nodes.Run)
    run.nodes, run.logs, run.results, run.stop_at = {"buyer": tmp_path}, [], [{}], time.monotonic() + 60
    run.model = SimpleNamespace(entered=SimpleNamespace(is_set=lambda: len(programs) > len(said)))
    if bought:
        assert run.start_buying("buyer", "buy") is programs[-1] and run.results == [{"ordered_again": 1}]
    else:
        with pytest.raises(two_nodes.Failed) as failed:
            run.start_buying("buyer", "buy")
        assert failed.value.details["reason"] == said[0]
    assert len(programs) == started
