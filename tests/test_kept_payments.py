"""A payment that failed when an order ended: every other account of the same money has to know it too."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_settlement import ended, issuer
from test_usdc import pair  # noqa: F401

from peercompute import casefile, settlement
from peercompute.chain import Chain, ChainError
from peercompute.fees import FeeIndex
from peercompute.income import DAY, Income
from peercompute.owner import Owner
from peercompute.provider import Refused
from peercompute.rebuild import Rebuild
from peercompute.webui import REFUSALS


@pytest.fixture
def paused(pair):  # noqa: F811
    """One order ended normally, a second one while the coin was paused."""
    chain, seller = pair[0].market(), pair[1]
    ended(chain, seller, "confirm", amount=10_000)
    offer = ended(chain, seller, None, amount=20_000)
    issuer(chain, "pause")
    chain.close("reject", offer.id)
    return chain, seller, offer.id


def test_the_rebuilt_account_and_the_first_one_agree(paused):
    chain, seller, _ = paused
    index = Rebuild(chain)
    index.result()  # refuses if anything does not add up, while the view would fall back to the first account
    seen = index.view()
    assert seen["books_agree"] and (seen["booked"], seen["kept_after_failed_payments"], seen["balance"]) == ("200", "100", "100")
    orders, _ = index._replay()
    assert sorted((o.state, o.back, o.seller_net, o.fee) for o in orders.values()) == [("Rejected", 10_000, 9_900, 100), ("Settled", 0, 9_900, 100)]
    issuer(chain, "unpause")
    for account in (seller.address, None, chain.maintenance):
        settlement.collect(chain, account)
    index.result()
    seen, fresh = index.view(), Rebuild(chain).view()
    for view in (seen, fresh, FeeIndex(chain).view()):
        assert view["books_agree"] and (view["booked"], view["kept_after_failed_payments"], view["balance"]) == ("200", "0", "200")
        assert view["other_income"]["entries"] == []


def test_income_is_only_what_arrived(paused):
    chain, seller, _ = paused
    index = Income(chain, seller.address)
    earned = index.view()["earned"]
    assert (earned["net"], earned["kept"], earned["last_day"]) == ("9900", "9900", "9900") and chain.balance(seller.address) == 9_900
    with pytest.raises(ChainError, match="paused"):
        settlement.collect(chain, seller.address)
    issuer(chain, "unpause")
    chain.w3.provider.make_request("evm_increaseTime", [DAY + 60])
    settlement.collect(chain, seller.address)
    earned = index.view()["earned"]
    assert (earned["net"], earned["kept"]) == ("19800", "0") and chain.balance(seller.address) == 19_800
    assert earned["last_day"] == "9900", "it counts for the day on which it came"
    assert earned == Income(chain, seller.address).view()["earned"]


@pytest.mark.parametrize("blocked", ["pause", "blacklist"])
def test_the_console_says_why_it_cannot_be_collected_yet(paused, blocked):
    chain, seller, _ = paused
    if blocked == "blacklist":
        issuer(chain, "unpause")
        issuer(chain, "blacklist", seller.address)
    own = SimpleNamespace(service=SimpleNamespace(chain=Chain(chain._rpc_url, replace(chain.deployment, escrow=chain.base_escrow), seller).market()))
    with pytest.raises(Refused) as refused:
        Owner.collect(own, None)
    assert (refused.value.status, refused.value.code) == (409, "still_blocked") and "领不了" in REFUSALS["still_blocked"]
    assert settlement.waiting(chain, seller.address) != []
    issuer(chain, *(("unpause",) if blocked == "pause" else ("unBlacklist", seller.address)))
    assert len(Owner.collect(own, None)["collected"]) == 1 and settlement.waiting(chain, seller.address) == []


def test_a_refund_to_the_same_address_is_no_income(paused):
    """Whoever sells and buys has both kept in one sum."""
    chain, seller, _ = paused
    index = Income(chain, chain.account.address)  # the buyer, who sold nothing yet
    assert index.view()["earned"]["kept"] == "0"
    issuer(chain, "unpause")
    other = Chain(chain._rpc_url, replace(chain.deployment, escrow=chain.base_escrow), seller).market()
    offer = ended(other, chain.account, None, amount=2_000)  # now it sells to the one it bought from
    issuer(chain, "pause")
    other.close("confirm", offer.id)
    assert index.view()["earned"]["kept"] == "1980"
    issuer(chain, "unpause")
    settlement.collect(chain)  # 10,000 back from the first order, and 1,980 earned
    earned = index.view()["earned"]
    assert (earned["net"], earned["kept"]) == ("1980", "0")


def test_the_case_says_that_a_payment_failed(paused):
    chain, seller, order = paused
    for side, me in (("buyer", chain.account.address), ("seller", seller.address)):
        case = casefile.view(chain, order, side, me)
        assert case["final"]["failed_then"] == {"buyer": "10000", "seller": "9900", "somebody else": "100"} and case["final"]["adds_up"]
        assert [e["for"] for e in case["timeline"] if e["what"] == "kept"] == ["buyer", "seller", "somebody else"]
