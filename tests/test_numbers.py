"""Two programs use one wallet: neither takes the other's transaction number or allowance, and what goes wrong is called by its name.

Shown elsewhere and not repeated here: several contracts in one program (test_payment_states.py::
test_two_contracts_do_not_use_the_same_transaction_number, ::test_requests_at_the_same_time_do_not_stop_each_other), one question from
two halls on one folder (::test_two_programs_do_not_sell_one_question_twice), an allowance that is being taken back (test_retry_wallet.py).
Programs of their own: test_shared_wallet.py."""

import pytest
from web3.exceptions import Web3RPCError

from peercompute import webui
from peercompute.buyer import BuyerError
from peercompute.chain import ChainError, Displaced, NodeSaid, NumberTaken, Refused, Unsure, WalletBusy, refusal


# -- the words -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("words, code", [
    ("replacement transaction underpriced", "chain_refused"), ("max fee per gas is over the limit", "chain_refused"),
    ("the filter has expired", "chain_refused"), ("lengths differ", "chain_refused"), ("execution reverted: WrongState()", "state_changed"),
    ("insufficient funds for gas * price + value", "no_gas"), ("Pausable: paused", "coin_paused")])
def test_words_of_the_node_decide_nothing(words, code):
    """They were looked through for "price", "the limit" and the like, as if this program had written them."""
    error = refusal(Web3RPCError(words))
    assert isinstance(error, NodeSaid) and webui.explain(error).code == code
    wrapped = BuyerError(f"token approval succeeded, but the last check failed: {error}")
    wrapped.__cause__ = error
    assert webui.explain(wrapped).code == "approved_only"


def test_four_ways_not_to_pay_have_four_names():
    assert webui.explain(BuyerError("price 5 is not the listed one")).code == "bad_price", "only what this program found out itself"
    assert webui.explain(Unsure("no answer")).unsure
    assert webui.explain(refusal(ConnectionError("gone"))).code == "chain" and not isinstance(refusal(ConnectionError("gone")), NodeSaid)
    for error in (NumberTaken(), Displaced(), WalletBusy()):
        said = webui.explain(error)
        assert isinstance(error, Refused) and isinstance(error, ChainError)
        assert (said.code, said.status, said.unsure) == (error.code, 409, False)
        assert "钱包" in said.message and "没有付款" not in said.message, "it may be about an order that is paid"
        paid = {"state": "authorised_unpaid", "code": error.code, "next": "order_again"}
        words, code = webui.of_payment(paid, said)
        assert code == error.code and "这一单没有付款" in words and "报价没有问题" in words
        assert webui.of_payment(paid | {"state": "confirmed"}, said)[0] == said.message
