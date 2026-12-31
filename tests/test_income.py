"""What the seller's page says about income agrees with the balance, and what is still open is never called income."""

import pytest
from conftest import PRICE
from metered_world import make_world
from test_hall import Page
from test_market import FEE, NET, fair  # noqa: F401

from peercompute import devchain
from peercompute.income import DAY, Income


def send(fair, method, *values):
    return fair.chain.w3.provider.make_request(method, list(values))["result"]


def bought(fair, seller):
    [row] = [e for e in fair.board()[0] if e.seller == seller.address and e.state == "active"]
    return fair.buy(row)


def test_income_is_what_arrived_and_the_rest_is_only_waiting(fair):
    for seller in (fair.alice, fair.bob):
        seller.publish()
    index, start = Income(fair.alice.chain, fair.alice.address), fair.chain.balance(fair.alice.address)
    nothing = index.view()
    assert (nothing["earned"]["net"], nothing["waiting"]["orders"], nothing["working"]["orders"]) == ("0", 0, 0)
    made = []
    for action in ("confirm", "reject", None):
        made.append(order := bought(fair, fair.alice))
        fair.buyer.collect(order)
        if action:
            fair.chain.close(action, order.order_id)
    bought(fair, fair.bob)  # of somebody else
    last = bought(fair, fair.alice)
    said = index.view()
    earned = said["earned"]
    assert (earned["orders"], earned["rejected"], earned["refunded"]) == (1, 1, 0)
    assert int(earned["net"]) == fair.chain.balance(fair.alice.address) - start == NET + 123_750 == int(earned["last_day"])
    assert int(earned["fee"]) == fair.chain.balance(fair.chain.maintenance) == FEE + 1250
    assert said["waiting"] == {"orders": 1, "net": str(NET), "claim_from": fair.chain.order(made[2].order_id).review_by}
    assert said["working"] == {"orders": 1, "at_most": str(NET)}
    # a day later nothing of it is of today; the overdue order goes back and earns nothing
    fair.advance(DAY + 5)
    fair.chain.close("refund", last.order_id)
    later = index.view()
    assert later["earned"] == earned | {"refunded": 1, "last_day": "0"} and later["working"] == {"orders": 0, "at_most": "0"}
    anew = Income(fair.alice.chain, fair.alice.address).view()
    when = ("block", "as_of")  # a second may have passed, and with it a block
    assert {k: v for k, v in later.items() if k not in when} == {k: v for k, v in anew.items() if k not in when}, "read in one go it is the same"


def test_income_goes_back_when_blocks_are_replaced(fair):
    fair.alice.publish()
    index, order = Income(fair.alice.chain, fair.alice.address), bought(fair, fair.alice)
    fair.buyer.collect(order)
    before, snapshot = index.view(), send(fair, "evm_snapshot")
    fair.chain.close("confirm", order.order_id)
    assert index.view()["earned"]["net"] == str(NET)
    assert send(fair, "evm_revert", snapshot)
    fair.advance(1)
    assert index.view()["earned"] == before["earned"] and index.view()["waiting"]["orders"] == 1 and index.rollbacks == 1


def test_the_buyer_sees_when_each_step_was(fair):
    page = Page(fair)
    fair.alice.publish()
    try:
        order = page.bought()
        view = page.get("orders/" + order)
        times, on_chain = view["times"], fair.chain.order(order)
        assert times["locked"] <= times["delivered"] <= on_chain.review_by == times["review_by"] and "closed" not in times
        assert times["deliver_by"] == on_chain.deliver_by
        fair.advance(20)
        page.act(order, "reject")
        closed = page.get("orders/" + order)["times"]["closed"]
        ended = fair.chain.escrow.events.Closed.get_logs(argument_filters={"orderId": order}, from_block=0)[-1]["blockNumber"]  # there may be newer ones by now
        assert closed >= times["delivered"] + 20 and closed == fair.chain.w3.eth.get_block(ended)["timestamp"]
        assert view["amount"] == str(PRICE)
    finally:
        page.hall.close()


@pytest.mark.parametrize("staged", [False, True])
def test_income_of_orders_paid_by_use_is_the_use_and_not_the_lock(rpc, tmp_path, staged):
    w = make_world(rpc, tmp_path, devchain.deploy(rpc), staged=staged)
    try:
        buyer = w.buyer()
        stream, index = buyer.run(w.buy(buyer)), Income(w.service.chain, w.seller)
        waiting = index.view()["waiting"]
        locked = w.streams.chain.order(stream.order_id).amount
        assert waiting["orders"] == 1 and 0 < int(waiting["net"]) < locked - locked // 100
        buyer.chain.close("confirm", stream.order_id)
        earned = index.view()["earned"]
        assert earned["net"] == waiting["net"] == str(w.streams.chain.balance(w.seller)) and int(earned["fee"]) == w.fees() > 0
    finally:
        w.close()
