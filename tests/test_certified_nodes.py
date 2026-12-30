"""The acceptance run of nodes and the simulated World ID check as a user starts it."""

import json
import os
import shutil
import signal
from pathlib import Path

import certified_nodes
import pytest
from test_two_nodes import finish, start
from two_nodes import Failed

from peercompute.procs import kill_tree


def test_certified_run(tmp_path):
    report = finish(start(tmp_path, Path(certified_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("CERTIFIED_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert report["books"]["fees_booked"] == 4 * certified_nodes.FEE + 1_250


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="holds a program still, which Windows cannot")
def test_what_it_means_that_a_seller_is_missing(tmp_path):
    """Real programs. One that answers late is asked again; whoever stays silent is not taken for paused, withdrawn or
    without a check; and what really changed is seen with the first answer."""
    nodes, asked = certified_nodes.CertifiedRun(tmp_path, 300), []
    cli = nodes.cli

    def counted(node, *parts, **options):
        done = cli(node, *parts, **options)
        if parts[:2] == ("market", "list"):
            asked.append(parts)
            if thaw:
                thaw.pop().send_signal(signal.SIGCONT)
        return done

    def count(reading) -> tuple:
        asked.clear()
        return reading(), len(asked)

    nodes.cli, thaw = counted, []
    try:
        nodes.set_up()
        alice, bob = nodes.programs["alice"], nodes.programs["bob"]
        nodes.request("alice")
        shutil.copy(nodes.nodes["alice"] / "request.json", nodes.nodes["verifier"])
        cli("verifier", "verifier", "simulate", "request.json", "--person", "made up", "--out", "result.json")
        shutil.copy(nodes.nodes["verifier"] / "result.json", nodes.nodes["alice"])
        nodes.submit("alice")
        both = [("alice", "certified"), ("bob", "not certified")]
        assert count(nodes.trusted) == (both, 1)

        alice.send_signal(signal.SIGSTOP)  # answers late once, as in job 162909339093
        thaw.append(alice)
        assert count(nodes.trusted) == (both, 2)

        bob.send_signal(signal.SIGSTOP)  # and one that stays away
        asked.clear()
        with pytest.raises(Failed) as silent:
            nodes.trusted()
        assert (silent.value.details["category"], len(asked)) == ("seller unreachable", 4)
        alone = ({nodes.ref("alice"): 1}, {nodes.ref("bob"): "unreachable"})
        assert count(lambda: nodes.offers(gone=[nodes.ref("bob")])) == (alone, 1)  # said beforehand that it is gone
        bob.send_signal(signal.SIGCONT)

        admin = ("--admin-port", nodes.ports["bob"][1])
        nodes.cli("bob", "provider", "pause", *admin)
        assert count(nodes.trusted) == ([("alice", "certified")], 1)
        nodes.cli("bob", "provider", "resume", *admin)
        node = nodes.plain.node_market().nodes.functions.nodeId(nodes.parties["alice"], nodes.plain.w3.keccak(text="node-1"))
        kill_tree(nodes.programs["verifier"])  # or the command finds its folder in use
        nodes.cli("verifier", "verifier", "revoke", "verifier.toml", "0x" + bytes(node.call()).hex())
        assert count(nodes.trusted) == ([("bob", "not certified"), ("alice", "revoked")], 1)
        nodes.cli("bob", "market", "withdraw", "chat")
        assert count(nodes.trusted) == ([("alice", "revoked")], 1)
    finally:
        for process in (nodes.programs[name] for name in ("alice", "bob") if name in nodes.programs):
            process.send_signal(signal.SIGCONT)
        assert nodes.stop_all()["ports_still_open"] == 0
