"""`buyer reconcile --accept` in a folder whose list of requests is gone: see `accept_buyer` in reconcile.py.

The budget is counted from that list. To accept without it would leave out for good what is not written down now. A folder in which
nobody ever ordered by a page or a program has no list either, and that is no fault. What tells them apart is the key of `market api`,
which is written after the list. Every folder here is a copy; the first one is not touched."""

import json
import shutil
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from test_accept_again import accept, accepted_earlier, refund_all, seen
from test_api import Desk
from test_recovery import staged  # noqa: F401
from typer.testing import CliRunner

from peercompute import cli, reconcile, recovery
from peercompute.buyer import BuyerError, BuyerService, require_all_known
from peercompute.metered import StagedBuyer

LIST = "requests.sqlite"


def market_api(w, home, monkeypatch):
    """The command itself, but for the page, which nobody asks for anything."""
    w.deployment.save(w.tmp / "deployment.json")
    with monkeypatch.context() as change:
        change.setattr(cli.webui, "serve", lambda *_, **__: None)
        done = CliRunner().invoke(cli.app, ["market", "api", "--max-spend", "1000000", "--budget", "1000000", "--rpc", w.rpc, "--deployment",
                                            str(w.tmp / "deployment.json"), "--home", str(home)])
    assert done.exit_code == 0, done.output


def files(home):
    return {str(p.relative_to(home)): p.read_bytes() for p in home.rglob("*") if p.is_file() and not p.name.endswith(".lock")}


def test_the_key_is_never_there_before_the_list(world, monkeypatch):
    """What the refusal rests on. If this order changes, a program that ends in between would leave a folder that is refused for nothing."""
    home, there, real = world.buyer_home, [], cli.write_private

    def write(path, *more, **others):
        if path.name == "api-key":
            db = sqlite3.connect(home / LIST)
            there.append(db.execute("SELECT count(*) FROM requests").fetchone())
            db.close()
        return real(path, *more, **others)

    monkeypatch.setattr(cli, "write_private", write)
    market_api(world, home, monkeypatch)
    assert there == [(0,)] and (home / "api-key").exists()
    assert accept(SimpleNamespace(**{**vars(world), "tmp": home.parent}), "none")[0] == 0, "first use"


def test_the_list_is_gone(staged, monkeypatch):  # noqa: F811
    w, home = staged, staged.tmp / "buyer"
    market_api(w, home, monkeypatch)
    earlier, chain = accepted_earlier(w)
    buyer = w.buyer()
    by_use = w.buy(buyer, "by use", most=40)
    buyer.run(by_use, wait=30)
    direct = BuyerService(chain, home, client=httpx.Client(trust_env=False))
    fixed = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "fixed", 32).order_id
    (home / "staged" / f"{by_use.order_id}.json").unlink()
    (home / "orders" / f"{fixed}.json").unlink()
    lost, everything = sorted([by_use.order_id, fixed]), sorted([earlier, by_use.order_id, fixed])
    first, wallet = files(home), None

    def copied(name, source):
        """In a new folder."""
        shutil.copytree(source, w.tmp / name / "buyer")
        return SimpleNamespace(**{**vars(w), "tmp": w.tmp / name})

    usual = copied("usual", home)
    wallet = seen(usual)[4]
    code, out, _ = accept(usual, "none")
    expected = (everything, wallet[1], everything, True, wallet)
    assert (code, json.loads(out)["accepted"]) == (0, lost) and seen(usual) == expected

    gone = copied("gone", home)
    folder, me = gone.tmp / "buyer", chain.account.address
    (folder / LIST).unlink()
    before = files(folder)
    for _ in range(2):
        code, out, err = accept(gone, "none")
        assert (code, out) == (1, "") and err.startswith("error: the list of requests (requests.sqlite) is missing") and err.count("\n") == 1, err
        for words in ("Nothing was accepted, signed or paid now, and no record was changed", "Keep this folder as it is and delete nothing",
                      "Do not start the hall or `market api` with it before that", "from the same time as the rest", "run `buyer reconcile --accept` again"):
            assert words in err
        assert not any(part in err for part in (str(w.tmp), "Traceback", "Errno", me, *everything))
        assert files(folder) == before and not (folder / LIST).exists(), "no list is made up"
    assert json.loads((folder / recovery.ACCEPTED).read_text()) == [earlier]
    with pytest.raises(BuyerError, match="have no record here"):
        require_all_known(chain, folder, me)
    direct = BuyerService(chain, folder, client=httpx.Client(trust_env=False))
    with pytest.raises(BuyerError, match="have no record here"):
        direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "another", 32)
    with pytest.raises(BuyerError, match="have no record here"):
        w.buy(StagedBuyer(chain.staged(), folder, httpx.Client(trust_env=False)), "another", most=40)

    again = copied("again", folder)
    shutil.copy(home / LIST, again.tmp / "buyer" / LIST)
    for found in (lost, []):
        code, out, err = accept(again, "none")
        assert (code, json.loads(out), err) == (0, {"accepted": found, "confirmations_unknown": []}, "")
        assert seen(again) == expected, "as if the list had never been gone, and nothing was paid"
    assert files(home) == first

    refund_all(w)
    rows, counted, _, lets, (_, spent, funded) = seen(again)
    assert (rows, counted, lets) == (everything, spent, True)
    desk = Desk(again)
    try:
        assert desk.ask().json()["error"]["code"] == "record_lost" and desk.funded() == funded, "the earlier request is not paid once more"
        assert desk.ask("another key").status_code == 200 and desk.funded() == funded + 1
    finally:
        desk.close()
        desk.requests._db.close()


def test_a_folder_that_never_had_a_list(world):
    """Orders from the command line alone, some of them accepted before: there was no list, so none is missing."""
    w = world
    assert reconcile.accept_buyer(w.buyer_home, w.chain)["accepted"] == [], "nothing was ordered yet"
    for name in ("one", "two"):
        order = w.buy(name).order_id
        (w.buyer_home / "orders" / f"{order}.json").unlink()
        assert reconcile.accept_buyer(w.buyer_home, w.chain)["accepted"] == [order]
        assert order in json.loads((w.buyer_home / recovery.ACCEPTED).read_text()) and not (w.buyer_home / LIST).exists()
