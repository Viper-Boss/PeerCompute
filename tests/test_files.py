"""Who can open the private files, and locking between programs."""

import os
import subprocess
import sys

import pytest

from peercompute.local import LockedError, file_lock, load_or_create_key, load_or_create_token, write_private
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
    assert len(paths) == 6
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
