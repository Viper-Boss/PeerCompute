"""The simulated wallet: it holds the key, reads for itself what it signs, and signs a payment only after a yes to it."""

import json
import threading
import time

import httpx
import pytest
from conftest import PRICE, START
from fastapi.testclient import TestClient
from test_api import world  # noqa: F401
from test_hall import BASE, KEY, PORT, Page
from test_market import fair  # noqa: F401

from peercompute import devchain, disputes, wallet, webui
from peercompute.chain import Chain, NotSigned, Undecided
from peercompute.hall import Hall, hall_app
from peercompute.local import load_or_create_key
from peercompute.protocol import Progress, ResultFetch, digest, sign
from peercompute.simwallet import ELSEWHERE, split
from peercompute.wallet import WalletAccount, WalletError


class Shop(Page):
    """The page of a hall that has no key."""

    def __init__(self, fair, patience=None):
        file = fair.tmp / "deployment-for-the-wallet.json"
        fair.deployment.save(file)
        self.held = WalletAccount.open(fair.home, fair.rpc, file, patience)
        self.fair = fair
        self.hall = Hall(Chain(fair.rpc, fair.deployment, self.held).market(), fair.home, client=fair.router)
        self.http = TestClient(webui.protect(hall_app(self.hall), PORT, KEY)[0], base_url=BASE, headers={webui.KEY_HEADER: KEY})

    def close(self):
        self.hall.close()
        self.held.close()

    def asked(self, state="waiting"):
        return until(lambda: (p := self.get("wallet")["wallet"]["pending"]) and p["state"] == state and p)

    def decide(self, agreed=True, status=200, **changes):
        p = self.asked()
        return self.post("wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": agreed, **changes}, status)

    def begin(self, **changes):
        draft = self.quote()
        self.post(f"quotes/{draft['id']}/pay", self.wanted(**changes))
        return draft

    def over(self, draft):
        return until(lambda: (d := self.get(f"quotes/{draft['id']}"))["state"] == "failed" and d)

    def untouched(self):
        """Nothing of an order that was not paid is left."""
        f = self.fair
        assert f.chain.balance(self.held.address) == self.before and f.chain.allowance() == 0
        assert not list((f.home / "orders").glob("0x*.json"))


def until(look, seconds=20):
    stop = time.monotonic() + seconds
    while not (found := look()):
        assert time.monotonic() < stop, "it did not happen"
        time.sleep(0.05)
    return found


@pytest.fixture
def shop(fair):  # noqa: F811
    fair.alice.publish()
    made = Shop(fair)
    made.before = fair.chain.balance(made.held.address)
    yield made
    made.close()


def test_the_hall_has_no_key(shop):
    assert not hasattr(shop.held, "key") and not hasattr(shop.held, "_private_key")
    secret = (shop.fair.home / "test-key").read_text().strip().removeprefix("0x")
    order = shop.begin()
    said = json.dumps(shop.get("wallet"))
    assert secret not in said and shop.held.address in said
    assert shop.held.address == shop.fair.chain.account.address
    shop.decide(False)
    shop.over(order)


def test_a_payment_is_shown_in_full_and_signed_once(shop):
    draft = shop.begin()
    p = shop.asked()
    quote = shop.hall._drafts[draft["id"]].offer.quote
    fee = PRICE // 100
    assert (p["kind"], p["amount"], p["most_fee"], p["seller_most"]) == ("pay", str(PRICE), str(fee), str(PRICE - fee))
    assert (p["back_if_not_delivered"], p["back_if_rejected"]) == (str(PRICE), str(PRICE - PRICE // 2))
    assert (p["seller"], p["account_address"], p["escrow"]) == (quote.seller, quote.buyer, shop.hall._drafts[draft["id"]].offer.escrow)
    assert p["order"] == digest(quote, p["escrow"]) and p["coin"]["simulated"] and int(p["most_gas"]) > 0
    # Nothing has happened yet, and nothing is written.
    shop.untouched()
    shop.decide()
    shop.wait(p["order"])
    chain = shop.fair.chain
    assert chain.balance(quote.buyer) == shop.before - PRICE and chain.allowance() == 0
    approvals = chain.token.events.Approval.get_logs(argument_filters={"owner": quote.buyer}, from_block=0)
    assert [a["args"]["value"] for a in approvals][-1:] == [PRICE]  # exactly this order, never more
    used = [chain.w3.eth.get_transaction_receipt(t) for t in {a["transactionHash"].hex() for a in approvals[-1:]}
            | {chain.settling(p["escrow"]).find_fund_tx(p["order"])}]
    assert sum(r["gasUsed"] * r["effectiveGasPrice"] for r in used) <= int(p["most_gas"])
    assert shop.get("wallet")["wallet"]["pending"] is None
    # The same yes pays nothing else.
    shop.post("wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": True}, 409)


def test_a_no_leaves_nothing(shop):
    for _ in range(2):  # and the seat is free again for the next try
        draft = shop.begin()
        shop.decide(False)
        assert "拒绝" in shop.over(draft)["trouble"]["message"]
        shop.untouched()


def test_no_answer_is_a_no(fair):  # noqa: F811
    fair.alice.publish()
    shop = Shop(fair, patience=1)
    shop.before = fair.chain.balance(shop.held.address)
    try:
        assert "没有人确认" in shop.over(shop.begin())["trouble"]["message"]
        shop.untouched()
        assert shop.get("wallet")["wallet"]["pending"] is None
    finally:
        shop.close()


@pytest.mark.parametrize("change", [{"account": 1}, {"chain": ELSEWHERE}])
def test_after_a_change_everything_is_shown_and_agreed_to_again(shop, change):
    draft = shop.begin()
    old = shop.asked()
    back = {"account": 0} if "account" in change else {"chain": 31337}
    shop.post("wallet/switch", change)
    p = shop.asked("changed")
    shop.post("wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": True}, 409)
    shop.post("wallet/again", {"id": p["id"]}, 409)  # not while it is the wrong one
    shop.post("wallet/switch", back)
    assert shop.get("wallet")["wallet"]["pending"]["state"] == "changed"  # going back is no agreement
    shop.post("wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": True}, 409)
    shop.untouched()
    shop.post("wallet/again", {"id": p["id"]})
    new = shop.asked()
    assert new["mark"] != old["mark"] and new["amount"] == old["amount"]
    shop.post("wallet/decide", {"id": p["id"], "mark": old["mark"], "agreed": True}, 409)  # what the page drew before
    shop.decide()
    shop.wait(new["order"])
    assert shop.hall._drafts[draft["id"]].state == "paid"


@pytest.mark.parametrize("moment", ["before the allowance", "before the payment"])
def test_a_change_after_the_yes(shop, monkeypatch, moment):
    """Agreed, and then the account is changed before the hall has sent everything."""
    real, count = WalletAccount.sign_transaction, []

    def sign_(self, tx):
        said = wallet.read(tx, shop.fair.deployment)
        if (said.action == "approve" and said.amount) if moment == "before the allowance" else said.action == "fund":
            count.append(said.action)
            self.switch(account=1)
        return real(self, tx)

    monkeypatch.setattr(WalletAccount, "sign_transaction", sign_)
    draft = shop.begin()
    chain = shop.fair.chain
    pays = chain.settling(shop.hall._drafts[draft["id"]].offer.escrow)
    shop.decide()
    said = shop.over(draft)
    assert count and "另一个账户" in said["trouble"]["message"]
    assert chain.balance(shop.held.address) == shop.before and not list((shop.fair.home / "orders").glob("0x*.json"))
    assert pays.order(draft["order"]).state == "None"
    monkeypatch.setattr(WalletAccount, "sign_transaction", real)
    shop.post("wallet/switch", {"account": 0})
    assert shop.get("wallet")["wallet"]["pending"] is None  # the hall gave it up, so the wallet asks no more
    # An allowance could not be taken back by the wrong account. The next order does it first, even if it gets a no.
    # With another seller: nobody could sign for giving the first one's seat back, so it is kept until it ends by itself.
    shop.fair.alice = shop.fair.bob
    shop.fair.bob.publish()
    second = shop.begin(amount=str(PRICE - 1))
    shop.decide(False)
    shop.over(second)
    assert pays.allowance() == 0


@pytest.mark.parametrize("action", ["confirm", "reject"])
def test_the_end_of_an_order_is_asked_for_with_its_sums(shop, action):
    draft = shop.begin()
    shop.decide()
    shop.wait(draft["order"])
    fair, chain = shop.fair, shop.fair.chain  # noqa: F811
    sums = lambda: [chain.balance(a) for a in (shop.held.address, fair.alice.address, fair.deployment.maintenance)]  # noqa: E731
    before = sums()
    done = threading.Thread(target=lambda: shop.act(draft["order"], action))
    done.start()
    p = shop.asked()
    assert (p["kind"], p["order"]) == (action, draft["order"]) and sums() == before
    shop.decide()
    done.join(20)
    assert [str(b - a) for a, b in zip(before, sums(), strict=True)] == [p["back"], p["seller_net"], p["fee"]]


def test_a_no_to_an_end_changes_nothing(shop):
    draft = shop.begin()
    shop.decide()
    shop.wait(draft["order"])
    said = []
    done = threading.Thread(target=lambda: said.append(shop.act(draft["order"], "reject", 409)))
    done.start()
    shop.decide(False)
    done.join(20)
    assert "拒绝" in said[0]["message"] and shop.get("orders/" + draft["order"])["state"] == "Delivered"


def test_what_the_hall_cannot_have_signed(shop):
    held, fair = shop.held, shop.fair  # noqa: F811
    chain = shop.hall.chain
    for make in (lambda: wallet.build(chain, "approve", PRICE), lambda: wallet.build(chain, "approve", 2**256 - 1)):
        with pytest.raises(WalletError, match="nobody agreed"):
            held.sign_transaction(make())
    with pytest.raises(WalletError, match="no allowance"):
        held.sign_transaction(wallet.build(chain, "approve", 0))
    # An agreement to one order is none to another sum, and an allowance is given once.
    draft = shop.quote()
    offer = shop.hall._drafts[draft["id"]].offer
    pays = chain.settling(offer.escrow)
    waiting = threading.Thread(target=lambda: held.agree(offer))
    waiting.start()
    shop.decide()
    waiting.join(10)
    with pytest.raises(WalletError, match="nobody agreed"):
        held.sign_transaction(wallet.build(pays, "approve", PRICE + 1))
    held.sign_transaction(wallet.build(pays, "approve", PRICE))
    with pytest.raises(WalletError, match="nobody agreed"):
        held.sign_transaction(wallet.build(pays, "approve", PRICE))
    held.drop(draft["order"])
    # Messages: only those of this market, only for its contracts, and no confirmation for an order that is not open.
    me = {"orderId": "0x" + "11" * 32}
    assert sign(ResultFetch(**me, issuedAt=1), offer.escrow, held) == sign(ResultFetch(**me, issuedAt=1), offer.escrow, fair.chain.account)
    with pytest.raises(WalletError, match="does not sign"):
        sign(offer.quote, offer.escrow, held)
    with pytest.raises(WalletError, match="does not sign"):
        held._ask("sign_message", name="ResultFetch", fields={**me, "issuedAt": 1}, escrow=fair.alice.address)
    fields = {k: "0x" + "22" * 32 if f.metadata and "Hash" in k or "igest" in k else 1 for k, f in Progress.model_fields.items()} | me
    with pytest.raises(WalletError, match="no open order"):
        held._ask("sign_message", name="Progress", fields=fields, escrow=chain.staged().deployment.escrow)
    with pytest.raises(WalletError, match="cannot do that"):
        held._ask("_signed", tx={})


def test_a_manipulated_offer_is_not_even_shown(shop):
    offer = shop.hall._drafts[shop.quote()["id"]].offer
    for changed in (offer.quote.model_copy(update={"amount": 1}), offer.quote.model_copy(update={"token": offer.quote.seller}),
                    offer.quote.model_copy(update={"buyer": offer.quote.seller})):
        with pytest.raises(WalletError):
            shop.held.agree(offer.model_copy(update={"quote": changed}))
    with pytest.raises(WalletError, match="not configured"):
        shop.held.agree(offer.model_copy(update={"escrow": offer.quote.seller}))
    assert shop.get("wallet")["wallet"]["pending"] is None


def test_a_wallet_that_is_gone(shop):
    shop.held._process.kill()
    shop.held._process.wait(5)
    with pytest.raises(WalletError, match="gone"):
        shop.held.view()


def test_a_plain_key_is_asked_nothing(fair):  # noqa: F811
    wallet.agree(fair.chain, None, fair.home / "orders" / ".lock")
    wallet.take_back(fair.chain, fair.home / "orders" / ".lock")


# -- paid by use ------------------------------------------------------------------------------------
@pytest.mark.parametrize("agreed", [True, False])
def test_a_stream_is_agreed_to_once_with_its_maximum(world, agreed):  # noqa: F811
    w = world()
    account = load_or_create_key(w.tmp / "buyer")
    devchain.faucet(w.rpc, w.deployment, account.address, START)
    w.deployment.save(file := w.tmp / "deployment.json")
    held = WalletAccount.open(w.tmp / "buyer", w.rpc, file)
    chain = Chain(w.rpc, w.deployment, held).market()
    hall = Hall(chain, w.tmp / "buyer", client=httpx.Client(trust_env=False))
    contract = (chain.staged if w.rule == "staged" else chain.metered)()
    client = TestClient(webui.protect(hall_app(hall), PORT, KEY)[0], base_url=BASE, headers={webui.KEY_HEADER: KEY})

    def said(method, path, body=None):
        response = client.request(method, "/api/" + path, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    ask = lambda: until(lambda: said("GET", "wallet")["wallet"]["pending"])  # noqa: E731
    sums = lambda: [chain.balance(a) for a in (held.address, w.seller, w.deployment.maintenance)]  # noqa: E731
    try:
        [row] = said("POST", "pick", {})["rows"]
        said("POST", "streams", {"key": "0123456789abcdef", "listing": row["node"], "prompt": "hello", "max_chars": 100, "max_spend": "40500",
                                 "step": row["metered"].get("step", 0), "agreed": True})
        p = ask()
        assert (p["kind"], p["by_use"], p["amount"], p["most_fee"]) == ("pay", True, "40500", "405")
        assert chain.balance(held.address) == START and contract.order(p["order"]).state == "None"
        said("POST", "wallet/decide", {"id": p["id"], "mark": p["mark"], "agreed": agreed})
        now = until(lambda: (n := said("GET", "streams/request/0123456789abcdef"))["over"] and n)
        if not agreed:
            assert "拒绝" in json.dumps(now, ensure_ascii=False) and said("GET", "streams")["orders"] == []
            assert chain.balance(held.address) == START and contract.allowance() == 0 and w.backend.calls == 0
            return
        # Whatever was confirmed on the way was signed without another question, for this order only.
        assert contract.allowance() == 0 and said("GET", "wallet")["wallet"]["pending"] is None
        way = "confirm" if w.rule == "metered" else "reject"
        body = {"agreed": True, **({"cost": now["view"]["cost"]} if way == "confirm" else {})}
        before, done = sums(), threading.Thread(target=lambda: said("POST", f"streams/{p['order']}/{way}", body))
        done.start()
        end = ask()
        assert end["kind"] == way
        said("POST", "wallet/decide", {"id": end["id"], "mark": end["mark"], "agreed": True})
        done.join(20)
        assert [str(b - a) for a, b in zip(before, sums(), strict=True)] == [end["back"], end["seller_net"], end["fee"]]
    finally:
        hall.close()
        held.close()


def test_the_sums_of_a_dispute(world):  # noqa: F811
    """The buyer counted less: what the wallet shows is what the contract does."""
    w = world()
    buyer = w.buyer()
    stream = w.buy(buyer)
    buyer._start(stream)
    until(lambda: buyer.chain.order(stream.order_id).state == "Delivered")
    chain, order = buyer.chain, buyer.chain.order(stream.order_id)
    said = wallet.read(wallet.build(chain, "dispute", stream.order_id, order.input_units, order.output_units - 1), w.deployment)
    expected = split(chain, said)
    sums = lambda: [chain.balance(a) for a in (chain.account.address, w.seller, w.deployment.maintenance)]  # noqa: E731
    before = sums()
    chain.dispute(stream.order_id, order.input_units, order.output_units - 1)
    assert tuple(b - a for a, b in zip(before, sums(), strict=True)) == expected and expected[0] > 0


def test_an_entry_in_the_register_is_shown_as_one(fair):  # noqa: F811
    register = disputes.Register(fair.chain)
    call = register.contract.functions.withdrawAppeal("0x" + "11" * 32, "0x" + "22" * 32)
    tx = call.build_transaction({"from": fair.chain.account.address, "nonce": 0, "chainId": 31337, "gas": 100_000})
    said = wallet.read({"type": 2, **tx}, fair.deployment)
    assert (said.action, said.note, said.order_id, said.digest) == ("note", "withdrawAppeal", "0x" + "11" * 32, "0x" + "22" * 32)
    assert said.amount is None


def test_asking_again_is_no_answer(shop):
    """A hall that does not wait for the person in front of the wallet gets nothing."""
    draft = shop.begin()
    shop.decide()
    shop.wait(draft["order"])
    tx = wallet.build(shop.hall.chain, "confirm", draft["order"])
    for _ in range(3):
        with pytest.raises(Undecided):
            shop.held.sign_transaction(tx)
    shop.decide(False)
    assert shop.get("wallet")["wallet"]["pending"] is None, "the same question three times is one question"
    with pytest.raises(Undecided):
        shop.held.sign_transaction(tx)  # a no is not kept for later either: it is asked anew
    shop.decide(False)


def test_there_and_back_ends_an_agreement(shop):
    draft = shop.quote()
    offer = shop.hall._drafts[draft["id"]].offer
    pays = shop.hall.chain.settling(offer.escrow)
    waiting = threading.Thread(target=lambda: shop.held.agree(offer))
    waiting.start()
    shop.asked()
    with pytest.raises(WalletError, match="nobody agreed"):  # shown is not agreed
        shop.held.sign_transaction(wallet.build(pays, "approve", PRICE))
    shop.decide()
    waiting.join(10)
    shop.held.switch(account=1)
    shop.held.switch(account=0)
    with pytest.raises(WalletError, match="nobody agreed"):
        shop.held.sign_transaction(wallet.build(pays, "approve", PRICE))
    shop.held.drop(draft["order"])


def test_an_old_allowance_goes_before_the_next_order(shop):
    """For example from a version that signed by itself. The order then gets exactly its own sum."""
    draft = shop.quote()
    pays = shop.fair.chain.settling(shop.hall._drafts[draft["id"]].offer.escrow)
    pays.approve(5 * PRICE)
    shop.post(f"quotes/{draft['id']}/pay", shop.wanted())
    shop.decide()
    shop.wait(draft["order"])
    assert pays.allowance() == 0


def test_a_question_from_before_a_break_is_over(shop):
    """As offline.py does it: nobody may sign any more, and the check has the wallet forget before it opens the door again."""
    def closed():
        raise NotSigned("begun before the connection was checked; nothing was signed")

    draft = shop.begin()
    old = shop.asked()
    shop.held.allowed = closed
    assert shop.over(draft)["trouble"]["error"] == "interrupted", "it does not wait until nobody can answer any more"
    shop.held.forget()
    del shop.held.allowed
    assert shop.get("wallet")["wallet"]["pending"] is None
    assert "error" in shop.post("wallet/decide", {"id": old["id"], "mark": old["mark"], "agreed": True}, 409)
    shop.untouched()


def test_an_agreement_from_before_a_break_counts_no_more(shop):
    draft = shop.begin()
    shop.decide()
    shop.wait(draft["order"])
    tx = wallet.build(shop.hall.chain, "confirm", draft["order"])
    with pytest.raises(Undecided):
        shop.held.sign_transaction(tx)
    shop.decide()  # and the line breaks before it is signed
    shop.held.forget()
    assert shop.get("wallet")["wallet"]["pending"] is None
    with pytest.raises(Undecided):
        shop.held.sign_transaction(tx)  # asked anew
    shop.decide()
    assert shop.held.sign_transaction(tx).raw_transaction, "after a new yes"
