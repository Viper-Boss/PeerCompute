"""Moving a folder to this version and back: nothing is lost, repeated or paid twice, wherever it is interrupted."""

import json
import socket
import sqlite3

import pytest
from conftest import CONFIG, PRICE, START, URL
from metered_world import make_world

from peercompute import devchain, store, upgrade
from peercompute.buyer import ProviderRefused
from peercompute.chain import FORMATS, Chain, ChainError, Deployment
from peercompute.local import LockedError
from peercompute.provider import ProviderService
from peercompute.store import NewerFormat, Store
from peercompute.upgrade import UpgradeError

STEPS = ("copied", "backed up", "rehearsed", "changed", "migrated")


def as_before(path, *later):
    """The same orders as a program from before `user_version` would have stored them."""
    db = sqlite3.connect(path)
    for table in ("reservations", *later):
        db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute("PRAGMA user_version=0")
    db.commit()
    db.close()


@pytest.fixture
def old(world):
    """A stopped seller with an order in every state, and the buyer of them."""
    w = world
    w.path = w.tmp / "deployment.json"
    w.deployment.save(w.path)
    done = w.buy("settled")
    w.buyer.collect(done, wait=5)
    w.buyer.chain.close("confirm", done.order_id)
    rejected = w.buy("rejected")
    w.buyer.collect(rejected, wait=5)
    w.buyer.chain.close("reject", rejected.order_id)
    w.provider.sweep()
    delivered = w.buy("delivered")
    w.buyer.collect(delivered, wait=5)
    paid = w.buy("paid")
    w.buyer.request_offer(URL, PRICE)
    w.orders = {"settled": done, "rejected": rejected, "delivered": delivered, "paid": paid}
    w.provider.store.close()
    w.home = w.tmp / "seller"
    as_before(w.home / "orders.sqlite")
    w.seller_chain = w.provider.chain
    return w


def money(w):
    return w.balances()


def test_every_order_and_all_money_is_the_same_afterwards(old):
    w, calls = old, old.backend.calls
    before, balances = upgrade.account(w.home, w.seller_chain), money(w)
    assert upgrade.needed(w.home)
    said = upgrade.run(w.home, w.seller_chain, w.path)
    assert said["orders"] == 5 and said["unfinished"] == 3 and said["before"] == said["now"]
    assert said["now"]["locked"] == 2 * PRICE and said["now"]["to_seller"] + said["now"]["to_buyer"] == 2 * PRICE
    assert all(said["rehearsal"].values()) and set(said["rehearsal"]) == {
        "interrupted", "done", "repeated", "taken_back", "done_again", "orders"}
    assert upgrade.account(w.home, w.seller_chain)["orders"] == before["orders"] and money(w) == balances
    assert not upgrade.needed(w.home) and upgrade.run(w.home, w.seller_chain, w.path)["already"]
    # This version finishes what the earlier one began: one answer, one payment for each.
    w.restart()
    w.buyer.collect(w.orders["paid"], wait=5)
    for name in ("paid", "delivered"):
        w.buyer.chain.close("confirm", w.orders[name].order_id)
    w.provider.sweep()
    after = upgrade.account(w.home, w.seller_chain)
    assert after["sums"]["locked"] == 0 and sum(after["sums"].values()) == 4 * PRICE and w.backend.calls == calls + 1
    buyer, seller, escrow = money(w)
    assert (START - buyer, seller, escrow) == (after["sums"]["to_seller"], after["sums"]["to_seller"], 0)
    upgrade.compare(before, after)


@pytest.mark.parametrize("where", STEPS)
def test_interrupted_anywhere_and_taken_up_again(old, where):
    class Killed(BaseException):
        pass

    def step(name):
        if name == where:
            raise Killed

    w, before = old, upgrade.content(old.home)
    with pytest.raises(Killed):
        upgrade.run(w.home, w.seller_chain, w.path, step)
    assert upgrade.content(w.home) == before and upgrade.needed(w.home)
    said = upgrade.run(w.home, w.seller_chain, w.path)
    assert said["before"] == said["now"] and upgrade.content(w.home) == before
    assert not list((w.home / "backups").glob("*.partial")) and not list((w.home / "backups").glob(".rehearsal-*"))


def test_traded_with_the_earlier_version_between_two_attempts(old):
    class Killed(BaseException):
        pass

    def step(name):
        if name == "backed up":
            raise Killed

    w = old
    with pytest.raises(Killed):
        upgrade.run(w.home, w.seller_chain, w.path, step)
    first = upgrade.journal(w.home)["backup"]
    w.restart()
    late = w.buy("late")
    w.buyer.collect(late, wait=5)
    w.provider.store.close()
    as_before(w.home / "orders.sqlite")
    said = upgrade.run(w.home, w.seller_chain, w.path)
    assert said["backup"] != first and said["orders"] == 6, "the first backup lacks the late order"
    assert late.order_id in upgrade.account(w.home, w.seller_chain)["orders"]


def test_a_failed_migration_changes_nothing(old, monkeypatch):
    w, before = old, old.home.joinpath("orders.sqlite").read_bytes()
    monkeypatch.setattr(store, "RESERVATIONS", "CREATE NONSENSE")
    with pytest.raises(sqlite3.OperationalError):
        Store(w.home / "orders.sqlite")
    db = sqlite3.connect(w.home / "orders.sqlite")
    assert db.execute("PRAGMA user_version").fetchone() == (0,)
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='reservations'").fetchall()
    db.close()
    with pytest.raises(sqlite3.OperationalError):
        upgrade.run(w.home, w.seller_chain, w.path)
    assert w.home.joinpath("orders.sqlite").read_bytes() == before and upgrade.journal(w.home)["step"] == "backed up"
    monkeypatch.undo()
    assert upgrade.run(w.home, w.seller_chain, w.path)["orders"] == 5


def test_backup_holds_no_key_and_no_answer_of_a_finished_order(old):
    w = old
    (w.home / "admin-token").write_text("TOKEN-OF-THE-CONSOLE")
    said = upgrade.run(w.home, w.seller_chain, w.path)
    made = w.home / "backups" / said["backup"]
    held = b"".join(p.read_bytes() for p in made.rglob("*") if p.is_file())
    key = (w.home / "test-key").read_text().strip()
    assert key.encode() not in held and key[2:].encode() not in held and b"TOKEN-OF-THE-CONSOLE" not in held
    db = sqlite3.connect(made / "home" / "orders.sqlite")
    kept = dict(db.execute("SELECT id, delivery FROM orders"))
    db.close()
    assert kept[w.orders["settled"].order_id] is None and kept[w.orders["rejected"].order_id] is None
    assert kept[w.orders["delivered"].order_id], "the buyer may still ask for this one"
    with pytest.raises(UpgradeError, match="3 orders are not finished"):
        upgrade.forget(w.home, w.seller_chain)
    w.advance(200)
    w.buyer.chain.close("refund", w.orders["paid"].order_id)
    w.seller_chain.close("claim", w.orders["delivered"].order_id)
    assert upgrade.forget(w.home, w.seller_chain) == 1 and not list((w.home / "backups").iterdir())
    assert upgrade.run(w.home, w.seller_chain, w.path)["already"], "the backup is not needed for that"


def test_backup_goes_by_itself_when_its_orders_are_finished(old):
    w = old
    assert not upgrade.tidy(w.home, w.seller_chain)
    upgrade.run(w.home, w.seller_chain, w.path)
    assert not upgrade.tidy(w.home, w.seller_chain) and list((w.home / "backups").iterdir())
    w.advance(200)
    w.buyer.chain.close("refund", w.orders["paid"].order_id)
    w.seller_chain.close("claim", w.orders["delivered"].order_id)
    w.restart()
    w.buyer.request_offer(URL, PRICE)  # a later order, which no backup has
    w.provider.store.close()
    assert upgrade.tidy(w.home, w.seller_chain) and not list((w.home / "backups").iterdir())


def test_damaged_backup_and_foreign_key_are_refused(old):
    class Killed(BaseException):
        pass

    def step(name):
        if name == "backed up":
            raise Killed

    w = old
    with pytest.raises(Killed):
        upgrade.run(w.home, w.seller_chain, w.path, step)
    with pytest.raises(UpgradeError, match="another key"):
        upgrade.run(w.home, w.buyer.chain, w.path)
    saved = w.home / "backups" / upgrade.journal(w.home)["backup"] / "home" / "orders.sqlite"
    data = saved.read_bytes()
    saved.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(UpgradeError, match="damaged"):
        upgrade.run(w.home, w.seller_chain, w.path)
    assert upgrade._format(w.home) == 0


def test_not_while_the_program_runs_or_a_transaction_is_under_way(old, monkeypatch):
    w = old
    running = Store(w.home / "orders.sqlite")
    with pytest.raises(LockedError):
        upgrade.run(w.home, w.seller_chain, w.path)
    running.close()
    monkeypatch.setattr(type(w.seller_chain), "sending", lambda self: True)
    for work in (lambda: upgrade.run(w.home, w.seller_chain, w.path),
                 lambda: upgrade.rollback(w.home, w.seller_chain, w.path, 4, w.tmp / "old.json")):
        with pytest.raises(ChainError, match="under way"):
            work()
    assert not (w.home / "backups").exists() and not (w.tmp / "old.json").exists()


def test_back_and_forth_keeps_later_orders(old):
    w = old
    upgrade.run(w.home, w.seller_chain, w.path)
    w.restart()
    later = w.buy("later")
    w.buyer.collect(later, wait=5)
    w.provider.store.close()
    before = upgrade.content(w.home)
    said = upgrade.rollback(w.home, w.seller_chain, w.path, 3, w.tmp / "old.json")
    assert said["orders"] == 6 and upgrade.content(w.home) == before and upgrade._format(w.home) == 0
    assert set(json.loads((w.tmp / "old.json").read_text())) == {n for f in (1, 2, 3) for n in FORMATS[f]}
    assert upgrade.journal(w.home)["step"] == "taken back"
    again = upgrade.run(w.home, w.seller_chain, w.path)
    assert again["orders"] == 6 and upgrade.content(w.home) == before
    with pytest.raises(UpgradeError, match="somewhere else"):
        upgrade.rollback(w.home, w.seller_chain, w.path, 3, w.path)
    with pytest.raises(UpgradeError, match="earlier formats"):
        upgrade.rollback(w.home, w.seller_chain, w.path, max(FORMATS), w.tmp / "x.json")


def test_restore_only_replaces_a_damaged_database(old):
    w = old
    upgrade.run(w.home, w.seller_chain, w.path)
    path = w.home / "orders.sqlite"
    with pytest.raises(UpgradeError, match="left unchanged"):
        upgrade.restore(w.home, w.seller_chain)
    w.restart()
    calls, lost = w.backend.calls, w.buy("paid after the backup")
    w.provider.store.close()
    path.write_bytes(b"\0" * 5000)
    said = upgrade.restore(w.home, w.seller_chain)
    assert said["orders"] == 5 and said["paid_but_not_in_the_backup"] == [lost.order_id]
    assert list(w.home.glob("orders.sqlite.damaged-*"))
    assert upgrade.run(w.home, w.seller_chain, w.path)["orders"] == 5
    # The order that had not been started by the time of the backup may have been run since: it is given back, not run.
    before = w.balances()[0]
    w.restart()
    assert w.balances()[0] == before + PRICE
    with pytest.raises(ProviderRefused, match="refunded"):
        w.buyer.collect(w.orders["paid"], wait=5)
    # The lost one holds back new orders until its buyer has everything back.
    with pytest.raises(ProviderRefused, match="paused"):
        w.buyer.request_offer(URL, PRICE)
    w.buyer.chain.close("confirm", w.orders["delivered"].order_id)
    w.advance(200)
    w.buyer.chain.close("refund", lost.order_id)
    assert w.balances()[0] == before + 2 * PRICE and w.balances()[2] == 0 and w.backend.calls == calls
    w.provider.sweep()
    w.buyer.request_offer(URL, PRICE)


def test_records_of_a_newer_version_are_left_alone(old):
    path = old.home / "orders.sqlite"
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA user_version={store.FORMAT + 1}")
    db.close()
    before = path.read_bytes()
    for work in (lambda: Store(path), lambda: upgrade.run(old.home, old.seller_chain, old.path)):
        with pytest.raises(NewerFormat):
            work()
    assert path.read_bytes() == before


def test_buyer_folder(old):
    w = old
    before = upgrade.content(w.buyer_home)
    said = upgrade.run(w.buyer_home, w.buyer.chain, w.path)
    assert said["orders"] == 4 and said["before"] == said["now"] and upgrade.content(w.buyer_home) == before
    assert upgrade.rollback(w.buyer_home, w.buyer.chain, w.path, 3, w.tmp / "old.json")["orders"] == 4
    record = w.buyer_home / "orders" / f"{w.orders['paid'].order_id}.json"
    record.write_text("{")
    with pytest.raises(Exception, match="damaged"):
        upgrade.run(w.buyer_home, w.buyer.chain, w.path)
    assert record.read_text() == "{"


def test_no_way_back_with_an_open_order_paid_by_use(rpc, tmp_path):
    deployment, path = devchain.deploy(rpc), tmp_path / "deployment.json"
    deployment.save(path)
    w = make_world(rpc, tmp_path, deployment)
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer.run(stream, wait=10)
    seller = w.service.chain
    w.close()
    for home, chain in ((tmp_path / "seller", seller), (tmp_path / "buyer", buyer.chain)):
        with pytest.raises(UpgradeError, match="does not know"):
            upgrade.rollback(home, chain, path, 4, tmp_path / "old.json")
    assert not (tmp_path / "old.json").exists() and upgrade.journal(tmp_path / "seller") is None
    buyer.chain.close("confirm", stream.order_id)
    for home, chain in ((tmp_path / "seller", seller), (tmp_path / "buyer", buyer.chain)):
        assert upgrade.rollback(home, chain, path, 4, tmp_path / f"{home.name}.json")["unfinished"] == 0
    # A backup of this version leaves out the answer, too. The buyer's money and the receipt are on the chain.
    w.open()
    w.close()
    made = upgrade.backup(tmp_path / "seller", seller, path)
    held = b"".join(p.read_bytes() for p in made.rglob("*") if p.is_file())
    assert "世界".encode() not in held and "世界".encode() in (tmp_path / "seller" / "orders.sqlite").read_bytes()


# -- deployment files -------------------------------------------------------------------------------
def test_deployment_files_of_every_format(rpc, tmp_path):
    whole = devchain.deploy(rpc)
    for number in FORMATS:
        whole.save(tmp_path / "f.json", number)
        said = json.loads((tmp_path / "f.json").read_text())
        assert set(said) == {n for f, names in FORMATS.items() if f <= number for n in names}
        assert Chain(rpc, Deployment.load(tmp_path / "f.json")).deployment.escrow == whole.escrow
    (tmp_path / "f.json").write_text(json.dumps(said | {"later": "0x"}))
    with pytest.raises(ChainError, match="newer version"):
        Deployment.load(tmp_path / "f.json")
    (tmp_path / "f.json").write_text("[]")
    with pytest.raises(ChainError, match="no deployment file"):
        Deployment.load(tmp_path / "f.json")


def test_extending_a_chain_keeps_the_old_contracts(rpc, tmp_path):
    whole = devchain.deploy(rpc)
    for number in FORMATS:
        whole.save(tmp_path / "f.json", number)
        old = Deployment.load(tmp_path / "f.json")
        new = devchain.extend(rpc, old)
        assert all(getattr(new, n) for names in FORMATS.values() for n in names)
        for f, names in FORMATS.items():
            assert all((getattr(new, n) == getattr(old, n)) == (f <= number) for n in names if n not in ("chain_id", "maintenance"))
        chain = Chain(rpc, new)
        assert chain.market().metered().max_amount() and chain.metered() and chain.node_market()
    with pytest.raises(ChainError, match="never changes"):
        devchain.extend(rpc, whole, "0x" + "11" * 20)


def test_every_test_chain_has_contracts_of_its_own(rpc):
    """Both chains are fresh, so the same account would create the same addresses in both."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = devchain.start_anvil(port)
    try:
        first, second = devchain.deploy(rpc), devchain.deploy(f"http://127.0.0.1:{port}")
    finally:
        devchain.stop_anvil(process)
    assert not {first.escrow, first.market, first.metered_market} & {second.escrow, second.market, second.metered_market}


def test_the_seller_program_takes_old_records_over_by_itself(old, monkeypatch):
    """`provider run` on a folder of the earlier version, up to the point where it would listen."""
    from typer.testing import CliRunner

    from peercompute import cli

    class Enough(Exception):
        pass

    def stop(*args, **more):
        raise Enough

    w = old
    monkeypatch.setattr(cli, "ProviderService", stop)
    config = w.tmp / "provider.toml"
    lines = [f"[{part}]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in values.items())
             for part, values in CONFIG.items()]
    config.write_text("\n".join(lines))
    said = CliRunner().invoke(cli.app, ["provider", "run", str(config), "--home", str(w.home), "--rpc", w.rpc, "--deployment", str(w.path)])
    assert isinstance(said.exception, Enough), said.output
    assert "backed up as" in said.output and upgrade.journal(w.home)["step"] == "done"


def test_open_orders_of_an_unknown_market_are_not_taken_for_unpaid(old):
    """Another --deployment by mistake: the seller must not start, or it would forget orders that were paid."""
    w = old
    from peercompute.config import ProviderConfig

    other = Chain(w.rpc, devchain.deploy(w.rpc), w.seller_chain.account)
    config = ProviderConfig.model_validate(CONFIG)
    before = upgrade.content(w.home)
    with pytest.raises(ChainError, match="another market or of another test chain"):
        ProviderService(config, other, w.backend, Store(w.home / "orders.sqlite"))
    assert upgrade.content(w.home) == before
    # And an upgrade with that file would find no money; it counts these orders as open.
    assert set(upgrade.unfinished(w.home, other)) == set(upgrade.account(w.home, other)["orders"])


# -- what must stop an upgrade ----------------------------------------------------------------------
def test_books_before_and_after():
    zero = {"locked": 0, "to_seller": 0, "to_buyer": 0, "maintenance_fee": 0}

    def one(state, **money):
        return {"orders": {"0x1": {"state": state, **zero, **money}}}

    paid, settled = one("Delivered", locked=1000), one("Settled", to_seller=990, maintenance_fee=10)
    upgrade.compare(paid, paid)
    upgrade.compare(paid, settled)
    upgrade.compare(paid, one("Refunded", to_buyer=1000))
    upgrade.compare(settled, settled)
    upgrade.compare(one("None"), {"orders": {}})  # a quote that nobody paid
    for before, now, reason in (
        (paid, {"orders": {}}, "missing"),
        (settled, one("Settled", to_seller=1000), "is now different"),
        (settled, one("Refunded", to_buyer=1000), "is now different"),
        (paid, one("Settled", to_seller=990), "not the same"),
        (paid, one("Funded", locked=2000), "not the same"),
    ):
        with pytest.raises(UpgradeError, match=reason):
            upgrade.compare(before, now)


def test_a_migration_that_changes_an_order_is_noticed(old, monkeypatch):
    w, real = old, store.migrate

    def careless(db):
        real(db)
        db.execute("UPDATE orders SET state='closed' WHERE state='done'")

    monkeypatch.setattr(upgrade.store, "migrate", careless)
    with pytest.raises(UpgradeError, match="rehearsal failed at: .*done"):
        upgrade.run(w.home, w.seller_chain, w.path)
    assert upgrade._format(w.home) == 0 and upgrade.journal(w.home)["step"] == "backed up", "only the copy was touched"
    # And if the rehearsal had missed it, the comparison afterwards would not.
    monkeypatch.setattr(upgrade, "rehearse", lambda made: {"done": True})
    with pytest.raises(UpgradeError, match="not the same as before"):
        upgrade.run(w.home, w.seller_chain, w.path)
    # It stays like that: another attempt must not take the changed orders for the original ones.
    monkeypatch.undo()
    assert upgrade.journal(w.home)["step"] == "failed" and upgrade.needed(w.home), "so the seller's program does not start"
    with pytest.raises(UpgradeError, match="not the same as before"):
        upgrade.run(w.home, w.seller_chain, w.path)
    assert upgrade.restore(w.home, w.seller_chain)["orders"] == 5
    said = upgrade.run(w.home, w.seller_chain, w.path)
    assert said["before"] == said["now"] and said["unfinished"] == 3
    with pytest.raises(UpgradeError, match="left unchanged"):
        upgrade.restore(w.home, w.seller_chain)


def test_restore_after_a_failed_upgrade_keeps_newer_orders(old, monkeypatch):
    w = old
    monkeypatch.setattr(upgrade.store, "migrate", lambda db, real=store.migrate: (
        real(db), db.execute("UPDATE orders SET state='closed' WHERE state='done'")))
    monkeypatch.setattr(upgrade, "rehearse", lambda made: {"done": True})
    with pytest.raises(UpgradeError):
        upgrade.run(w.home, w.seller_chain, w.path)
    monkeypatch.undo()
    w.restart()
    w.buyer.request_offer(URL, PRICE)
    w.provider.store.close()
    with pytest.raises(UpgradeError, match="newer orders"):
        upgrade.restore(w.home, w.seller_chain)


def test_a_migration_in_two_pieces_fails_the_rehearsal(old, monkeypatch):
    """The rehearsal ends the program after every statement, so one that is not a single transaction is found."""
    w, real = old, store.migrate

    def in_pieces(db):
        db.execute("UPDATE orders SET delivery=NULL WHERE state='done'")
        real(db)

    monkeypatch.setattr(upgrade.store, "migrate", in_pieces)
    with pytest.raises(UpgradeError, match="rehearsal failed at: interrupted"):
        upgrade.run(w.home, w.seller_chain, w.path)
    assert upgrade._format(w.home) == 0 and upgrade.journal(w.home)["step"] == "backed up"
