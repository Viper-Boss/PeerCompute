"""`buyer orders --offline`: finding order ids in restored records, with nothing else at hand.

`pytest -rP` prints one line for each listed order.
"""

import json
import os
import shutil
import subprocess

import pytest
from conftest import URL
from test_buyer_status import PROMPT
from test_saved_answers import ANSWER, OFFLINE, change, delivered, record, result, tree  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli
from peercompute.buyer import BuyerError, stored_purchase


@pytest.fixture
def listing(world):
    """Runs the command as a program of its own, without network, and checks what every call must keep to."""

    def run(home, *options, cwd=world.tmp):
        files = tree(home)
        done = subprocess.run([*OFFLINE, "buyer", "orders", "--offline", *options], capture_output=True, cwd=cwd,
                              encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)
        assert done.stderr == "" and tree(home) == files, done.stderr
        for private in (PROMPT, "stored answer", URL, world.rpc, "signature", "salt"):
            assert private not in done.stdout
        view = json.loads(done.stdout)
        ids = [entry["order"] for entry in view["orders"]]
        assert ids == sorted(ids) and done.returncode == (0 if view["folder_found"] else 1)
        for entry in view["orders"]:
            assert "state" not in entry and "amount" not in entry
            print("LISTED", entry["order"][:8], entry["record_status"], "received", entry["result_received"],
                  "viewable", entry["viewable"], "|", (entry["command"] or entry.get("problem") or "-")[:60])
        return view

    return run


def at(home):
    return "--home", str(home)


def test_backup_of_records_alone(world, listing, result, delivered):  # noqa: F811
    home = world.tmp / "restored"
    (home / "orders").mkdir(parents=True)
    shutil.copy2(record(world, delivered.order_id), home / "orders")
    view = listing(home, *at(home))
    [entry] = view["orders"]
    assert entry == {"order": delivered.order_id, "record_status": "ok", "result_received": True, "viewable": True,
                     "command": f"buyer result {delivered.order_id} --show"}
    assert "does not say whether an order was paid" in view["notes"][0] and "same --home" in view["notes"][-1]
    _, _, order_id, option = entry["command"].split()
    assert result(order_id, option, home=home)[0]["output"] == ANSWER
    assert world.backend.calls == 1


def test_one_bad_file_hides_no_other_order(world, listing, delivered):  # noqa: F811
    orders = world.buyer_home / "orders"
    waiting = world.buy(PROMPT)
    failed, misplaced, damaged, nested, folder = ("0x" + c * 64 for c in "12345")
    good = record(world, delivered.order_id)
    shutil.copyfile(good, orders / f"{misplaced}.json")
    (orders / f"{damaged}.json").write_bytes(b"\xff" + PROMPT.encode())
    (orders / f"{nested}.json").write_text("[" * 200_000, encoding="utf-8")
    (orders / f"{folder}.json").mkdir()
    # Names that are no order ids: counted, neither shown nor turned into commands.
    odd = [f"{delivered.order_id} (1).json", f"{delivered.order_id}.json.bak", "0xabc; echo hacked.json",
           f"{'0X' + 'AB' * 32}.json", "--show.json"]
    for name in odd:
        shutil.copyfile(good, orders / name)
    view = listing(world.buyer_home, *at(world.buyer_home))
    found = {entry["order"]: entry for entry in view["orders"]}
    assert set(found) == {delivered.order_id, waiting.order_id, misplaced, damaged, nested, folder}
    assert found[delivered.order_id]["viewable"] and found[delivered.order_id]["command"].endswith("--show")
    mine = found[waiting.order_id]
    assert mine["record_status"] == "ok" and mine["result_received"] is False and mine["command"] is None
    for order_id, why in ((misplaced, "another order"), (damaged, "damaged"), (nested, "damaged"),
                          (folder, "cannot be read")):
        entry = found[order_id]
        assert entry["record_status"] == "unusable" and why in entry["problem"]
        assert entry["command"] is None and entry["result_received"] is None and not entry["viewable"]
    assert view["other_files"] == len(odd) and "hacked" not in json.dumps(view)

    change(world, delivered.order_id, lambda raw: raw.update(delivery_ok=False))
    [entry] = [e for e in listing(world.buyer_home, *at(world.buyer_home))["orders"] if e["result_received"]]
    assert not entry["viewable"] and entry["command"] == f"buyer result {delivered.order_id}"
    record(world, waiting.order_id).unlink()
    assert waiting.order_id not in [e["order"] for e in listing(world.buyer_home, *at(world.buyer_home))["orders"]]


def test_empty_and_missing_folders(world, listing):
    home = world.tmp / "empty"
    (home / "orders").mkdir(parents=True)
    view = listing(home, *at(home))
    assert view["folder_found"] and view["orders"] == [] and view["other_files"] == 0
    nowhere = world.tmp / "nowhere"
    view = listing(nowhere, *at(nowhere))
    assert not view["folder_found"] and "is --home right?" in view["notes"][0] and not nowhere.exists()
    (nowhere).mkdir()
    (nowhere / "orders").write_text("not a folder", encoding="utf-8")
    assert not listing(nowhere, *at(nowhere))["folder_found"]


def test_default_folder_needs_no_reminder(world, listing, delivered):  # noqa: F811
    place = world.tmp / "elsewhere"
    home = place / cli.BUYER_HOME
    (home / "orders").mkdir(parents=True)
    shutil.copy2(record(world, delivered.order_id), home / "orders")
    view = listing(home, cwd=place)
    assert len(view["orders"]) == 1 and "--home" not in json.dumps(view)


def test_without_the_option_nothing_changed(world, monkeypatch, delivered):  # noqa: F811
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    listed = CliRunner().invoke(cli.app, ["buyer", "orders"])
    assert json.loads(listed.output) == [{"order": delivered.order_id, "state": "Delivered", "amount": 250_001}]
    monkeypatch.undo()
    home = world.tmp / "no-key"
    failed = CliRunner().invoke(cli.app, ["buyer", "orders", *at(home), "--deployment", str(world.tmp / "none.json")])
    assert failed.exit_code != 0


def test_a_folder_in_place_of_a_record_is_reported(world):
    order_id = "0x" + "9" * 64
    (world.buyer_home / f"orders/{order_id}.json").mkdir(parents=True)
    with pytest.raises(BuyerError, match="cannot be read"):
        stored_purchase(world.buyer_home, order_id)
