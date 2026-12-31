"""`buyer reconcile` while a folder with the records of the orders cannot be read, see `_recorded` in reconcile.py, and `--accept` while
its locks cannot be had, see `_nobody_else`.

It must neither say that there are no orders nor that some are missing: `--accept` would then take away what stops a second payment. The
faults are put in at an exact point, or are real where something else stands in place of the folder. No permission is changed."""

import contextlib
import errno
import json
import os
import sqlite3
import sys

import pytest
from test_unread_blocks_new import FAULTS, old_record, unread

from peercompute import cli, local, reconcile, recovery

faults = pytest.mark.parametrize("fault", FAULTS)
FOLDERS = tuple(recovery.FOLDERS)


@pytest.fixture
def said(world, monkeypatch, capsys):
    """As the program ends in a terminal: its code, what it prints, and what it says about errors."""
    world.deployment.save(world.tmp / "deployment.json")
    monkeypatch.setattr(cli, "interrupt_on_termination", lambda: None)  # it would outlive the test

    def run(*more, home=world.buyer_home):
        monkeypatch.setattr(sys, "argv", ["peercompute", "buyer", "reconcile", "--rpc", world.rpc, "--deployment",
                                          str(world.tmp / "deployment.json"), "--home", str(home), *more])
        code = 0
        try:
            cli.main()
        except SystemExit as end:
            code = end.code or 0
        return code, *capsys.readouterr()

    return run


@pytest.fixture
def one_missing(world):
    """Two paid orders, one of them without its record, and a program that keeps a list of requests."""
    kept, lost = world.buy("kept"), world.buy("lost")
    (world.buyer_home / "orders" / f"{lost.order_id}.json").unlink()
    for name in FOLDERS:
        old_record(world.buyer_home / name)
    db = sqlite3.connect(world.buyer_home / "requests.sqlite")
    db.execute("CREATE TABLE requests (key TEXT PRIMARY KEY, body TEXT, kind TEXT, order_id TEXT, cap INTEGER, at INTEGER)")
    db.commit()
    db.close()
    # The chain makes a block every second by itself, and a report names the time of the last one: two reports would differ in that alone.
    assert "error" not in world.chain.w3.provider.make_request("evm_setIntervalMining", [0])
    return kept.order_id, lost.order_id


def everything(w):
    """Every file of the buyer with what is in it, and what the wallet has done."""
    files = {str(p.relative_to(w.buyer_home)): p.read_bytes() for p in w.buyer_home.rglob("*") if p.is_file()}
    return files, w.chain.w3.eth.get_transaction_count(w.buyer_address, "pending"), w.balances()


def refused(w, answer):
    code, out, err = answer
    assert (code, out) == (1, "") and err.startswith("error: one of the folders with your orders") and err.count("\n") == 1, answer
    for words in ("does not mean that there are no orders", "Nothing was changed, accepted, signed or paid", "Put the folder back in order, then run `buyer reconcile` again",
                  "--accept is no way around"):
        assert words in err
    assert not any(part in err for part in (str(w.tmp), str(w.buyer_home), "Errno", "disk", "Traceback"))


@faults
@pytest.mark.parametrize("which", FOLDERS)
def test_a_folder_cannot_be_read(world, said, one_missing, which, fault, monkeypatch):
    w, (kept, lost) = world, one_missing
    monkeypatch.setattr(w.chain.__class__, "_send", lambda *_, **__: pytest.fail("nothing may be sent"))
    code, out, _ = said("--all")
    assert code == 1 and lost in {o["order"] for o in json.loads(out)["orders"] if o["why"] == "not_here"}
    before = everything(w)
    with unread(monkeypatch, w.buyer_home / which, fault):
        during = everything(w)
        for more in ((), ("--all",), ("--accept",), ("--accept",)):
            refused(w, said(*more))
        assert everything(w) == during and not (w.buyer_home / recovery.ACCEPTED).exists()
    assert everything(w) == before
    # Put back in order: the same report as before, and the owner may accept what is really missing.
    assert said("--all")[:2] == (code, out)
    code, out, err = said("--accept")
    assert (code, json.loads(out)["accepted"], err) == (0, [lost], "")
    assert json.loads((w.buyer_home / recovery.ACCEPTED).read_text()) == [lost]
    assert not json.loads(said("--all")[1])["holds_new_orders"] and kept in said("--all")[1]


@faults
def test_nothing_is_missing(world, said, fault, monkeypatch):
    """Not one paid order: that look at the chain is no reason to skip the folders. An earlier acceptance stays as it is."""
    w = world
    old_record(w.buyer_home / "orders")
    (w.buyer_home / recovery.ACCEPTED).write_text(json.dumps(["0x" + "7" * 64]))
    before = everything(w)
    with unread(monkeypatch, w.buyer_home / "orders", fault):
        refused(w, said())
        refused(w, said("--accept"))
    assert everything(w) == before


def test_it_breaks_after_the_first_look(world, said, one_missing, monkeypatch):
    """The locks are taken by then. Still nothing is written, neither to the list of requests nor to the accepted orders."""
    w, looks, real = world, [], recovery.on_record

    def second_time(home):
        looks.append(home)
        if len(looks) == 2:
            raise PermissionError(13, "no", str(home / "orders"))
        return real(home)

    said("--all")
    for name in ("requests.lock", *(f"{name}/.lock" for name in FOLDERS)):
        (w.buyer_home / name).touch()
    before = everything(w)
    monkeypatch.setattr(reconcile, "on_record", second_time)
    refused(w, said("--accept"))
    assert len(looks) == 2 and everything(w) == before


def test_no_folder_yet(world, said):
    """Nothing was ordered from here: that is no fault."""
    w = world
    assert not any((w.buyer_home / name).exists() for name in FOLDERS)
    code, out, err = said()
    assert (code, json.loads(out)["orders"], err) == (0, [], "")
    code, out, err = said("--accept")
    assert (code, json.loads(out), err) == (0, {"accepted": [], "confirmations_unknown": []}, "")


def test_other_trouble_keeps_its_own_words(world, said, one_missing, monkeypatch):
    """Only the look at the folders is caught, and not a chain that gives no answer, which is an OSError as well."""
    monkeypatch.setattr(reconcile, "paid", lambda *_, **__: (_ for _ in ()).throw(ConnectionError("silent")))
    code, out, err = said("--accept")
    assert (code, out) == (1, "") and "folders with your orders" not in err and not (world.buyer_home / recovery.ACCEPTED).exists()


# -- the locks of --accept ------------------------------------------------------------------------------
LOCKS = ("requests.lock", *(f"{name}/.lock" for name in FOLDERS))  # in the order in which they are taken
IN_USE, NO_LOCK = "error: another program is using the folder", "error: a lock file in the folder of this buyer cannot be opened or locked"
TROUBLE = {"held": IN_USE, "refused": NO_LOCK, "not a file": NO_LOCK, "no locks here": NO_LOCK}


@contextlib.contextmanager
def no_lock(monkeypatch, path, trouble):
    """`held` and `not a file` are real, the others are what a system says."""
    if trouble == "held":
        handle = local.hold_lock(path)
        try:
            yield
        finally:
            os.close(handle)
    elif trouble == "not a file":
        path.unlink(missing_ok=True)
        path.mkdir(parents=True)
        try:
            yield
        finally:
            path.rmdir()
    else:
        real, handles = os.open, set()

        def opened(name, *more, **others):
            if name == path and trouble == "refused":
                raise PermissionError(errno.EACCES, "no", str(name))
            handle = real(name, *more, **others)
            handles.add(handle) if name == path else handles.discard(handle)
            return handle

        module = __import__("msvcrt" if os.name == "nt" else "fcntl")
        name = "locking" if os.name == "nt" else "flock"
        lock = getattr(module, name)

        def locked(handle, *more):
            if handle in handles:
                raise OSError(errno.ENOLCK, "no locks", str(path))
            return lock(handle, *more)

        with monkeypatch.context() as change:
            change.setattr(os, "open", opened)
            change.setattr(module, name, locked)
            yield


def records(w):
    """All but the locks, which are empty, and which Windows lets nobody read while they are held."""
    files = {str(p.relative_to(w.buyer_home)): p.read_bytes() for p in w.buyer_home.rglob("*") if p.is_file() and not p.name.endswith(".lock")}
    return files, w.chain.w3.eth.get_transaction_count(w.buyer_address, "pending"), w.balances()


def all_free(home):
    """Each can be had by somebody else at once, also between threads of one program."""
    for name in LOCKS:
        os.close(local.hold_lock(home / name))


@pytest.mark.parametrize("trouble", TROUBLE)
@pytest.mark.parametrize("which", LOCKS)
def test_a_lock_cannot_be_had(world, said, one_missing, which, trouble, monkeypatch):
    w, (_, lost) = world, one_missing
    monkeypatch.setattr(w.chain.__class__, "_send", lambda *_, **__: pytest.fail("nothing may be sent"))
    before = records(w)
    with no_lock(monkeypatch, w.buyer_home / which, trouble):
        for _ in range(2):
            code, out, err = said("--accept")
            assert (code, out) == (1, "") and err.startswith(TROUBLE[trouble]) and err.count("\n") == 1, err
            assert "Nothing was accepted, signed or paid now, and no record was changed" in err and "run `buyer reconcile --accept` again" in err
            assert not any(part in err for part in (str(w.tmp), w.buyer_home.name + os.sep, "Errno", "no locks", "held by", "Traceback"))
            assert records(w) == before and not (w.buyer_home / recovery.ACCEPTED).exists()
        for name in LOCKS:  # those that were had are given back, and the one in trouble is as it was
            if name != which:
                os.close(local.hold_lock(w.buyer_home / name))
        assert json.loads(said("--all")[1])["holds_new_orders"], "looking needs no lock"
    all_free(w.buyer_home)
    code, out, err = said("--accept")
    assert (code, json.loads(out)["accepted"], err) == (0, [lost], "")
    assert json.loads((w.buyer_home / recovery.ACCEPTED).read_text()) == [lost]
    all_free(w.buyer_home)


@pytest.mark.parametrize("error", [local.LockedError("the wallet is busy"), PermissionError(errno.EACCES, "the disk"), ValueError("damaged")])
def test_trouble_under_the_locks_keeps_its_own_words(world, one_missing, error, monkeypatch):
    """Of the same kinds as those of a lock, but from the work itself. The locks are given back all the same. An OSError of the very last
    write is told in other words, see test_accept_again.py."""
    def fail(*_, **__):
        raise error

    with monkeypatch.context() as change:
        change.setattr(reconcile, "paid" if isinstance(error, OSError) else "write_private", fail)
        with pytest.raises(type(error)) as said:
            reconcile.accept_buyer(world.buyer_home, world.chain)
    assert said.value is error
    all_free(world.buyer_home)
    assert reconcile.accept_buyer(world.buyer_home, world.chain)["accepted"] == [one_missing[1]]
