"""The file of the order journal stays as it is when a program opens it. No chain, no network, made-up orders only.

Windows opens a file as text unless it is told otherwise. If such a file is opened for reading and writing, a last byte
0x1A (Ctrl+Z) is cut off. In this database that byte belongs to an order. On Windows these tests use the real `os.open`,
elsewhere an imitation of it; the name of each test says which.
"""

import hashlib
import json
import os
import sqlite3

import pytest

from peercompute.store import Store

HOW = "real Windows" if os.name == "nt" else "imitated Windows"
BINARY = getattr(os, "O_BINARY", 1 << 30)
COLUMNS = ("id", "offer", "forget_after", "state", "request_digest", "delivery", "completed_at")


@pytest.fixture(params=[HOW])
def windows(request, monkeypatch):
    """Files are opened as Windows does it."""
    if os.name == "nt":
        return
    real = os.open

    def opened(path, flags, *more, **named):
        handle = real(path, flags & ~BINARY, *more, **named)
        size = os.fstat(handle).st_size
        if flags & os.O_RDWR and not flags & BINARY and size:
            os.lseek(handle, size - 1, os.SEEK_SET)
            if os.read(handle, 1) == b"\x1a":
                os.ftruncate(handle, size - 1)
            os.lseek(handle, 0, os.SEEK_SET)
        return handle

    monkeypatch.setattr(os, "O_BINARY", BINARY, raising=False)
    monkeypatch.setattr(os, "open", opened)


def journal(path, last):
    """Finished orders, until the last byte of the file is `last`: the lowest one of `completed_at` of some order."""
    store = Store(path)
    for number in range(400):
        order, now = f"0x{hashlib.sha256(b'%d' % number).hexdigest()}", (1_767_225_600 + 1000 * number) // 256 * 256 + last
        store.add_quote(order, json.dumps({"made up": "offer " * 60, "number": number}), now + 60)
        store.start(order, "0x" + "ab" * 32)
        store.finish(order, json.dumps({"made up": "answer " * 40, "completedAt": now}), now)
        if number >= 20 and path.read_bytes()[-1] == last:
            break
    store._db.close()
    assert path.read_bytes()[-1] == last, "no order came to the very end of the file"
    return path


def look(path):
    """Size and digest of the file, whether SQLite finds it sound, and every order."""
    content = path.read_bytes()
    db = sqlite3.connect(path)
    try:
        sound = db.execute("PRAGMA integrity_check").fetchall()
        rows = {row[0]: dict(zip(COLUMNS, row)) for row in db.execute(f"SELECT {', '.join(COLUMNS)} FROM orders")}
    finally:
        db.close()
    return len(content), hashlib.sha256(content).hexdigest(), sound, rows


def open_again(path, times=3):
    for _ in range(times):
        Store(path)._db.close()


@pytest.mark.parametrize("last", [0x1A, 0x42], ids=["last byte 0x1A", "last byte 0x42, the control"])
def test_opening_changes_nothing(tmp_path, windows, last):
    path = journal(tmp_path / "orders.sqlite", last)
    size, digest, sound, rows = look(path)
    assert sound == [("ok",)] and len(rows) > 20
    open_again(path)
    size_now, digest_now, sound_now, rows_now = look(path)
    changed = {(order, name): (rows[order][name], rows_now[order][name])
               for order in rows for name in COLUMNS if rows[order][name] != rows_now[order][name]}
    assert not changed, "the last byte of the file belongs to `completed_at`, the last column of an order"
    assert (size_now, digest_now, sound_now) == (size, digest, sound)
    oldest = min(rows_now.values(), key=lambda row: row["completed_at"])
    promised = json.loads(oldest["delivery"])["completedAt"]
    assert (oldest["completed_at"], oldest["forget_after"]) == (promised, promised + 60), "content and deadlines of the oldest order"


def test_what_the_earlier_way_of_opening_does(tmp_path, windows, monkeypatch):
    """The cause, shown: without O_BINARY one byte is gone, one order has another time, and SQLite notices nothing."""
    path = journal(tmp_path / "orders.sqlite", 0x1A)
    size, _, _, rows = look(path)
    monkeypatch.setattr(os, "O_BINARY", 0)  # so that the flag says nothing, as before
    open_again(path)
    size_now, _, sound_now, rows_now = look(path)
    changed = [(name, rows[order][name] - rows_now[order][name]) for order in rows for name in COLUMNS
               if rows[order][name] != rows_now[order][name]]
    assert (size - size_now, changed, sound_now) == (1, [("completed_at", 0x1A)], [("ok",)])
