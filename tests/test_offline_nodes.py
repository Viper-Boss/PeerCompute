"""The hall without the test chain as a program of its own, against notes, events, balances and the seller. And that the check would notice."""

import json
import os
import shutil
import socket
import time
from pathlib import Path

import offline_nodes
import pytest
from bill_nodes import AMOUNTS
from chain_line import ChainLine
from test_two_nodes import finish, start

import peercompute
from peercompute.devchain import find_anvil

SCRIPT = Path(offline_nodes.__file__)


def test_the_hall_starts_without_the_chain_and_opens_only_after_the_check(tmp_path):
    report = finish(start(tmp_path, SCRIPT, "--timeout", 480, "--json"), tmp_path, 540)
    assert report["passed"], json.dumps(report, indent=2)
    history, strangers, payments, wallet = (report["parts"][name] for name in ("history", "strangers", "payments", "wallet"))
    # Added up here once more.
    sums = {name: int(history["figures"][name]) for name in AMOUNTS}
    assert sums["locked"] == sums["back"] + sums["kept"] + sums["seller_net"] + sums["fee"] and sums["locked"] > 2**53 and sums["cost"] == sums["seller_net"] + sums["fee"]
    assert history["figures"]["orders"] == 158 + len(offline_nodes.MEANWHILE) + len(offline_nodes.MEANWHILE_EARLIER)
    assert history["figures"]["sent_by_the_hall"] == strangers["figures"]["sent_by_the_hall"] == 0
    for part in (payments, wallet):
        assert [r["name"] for r in part["scenarios"] if not r["passed"]] == []
        orders, coins = [o for r in part["scenarios"] for o in r["orders"]], part["scenarios"][-1]["coins"]
        assert all(o["locked"] == o["back"] + o["net"] + o["fee"] and o["fee"] == (o["locked"] - o["back"]) // 100 for o in orders)
        assert coins == {"buyer_paid": sum(o["net"] + o["fee"] for o in orders), "seller_got": sum(o["net"] for o in orders),
                         "maintenance_got": sum(o["fee"] for o in orders), "sent": 3 * len(orders)}
    opened = next(r["checks_at_once"] for r in payments["scenarios"] if "checks_at_once" in r)
    assert opened["opened"] >= offline_nodes.TIMES and sum(opened.values()) == 5 * offline_nodes.TIMES


OPENS = "            self._open(hall)\n            self._keep(now)\n"
WRONG = {
    "the first block of the chain is not compared": (
        "strangers", "if not genesis or self.genesis and genesis != self.genesis:", "if not genesis:", "the check finds: other chain"),
    "the bill of another wallet is shown": (
        "strangers", 'if (said["address"], said["contracts"]) == (self.address, self.contracts):', 'if said["contracts"] == self.contracts:',
        "another wallet: not shown, and said so"),
    "a paid order may be gone": ("history", "if before is not None and differences(before, now.rows):", "if False:", "the check finds: orders differ"),
    "what is unknown is shown as 0": (
        "history", '"state": "unknown", "chain": None, **dict.fromkeys(AMOUNTS), "at_most"', '"state": "unknown", "chain": None, **dict.fromkeys(AMOUNTS, "0"), "at_most"',
        "offline: what may have been paid since is unknown"),
    "the check sends something again": (
        "payments", OPENS, OPENS + '            if now.all["open"]["orders"]:\n                BEGUN.set(self._opening)\n                hall.chain.approve(int(now.all["open"]["locked"]))\n',
        "started without the chain, and checked: no record changed, nothing came to the chain"),
    "what was begun before the break goes on after the check": (
        "payments", 'if self.state != "online" or begun is not self._opening:', 'if self.state != "online":', "checked meanwhile: it is over, and says why"),
    "a door that was closed while running lets things through": (
        "strangers", "if not looking and not await run_in_threadpool(self.look):", "if not looking and self.hall is None:", "lost: whatever has an effect is refused")}


@pytest.mark.parametrize("wrong", WRONG)
def test_a_wrong_door_is_noticed(tmp_path, monkeypatch, wrong):
    """The same check with a hall that has this one mistake."""
    tmp_path, copy = tmp_path / "run", tmp_path / "src"
    tmp_path.mkdir()
    part, right, instead, step = WRONG[wrong]
    shutil.copytree(Path(peercompute.__file__).parent, copy / "peercompute", ignore=shutil.ignore_patterns("__pycache__"))
    text = (copy / "peercompute/offline.py").read_text(encoding="utf-8")
    assert text.count(right) == 1
    (copy / "peercompute/offline.py").write_text(text.replace(right, instead), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(copy))
    monkeypatch.setenv("PATH", str(Path(find_anvil()).parent), prepend=os.pathsep)
    report = finish(start(tmp_path, SCRIPT, "--only", part, "--timeout", 420, "--json"), tmp_path, 480)
    assert not report["passed"] and report["parts"][part]["error"]["step"].endswith(step), json.dumps(report, indent=2)


def test_a_hall_that_does_not_start_is_told_and_leaves_nothing_behind(monkeypatch):
    chains, start_anvil = [], offline_nodes.devchain.start_anvil
    monkeypatch.setattr(offline_nodes.devchain, "start_anvil", lambda *a, **k: chains.append(start_anvil(*a, **k)) or chains[-1])
    monkeypatch.setattr(offline_nodes.Behind, "start_hall", lambda run, *_: offline_nodes.Page(run, "buyer", "no-such-command", "hall"))
    monkeypatch.setenv("PEERCOMPUTE_WALLETS", os.environ["PEERCOMPUTE_WALLETS"])  # the run sets its own, for itself
    report = offline_nodes.exercise(60, "strangers")
    assert not report["passed"] and report["parts"]["strangers"]["error"]["category"] == "program ended early", report
    assert report["cleanup"] == {"programs_that_had_to_be_killed": 0, "ports_still_open": 0, "temporary_folder_removed": True}
    assert len(chains) == 2 and all(c.poll() is not None for c in chains)


@pytest.mark.parametrize("sent", [b"", b'{"jsonrpc": "2.0", "met'])
def test_a_program_that_is_stopped_while_it_asks_leaves_no_error_of_the_line(capfd, sent):
    """A hall that is killed at that moment has sent the head of its question and not, or not all of, the rest."""
    line = ChainLine("http://127.0.0.1:9")  # nobody is asked
    try:
        for address in (line.url, line.control):
            with socket.create_connection(("127.0.0.1", int(address.rsplit(":", 1)[1]))) as asking:
                asking.sendall(b"POST / HTTP/1.1\r\nhost: x\r\ncontent-type: application/json\r\ncontent-length: 60\r\n\r\n" + sent)
                asking.shutdown(socket.SHUT_WR)
                asking.settimeout(10)
                assert asking.recv(1) == b"", "it ends without an answer"
        time.sleep(0.2)
        assert (line.sent, line.dead) == (0, False)
    finally:
        line.close()
    assert capfd.readouterr() == ("", "")
