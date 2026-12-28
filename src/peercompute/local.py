"""Files that must stay private to the current user: test keys, admin tokens, order records."""

import os
import secrets
from pathlib import Path

from eth_account import Account


def write_private(path: Path, text: str, exclusive: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if exclusive:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(text)
        return
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    write_private(temporary, text, exclusive=True)
    os.replace(temporary, path)


def load_or_create_key(home: Path):
    """There is deliberately no way to import a key: only throwaway test keys are generated here."""
    path = home / "test-key"
    if not path.exists():
        write_private(path, "0x" + secrets.token_bytes(32).hex(), exclusive=True)
    return Account.from_key(path.read_text().strip())


def load_or_create_token(home: Path) -> str:
    path = home / "admin-token"
    if not path.exists():
        write_private(path, secrets.token_urlsafe(32), exclusive=True)
    return path.read_text().strip()
