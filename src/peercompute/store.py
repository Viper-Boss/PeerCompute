"""Provider order journal. Prompts are never stored; outputs are erased after a while."""

import os
import sqlite3
import threading
from pathlib import Path

# quoted -> running -> done -> closed
# quoted | running | done -> failed -> refunded
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY,
  offer TEXT NOT NULL,
  forget_after INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'quoted',
  request_digest TEXT,
  delivery TEXT,
  completed_at INTEGER
)
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # As a binary file: Windows cuts a last byte 0x1A off a text file that is opened for writing, and here that byte
        # belongs to an order.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600))
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA secure_delete=ON")
        self._db.execute(SCHEMA)
        self._lock = threading.Lock()
        # Work interrupted by a crash is never repeated; the sweeper refunds it.
        self._run("UPDATE orders SET state='failed' WHERE state='running'")

    def _run(self, sql: str, *args) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def _all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def add_quote(self, order_id: str, offer: str, forget_after: int) -> None:
        self._run("INSERT INTO orders (id, offer, forget_after) VALUES (?,?,?)", order_id, offer, forget_after)

    def get(self, order_id: str) -> sqlite3.Row | None:
        rows = self._all("SELECT * FROM orders WHERE id=?", order_id)
        return rows[0] if rows else None

    def start(self, order_id: str, request_digest: str) -> bool:
        """Atomically claim the only run this order will ever get."""
        return 1 == self._run(
            "UPDATE orders SET state='running', request_digest=? WHERE id=? AND state='quoted'",
            request_digest,
            order_id,
        )

    def finish(self, order_id: str, delivery: str, now: int) -> None:
        self._run("UPDATE orders SET state='done', delivery=?, completed_at=? WHERE id=?", delivery, now, order_id)

    def set_delivery(self, order_id: str, delivery: str) -> None:
        self._run("UPDATE orders SET delivery=? WHERE id=? AND delivery IS NOT NULL", delivery, order_id)

    def move(self, order_id: str, old: str, new: str) -> bool:
        return 1 == self._run("UPDATE orders SET state=? WHERE id=? AND state=?", new, order_id, old)

    def open_orders(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM orders WHERE state NOT IN ('closed', 'refunded')")

    def erase_outputs(self, completed_before: int) -> None:
        self._run("UPDATE orders SET delivery=NULL WHERE completed_at < ?", completed_before)

    def delete(self, order_id: str) -> None:
        self._run("DELETE FROM orders WHERE id=?", order_id)

    def counts(self) -> dict[str, int]:
        return {r["state"]: r["n"] for r in self._all("SELECT state, COUNT(*) n FROM orders GROUP BY state")}
