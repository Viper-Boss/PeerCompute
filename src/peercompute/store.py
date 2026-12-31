"""Provider order journal. Prompts are never stored; outputs are erased after a while."""

import json
import os
import sqlite3
import threading
from contextlib import suppress
from pathlib import Path

from .local import LockedError, hold_lock, read_private, write_private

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
  completed_at INTEGER,
  result_ttl INTEGER,
  erase_after INTEGER,
  pay_by INTEGER,
  deliver_by INTEGER
)
"""
# pay_by: the last second in which the quote can be paid. deliver_by: known once a payment has been seen; it is
# the deadline on chain. forget_after, the latest delivery deadline a quote could lead to, is no longer used, but
# still written: earlier versions need it.
ADDED_LATER = ("result_ttl", "erase_after", "pay_by", "deliver_by")

# Part of the statements that quote and start, so that the database itself orders them against a pause: once
# the pause is stored, neither can happen until `end_pause` has decided which orders are refunded.
NOT_PAUSED = "NOT EXISTS (SELECT 1 FROM settings WHERE name='paused' AND value<>0)"

# One for each order, ever. Whether it was used is told by the state of the order. `until` is by the clock of
# this computer, not by the chain. Removed after a day.
RESERVATIONS = """
CREATE TABLE IF NOT EXISTS reservations (
  order_id TEXT PRIMARY KEY,
  buyer TEXT NOT NULL,
  made_at INTEGER NOT NULL,
  until INTEGER NOT NULL,
  signed TEXT
)
"""

# Written as `user_version`. 0 is every version before this number existed; they ignore it, and what was added since.
FORMAT = 2


class NewerFormat(RuntimeError):
    pass


def format_of(db: sqlite3.Connection) -> int:
    found = db.execute("PRAGMA user_version").fetchone()[0]
    if found > FORMAT:
        raise NewerFormat("these order records are of a newer version of this program; nothing was changed")
    return found


def migrate(db: sqlite3.Connection) -> None:
    """All or nothing, and as often as you like. No order is changed; interrupted work is dealt with elsewhere."""
    db.execute("BEGIN IMMEDIATE")
    try:
        format_of(db)
        db.execute(SCHEMA)
        db.execute(RESERVATIONS)
        db.execute("CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flags'").fetchone():
            # A development version (10fac0f) kept its pause here. Taken over once: afterwards a setting exists.
            db.execute("INSERT OR IGNORE INTO settings SELECT 'paused', EXISTS (SELECT 1 FROM flags WHERE name='paused')")
        # Holds open orders only, so counting them reads neither their contents nor finished orders.
        db.execute(f"CREATE INDEX IF NOT EXISTS open_orders ON orders (state) WHERE {OPEN}")
        columns = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
        for name in ADDED_LATER:
            if name not in columns:
                db.execute(f"ALTER TABLE orders ADD COLUMN {name} INTEGER")
        # Quotes stored by earlier versions: read each deadline from the signed quote, once.
        for order_id, offer, forget_after in db.execute(
                "SELECT id, offer, forget_after FROM orders WHERE state='quoted' AND pay_by IS NULL").fetchall():
            try:
                pay_by = int(json.loads(offer)["quote"]["expiresAt"])
            except (ValueError, KeyError, TypeError):
                pay_by = forget_after  # later than necessary, never too early
            db.execute("UPDATE orders SET pay_by=? WHERE id=?", (pay_by, order_id))
        db.execute(f"PRAGMA user_version={FORMAT}")
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


FINISHED = ("closed", "refunded")
OPEN = "state NOT IN ('closed', 'refunded')"


# What a table calls the answer it keeps, and what shows that an order in it was paid.
ANSWERS = {"orders": "delivery", "streams": "ended", "staged": "ended"}


class Store:
    """Belongs to one running provider at a time. Opening it recovers from a crash, which means giving up on
    running orders; doing that while another instance is alive would refund the work it is busy with."""

    def __init__(self, path: Path):
        try:
            self._owner = hold_lock(path.with_name(path.name + ".lock"))
        except LockedError:
            raise LockedError(f"another provider is running with {path.parent}; nothing was changed") from None
        try:
            self._open(path)
        except BaseException:
            os.close(self._owner)
            raise

    FINISHED = FINISHED

    def _open(self, path: Path) -> None:
        self.home, self._runs = path.parent, path.with_name("orders.runs")
        # As a binary file: Windows cuts a last byte 0x1A off a text file that is opened for writing, and here that byte
        # belongs to an order.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600))
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA secure_delete=ON")
        try:
            migrate(self._db)
        except BaseException:
            self._db.close()
            raise
        self._lock = threading.Lock()
        # Work interrupted by a crash is never repeated; the sweeper refunds it.
        self._run("UPDATE orders SET state='failed' WHERE state='running'")

    def close(self) -> None:
        with self._lock:
            self._db.close()
            if self._owner is not None:
                os.close(self._owner)
                self._owner = None

    def _run(self, sql: str, *args) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def _all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def setting(self, name: str) -> int | None:
        rows = self._all("SELECT value FROM settings WHERE name=?", name)
        return rows[0]["value"] if rows else None

    def put(self, name: str, value: int) -> None:
        self._run("INSERT OR REPLACE INTO settings VALUES (?,?)", name, value)

    def end_pause(self, block: int, paid: set[str]) -> list[str]:
        """All or nothing: orders in `paid` that have not started will be refunded, and the pause is over."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                quoted = [r["id"] for r in self._db.execute("SELECT id FROM orders WHERE state='quoted'")]
                failed = [order_id for order_id in quoted if order_id in paid]
                self._db.executemany("UPDATE orders SET state='failed' WHERE id=?", [(i,) for i in failed])
                self._db.executemany(
                    "INSERT OR REPLACE INTO settings VALUES (?,?)", [("resumed_after_block", block), ("paused", 0)]
                )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return failed

    def add_quote(
        self, order_id: str, offer: str, pay_by: int, forget_after: int, result_ttl: int, limit: int
    ) -> str | None:
        """None if stored. Otherwise "paused" or "full", and the quote must not be handed out.

        One statement decides, so neither a pause nor another quote can come between the check and the write.
        """
        with self._lock:
            stored = self._db.execute(
                "INSERT INTO orders (id, offer, pay_by, forget_after, result_ttl) SELECT ?,?,?,?,?"
                f" WHERE {NOT_PAUSED} AND (SELECT COUNT(*) FROM orders WHERE {OPEN}) < ?",
                (order_id, offer, pay_by, forget_after, result_ttl, limit),
            ).rowcount
            if stored:
                return None
            return "full" if self._db.execute(f"SELECT {NOT_PAUSED}").fetchone()[0] else "paused"

    # -- slots kept for orders that are not paid yet ------------------------------------------------
    def reservation(self, order_id: str) -> sqlite3.Row | None:
        rows = self._all("SELECT * FROM reservations WHERE order_id=?", order_id)
        return rows[0] if rows else None

    def add_reservation(self, order_id: str, buyer: str, now: int, until: int, signed: str | None) -> None:
        self._run("INSERT INTO reservations VALUES (?,?,?,?,?)", order_id, buyer, now, until, signed)

    def end_reservation(self, order_id: str, now: int) -> None:
        self._run("UPDATE reservations SET until=MIN(until, ?) WHERE order_id=?", now, order_id)

    def held(self, now: int) -> list[sqlite3.Row]:
        """Reservations that still keep a slot."""
        return self._all(
            "SELECT r.* FROM reservations r JOIN orders o ON o.id=r.order_id WHERE o.state='quoted' AND r.until > ?", now)

    def ended_unpaid_reservations_for(self, order_ids: list[str], now: int) -> list[sqlite3.Row]:
        """Ended reservations of unpaid quotes for a bounded set of exact order ids."""
        if not order_ids:
            return []
        marks = ",".join("?" for _ in order_ids)
        return self._all(
            "SELECT r.order_id, r.until, r.signed FROM reservations r JOIN orders o ON o.id=r.order_id"
            f" WHERE r.order_id IN ({marks}) AND o.state='quoted' AND o.deliver_by IS NULL"
            " AND r.signed IS NOT NULL AND r.until <= ?",
            *order_ids, now,
        )

    def ended_unpaid_reservations(self, now: int, since: int, limit: int = 64) -> tuple[list[sqlite3.Row], bool]:
        """Recently ended reservations of unpaid quotes, bounded by creation time, for unreadable-pool recovery."""
        rows = self._all(
            "SELECT r.order_id, r.made_at, r.until, r.signed FROM reservations r JOIN orders o ON o.id=r.order_id"
            " WHERE o.state='quoted' AND o.deliver_by IS NULL AND r.signed IS NOT NULL"
            " AND r.until <= ? AND r.made_at >= ? ORDER BY r.made_at DESC, r.order_id DESC LIMIT ?",
            now, since, limit + 1,
        )
        return rows[:limit], len(rows) > limit

    def unpaid_reservations(self, buyer: str, since: int) -> list[sqlite3.Row]:
        """Those of one buyer without a known payment, oldest first. Where nothing was kept, nothing was signed."""
        return self._all(
            "SELECT r.* FROM reservations r LEFT JOIN orders o ON o.id=r.order_id WHERE r.buyer=? AND r.made_at > ?"
            " AND r.signed IS NOT NULL"
            " AND (o.id IS NULL OR (o.state='quoted' AND o.deliver_by IS NULL)) ORDER BY r.made_at",
            buyer, since)

    def forget_reservations(self, before: int) -> None:
        self._run("DELETE FROM reservations WHERE made_at < ?", before)

    def open_count(self) -> int:
        return self._all(f"SELECT COUNT(*) n FROM orders WHERE {OPEN}")[0]["n"]

    def get(self, order_id: str) -> sqlite3.Row | None:
        rows = self._all("SELECT * FROM orders WHERE id=?", order_id)
        return rows[0] if rows else None

    def start(self, order_id: str, request_digest: str) -> bool:
        """Atomically claim the only run this order will ever get. False if taken, closed or paused."""
        began = 1 == self._run(
            f"UPDATE orders SET state='running', request_digest=? WHERE id=? AND state='quoted' AND {NOT_PAUSED}",
            request_digest,
            order_id,
        )
        if began:
            self.count_run()
        return began

    # -- is this the database that was used last? ----------------------------------------------------
    # The runs are counted twice, in the database and next to it. An older copy of the database has the lower number.
    def count_run(self) -> None:
        """After the start is stored and before anything is run."""
        with self._lock:
            self._db.execute("INSERT INTO settings VALUES ('runs', 1) ON CONFLICT (name) DO UPDATE SET value=value+1")
            [number] = self._db.execute("SELECT value FROM settings WHERE name='runs'").fetchone()
            with suppress(OSError):  # the order goes on all the same: this number only helps to notice an old copy
                write_private(self._runs, str(number))

    def _runs_outside(self) -> int:
        try:
            return int(read_private(self._runs))
        except (FileNotFoundError, ValueError):
            return 0

    def runs_forgotten(self) -> bool:
        return self._runs_outside() > (self.setting("runs") or 0)

    def catch_up_runs(self) -> None:
        if self.runs_forgotten():
            self.put("runs", self._runs_outside())

    def states(self, table: str) -> list[sqlite3.Row]:
        """All orders of a table without their contents. was_paid: as far as was noted here."""
        paid = "deliver_by IS NOT NULL OR state NOT IN ('quoted', 'cancelled', 'expired')"
        return self._all(f"SELECT id, state, pay_by, {ANSWERS[table]} IS NOT NULL answered, {paid} was_paid FROM {table}")

    def pay_by(self, order_id: str) -> int | None:
        tables = {r["name"] for r in self._all("SELECT name FROM sqlite_master WHERE type='table'")} & set(ANSWERS)
        return next((r["pay_by"] for t in tables for r in self._all(f"SELECT pay_by FROM {t} WHERE id=?", order_id)), None)

    def reopen(self, table: str, order_id: str, old: str, new: str) -> None:
        """Only if the chain has gone back. What was sent there before has to be sent again."""
        column = ANSWERS[table]
        with self._lock:
            row = self._db.execute(f"SELECT {column} FROM {table} WHERE id=? AND state=?", (order_id, old)).fetchone()
            if row:
                kept = row[0] and json.dumps(json.loads(row[0]) | {"deliver_tx": None})
                self._db.execute(f"UPDATE {table} SET state=?, {column}=? WHERE id=? AND state=?", (new, kept, order_id, old))

    def finish(self, order_id: str, delivery: str, now: int) -> bool:
        """False if the order is no longer running; then the result came too late and is not stored."""
        return 1 == self._run(
            "UPDATE orders SET state='done', delivery=?, completed_at=? WHERE id=? AND state='running'",
            delivery, now, order_id,
        )

    def set_delivery(self, order_id: str, delivery: str) -> None:
        self._run(
            "UPDATE orders SET delivery=? WHERE id=? AND delivery IS NOT NULL AND state IN ('done', 'closed')",
            delivery, order_id,
        )

    def move(self, order_id: str, old: str, new: str) -> bool:
        return 1 == self._run("UPDATE orders SET state=? WHERE id=? AND state=?", new, order_id, old)

    def close_order(self, order_id: str, erase_after: int) -> None:
        self._run("UPDATE orders SET state='closed', erase_after=? WHERE id=? AND state='done'", erase_after, order_id)

    def note_payments(self, deadlines: dict[str, int]) -> None:
        with self._lock:
            self._db.executemany(
                "UPDATE orders SET deliver_by=? WHERE id=? AND state='quoted'",
                [(deliver_by, order_id) for order_id, deliver_by in deadlines.items()],
            )

    def due(self, now: int, paused: bool) -> list[sqlite3.Row]:
        """Orders the sweeper has to look at on the chain, without their contents.

        A quote only once it cannot be paid any more, or, if a payment is known, once it cannot be delivered
        any more or the provider is paused.
        """
        return self._all(
            "SELECT id, state, pay_by, deliver_by, completed_at, result_ttl FROM orders"
            f" WHERE {OPEN} AND (state<>'quoted' OR (deliver_by IS NULL AND pay_by < ?)"
            " OR (deliver_by IS NOT NULL AND (? OR deliver_by < ?)))",
            now, paused, now,
        )

    def end_all_reservations(self, now: int) -> list[str]:
        """Those that keep a slot right now. Nobody is waiting for it any more."""
        kept = [row["order_id"] for row in self.held(now)]
        for order_id in kept:
            self.end_reservation(order_id, now)
        return kept

    def quoted_ids(self) -> list[str]:
        return [row["id"] for row in self._all("SELECT id FROM orders WHERE state='quoted'")]

    def erase_outputs(self, now: int, default_ttl: int) -> None:
        """Only finished orders lose their output. One that is still open may yet need it.

        Orders closed by V0.1 have no `erase_after`; they keep the rule they were closed under.
        """
        self._run(
            "UPDATE orders SET delivery=NULL WHERE delivery IS NOT NULL"
            " AND (state='refunded' OR (state='closed' AND COALESCE(erase_after, completed_at + ?) < ?))",
            default_ttl,
            now,
        )

    def forget_quote(self, order_id: str) -> bool:
        """Only if no payment is known by now; another sweep may have noted one since the caller looked."""
        return 1 == self._run("DELETE FROM orders WHERE id=? AND state='quoted' AND deliver_by IS NULL", order_id)

    def open_rows(self) -> list[sqlite3.Row]:
        """For the owner: unfinished orders without their results, those with a payment first."""
        return self._all(f"SELECT id, state, offer, pay_by, deliver_by FROM orders WHERE {OPEN}"
                         " ORDER BY state='quoted' AND deliver_by IS NULL, COALESCE(deliver_by, pay_by) LIMIT 500")

    def needing_seats(self, now: int) -> set[str]:
        """Orders that may still need a seat: running, paid, or with a reservation that is not over."""
        return {row["id"] for row in self._all(
            "SELECT o.id FROM orders o LEFT JOIN reservations r ON r.order_id=o.id WHERE o.state='running'"
            " OR (o.state='quoted' AND (o.deliver_by IS NOT NULL OR r.until > ?))", now)}

    def open_offers(self) -> list[str]:
        return [row["offer"] for row in self._all(f"SELECT offer FROM orders WHERE {OPEN}")]

    def counts(self) -> dict[str, int]:
        return {r["state"]: r["n"] for r in self._all("SELECT state, COUNT(*) n FROM orders GROUP BY state")}
