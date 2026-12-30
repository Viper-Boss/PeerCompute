"""Move the folder of one seller or buyer to this version, and back, without losing or repeating an order.

Nothing here pays, answers or refunds. An upgrade is a backup, a rehearsal on a copy of that backup, one transaction in
the database, and a comparison. Every step is written down before the next one, so `run` goes on after an interruption.

Going back never brings back old records: the database keeps every order that was made since. It is refused while an
order is open that the earlier version could not finish. `restore` is only for a database that is damaged.
"""

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from . import store
from .buyer import recorded_orders, stored_purchase
from .chain import FORMATS, Chain, ChainError, Deployment
from .local import file_lock, hold_lock, read_private, write_private
from .metered import StagedStream, Stream
from .recovery import RESTORED, say_restored

JOURNAL, BACKUPS, DATABASE = "upgrade.json", "backups", "orders.sqlite"
# Never copied: keys and tokens, which do not change and should exist once only; and the memory of the machines of a
# fleet, because an old copy of it could promise a seat a second time. The count of runs is what an old copy is known by.
LEFT_OUT = {"test-key", "admin-token", "api-key", "fleet", "orders.runs", RESTORED, BACKUPS, JOURNAL}
DIFFERENT = "the orders are not the same as before; `upgrade restore` brings back the backup"
FINAL = ("Settled", "Rejected", "Refunded")
BY_USE = {"streams": Stream, "staged": StagedStream}  # a table of the seller, a folder of the buyer


class UpgradeError(RuntimeError):
    pass


# -- what is there -------------------------------------------------------------------------------------
def is_seller(home: Path) -> bool:
    if (home / DATABASE).exists():
        return True
    if any((home / name).is_dir() for name in ("orders", *BY_USE)):
        return False
    raise UpgradeError(f"{home} holds no orders of a seller or a buyer")


@contextlib.contextmanager
def alone(home: Path):
    """No program of either version may use the folder meanwhile. They all hold these locks while they work."""
    if is_seller(home):
        handle = hold_lock(home / f"{DATABASE}.lock")
        try:
            yield
        finally:
            os.close(handle)
    else:
        with file_lock(home / "requests.lock", 0), file_lock(home / "orders" / ".lock", 0), file_lock(home / "streams" / ".lock", 0), \
                file_lock(home / "staged" / ".lock", 0):
            yield


@contextlib.contextmanager
def _reading(path: Path):
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        yield db
    finally:
        db.close()


def _tables(db) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _rows(path: Path) -> list[tuple]:
    """Every order, with what an upgrade must not change: columns it adds or fills in are left out."""
    with _reading(path) as db:
        found = [("fixed", r["id"], r["offer"], r["state"], r["request_digest"], r["delivery"])
                 for r in db.execute("SELECT * FROM orders ORDER BY id")] if "orders" in _tables(db) else []
        for table in BY_USE:
            if table in _tables(db):
                found += [("by use", *tuple(r)) for r in db.execute(f"SELECT * FROM {table} ORDER BY id")]
    return found


def content(home: Path) -> str:
    """A digest of all orders. Equal before and after an upgrade."""
    digest = hashlib.sha256()
    if is_seller(home):
        digest.update(json.dumps(_rows(home / DATABASE)).encode())
    else:
        for path in _files(home):
            digest.update(json.dumps([path.relative_to(home).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()]).encode())
    return digest.hexdigest()


def _orders(home: Path) -> list[tuple[str, str, str, str, int]]:
    """(order, kind, contract, state in the records here, last second in which it can be paid)"""
    if is_seller(home):
        with _reading(home / DATABASE) as db:
            kinds = [("fixed", "orders"), *(("by use", table) for table in BY_USE)]
            rows = [(kind, r, json.loads(r["offer"])) for kind, table in kinds if table in _tables(db)
                    for r in db.execute(f"SELECT id, offer, state FROM {table} ORDER BY id")]
            return [(r["id"], kind, offer["escrow"], r["state"], offer["quote"]["expiresAt"]) for kind, r, offer in rows]
    found = []
    for order_id in (recorded_orders(home) or ([], 0))[0]:
        purchase = stored_purchase(home, order_id)
        found.append((order_id, "fixed", purchase.offer.escrow, "answered" if purchase.delivery else "waiting",
                      purchase.offer.quote.expiresAt))
    for folder, kind in BY_USE.items():
        for path in sorted((home / folder).glob("0x*.json")):
            stream = kind.from_json(read_private(path))
            found.append((stream.order_id, "by use", stream.offer.escrow, "answered" if stream.end else "waiting",
                          stream.offer.quote.expiresAt))
    return found


def account(home: Path, chain: Chain) -> dict:
    """Every order with its money, as the contracts tell it, and the sums: what is locked, was paid, and came back."""
    now = chain.block_time()  # before the orders are read: what cannot be paid any more by now, and is not, never will be
    orders, sums = {}, {"locked": 0, "to_seller": 0, "to_buyer": 0, "maintenance_fee": 0}
    for order_id, kind, escrow, here, pay_by in _orders(home):
        contract = chain.metered_by(escrow) if kind == "by use" else chain.settling(escrow)
        if contract is None:
            orders[order_id] = {"kind": kind, "here": here, "state": "other market", "open": True}
            continue
        order = contract.order(order_id)
        entry = {"kind": kind, "here": here, "state": order.state, "locked": 0, "to_seller": 0, "to_buyer": 0, "maintenance_fee": 0}
        if order.state in ("Funded", "Delivered"):
            entry["locked"] = order.amount
        elif order.state in FINAL:
            [closed] = contract.escrow.events.Closed.get_logs(argument_filters={"orderId": order_id}, from_block=0)
            entry |= {"to_seller": closed["args"]["toSeller"], "to_buyer": closed["args"]["toBuyer"]}
            entry["maintenance_fee"] = order.amount - entry["to_seller"] - entry["to_buyer"]
        if order.state != "None" and order.amount != sum(entry[k] for k in sums):
            raise UpgradeError(f"the money of order {order_id} does not add up")
        for name in sums:
            sums[name] += entry[name]
        entry["open"] = now <= pay_by if order.state == "None" else order.state not in FINAL
        orders[order_id] = entry
    return {"block": chain.height(), "orders": orders, "sums": sums}


def unfinished(home: Path, chain: Chain) -> dict:
    return {k: v for k, v in account(home, chain)["orders"].items() if v["open"]}


# -- backup ------------------------------------------------------------------------------------------
def _files(home: Path) -> list[Path]:
    found = []
    for path in sorted(home.rglob("*")):
        parts = path.relative_to(home).parts
        if path.is_file() and parts[0] not in LEFT_OUT and not parts[-1].startswith(".") and not parts[-1].endswith(
                (".lock", "-journal", "-wal", "-shm")):
            found.append(path)
    return found


def _copy(home: Path, to: Path) -> dict[str, str]:
    """Returns the digest of every copy."""
    made = {}
    for path in _files(home):
        name = path.relative_to(home)
        target = to / name
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.suffix == ".sqlite":
            source, copy = sqlite3.connect(path), sqlite3.connect(target)
            try:
                source.backup(copy)
                if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise UpgradeError(f"{path.name} is damaged; nothing was changed")
            finally:
                source.close()
                copy.close()
        else:
            shutil.copyfile(path, target)
        if os.name != "nt":
            target.chmod(0o600)
        made[name.as_posix()] = hashlib.sha256(target.read_bytes()).hexdigest()
    return made


def backup(home: Path, chain: Chain, deployment: Path) -> Path:
    """In the private folder itself, complete or not there at all. The answers of finished orders are not in it."""
    root = home / BACKUPS
    root.mkdir(exist_ok=True, mode=0o700)
    for old in root.glob("*.partial"):  # of an interrupted run of this very function
        shutil.rmtree(old)
    name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    while (root / name).exists():
        name += "x"
    partial = root / f"{name}.partial"
    (partial / "home").mkdir(parents=True, mode=0o700)
    _copy(home, partial / "home")
    money = account(home, chain)
    if is_seller(home):
        finished = [(order_id,) for order_id, entry in money["orders"].items() if entry["state"] in FINAL]
        db = sqlite3.connect(partial / "home" / DATABASE)
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.executemany("UPDATE orders SET delivery=NULL WHERE id=?", finished)
            for table in _tables(db) & set(BY_USE):
                db.executemany(f"UPDATE {table} SET output=NULL WHERE id=?", finished)
            db.commit()
        finally:
            db.close()
    shutil.copyfile(deployment, partial / "deployment.json")
    files = {p.relative_to(partial).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(partial.rglob("*")) if p.is_file()}
    write_private(partial / "manifest.json", json.dumps({
        "made_at": int(time.time()), "address": chain.account.address, "content": content(home), "files": files,
        "account": money}, indent=2))
    partial.rename(root / name)
    return root / name


def check_backup(made: Path) -> dict:
    said = json.loads(read_private(made / "manifest.json"))
    for name, digest in said["files"].items():
        if not (made / name).is_file() or hashlib.sha256((made / name).read_bytes()).hexdigest() != digest:
            raise UpgradeError(f"the backup {made.name} is damaged: {name}")
    return said


# -- the steps ---------------------------------------------------------------------------------------
def _migrate(home: Path) -> None:
    if is_seller(home):
        db = sqlite3.connect(home / DATABASE, isolation_level=None)
        try:
            store.migrate(db)
        finally:
            db.close()
    # The records of a buyer are the same in all versions so far; reading each of them is the test of that.
    _orders(home)


def _format(home: Path) -> int:
    with _reading(home / DATABASE) as db:
        return store.format_of(db)


def rehearse(made: Path) -> dict:
    """On a copy of the backup, which is deleted afterwards: interrupted, repeated, taken back and done again."""
    said, seen = check_backup(made), {}
    for old in made.parent.glob(".rehearsal-*"):
        shutil.rmtree(old, ignore_errors=True)
    with tempfile.TemporaryDirectory(dir=made.parent, prefix=".rehearsal-", ignore_cleanup_errors=True) as folder:
        copy = Path(folder) / "home"
        shutil.copytree(made / "home", copy)
        if not (copy / DATABASE).exists():
            for name in ("orders", *BY_USE):
                (copy / name).mkdir(exist_ok=True)
        before = content(copy)
        if is_seller(copy):
            seen["interrupted"] = _interrupted(copy, before)
        for name in ("done", "repeated"):
            _migrate(copy)
            seen[name] = content(copy) == before
        shutil.rmtree(copy)
        shutil.copytree(made / "home", copy)
        for name in ("orders", *BY_USE) if not (copy / DATABASE).exists() else ():
            (copy / name).mkdir(exist_ok=True)
        seen["taken_back"] = content(copy) == before
        _migrate(copy)
        seen["done_again"] = content(copy) == before
        seen["orders"] = len(_orders(copy)) == len(said["account"]["orders"])
    if not all(seen.values()):
        raise UpgradeError(f"the rehearsal failed at: {', '.join(k for k, v in seen.items() if not v)}; nothing was changed")
    return seen


def _interrupted(copy: Path, before: str) -> bool:
    """The program ends after each statement of the migration in turn. Each time nothing at all may have happened."""
    class Ended(Exception):
        pass

    class Failing:
        def __init__(self, db, left):
            self.db, self.left = db, left

        def execute(self, sql, *args):
            if sql != "ROLLBACK":
                self.left -= 1
                if self.left < 0:
                    raise Ended
            return self.db.execute(sql, *args)

    for left in range(200):
        db = sqlite3.connect(copy / DATABASE, isolation_level=None)
        try:
            began = db.execute("PRAGMA user_version").fetchone()[0]
            store.migrate(Failing(db, left))
            return True  # there is no statement left to stop at
        except Ended:
            if db.in_transaction or db.execute("PRAGMA user_version").fetchone()[0] != began or content(copy) != before:
                return False
        except sqlite3.OperationalError:  # ROLLBACK without a transaction: ended before the first statement
            if left:
                raise
        finally:
            db.close()
    return False


def journal(home: Path) -> dict | None:
    try:
        return json.loads(read_private(home / JOURNAL))
    except FileNotFoundError:
        return None


def needed(home: Path) -> bool:
    """Whether a seller's folder has orders in an earlier format, or an upgrade that was not finished."""
    if (said := journal(home)) and said["step"] not in ("done", "taken back"):
        return True
    return (home / DATABASE).exists() and _format(home) < store.FORMAT and bool(_rows(home / DATABASE))


def _quiet(chain: Chain) -> None:
    if chain.sending():
        raise ChainError("a transaction of this account is still under way; try again when it is finished")


def _same_owner(home: Path, chain: Chain, made: dict) -> None:
    if made["address"] != chain.account.address:
        raise UpgradeError("the backup belongs to another key")


def run(home: Path, chain: Chain, deployment: Path, step=lambda name: None) -> dict:
    """Goes on where an earlier run stopped. `step` is told what was just finished; tests end the program there."""
    with alone(home):
        _quiet(chain)
        if is_seller(home):
            _format(home)  # refuses what a newer version wrote
        said = journal(home)

        def note(name: str, **more) -> dict:
            now = {**(said or {}), "step": name, "at": int(time.time()), **more}
            write_private(home / JOURNAL, json.dumps(now, indent=2))
            step(name)
            return now

        if said and said["step"] == "done" and (not is_seller(home) or _format(home) == store.FORMAT):
            return {"already": True, **_result(home, chain, said)}
        if said and said["step"] == "failed":  # never start from there, as if it were what had been before
            raise UpgradeError(DIFFERENT)
        # Something may have been traded with the earlier version since the backup: then a new one is needed.
        if said is None or said["step"] in ("done", "taken back") or said["content"] != content(home):
            made = backup(home, chain, deployment)
            step("copied")
            said = note("backed up", backup=made.name, content=content(home), rehearsal=None)
        made = home / BACKUPS / said["backup"]
        _same_owner(home, chain, check_backup(made))
        if said["step"] == "backed up":
            said = note("rehearsed", rehearsal=rehearse(made))
        if said["step"] == "rehearsed":
            _migrate(home)
            step("changed")
            said = note("migrated")
        if (found := content(home)) != said["content"]:
            note("failed", found=found)
            raise UpgradeError(DIFFERENT)
        result = _result(home, chain, said)
        note("done")
        return result


def _result(home: Path, chain: Chain, said: dict) -> dict:
    """The money before and now. Orders may have ended meanwhile, but none may be missing or have been paid twice."""
    before = check_backup(home / BACKUPS / said["backup"])["account"] if (home / BACKUPS / said["backup"]).exists() else None
    now = account(home, chain)
    if before:
        compare(before, now)
    return {"step": said["step"], "backup": said["backup"], "rehearsal": said["rehearsal"],
            "before": before and before["sums"], "now": now["sums"], **counts(now)}


def counts(now: dict) -> dict[str, int]:
    """`paid`: whatever became of the order later. An unpaid quote is unfinished as long as it can still be paid."""
    orders = now["orders"].values()
    return {"orders": len(orders), "paid": sum(o["state"] in ("Funded", "Delivered", *FINAL) for o in orders),
            "unfinished": sum(o["open"] for o in orders)}


def compare(before: dict, now: dict) -> None:
    for order_id, old in before["orders"].items():
        new = now["orders"].get(order_id)
        if new is None:
            if old["state"] == "None":
                continue  # a quote that nobody paid is forgotten after a while
            raise UpgradeError(f"order {order_id} is missing")
        if old["state"] in FINAL and any(old[k] != new[k] for k in ("state", "to_seller", "to_buyer", "maintenance_fee")):
            raise UpgradeError(f"order {order_id} was finished before, and is now different")
        if old.get("locked") and old["locked"] != sum(new[k] for k in ("locked", "to_seller", "to_buyer", "maintenance_fee")):
            raise UpgradeError(f"the money of order {order_id} is not the same as before")


# -- back --------------------------------------------------------------------------------------------
def rollback(home: Path, chain: Chain, deployment: Path, format: int, out: Path) -> dict:
    """Get the folder ready for an earlier version. Keeps all records and writes the deployment file for that version."""
    if format not in FORMATS or format >= max(FORMATS):
        raise UpgradeError(f"earlier formats are {min(FORMATS)} to {max(FORMATS) - 1}")
    if out.exists() and out.resolve() == deployment.resolve():
        raise UpgradeError("write the file for the earlier version somewhere else; this version still needs its own")
    with alone(home):
        _quiet(chain)
        if is_seller(home):
            _format(home)
        known = Deployment.load(deployment)
        names = {n for number, group in FORMATS.items() if number <= format for n in group}
        contracts = {getattr(known, n) for n in ("escrow", "market", "node_market", "metered", "metered_market") if n in names}
        if waiting := stuck(home, chain, contracts):
            raise UpgradeError(f"{len(waiting)} open orders are of a kind that the earlier version does not know, for example"
                               f" {waiting[0]}; finish them with this version first. Pause to take no new ones")
        if is_seller(home):
            db = sqlite3.connect(home / DATABASE, isolation_level=None)
            try:
                db.execute("PRAGMA user_version=0")
                _safe_for_earlier(db, home / DATABASE)
            finally:
                db.close()
        known.save(out, format)
        if said := journal(home):
            write_private(home / JOURNAL, json.dumps({**said, "step": "taken back", "at": int(time.time())}, indent=2))
        now = account(home, chain)
        return {"deployment": str(out), "now": now["sums"], **counts(now)}


def _safe_for_earlier(db: sqlite3.Connection, path: Path) -> None:
    """Earlier versions open the database as a text file first. Under Windows that cuts a last byte 0x1A off, and an order
    would have another deadline or a damaged answer. So the file ends with unused pages instead."""
    with path.open("rb") as file:
        file.seek(-1, os.SEEK_END)
        if file.read(1) != b"\x1a":
            return
    unused, size = (db.execute(f"PRAGMA {name}").fetchone()[0] for name in ("freelist_count", "page_size"))
    db.execute("CREATE TABLE padding (zeros BLOB)")
    db.execute("INSERT INTO padding VALUES (zeroblob(?))", ((unused + 2) * size,))  # more than fits into what is free
    db.execute("DROP TABLE padding")


def stuck(home: Path, chain: Chain, contracts: set[str]) -> list[str]:
    """Open orders that only this version can finish. A quote counts, too: it may still be paid."""
    waiting = unfinished(home, chain)
    return [order_id for order_id, _, escrow, *_ in _orders(home)
            if order_id in waiting and escrow not in contracts]


def restore(home: Path, chain: Chain) -> dict:
    """Bring back a seller's database that is damaged, gone, or changed by an upgrade that failed. A good one with newer
    orders is never overwritten."""
    said, path = journal(home), home / DATABASE
    if not said or not (home / BACKUPS / said["backup"] / "home" / DATABASE).exists():
        raise UpgradeError("there is no backup of a seller here")
    made = home / BACKUPS / said["backup"]
    handle = hold_lock(home / f"{DATABASE}.lock")
    try:
        manifest = check_backup(made)
        _same_owner(home, chain, manifest)
        _quiet(chain)
        if path.exists():
            if _healthy(path) and not (said["step"] == "failed" and said["found"] == content(home)):
                raise UpgradeError("the database is in order and may hold newer orders; it was left unchanged")
            path.rename(home / f"{DATABASE}.damaged-{int(time.time())}")
        for name in ("-journal", "-wal", "-shm"):  # of the damaged one
            (home / (DATABASE + name)).unlink(missing_ok=True)
        temporary = home / f".{DATABASE}.restored"
        shutil.copyfile(made / "home" / DATABASE, temporary)
        if os.name != "nt":
            temporary.chmod(0o600)
        say_restored(home)  # first: the seller must not run again what this database has forgotten
        os.replace(temporary, path)
        known = {order_id for order_id, *_ in _orders(home)}
        paid = {k for c in [*chain.contracts(), *chain.by_use()]
                for k in c.paid_until(c.height())} if chain.deployment.market else chain.paid_until(chain.height())
        write_private(home / JOURNAL, json.dumps({**said, "step": "backed up", "at": int(time.time())}, indent=2))
        # Paid orders of which nothing is known any more: their buyers get everything back after the deadline.
        return {"backup": said["backup"], "orders": len(known), "paid_but_not_in_the_backup": sorted(paid - known)}
    finally:
        os.close(handle)


def _healthy(path: Path) -> bool:
    try:
        with _reading(path) as db:
            return db.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and "orders" in _tables(db)
    except sqlite3.DatabaseError:
        return False


def _still_needed(home: Path, chain: Chain) -> list[str]:
    """Orders of any backup that are not finished yet. Later orders do not count: no backup has them."""
    now, held = account(home, chain)["orders"], set()
    for path in (home / BACKUPS).glob("*/manifest.json"):
        held |= set(json.loads(read_private(path))["account"]["orders"])
    return [order_id for order_id in held if order_id in now and now[order_id]["open"]]


def tidy(home: Path, chain: Chain) -> bool:
    """For the start of a seller: backups go once they are of no more use, so that no question outlives them."""
    if not (home / BACKUPS).is_dir() or not any((home / BACKUPS).iterdir()):
        return False
    try:
        return forget(home, chain) > 0
    except UpgradeError:
        return False


def forget(home: Path, chain: Chain) -> int:
    """Delete the backups, which may hold questions and answers, once all orders in them are finished."""
    with alone(home):
        said = journal(home)
        if said and said["step"] not in ("done", "taken back"):
            raise UpgradeError("the upgrade is not finished; `upgrade run` goes on")
        if waiting := _still_needed(home, chain):
            raise UpgradeError(f"{len(waiting)} orders are not finished; keep the backup until they are")
        made = [p for p in (home / BACKUPS).glob("*") if p.is_dir()] if (home / BACKUPS).exists() else []
        for path in made:
            shutil.rmtree(path)
        return len(made)
