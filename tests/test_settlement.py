"""Orders in simulated USDC, compared with the coins that moved: shares, the fee, failed payments, and older contracts."""

import copy
import json
import runpy
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import PRICE, START
from test_market import fair  # noqa: F401
from test_usdc import Offered, pair  # noqa: F401
from test_wallet import Shop
from typer.testing import CliRunner

from peercompute import devchain, settlement
from peercompute import market as trading
from peercompute.chain import Chain, ChainError
from peercompute.cli import app
from peercompute.fees import FeeIndex
from peercompute.wallet import WalletAccount, WalletError

SCRIPT = runpy.run_path(str(Path(__file__).parents[1] / "scripts/usdc_settlement.py"))


@pytest.mark.parametrize("fields", [("market",), ("staged_market",), ("metered",)])
def test_every_end_of_an_order(rpc, fields):
    """Paid, half paid, returned, collected, with somebody blocked or everything paused, and all of it sent twice."""
    result = SCRIPT["play"](rpc, fields=fields)
    assert result["agrees"] and result["orders"] == {"market": 21, "staged_market": 9, "metered": 8}[fields[0]]
    assert (result["fees"]["total"] == "0") == (fields == ("metered",)) and result["fees"]["from_direct_orders"] == "0"
    assert {tuple(c["kept_and_collected_later"]) for c in result["cases"]} >= {(), ("seller",), ("buyer",)}


def issuer(chain, what, *args):
    call = chain.token.functions[what](*args)
    chain.w3.eth.wait_for_transaction_receipt(call.transact({"from": chain.token.functions.issuer().call()}))


def ended(chain, seller, action="reject", **changes):
    """One delivered order, ended by the buyer."""
    offer = Offered(chain, "market", chain.account.address, seller, **changes)
    chain.approve(offer.quote.amount)
    chain.fund(offer.quote, offer.signature)
    Chain(chain._rpc_url, replace(chain.deployment, escrow=chain.base_escrow), seller).market().deliver(offer.id, "0x" + "22" * 32)
    if action:
        chain.close(action, offer.id)
    return offer


def test_the_books_find_what_is_wrong(pair, monkeypatch):  # noqa: F811
    chain, seller = pair[0].market(), pair[1]
    ended(chain, seller, amount=20_001)
    ended(chain, seller, None, amount=5_000)
    assert settlement.check(chain)["agrees"]
    real, market = settlement._logs, chain.deployment.escrow

    def told(change, contract):
        logs = [{"event": e["event"], "args": dict(e["args"]), "transactionHash": e["transactionHash"]} for e in real(contract)]
        return change(copy.copy(logs)) if contract.deployment.escrow == market else logs

    def without(name, which=0):
        def change(logs):
            found = [e for e in logs if e["event"] == name]
            return [e for e in logs if e is not found[which]]
        return change

    def with_(name, **args):
        def change(logs):
            next(e for e in logs if e["event"] == name)["args"].update(args)
            return logs
        return change

    def repeated(name):
        return lambda logs: logs + [next(e for e in logs if e["event"] == name)]

    for change, said in (
        (without("Transfer"), "did not get what it counts as locked"),
        (without("Transfer", 1), "neither got"),
        (without("FeePaid"), "1% of what was earned"),
        (without("Funded"), "never paid"),
        (without("Closed"), "open order"),
        (with_("FeePaid", fee=101), "1% of what was earned"),
        (with_("Closed", toSeller=10_000), "shares do not follow"),
        (repeated("Funded"), "paid twice"),
        (repeated("Closed"), "more than once"),
        (repeated("Transfer"), "is not what is open"),
        (lambda logs: logs + [next(e for e in logs if e["event"] == "Transfer" and e["args"]["to"] == seller.address)], "without an order"),
    ):
        monkeypatch.setattr(settlement, "_logs", lambda contract, change=change: told(change, contract))
        view = settlement.check(chain)
        assert not view["agrees"] and any(said in p for p in view["problems"]), (said, view["problems"])


def test_the_books_find_what_is_wrong_with_kept_payments(pair, monkeypatch):  # noqa: F811
    """20_000 paid; the blocked seller is owed 19_800 and collects it later. Each time one amount is told wrong."""
    chain, seller = pair[0].market(), pair[1]
    offer = ended(chain, seller, None, amount=20_000)
    issuer(chain, "blacklist", seller.address)
    chain.close("confirm", offer.id)
    issuer(chain, "unBlacklist", seller.address)
    real, market = settlement._logs, chain.deployment.escrow

    def problems(name=None, amount=None):
        def told(contract):
            logs = [{"event": e["event"], "args": dict(e["args"]), "transactionHash": e["transactionHash"]} for e in real(contract)]
            for e in logs if contract.deployment.escrow == market else ():
                if e["event"] == name:
                    e["args"]["amount"] = amount
            return logs
        monkeypatch.setattr(settlement, "_logs", told)
        return " | ".join(settlement.check(chain)["problems"])

    assert problems() == ""
    assert "more is kept than was due" in problems("Owed", 19_801) and "is not what its events say" in problems("Owed", 19_801)
    assert "nor has it kept" in problems("Owed", 19_799)
    monkeypatch.setattr(settlement, "_logs", real)
    settlement.collect(chain, seller.address)
    assert problems() == "" and "but 19800 was kept for it" in problems("Withdrawn", 19_799)


def test_a_gift_is_no_mistake(pair):  # noqa: F811
    chain = pair[0].market()
    chain._send(chain.token.functions.transfer(chain.deployment.escrow, 7))
    view = settlement.check(chain)
    assert view["agrees"] and next(p for p in view["contracts"] if p["contract"] == "market")["sent_without_order"] == "7"


def test_fees_and_ledger_while_the_coin_is_paused(pair):  # noqa: F811
    chain, seller = pair[0].market(), pair[1]
    fees = FeeIndex(chain)
    offer = ended(chain, seller, None, amount=20_000)
    issuer(chain, "pause")
    chain.close("reject", offer.id)
    view, books = fees.view(), trading.ledgers(chain)
    assert view["books_agree"] and (view["booked"], view["kept_after_failed_payments"], view["balance"]) == ("100", "100", "0")
    assert books["books_agree"] and books["whole_market"]["kept_after_failed_payments"] == 20_000
    assert settlement.waiting(chain, chain.maintenance) == [{"escrow": chain.deployment.escrow, "amount": "100"}]
    with pytest.raises(ChainError, match="paused"):
        settlement.collect(chain, chain.maintenance)
    issuer(chain, "unpause")
    for account in (chain.maintenance, seller.address, None):
        assert len(settlement.collect(chain, account)) == 1 and settlement.collect(chain, account) == []
    view = fees.view()
    assert view["books_agree"] and (view["booked"], view["kept_after_failed_payments"], view["balance"]) == ("100", "0", "100")
    assert view["other_income"]["entries"] == [] and chain.balance(seller.address) == 9_900
    assert chain.balance(chain.account.address) == START - 10_000 and trading.ledgers(chain)["books_agree"]


def test_contracts_of_an_earlier_version_keep_their_rule(rpc, tmp_path):
    """Their orders are settled as before. A blocked seller holds up the end there, and nothing is lost."""
    from peercompute.local import load_or_create_key

    d = devchain.deploy(rpc)
    buyer, seller = load_or_create_key(tmp_path / "b"), load_or_create_key(tmp_path / "s")
    for key, coins in ((buyer, START), (seller, 0)):
        devchain.faucet(rpc, d, key.address, coins)
    w3 = Chain(rpc, d).w3
    old = json.loads((Path(__file__).parent / "data/market_before_payouts.json").read_text(encoding="utf-8"))["bytecode"]
    made = w3.eth.contract(abi=devchain.load_artifact("PeerComputeMarket")["abi"], bytecode=old).constructor(d.token, 10_000_000, d.maintenance)
    d = replace(d, market=w3.eth.wait_for_transaction_receipt(made.transact({"from": w3.eth.accounts[1]}))["contractAddress"])
    chain = Chain(rpc, d, buyer).market()
    assert not chain.keeps_payments and chain.owed() == 0 and Chain(rpc, d).direct().keeps_payments
    offer = ended(chain, seller, None, amount=20_000)
    issuer(chain, "blacklist", seller.address)
    with pytest.raises(ChainError, match="blacklisted"):
        chain.close("confirm", offer.id)
    assert chain.order(offer.id).state == "Delivered"
    issuer(chain, "unBlacklist", seller.address)
    chain.close("confirm", offer.id)
    assert chain.balance(seller.address) == 19_800
    view = settlement.check(chain)
    assert view["agrees"] and [p["keeps_failed_payments"] for p in view["contracts"] if p["contract"] == "market"] == [False]
    assert FeeIndex(chain).view()["books_agree"] and trading.ledgers(chain)["books_agree"]


def test_the_page_offers_what_is_kept(fair):  # noqa: F811
    """The buyer rejects while the coin is paused. The page shows the half that is kept, and the wallet asks before it is collected."""
    import threading

    fair.alice.publish()
    shop = Shop(fair)
    try:
        draft = shop.begin()
        shop.decide()
        shop.wait(draft["order"])
        chain = fair.chain
        assert shop.get("owed") == {"owed": []}
        issuer(chain, "pause")
        run = lambda work: (t := threading.Thread(target=work), t.start())[0]  # noqa: E731
        ending = run(lambda: shop.act(draft["order"], "reject"))
        shop.decide()
        ending.join(20)
        [kept] = shop.get("owed")["owed"]
        assert kept["amount"] == str(PRICE - PRICE // 2)
        issuer(chain, "unpause")
        before = chain.balance(shop.held.address)
        collecting = run(lambda: shop.post("owed/collect"))
        p = shop.asked()
        assert (p["kind"], p["back"], p["escrow"]) == ("withdraw", kept["amount"], kept["escrow"])
        shop.decide()
        collecting.join(20)
        assert chain.balance(shop.held.address) - before == int(kept["amount"]) and shop.get("owed") == {"owed": []}
        # The wallet collects for its own account only.
        there = chain.settling(kept["escrow"])
        tx = there.unsigned(there.collecting(fair.alice.address))
        with pytest.raises(WalletError, match="another account"):
            WalletAccount.sign_transaction(shop.held, tx)
    finally:
        shop.close()


def test_the_commands(rpc, tmp_path, pair):  # noqa: F811
    chain, seller = pair[0].market(), pair[1]
    pair[0].deployment.save(file := tmp_path / "deployment.json")
    offer = ended(chain, seller, None, amount=20_000)
    issuer(chain, "blacklist", seller.address)
    chain.close("confirm", offer.id)
    issuer(chain, "unBlacklist", seller.address)
    where = ["--rpc", rpc, "--deployment", str(file)]
    said = CliRunner().invoke(app, ["market", "settlement", *where])
    assert said.exit_code == 0, said.output
    assert json.loads(said.stdout)["orders"][0]["payments_that_failed_then"] == {seller.address: "19800"}
    said = CliRunner().invoke(app, ["market", "collect", "--account", seller.address, "--home", str(tmp_path / "b"), *where])
    assert said.exit_code == 0, said.output
    assert chain.balance(seller.address) == 19_800
