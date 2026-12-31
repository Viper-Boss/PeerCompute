"""Which paid orders are missing here is found with one look at the folder, however many there are: `lost` in recovery.py and
`accept_buyer` in reconcile.py. What is counted is every look at a folder and every reading of the accepted orders, and no time."""

import json
import sqlite3
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_unread_blocks_new import FAULTS, unread

from peercompute import reconcile, recovery
from peercompute.buyer import BuyerError

FOLDERS = tuple(recovery.FOLDERS)
AMOUNT = 7


def number(n):
    return f"0x{n:064x}"


class Many:
    """So many paid orders in turn: on record in one of the three folders, accepted earlier, or missing. The chain only names them."""

    def __init__(self, home, orders):
        self.home, self.said = home, []
        contract = SimpleNamespace(order=lambda i: SimpleNamespace(amount=AMOUNT, state="Settled"))
        self.paid = {number(n): (("fixed", "metered", "staged")[n % 3], contract) for n in range(1, orders + 1)}
        groups = [[i for n, i in enumerate(self.paid) if n % 5 == k] for k in range(5)]
        for folder, ids in zip(FOLDERS, groups):
            (home / folder).mkdir(parents=True)
            for i in ids:
                (home / folder / f"{i}.json").write_text("{")
        self.accepted, self.missing = groups[3], groups[4]
        (home / recovery.ACCEPTED).write_text(json.dumps(self.accepted))
        self.chain = SimpleNamespace(account=SimpleNamespace(address="me"), staged_contracts=lambda: [])

    def ask(self, chain, buyer):
        assert (chain, buyer) == (self.chain, "me")
        self.said.append("chain")
        return dict(self.paid)

    def files(self):
        return {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}

    def rows(self):
        db = sqlite3.connect(self.home / "requests.sqlite")
        try:
            return db.execute("SELECT key, kind, order_id, cap FROM requests ORDER BY key").fetchall()
        finally:
            db.close()


@pytest.fixture
def many(tmp_path, monkeypatch):
    def new(orders):
        m = Many(tmp_path / f"buyer-{orders}", orders)
        db = sqlite3.connect(m.home / "requests.sqlite")
        db.execute("CREATE TABLE requests (key TEXT PRIMARY KEY, body TEXT, kind TEXT, order_id TEXT, cap INTEGER, at INTEGER)")
        db.commit()
        db.close()
        for module in (recovery, reconcile):
            monkeypatch.setattr(module, "paid", m.ask)
        listed, read = Path.iterdir, recovery.read_private

        def iterdir(self):
            if self.parent == m.home and self.name in FOLDERS:
                m.said.append(self.name)
            return listed(self)

        def read_private(path):
            m.said.append(path.name)
            return read(path)

        monkeypatch.setattr(Path, "iterdir", iterdir)
        monkeypatch.setattr(recovery, "read_private", read_private)
        return m

    return new


@pytest.mark.parametrize("orders", [5, 50, 500])
def test_one_look_however_many_orders(many, orders):
    m = many(orders)
    assert len(m.missing) == orders // 5
    assert recovery.lost(m.chain, m.home, "me") == {i: m.paid[i] for i in m.missing}
    assert m.said[0] == "chain" and Counter(m.said) == Counter(["chain", recovery.ACCEPTED, *FOLDERS])

    m.said.clear()
    assert reconcile.accept_buyer(m.home, m.chain) == {"accepted": m.missing, "confirmations_unknown": []}
    # Before the locks and again under them; the accepted orders once to compare, and once more for what is written at the end.
    assert Counter(m.said) == Counter(["chain", *FOLDERS * 2, recovery.ACCEPTED, recovery.ACCEPTED])
    at = m.said.index("chain")
    assert sorted(m.said[:at]) == sorted(FOLDERS) and sorted(m.said[at + 1:at + 4]) == sorted(FOLDERS)
    assert json.loads((m.home / recovery.ACCEPTED).read_text()) == sorted(m.accepted + m.missing)
    assert m.rows() == [(f"lost:{i}", m.paid[i][0], i, AMOUNT) for i in m.missing]

    before = m.files()
    assert recovery.lost(m.chain, m.home, "me") == {} and reconcile.accept_buyer(m.home, m.chain)["accepted"] == []
    assert m.files() == before, "a second time changes nothing"


def test_nothing_was_paid(many, monkeypatch):
    """No order on the chain: `lost` does not look at the folder at all, as before. `--accept` looks all the same, see test_reconcile_unread.py."""
    m = many(5)
    m.paid = {}
    for fault in FAULTS:
        with unread(monkeypatch, m.home / "orders", fault):
            m.said.clear()
            assert recovery.lost(m.chain, m.home, "me") == {} and m.said == ["chain"]
    m.said.clear()
    assert reconcile.accept_buyer(m.home, m.chain)["accepted"] == [] and m.rows() == []
    assert Counter(m.said) == Counter(["chain", *FOLDERS * 2, recovery.ACCEPTED])
    assert json.loads((m.home / recovery.ACCEPTED).read_text()) == m.accepted


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("which", FOLDERS)
def test_a_folder_cannot_be_read(many, which, fault, monkeypatch):
    m = many(50)
    before = m.files()
    with unread(monkeypatch, m.home / which, fault):
        during = m.files()
        with pytest.raises(OSError):
            recovery.lost(m.chain, m.home, "me")
        with pytest.raises(BuyerError, match="cannot be read"):
            reconcile.accept_buyer(m.home, m.chain)
        assert m.files() == during and m.rows() == []
    assert m.files() == before and set(recovery.lost(m.chain, m.home, "me")) == set(m.missing)


@pytest.mark.parametrize("ask", ["lost", "accept"])
def test_a_record_written_until_the_chain_has_answered(many, ask, monkeypatch):
    """Whoever pays writes the record first. So one that comes while the chain is asked counts, also after the look before the locks."""
    m = many(5)
    [late] = m.missing

    def paying(chain, buyer):
        (m.home / "staged" / f"{late}.json").write_text("{")
        return m.ask(chain, buyer)

    for module in (recovery, reconcile):
        monkeypatch.setattr(module, "paid", paying)
    if ask == "lost":
        assert recovery.lost(m.chain, m.home, "me") == {}
    else:
        assert reconcile.accept_buyer(m.home, m.chain)["accepted"] == []
        assert json.loads((m.home / recovery.ACCEPTED).read_text()) == m.accepted and m.rows() == []


def test_every_call_looks_anew(many):
    """Nothing is kept from one call to the next."""
    m = many(5)
    [gone], [kept] = m.missing, [i for i in m.paid if (m.home / "orders" / f"{i}.json").exists()]
    assert set(recovery.lost(m.chain, m.home, "me")) == {gone}
    (m.home / "orders" / f"{kept}.json").unlink()
    assert set(recovery.lost(m.chain, m.home, "me")) == {gone, kept}
    (m.home / recovery.ACCEPTED).write_text(json.dumps([*m.accepted, gone]))
    assert set(recovery.lost(m.chain, m.home, "me")) == {kept}
    assert reconcile.accept_buyer(m.home, m.chain)["accepted"] == [kept]


def test_with_a_real_chain(world):
    """Four orders that were really paid on the simulated chain: two on record, one accepted, one missing."""
    w = world
    kept, accepted, missing, other = (w.buy(name).order_id for name in ("a", "b", "c", "d"))
    for order in (accepted, missing):
        (w.buyer_home / "orders" / f"{order}.json").unlink()
    (w.buyer_home / recovery.ACCEPTED).write_text(json.dumps([accepted]))
    sent, money = w.chain.w3.eth.get_transaction_count(w.buyer_address, "pending"), w.balances()
    assert set(recovery.lost(w.chain, w.buyer_home, w.buyer_address)) == {missing}
    assert reconcile.accept_buyer(w.buyer_home, w.chain)["accepted"] == [missing]
    assert recovery.lost(w.chain, w.buyer_home, w.buyer_address) == {}
    assert json.loads((w.buyer_home / recovery.ACCEPTED).read_text()) == sorted([accepted, missing])
    assert {o["order"] for o in reconcile.buyer(w.buyer_home, w.chain, w.buyer_address)["orders"]} == {kept, accepted, missing, other}
    assert (w.chain.w3.eth.get_transaction_count(w.buyer_address, "pending"), w.balances()) == (sent, money)
