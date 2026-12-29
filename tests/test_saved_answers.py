"""An answer the buyer already received stays readable: seller and chain gone, nothing written, nothing overclaimed.

`pytest -rP` prints a short line for each look at a stored answer.
"""

import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
from conftest import PRICE, START, URL
from test_buyer_status import PROMPT, ask, commands, everything  # noqa: F401  (`ask` is a fixture)
from typer.testing import CliRunner

from peercompute import buyer, cli
from peercompute.backends import Generation
from peercompute.buyer import stored_purchase
from peercompute.chain import ChainError

# Terminal control, a line that pretends to be JSON, text direction, an invisible tag, and ordinary text.
ANSWER = 'stored answer 41c7 \x1b[2J\x9b31m\r\n"},{"\u202e\u2028\U000e0041 中文 é 🙂'
# A program that fails on any use of the network, whatever is running on this computer.
OFFLINE = [sys.executable, "-c", """
import socket, sys
def refuse(*_, **__):
    print("NETWORK USED", file=sys.stderr)
    raise SystemExit(99)
socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = refuse
from peercompute.cli import main
main()"""]


@pytest.fixture
def result(world):
    """Runs `buyer result` as a program of its own and checks what every call must keep to."""

    def run(order_id, *options, home=None, encoding="utf-8"):
        home = home or world.buyer_home
        files = tree(home)
        done = subprocess.run([*OFFLINE, "buyer", "result", order_id, "--home", str(home), *options],
                              capture_output=True, cwd=world.tmp, timeout=60,
                              env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": encoding})
        said = done.stdout.decode(encoding)
        assert done.stderr == b"" and tree(home) == files, done.stderr
        view = json.loads(said)
        for private in private_data(world, order_id):
            assert private not in said
        assert all(c == "\n" or c.isprintable() for c in said.replace("\r\n", "\n"))
        assert view["chain_verified"] is False
        assert ("output" in view) is ("--show" in options and done.returncode == 0)
        assert view["viewable"] is (done.returncode == 0)
        print("RESULT", done.returncode, view["record_status"], "received", view["result_received"], "consistent",
              view["locally_consistent"], "at receipt", view["checks_when_received"], "|", view["meaning"][:60])
        return view, done.returncode

    return run


def tree(home):
    return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in ([home, *home.rglob("*")] if home.exists() else [])}


def private_data(world, order_id):
    found = [PROMPT, URL, world.rpc, (world.buyer_home / "test-key").read_text(encoding="utf-8")]
    path = record(world, order_id)
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            found += [raw["offer"]["signature"], raw["sent"]["signature"], raw["sent"]["prompt_salt"]]
            found += [raw["delivery"]["signature"], raw["delivery"]["output_salt"]] if raw["delivery"] else []
        except (ValueError, KeyError, TypeError):
            pass
    return found


def record(world, order_id):
    return world.buyer_home / f"orders/{order_id}.json"


def change(world, order_id, edit):
    raw = json.loads(record(world, order_id).read_text(encoding="utf-8"))
    edit(raw)
    record(world, order_id).write_text(json.dumps(raw), encoding="utf-8")


@pytest.fixture
def delivered(world, monkeypatch):
    real = world.backend.generate
    monkeypatch.setattr(world.backend, "generate", lambda *a: real(*a) and Generation(ANSWER, 3, 9))
    purchase = world.buy(PROMPT)
    assert world.buyer.collect(purchase, wait=5).ok
    return purchase


def erase_at_seller(world, order_id):
    world.buyer.close("confirm", order_id)
    world.provider.sweep()
    world.advance(150)
    world.provider.sweep()
    assert world.provider.store.get(order_id)["delivery"] is None


def fetch(world, monkeypatch, order_id):
    monkeypatch.setattr(cli, "_buyer", lambda *_: world.buyer)
    done = CliRunner().invoke(cli.app, ["buyer", "fetch", order_id, "--wait", "1"])
    assert PROMPT not in done.output and ANSWER not in done.output
    return done.exit_code, done.output


def test_answer_outlives_the_seller_and_the_chain(world, ask, result, monkeypatch, delivered):  # noqa: F811
    order_id = delivered.order_id
    erase_at_seller(world, order_id)
    before = everything(world, order_id)
    code, said = fetch(world, monkeypatch, order_id)
    assert code == 1 and "erased" in said and "is Settled" in said, "a failed fetch must not become a success"
    assert "buyer fetch" not in said and f"buyer result {order_id} --show" in said
    status = ask(order_id)
    assert commands(status) == ["fetch"] and status["local_record"] == {"payment_noted": True, "result_received": True}
    assert status["local_result"] == {"locally_consistent": True, "checks_when_received": "passed", "viewable": True,
                                      "command": f"buyer result {order_id} --show"}

    brief, code = result(order_id)
    assert code == 0 and brief["locally_consistent"] and brief["checks_when_received"] == "passed"
    assert "stored answer" not in json.dumps(brief)
    assert "neither the seller's commitment there nor any payment is verified" in " ".join(brief["notes"])
    assert "do not prove that the named model ran" in " ".join(brief["notes"])
    shown, code = result(order_id, "--show")
    assert code == 0 and shown["output"] == ANSWER and shown["usage_reported_by_seller"]["completion"] == 9
    assert everything(world, order_id) == before
    assert world.backend.calls == 1 and world.balances() == (START - PRICE, PRICE, 0)

    offline = ask(order_id, rpc="http://127.0.0.1:9")
    assert not offline["verified"] and offline["local_result"]["locally_consistent"]


@pytest.mark.parametrize("encoding", ["ascii", "cp1252", "gbk"])
def test_nothing_is_lost_on_an_old_console(result, delivered, encoding):
    assert result(delivered.order_id, "--show", encoding=encoding)[0]["output"] == ANSWER


def test_erased_without_a_copy(world, ask, result, monkeypatch, delivered):  # noqa: F811
    order_id = delivered.order_id
    erase_at_seller(world, order_id)
    change(world, order_id, lambda raw: raw.update(delivery=None, delivery_ok=None))
    code, said = fetch(world, monkeypatch, order_id)
    assert code == 1 and "cannot send it again; no answer is stored on this computer" in said
    assert "buyer fetch" not in said and "buyer result" not in said
    view, code = result(order_id, "--show")
    assert code == 1 and view["result_received"] is False and view["locally_consistent"] is None
    assert ask(order_id)["local_result"] is None
    assert world.backend.calls == 1


def test_erased_while_the_chain_is_unreachable(world, monkeypatch, delivered):
    erase_at_seller(world, delivered.order_id)

    def lost(*_):
        raise ChainError("gone")

    monkeypatch.setattr(world.buyer, "order", lost)
    code, said = fetch(world, monkeypatch, delivered.order_id)
    assert code == 1 and "is unknown" in said and "buyer result" in said and "buyer fetch" not in said


def test_unreachable_seller_still_leaves_the_copy(world, monkeypatch, delivered):
    def down(*_, **__):
        raise ConnectionError("provider unreachable")

    monkeypatch.setattr(world.buyer, "_call", down)
    code, said = fetch(world, monkeypatch, delivered.order_id)
    assert code == 1 and "buyer fetch" in said and "buyer result" in said


FORGED = {
    "output": lambda raw: raw["delivery"].update(output="forged answer"),
    "signature": lambda raw: raw["delivery"].update(signature="0x" + "11" * 65),
    "usage": lambda raw: raw["delivery"]["receipt"].update(completionTokens=33),
    "model": lambda raw: raw["offer"]["terms"].update(model="another model"),
}


@pytest.mark.parametrize("what", FORGED)
def test_inconsistent_answer_is_not_shown(world, ask, result, delivered, what):  # noqa: F811
    change(world, delivered.order_id, FORGED[what])
    view, code = result(delivered.order_id, "--show")
    assert code == 3 and view["locally_consistent"] is False and view["problems"]
    assert view["checks_when_received"] == "passed", "only a note from then; it must not outweigh the check now"
    assert "forged" not in json.dumps(view)
    status = ask(delivered.order_id)
    assert status["local_result"] == {"locally_consistent": False, "checks_when_received": "passed",
                                      "viewable": False, "command": f"buyer result {delivered.order_id}"}
    assert "does not pass the checks" in " ".join(status["notes"])


def test_answer_that_failed_the_chain_check_is_not_shown(world, ask, result, monkeypatch):  # noqa: F811
    """Signed by the seller, but not what it committed to. Offline, only the note made at receipt tells."""
    purchase, real = world.buy(PROMPT), world.buyer.verifier.check
    monkeypatch.setattr(world.buyer.verifier, "check", lambda offer, sent, delivery, order: real(
        offer, sent, delivery, SimpleNamespace(output_digest="0x" + "00" * 32)))
    verdict = world.buyer.collect(purchase, wait=5)
    assert verdict.problems == ("on-chain digest does not match",)
    view, code = result(purchase.order_id, "--show")
    assert code == 3 and view["locally_consistent"] is True and view["checks_when_received"] == "failed"
    assert ask(purchase.order_id)["local_result"] == {
        "locally_consistent": True, "checks_when_received": "failed", "viewable": False,
        "command": f"buyer result {purchase.order_id}"}
    monkeypatch.undo()
    assert world.buyer.collect(world.buyer.load(purchase.order_id), wait=5).ok
    view, code = result(purchase.order_id, "--show")
    assert code == 0 and view["checks_when_received"] == "passed" and world.backend.calls == 1


ABSENT = object()
NOTED = {  # value in the file: (record, checks when received, may be shown)
    "absent": (ABSENT, "ok", "not recorded", True), "null": (None, "ok", "not recorded", True),
    "true": (True, "ok", "passed", True), "false": (False, "ok", "failed", False),
    **{name: (value, "unusable", None, False)
       for name, value in {"0": 0, "0.0": 0.0, "1": 1, "1.0": 1.0, "text": "false", "list": []}.items()},
}


@pytest.mark.parametrize("name", NOTED)
def test_both_commands_agree_on_every_noted_value(world, ask, result, delivered, name):  # noqa: F811
    value, usable, noted, viewable = NOTED[name]
    order_id = delivered.order_id
    change(world, order_id, lambda raw: raw.pop("delivery_ok") if value is ABSENT else raw.update(delivery_ok=value))
    before = everything(world, order_id)
    view, code = result(order_id, "--show")
    status = ask(order_id)
    assert view["record_status"] == status["record_status"] == usable
    assert (view["checks_when_received"], view["viewable"]) == (noted, viewable)
    assert code == (0 if viewable else 3 if usable == "ok" else 1)
    if usable == "ok":
        assert view["locally_consistent"] is True
        shared = {key: view[key] for key in ("locally_consistent", "checks_when_received", "viewable")}
        assert status["local_result"] == {**shared, "command": f"buyer result {order_id}{' --show' * viewable}"}
    else:
        assert status["local_result"] is None and view["result_received"] is None
    assert ("--show" in json.dumps(status)) is viewable
    assert status["state"] == "Delivered" and "confirm" in commands(status), "the chain can still be acted on"
    assert everything(world, order_id) == before


@pytest.mark.parametrize("change_to", [{"delivery": 0}, {"delivery": False}, {"delivery": {}}, {"fund_tx": 1},
                                       {"url": None}], ids=str)
def test_other_fields_are_not_guessed_either(world, result, delivered, change_to):
    change(world, delivered.order_id, lambda raw: raw.update(change_to))
    assert result(delivered.order_id, "--show")[0]["record_status"] == "unusable"


def test_an_answer_is_checked_once_per_command(world, monkeypatch, delivered):
    real, checked = buyer.local_problems, []
    monkeypatch.setattr(buyer, "local_problems", lambda *a: checked.append(1) or real(*a))
    world.deployment.save(world.tmp / "deployment.json")
    where = ["--home", str(world.buyer_home)]
    chain = ["--rpc", world.rpc, "--deployment", str(world.tmp / "deployment.json")]
    for command in (["result", delivered.order_id, "--show", *where], ["status", delivered.order_id, *where, *chain]):
        assert CliRunner().invoke(cli.app, ["buyer", *command]).exit_code == 0
        assert len(checked) == 1, command
        checked.clear()


def test_records_of_earlier_versions(world, result, delivered):
    change(world, delivered.order_id, lambda raw: raw.pop("delivery_ok"))
    view, code = result(delivered.order_id, "--show")
    assert code == 0 and view["output"] == ANSWER and view["checks_when_received"] == "not recorded"
    change(world, delivered.order_id, lambda raw: raw.update(delivery_ok="yes"))
    assert result(delivered.order_id)[0]["record_status"] == "unusable"


def test_restored_missing_and_damaged_records(world, result, delivered):
    other = world.buy(PROMPT)
    home = world.tmp / "restored"
    (home / "orders").mkdir(parents=True)
    shutil.copy2(record(world, delivered.order_id), home / "orders")
    view, code = result(delivered.order_id, "--show", home=home)
    assert code == 0 and view["output"] == ANSWER and not (home / "test-key").exists()

    view, code = result(other.order_id, "--show")
    assert code == 1 and view["record_status"] == "ok" and view["result_received"] is False
    shutil.copyfile(record(world, delivered.order_id), record(world, other.order_id))
    view, code = result(other.order_id, "--show")
    assert code == 1 and view["record_status"] == "unusable" and "another order" in view["meaning"]
    record(world, other.order_id).write_text(PROMPT, encoding="utf-8")
    view, code = result(other.order_id, "--show")
    assert code == 1 and "damaged" in view["meaning"]
    record(world, other.order_id).unlink()
    assert result(other.order_id)[1] == 1 and not record(world, other.order_id).exists()

    nowhere = world.tmp / "nowhere"
    assert result(other.order_id, home=nowhere)[0]["record_status"] == "missing" and not nowhere.exists()
    assert stored_purchase(world.buyer_home, delivered.order_id).delivery.output == ANSWER
    assert world.backend.calls == 1
