"""Files that must stay private to the current user: test keys, admin tokens, order records."""

import csv
import errno
import functools
import os
import secrets
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from eth_account import Account


class LockedError(RuntimeError):
    pass


def private_home(path: Path) -> Path:
    """Create a folder only the current user can open, or tighten one that is already in use as such.

    Any other folder with content is refused: changing who may open it could lock out something unrelated.
    """
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    names = {entry.name for entry in path.iterdir()}
    if names and not names & {"test-key", "admin-token"}:
        raise PermissionError(f"{path} already holds other files; use a new or empty folder")
    if os.name == "nt":
        _restrict_windows_acl(str(path.resolve()))
    else:
        path.chmod(0o700)
    return path


def _make_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)


@functools.lru_cache
def _restrict_windows_acl(path: str) -> None:
    """POSIX modes mean little on Windows. Allow this user alone, and let everything inside inherit that."""
    system = os.path.join(os.environ["SystemRoot"], "System32")
    who = subprocess.run([f"{system}\\whoami.exe", "/user", "/fo", "csv", "/nh"], capture_output=True, check=True)
    sid = next(csv.reader([who.stdout.decode(errors="replace").strip()]))[-1]
    for change in (["/reset"], ["/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"]):
        if subprocess.run([f"{system}\\icacls.exe", path, *change], capture_output=True).returncode:
            raise PermissionError(f"cannot restrict access to {path}; use a folder on an NTFS drive")


def _patiently(action):
    """Windows refuses to open, replace or remove a file at the very moment another program uses it; then try again."""
    stop = time.monotonic() + 5
    while True:
        try:
            return action()
        except PermissionError:
            if os.name != "nt" or time.monotonic() > stop:
                raise
            time.sleep(0.01)


def read_private(path: Path) -> str:
    """Complete even while `write_private` replaces the file, without a lock: reading must not create one.

    A FileNotFoundError means that there is no such file. Windows also says that if something else stands in the place of the folder;
    other systems call that a NotADirectoryError, and so does this, because nobody can say then what the folder holds."""
    try:
        return _patiently(lambda: path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        above = next((folder for folder in path.parents if folder.exists()), None)
        if above and not above.is_dir():
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(path)) from None
        raise


def write_private(path: Path, text: str, exclusive: bool = False) -> None:
    _make_parent(path)
    if exclusive:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        return
    # A full order ID can fit on Windows while a second copy with a suffix cannot.
    temporary = path.with_name(f".{secrets.token_urlsafe(12)}")
    write_private(temporary, text, exclusive=True)
    _patiently(lambda: os.replace(temporary, path))


def remove_private(path: Path) -> None:
    """Also while somebody reads it, as a page does all the time. Nothing to remove is fine, too."""
    _patiently(lambda: path.unlink(missing_ok=True))


def hold_lock(path: Path, wait: float = 0, *, strict: bool = False, pause: float = 0.05) -> int:
    """Exclusive between threads and processes until the returned handle is closed, or its process ends.

    strict: a folder that has no locks is an OSError, and not as if somebody held this one."""
    _make_parent(path)
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        stop = time.monotonic() + wait
        while not _try_lock(handle, strict):
            if time.monotonic() >= stop:
                raise LockedError(f"{path} is held by another process")
            time.sleep(pause)
    except BaseException:
        os.close(handle)
        raise
    return handle


@contextmanager
def file_lock(path: Path, wait: float):
    handle = hold_lock(path, wait)
    try:
        yield
    finally:
        os.close(handle)


def _try_lock(handle: int, strict: bool = False) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if strict and error.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK):
            raise
        return False
    return True


def load_or_create_key(home: Path):
    """There is deliberately no way to import a key: only throwaway test keys are generated here."""
    path = private_home(home) / "test-key"
    if not path.exists():
        write_private(path, "0x" + secrets.token_bytes(32).hex(), exclusive=True)
    return Account.from_key(path.read_text(encoding="utf-8").strip())


def existing_address(home: Path) -> str | None:
    """Address of the key in this folder, if there is one. Unlike `load_or_create_key` it changes nothing."""
    try:
        return Account.from_key((home / "test-key").read_text(encoding="utf-8").strip()).address
    except FileNotFoundError:
        return None
    except ValueError:
        raise ValueError(f"the test key in {home} is damaged") from None


def load_or_create_token(home: Path) -> str:
    path = private_home(home) / "admin-token"
    if not path.exists():
        write_private(path, secrets.token_urlsafe(32), exclusive=True)
    return path.read_text(encoding="utf-8").strip()
