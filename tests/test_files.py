"""Who can open the private files, and locking between programs."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from peercompute import local
from peercompute.local import LockedError, file_lock, load_or_create_key, load_or_create_token, read_private, remove_private, write_private
from peercompute.store import Store

WINDOWS = os.name == "nt"


def private_files(home):
    load_or_create_key(home)
    load_or_create_token(home)
    Store(home / "orders.sqlite").close()
    write_private(home / "orders/0x1.json", "prompt")
    return [home, *sorted(p for p in home.rglob("*"))]


def allowed_on_windows(path) -> set[str]:
    """SIDs with any allow entry, as Windows itself reports them.

    Uses .NET directly: Get-Acl silently finds nothing when started below PowerShell 7, as in CI.
    """
    kind = "Directory" if path.is_dir() else "File"
    found = powershell(
        f"[System.IO.{kind}]::GetAccessControl($env:CHECK_PATH)"
        ".GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])"
        " | Where-Object { $_.AccessControlType -eq 'Allow' } | ForEach-Object { $_.IdentityReference.Value }",
        path,
    )
    assert found, f"no access entries could be read for {path}"
    return set(found)


def powershell(script: str, path="") -> list[str]:
    done = subprocess.run(["powershell", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; " + script],
                          capture_output=True, text=True, env={**os.environ, "CHECK_PATH": str(path)})
    assert done.returncode == 0 and not done.stderr, done.stderr
    return done.stdout.split()


def me() -> str:
    (sid,) = powershell("[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value")
    return sid


def check_private(path):
    if WINDOWS:
        # SYSTEM, Administrators and "owner rights" may appear; administrators can reach any file anyway.
        others = allowed_on_windows(path) - {me(), "S-1-5-18", "S-1-5-32-544", "S-1-3-4"}
        assert not others, f"{path} is open to {others}"
    else:
        assert path.stat().st_mode & 0o077 == 0, path


def open_to_everyone(path):
    if WINDOWS:
        subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:(OI)(CI)R"], check=True, capture_output=True)
        assert "S-1-1-0" in allowed_on_windows(path)
    else:
        path.chmod(0o755)


def test_private_files_are_private(tmp_path):
    open_to_everyone(tmp_path)  # so that inheriting from the parent would be noticed
    paths = private_files(tmp_path / "home")
    assert len(paths) == 7
    for path in paths:
        check_private(path)


def test_an_older_open_home_is_tightened(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "test-key").write_text("0x" + "11" * 32)
    open_to_everyone(home)
    load_or_create_key(home)
    check_private(home)
    if WINDOWS:  # elsewhere nobody can reach the file through a closed folder
        check_private(home / "test-key")


def test_unrelated_folder_is_left_alone(tmp_path):
    (tmp_path / "thesis.txt").write_text("x")
    before = tmp_path.stat().st_mode
    with pytest.raises(PermissionError, match="new or empty folder"):
        load_or_create_key(tmp_path)
    assert tmp_path.stat().st_mode == before and [p.name for p in tmp_path.iterdir()] == ["thesis.txt"]


def test_replacing_a_private_order_needs_no_extra_path_length(tmp_path, monkeypatch):
    order = tmp_path / "orders" / ("0x" + "a" * 64 + ".json")
    write_private(order, "old", exclusive=True)
    replace = os.replace

    def check(temporary, destination):
        assert destination == order and temporary.parent == order.parent
        assert len(temporary.name) <= len(order.name)  # Windows may have no room left for a suffix.
        assert list(order.parent.glob("*.json")) == [order]
        assert read_private(order) == "old" and read_private(temporary) == "new"
        replace(temporary, destination)

    monkeypatch.setattr(os, "replace", check)
    write_private(order, "new")
    assert read_private(order) == "new" and list(order.parent.iterdir()) == [order]


def test_lock_between_programs_ends_with_its_holder(tmp_path):
    path = tmp_path / "x/.lock"
    code = ("import sys, time, pathlib; from peercompute.local import file_lock\n"
            "with file_lock(pathlib.Path(sys.argv[1]), 5):\n print('held', flush=True); time.sleep(60)")
    holder = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(LockedError):
            with file_lock(path, 0.3):
                pass
    finally:
        holder.kill()
        holder.communicate()
    with file_lock(path, 5):
        pass


def test_a_record_is_removed_although_somebody_reads_it(tmp_path):
    """Windows refuses that for a moment. An order that was certainly not paid was then reported as an unreachable chain."""
    path, over, found = tmp_path / "0x1.json", threading.Event(), []

    def look():
        while not over.is_set():
            try:
                found.append(read_private(path))
            except FileNotFoundError:
                pass
            time.sleep(0.003)  # a page reads often, but three that never pause leave no moment at all in which it could be removed

    readers = [threading.Thread(target=look) for _ in range(3)]
    for reader in readers:
        reader.start()
    try:
        for _ in range(200):
            write_private(path, "a record")
            remove_private(path)
            assert not path.exists()
    finally:
        over.set()
        for reader in readers:
            reader.join(10)
    assert set(found) <= {"a record"}
    remove_private(path)  # nothing there is fine


@pytest.mark.parametrize("system", ["nt", "posix"])
def test_only_windows_is_asked_again(monkeypatch, system):
    asked = []

    def busy(missing_ok):
        asked.append(missing_ok)
        if len(asked) < 3:
            raise PermissionError("another program has it")

    monkeypatch.setattr(local, "os", SimpleNamespace(name=system))
    if system == "nt":
        remove_private(SimpleNamespace(unlink=busy))
        assert asked == [True] * 3
    else:
        with pytest.raises(PermissionError):
            remove_private(SimpleNamespace(unlink=busy))


@pytest.mark.parametrize("name", ["buyer", "metered", "losslimit"])
def test_no_private_record_is_removed_in_another_way(name):
    assert ".unlink(" not in (Path(local.__file__).parent / f"{name}.py").read_text(encoding="utf-8")
