"""The buyer's whole bill against notes, events and balances, with the hall as a program of its own. And that the check would notice."""

import json
import os
import shutil
from pathlib import Path

import bill_nodes
import pytest
from bill_world import KINDS, NEVER_PAID, RECORDS, World, wishes
from test_two_nodes import finish, start

import peercompute
from peercompute.devchain import find_anvil

SCRIPT = Path(bill_nodes.__file__)


def test_the_bill_is_complete_and_right(tmp_path):
    report = finish(start(tmp_path, SCRIPT, "--timeout", 250, "--json"), tmp_path, 300)
    assert report["passed"], json.dumps(report, indent=2)
    assert report["orders"] == 152 + len(bill_nodes.ADDED)
    for many, by in ((50, "by_use"), (51, "by_use"), (100, "fixed"), (101, "fixed")):
        assert report["checks"][f"{many} orders, {by}: each of them once"]
    # Added up here once more, from the groups of the table.
    over = [g for g in report["groups"] if g["state"] == "settled"]
    sums = {name: sum(int(g[name]) for g in over) for name in bill_nodes.AMOUNTS}
    assert sums == {name: int(report["sums"][name]) for name in sums} and sums["locked"] > 2**53
    assert sums["locked"] == sums["back"] + sums["kept"] + sums["seller_net"] + sums["fee"]
    assert sums["kept"] > 0 and all(g["fee"] == "0" for g in over if g["way"] == "direct")
    assert {g["end"] for g in report["groups"] if g["state"] == "unknown"} == {why for _, why, _ in NEVER_PAID.values() if why}


WRONG = {
    "a refund is counted twice": ("bill.py", "total[name] += money[name]", "total[name] += money[name] * (1 + (name == 'back'))",
                                  "the sums of the filter and of everything|the sum of a page is that of its orders"),
    "only the newest hundred are listed": ("history.py", "rows = [row for _, row in sorted(placed, key=lambda p: p[0])]",
                                           "rows = [row for _, row in sorted(placed, key=lambda p: p[0])]\n"
                                           "        rows = [r for r in rows if r['kind'] != 'fixed' or r in [q for q in rows if q['kind'] == 'fixed'][:100]]",
                                           "every order is there"),
    "what may be paid counts as unpaid": ("history.py", 'why = "maybe_paid"', 'state = "unpaid"', "every order is as it was noted when it was made")}


@pytest.mark.parametrize("wrong", WRONG)
def test_a_wrong_bill_is_noticed(tmp_path, monkeypatch, wrong):
    """The same check with a hall that has this one mistake, consistently in every sum it shows."""
    tmp_path, copy = tmp_path / "run", tmp_path / "src"
    tmp_path.mkdir()
    name, right, instead, steps = WRONG[wrong]
    shutil.copytree(Path(peercompute.__file__).parent, copy / "peercompute", ignore=shutil.ignore_patterns("__pycache__"))
    text = (copy / "peercompute" / name).read_text(encoding="utf-8")
    assert text.count(right) == 1
    (copy / "peercompute" / name).write_text(text.replace(right, instead), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(copy))
    monkeypatch.setenv("PATH", str(Path(find_anvil()).parent), prepend=os.pathsep)
    report = finish(start(tmp_path, SCRIPT, "--timeout", 250, "--json"), tmp_path, 300)
    assert not report["passed"] and report["error"]["step"] in steps.split("|"), json.dumps(report, indent=2)
    if name == "history.py" and "[:100]" in instead:  # not before there are more
        assert (report["error"]["where"], report["error"]["missing"]) == ("51 and 101", 1)


def test_a_hall_that_does_not_start_is_told_and_leaves_nothing_behind(monkeypatch):
    chains, start_anvil = [], bill_nodes.devchain.start_anvil
    monkeypatch.setattr(bill_nodes.devchain, "start_anvil", lambda *a, **k: chains.append(start_anvil(*a, **k)) or chains[-1])
    monkeypatch.setattr(bill_nodes.BillRun, "start_hall", lambda run: bill_nodes.Page(run, "buyer", "no-such-command", "hall"))
    monkeypatch.setenv("PEERCOMPUTE_WALLETS", os.environ["PEERCOMPUTE_WALLETS"])  # the run sets its own, for itself
    report = bill_nodes.run(60)
    assert not report["passed"] and report["error"]["category"] != "unexpected error" and report["cleanup"]["ports_still_open"] == 0, report
    assert len(chains) == 1 and chains[0].poll() is not None


def test_the_invented_history_is_what_it_says(rpc, tmp_path):
    """Every special case is in it, whatever is wished for is made, and every coin is where the notes say."""
    from peercompute import devchain, payment, reconcile

    deployment, wanted = devchain.deploy(rpc), wishes()
    assert len(wanted) == 158 and sum(KINDS[w[0]][0] == "fixed" for w in wanted) == 104
    assert {w[0] for w in wanted} == set(KINDS) and {w[2] for w in wanted} == set(RECORDS) and set(NEVER_PAID) <= {w[1] for w in wanted}
    world = World(rpc, deployment, tmp_path / "buyer")
    world.add(wanted)
    assert sorted(n.wish for n in world.notes) == sorted(wanted)
    found = {e["order"]: e for e in reconcile.buyer(world.home, world.chain, world.buyer.address)["orders"]}
    assert found.keys() == {n.order for n in world.notes}
    assert all(found[n.order]["chain"] == n.chain for n in world.notes if n.chain != "None")
    cost = sum(n.locked if n.state == "open" else n.locked - n.back for n in world.notes if n.state in ("open", "settled"))
    assert world.chain.balance(world.buyer.address) == world.minted - cost
    assert world.chain.balance(deployment.maintenance) == sum(n.fee or 0 for n in world.notes)
    assert world.chain.sending() is False and all(c.allowance() == 0 for c in world.chain.settlement_contracts())
    assert payment.unclear(world.chain, world.home)[0] == "maybe_paid"  # so a hall over this folder takes no new order
