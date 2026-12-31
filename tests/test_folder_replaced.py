"""Something else stands in the place of a folder with records, and the system says it in the way of Windows: "not found", as if there had
never been such a record. An order of which nobody knows whether it was paid must not turn into one that was not paid by that.

Windows says it by itself. For every other system it is made up here, so that the same is checked everywhere."""

import errno
import io
import os

import pytest
import test_unread_blocks_new as blocks
from test_unread_blocks_new import by_use, new, places, purse, signed, silent  # noqa: F401

from peercompute.local import read_private

GONE = blocks.FAULTS[2]


@pytest.fixture
def as_windows(monkeypatch):
    """ERROR_PATH_NOT_FOUND for a name below a file. To list that file as a folder is a NotADirectoryError there, too."""
    def told(real):
        def call(*args, **more):
            try:
                return real(*args, **more)
            except NotADirectoryError:
                raise FileNotFoundError(errno.ENOENT, "The system cannot find the path specified", str(args[0])) from None
        return call

    monkeypatch.setattr(io, "open", told(io.open))
    for name in ("stat", "lstat", "open"):
        monkeypatch.setattr(os, name, told(getattr(os, name)))


@pytest.mark.parametrize("system", ["this one", "windows"])
def test_not_there_and_not_to_be_read(tmp_path, system, request):
    if system == "windows":
        request.getfixturevalue("as_windows")
    (tmp_path / "file").write_text("x")
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "kept.json").write_text("it is read", encoding="utf-8")
    assert read_private(tmp_path / "folder" / "kept.json") == "it is read"
    for path in ("folder/a.json", "none/a.json", "none/orders/a.json"):  # an order that was never made, and a first use
        with pytest.raises(FileNotFoundError):
            read_private(tmp_path / path)
    for path in ("file/a.json", "file/orders/a.json"):
        with pytest.raises(NotADirectoryError):
            read_private(tmp_path / path)
    if system == "windows":  # it was really said that way
        with pytest.raises(FileNotFoundError):
            (tmp_path / "file" / "a.json").read_text()


@pytest.mark.parametrize("again", [False, True], ids=["same program", "started anew"])
@blocks.each
def test_an_unknown_payment(new, kind, again, signed, silent, monkeypatch, as_windows):  # noqa: F811
    blocks.test_an_unknown_payment_that_cannot_be_seen(new, kind, GONE, again, signed, silent, monkeypatch)


@pytest.mark.parametrize("by_use", ["staged", "metered"], indirect=True)
def test_the_key_of_a_payment_that_was_sent(new, signed, silent, monkeypatch, as_windows):  # noqa: F811
    blocks.test_the_key_of_a_payment_that_was_sent(new, signed, silent, monkeypatch)


def test_what_is_said_of_an_order_with_a_fixed_price(purse, silent, monkeypatch, as_windows):  # noqa: F811
    blocks.test_what_is_said_of_an_order_with_a_fixed_price(purse, silent, monkeypatch)
