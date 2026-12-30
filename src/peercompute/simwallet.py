"""A SIMULATED wallet: a program of its own that alone holds the throw-away key of the buyer.

The trading hall asks it over a pipe and gets addresses and signatures, never a key. The wallet does not believe the
hall: it reads the offer and the transactions itself, looks at the chain itself, and signs a payment only after somebody
agreed to exactly what it showed. If the account or the chain is changed in between, what was shown counts no more.

One agreement to a payment covers two transactions: the allowance for exactly this amount, and the order itself, once
each. Everything that ends an order is agreed to one by one.

This is no real wallet. Whoever can read the files of this user can read the key, and the page of the hall draws the
question on behalf of the wallet, where a real one would use a window of its own.
"""

import argparse
import json
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from eth_account import Account

from . import protocol, usdc, wallet
from .budget import GAS
from .chain import UNREACHABLE, Chain, ChainError, Deployment, explain
from .local import load_or_create_key
from .protocol import CHAIN_ID, Offer, ProtocolError, StagedOffer, digest, fee_on, require_signer, sign
from .wallet import CONTRACTS, WalletError, most_charge

ELSEWHERE = 84532  # a chain the simulated wallet can be switched to, to see that nothing is signed there
# Messages that cost nothing by themselves. A confirmation costs money and needs an order this account has paid.
FREE = ("InferenceRequest", "StreamRequest", "SlotRequest", "QuoteRequest", "ResultFetch", "StreamRead", "StreamStop", "PriceBid")
OFFERS = {"PeerComputeEscrow": Offer, "PeerComputeMarket": Offer, "PeerComputeNodeMarket": Offer,
          "PeerComputeMetered": protocol.MeteredOffer, "PeerComputeStaged": StagedOffer}
KEEP = 120  # seconds somebody has for an answer
GOOD = 60  # and seconds an agreement stays good after that


@dataclass
class Plan:
    """Something somebody is asked to agree to. `shown` is all that the page gets to see of it."""

    kind: str  # pay or end
    order: str
    offer: object = None
    said: wallet.Meaning | None = None
    shown: dict = field(default_factory=dict)
    state: str = "waiting"  # waiting, agreed, refused, changed or used
    until: float = 0
    patience: float = KEEP
    covered: dict = field(default_factory=dict)  # action -> most gas of the transaction signed for it
    id: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    mark: str = ""  # new whenever something else is shown; an agreement names it


class SimulatedWallet:
    def __init__(self, keys: list, rpc: str, deployment: Deployment, patience: float = KEEP):
        self._keys, self.deployment, self.patience = keys, deployment, patience
        self.current, self.chain_id = 0, CHAIN_ID
        self.plans: dict[str, Plan] = {}
        self._first = Chain(rpc, deployment, keys[0])  # checks the chain, the coin and the contract

    # -- what the hall may ask ----------------------------------------------------------------------
    def hello(self) -> dict:
        return {"address": self._keys[0].address}

    def view(self) -> dict:
        self._tidy()
        waiting = next((p for p in self.plans.values() if p.state in ("waiting", "changed")), None)
        return {"simulated": True, "account": self.current, "accounts": [k.address for k in self._keys],
                "chain_id": self.chain_id, "chains": [CHAIN_ID, ELSEWHERE],
                "pending": waiting and {"id": waiting.id, "mark": waiting.mark, "state": waiting.state,
                                        "answer_by": int(waiting.until), **waiting.shown}}

    def pay(self, offer: dict, patience: float | None = None) -> dict:
        """Ask for the agreement to pay one order. Again for the same order: the same question."""
        self._ready()
        if (kind := next((OFFERS[CONTRACTS[f][0]] for f in CONTRACTS if getattr(self.deployment, f) == offer["escrow"]), None)) is None:
            raise WalletError("the order belongs to a contract that is not configured")
        made = kind.model_validate(offer)
        order = digest(made.quote, made.escrow)
        self._tidy()
        for plan in self.plans.values():
            if (plan.kind, plan.order) == ("pay", order) and plan.state in ("waiting", "agreed", "changed"):
                return {"plan": plan.id}
        return self._new(Plan("pay", order, offer=made, patience=min(patience or self.patience, self.patience)))

    def sign_transaction(self, tx: dict) -> dict:
        """The signed transaction, or the plan somebody has to agree to first."""
        self._ready()
        said = wallet.read(tx, self.deployment)
        if said.sender != self._keys[0].address:
            raise WalletError("the transaction is of another account")
        self._tidy()
        if said.action == "approve" and said.amount == 0:  # takes an allowance back; asked for nothing else to burn gas on
            if not self._contract(said.escrow).allowance():
                raise WalletError("there is no allowance to take back")
            return self._signed(tx)
        if said.action in ("approve", "fund"):
            for plan in self.plans.values():
                if plan.kind == "pay" and plan.state == "agreed" and self._covers(plan, said):
                    plan.covered[said.action] = said.most_gas
                    if said.action == "fund":
                        plan.state = "used"
                    return self._signed(tx)
            raise WalletError("nobody agreed to this payment in the wallet")
        for plan in self.plans.values():
            if plan.kind == "end" and plan.state in ("waiting", "changed", "agreed") and self._same(plan.said, said):
                if plan.state != "agreed":
                    return {"plan": plan.id}
                if said.most_gas <= int(plan.shown["most_gas"]):
                    plan.state = "used"
                    return self._signed(tx)
        return self._new(Plan("end", said.order_id, said=said, patience=self.patience))

    def sign_message(self, name: str, fields: dict, escrow: str) -> dict:
        self._ready()
        if name not in (*FREE, "Progress") or escrow not in [getattr(self.deployment, f) for f in CONTRACTS]:
            raise WalletError("the wallet does not sign such a message")
        message = getattr(protocol, name).model_validate(fields)
        if name == "Progress":
            order = self._contract(escrow).order(message.orderId)
            if order.buyer != self._keys[0].address or order.state != "Funded":
                raise WalletError("the confirmation is for no open order of this account")
        return {"signature": sign(message, escrow, self._keys[0])}

    def status(self, id: str) -> dict:
        self._tidy()
        plan = self.plans.get(id)
        return {"state": plan.state if plan else "gone"}

    def drop(self, order: str) -> dict:
        """The hall gave this order up: an agreement to pay it counts no more."""
        for plan in [p for p in self.plans.values() if (p.kind, p.order) == ("pay", order)]:
            del self.plans[plan.id]
        return {}

    # -- what the person in front of it does --------------------------------------------------------
    def decide(self, id: str, mark: str, agreed: bool) -> dict:
        plan = self.plans.get(id)
        if plan is None or plan.state not in ("waiting", "changed"):
            raise WalletError("the wallet no longer asks this")
        if not agreed:
            plan.state = "refused"
            return {}
        self._ready()
        if plan.state != "waiting" or plan.mark != mark:
            raise WalletError("the wallet shows something else now; look again")
        before = plan.shown
        self._look(plan)  # everything once more: time has passed since it was drawn
        if int(plan.shown["most_gas"]) <= int(before["most_gas"]):
            plan.shown["most_gas"] = before["most_gas"]  # what gas costs always moves; only more of it is news
        if plan.shown != before:
            plan.mark = secrets.token_urlsafe(9)
            raise WalletError("the wallet shows something else now; look again")
        plan.state, plan.until = "agreed", time.time() + GOOD
        return {}

    def switch(self, account: int | None = None, chain: int | None = None) -> dict:
        """Another account or chain. Whatever was shown or agreed to before counts no more."""
        if account is not None:
            self._keys[account]
            self.current = account
        if chain is not None:
            if chain not in (CHAIN_ID, ELSEWHERE):
                raise WalletError("no such chain")
            self.chain_id = chain
        for plan in self.plans.values():
            if plan.state in ("waiting", "agreed"):
                plan.state = "changed"
        return {}

    def again(self, id: str) -> dict:
        """After a change: look at everything anew. It has to be agreed to anew, too."""
        plan = self.plans.get(id)
        if plan is None or plan.state != "changed":
            raise WalletError("the wallet no longer asks this")
        self._ready()
        self._look(plan)
        plan.covered.clear()
        plan.state, plan.mark = "waiting", secrets.token_urlsafe(9)
        return {}

    # -- inside -------------------------------------------------------------------------------------
    def _ready(self) -> None:
        if self.current != 0:
            raise WalletError("the wallet is switched to another account")
        if self.chain_id != CHAIN_ID:
            raise WalletError("the wallet is switched to another chain")

    def _tidy(self) -> None:
        for plan in [p for p in self.plans.values() if p.until < time.time()]:
            del self.plans[plan.id]

    def _new(self, plan: Plan) -> dict:
        self._look(plan)
        plan.until = time.time() + plan.patience
        if plan.kind == "pay":
            plan.until = min(plan.until, plan.offer.quote.expiresAt)
        plan.mark, self.plans[plan.id] = secrets.token_urlsafe(9), plan
        return {"plan": plan.id}

    def _signed(self, tx: dict) -> dict:
        self._first.require_same_chain()
        return {"raw": "0x" + bytes(self._keys[0].sign_transaction(tx).raw_transaction).hex()}

    def _contract(self, escrow: str) -> Chain:
        found = self._first.settling(escrow) or self._first.metered_by(escrow)
        if found is None:
            raise WalletError("the order belongs to a contract that is not configured")
        return found

    @staticmethod
    def _same(a: wallet.Meaning, b: wallet.Meaning) -> bool:
        return all(getattr(a, k) == getattr(b, k) for k in ("action", "contract", "order_id", "counted", "note", "digest"))

    @staticmethod
    def _covers(plan: Plan, said: wallet.Meaning) -> bool:
        fits = said.amount == int(plan.shown["amount"]) and said.escrow == plan.shown["escrow"] and said.action not in plan.covered
        return (fits and (said.action == "approve" or said.order_id == plan.order)
                and sum(plan.covered.values()) + said.most_gas <= int(plan.shown["most_gas"]))

    def _look(self, plan: Plan) -> None:
        plan.shown = self._payment(plan.offer) if plan.kind == "pay" else self._ending(plan.said)

    def _common(self, contract: Chain, order: str, most_gas: int) -> dict:
        contract.require_same_chain()
        coin = contract.asset
        return {"account_address": self._keys[0].address, "order": order, "escrow": contract.deployment.escrow, "coin": coin.view(),
                "fee_bps": contract.fee_bps, "maintenance": contract.fee_bps and self.deployment.maintenance or None,
                "most_gas": str(most_gas)}

    def _payment(self, offer) -> dict:
        """Read from the offer the seller signed, and from the chain. Nothing here is taken from what the hall says."""
        quote, me = offer.quote, self._keys[0].address
        contract = self._contract(offer.escrow)
        require_signer(quote, offer.escrow, offer.signature, quote.seller)
        for wrong, reason in ((offer.chain_id != CHAIN_ID, "the offer is for another chain"), (quote.buyer != me, "the offer is for another account"),
                              (quote.token != self.deployment.token, "the offer is in another coin"), (quote.seller == me, "the seller is the buyer"),
                              (quote.expiresAt <= contract.now(), "InvalidQuote: the quote has expired")):
            if wrong:
                raise WalletError(reason)
        by_use = not isinstance(offer, Offer)
        amount = usdc.whole(most_charge(quote) if by_use else quote.amount)
        order = digest(quote, offer.escrow)
        if contract.order(order).state != "None":
            raise WalletError("this order was paid already")
        if (held := contract.balance(me)) < amount:
            raise WalletError(f"insufficient balance: have {held}, need {amount}")
        # Twice the estimate at the price of now, so that a price that moves a little does not stop the payment half way.
        price = contract.w3.eth.gas_price
        most_gas = 2 * (GAS["approve"] + GAS["fund"]) * max(price, 1)
        if contract.w3.eth.get_balance(me) < most_gas:
            raise WalletError("insufficient funds for gas")
        fee = fee_on(amount, contract.fee_bps)
        # Not here: balances and times, which change by themselves. The rest has to stay as it was shown.
        return {"kind": "pay", **self._common(contract, order, most_gas),
                "seller": quote.seller, "amount": str(amount), "by_use": by_use, "most_fee": str(fee), "seller_most": str(amount - fee),
                "back_if_not_delivered": str(amount), "back_if_rejected": None if by_use else str(amount - amount // 2),
                "expires_at": quote.expiresAt, "delivery_window": quote.deliveryWindow, "review_window": quote.reviewWindow}

    def _ending(self, said: wallet.Meaning) -> dict:
        if said.action == "note":
            return {"kind": "note", "note": said.note, "digest": said.digest, "account_address": said.sender, "order": said.order_id,
                    "escrow": said.escrow, "most_gas": str(2 * said.most_gas)}
        contract = self._contract(said.escrow)
        if said.action == "withdraw":
            if not (due := contract.owed(said.sender)):
                raise WalletError("nothing is kept for this account")
            return {"kind": "withdraw", **self._common(contract, None, 2 * said.most_gas), "back": str(due)}
        back, seller, fee = split(contract, said)
        return {"kind": said.action, **self._common(contract, said.order_id, 2 * said.most_gas), "seller": contract.order(said.order_id).seller,
                "counted": said.counted, "back": str(back), "seller_net": str(seller), "fee": str(fee)}


def split(contract: Chain, said: wallet.Meaning) -> tuple[int, int, int]:
    """Who gets what from an order that ends this way, by the numbers in the contract: buyer, seller, maintenance."""
    raw = tuple(contract.escrow.functions.getOrder(said.order_id).call())
    amount = raw[2]
    if said.action == "refund":
        gross = 0
    elif len(raw) == 8:
        gross = amount // 2 if said.action == "reject" else amount
    else:
        price = lambda asked, wrote: contract.escrow.functions.chargeFor(raw[8], raw[9], asked, wrote).call()  # noqa: E731
        gross = price(raw[12], raw[13])
        if said.action in ("reject", "dispute"):
            agreed = price(*(said.counted or raw[15:17]))
            gross = agreed + (gross - agreed) // 2
    fee = fee_on(gross, contract.fee_bps)
    return amount - gross, gross - fee, fee


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--deployment", type=Path, required=True)
    parser.add_argument("--patience", type=float, default=KEEP, help="seconds somebody has for an answer")
    options = parser.parse_args()
    allowed = {"hello", "view", "pay", "sign_transaction", "sign_message", "status", "drop", "decide", "switch", "again"}
    held, out = None, sys.stdout
    for line in sys.stdin:  # ends with the program that started it
        try:
            asked = json.loads(line)
            if held is None:  # the address of the chain may contain an access key, so it does not stand on the command line
                keys = [load_or_create_key(options.home), Account.create()]  # the second is there to be the wrong one
                held = SimulatedWallet(keys, asked.pop("rpc"), Deployment.load(options.deployment), options.patience)
            if (name := asked.pop("do")) not in allowed:
                raise WalletError("the wallet cannot do that")
            answer = {"ok": getattr(held, name)(**asked)}
        except (WalletError, ChainError, ProtocolError, usdc.AssetError) as error:
            answer = {"error": str(error)}
        except UNREACHABLE as error:
            answer = {"error": explain(error)}
        except Exception as error:  # never the content: it may be a message somebody else wrote
            answer = {"error": f"the wallet could not read this: {type(error).__name__}"}
        out.write(json.dumps(answer) + "\n")
        out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
