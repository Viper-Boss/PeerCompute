"""Every order against the coins that really moved. Rebuilt from the test chain each time, in all contracts of a deployment.

The events of a contract say what an order was meant to pay. The events of the coin say what moved. This compares the
two order by order: what was locked, what each side got, the fee worked out anew, payments that failed and are kept for
their owner, and in the end the balance of the contract. It only reads, and it trusts no record of this computer.
"""

import threading
from collections import Counter, defaultdict

from .chain import Chain, ChainError, MeteredChain
from .protocol import STATES, fee_on

OPEN = ("Funded", "Delivered")
_COLLECTING = threading.Lock()  # so that of two windows the second one finds nothing left
WAYS = {"escrow": "direct", "market": "market", "node_market": "node market", "metered": "by use, direct",
        "metered_market": "by use, market", "staged": "in steps, direct", "staged_market": "in steps, market"}


def _hex(value) -> str:
    return "0x" + bytes(value).hex()


def _logs(contract: Chain) -> list[dict]:
    """Of this contract and of the coin where this contract pays or is paid, in the order they happened."""
    there, coin, address = contract.escrow, contract.token.events.Transfer, contract.deployment.escrow
    known = {part["name"] for part in there.abi if part["type"] == "event"}
    last, found = contract.height(), []
    for name in ("Funded", "Used", "Disputed", "Closed", "FeePaid", "Owed", "Withdrawn"):
        if name in known:
            found += there.events[name].get_logs(from_block=0, to_block=last)
    for way in ("from", "to"):
        found += coin.get_logs(argument_filters={way: address}, from_block=0, to_block=last)
    unique = {(e["blockNumber"], e["logIndex"]): e for e in found}  # a transfer to itself is found twice
    return [unique[k] for k in sorted(unique)]


class _Books:
    """One contract. `problems` stays empty if everything adds up."""

    def __init__(self, contract: Chain, logs: list[dict]):
        self.address, self.bps = contract.deployment.escrow, contract.fee_bps
        self.maintenance = contract.deployment.maintenance
        self.by_use = isinstance(contract, MeteredChain)
        self.problems: list[str] = []
        self.orders: dict[str, dict] = {}
        self.kept: Counter = Counter()
        self.moved: dict[str, list[dict]] = defaultdict(list)  # transaction -> transfers not explained yet
        for e in logs:
            if e["event"] == "Transfer":
                self.moved[_hex(e["transactionHash"])].append(dict(e["args"]))
        for e in logs:
            if e["event"] != "Transfer":
                getattr(self, "_" + e["event"].lower())(e["args"], _hex(e["transactionHash"]))
        for number, order in self.orders.items():
            self._judge(number, order)
        left = [t for transfers in self.moved.values() for t in transfers]
        self.gifts = sum(t["value"] for t in left if t["to"] == self.address and t["from"] != self.address)
        if any(t["from"] == self.address != t["to"] and t["value"] for t in left):
            self.problems.append("coins left the contract without an order")
        self.open = sum(o["amount"] for o in self.orders.values() if o["state"] in OPEN)

    def _took(self, tx: str, sender: str, to: str, value: int) -> bool:
        """One transfer explains one payment, never two."""
        found = {"from": sender, "to": to, "value": value}
        if found not in self.moved[tx]:
            return False
        self.moved[tx].remove(found)
        return True

    def _known(self, args) -> dict:
        number = _hex(args["orderId"])
        if number not in self.orders:
            self.problems.append(f"{number}: something happened to an order that was never paid")
            self.orders[number] = {"buyer": None, "seller": None, "amount": 0, "state": "None", "fees": [], "failed": Counter(), "ends": []}
        return self.orders[number]

    # -- one for each event -------------------------------------------------------------------------
    def _funded(self, args, tx: str) -> None:
        number = _hex(args["orderId"])
        if number in self.orders:
            self.problems.append(f"{number}: paid twice")
        self.orders[number] = {"buyer": args["buyer"], "seller": args["seller"], "amount": args["amount"], "state": "Funded",
                               "fees": [], "failed": Counter(), "ends": []}
        if not self._took(tx, args["buyer"], self.address, args["amount"]):
            self.problems.append(f"{number}: the contract did not get what it counts as locked")

    def _used(self, args, _tx: str) -> None:
        self._known(args)["charge"] = args["charge"]

    def _disputed(self, args, _tx: str) -> None:
        self._known(args)["undisputed"] = args["undisputed"]

    def _closed(self, args, tx: str) -> None:
        order = self._known(args)
        order["state"] = STATES[args["state"]]
        order["ends"].append((args["toBuyer"], args["toSeller"], tx))

    def _feepaid(self, args, _tx: str) -> None:
        self._known(args)["fees"].append((args["maintenance"], args["gross"], args["fee"]))

    def _owed(self, args, _tx: str) -> None:
        self._known(args)["failed"][args["account"]] += args["amount"]
        self.kept[args["account"]] += args["amount"]

    def _withdrawn(self, args, tx: str) -> None:
        account, amount = args["account"], args["amount"]
        if self.kept[account] != amount:
            self.problems.append(f"{account} collected {amount}, but {self.kept[account]} was kept for it")
        self.kept[account] -= amount
        if not self._took(tx, self.address, account, amount):
            self.problems.append(f"{account}: collected without a payment")

    # -- one order ----------------------------------------------------------------------------------
    def _earned(self, order: dict) -> int | None:
        """What the seller earned before the fee, by the written rules. None: the events allow no answer."""
        whole = order.get("charge") if self.by_use else order["amount"]
        if order["state"] == "Refunded":
            return 0
        if order["state"] == "Settled" or whole is None:
            return whole
        agreed = order.get("undisputed") if self.by_use else 0
        return None if agreed is None else agreed + (whole - agreed) // 2

    def _judge(self, number: str, order: dict) -> None:
        def wrong(what: str) -> None:
            self.problems.append(f"{number}: {what}")

        if order["state"] in OPEN or not order["ends"]:
            if order["fees"] or order["failed"]:
                wrong("something was paid out of an open order")
            return
        if len(order["ends"]) != 1:
            wrong("ended more than once")
        to_buyer, to_seller, tx = order["ends"][0]
        gross = self._earned(order)
        if gross is None or not 0 <= gross <= order["amount"]:
            return wrong("the end does not follow from the counts")
        fee = fee_on(gross, self.bps)
        order |= {"gross": gross, "fee": fee, "tx": tx}
        if (to_buyer, to_seller) != (order["amount"] - gross, gross - fee):
            wrong("the shares do not follow from the rules")
        if order["fees"] != ([(self.maintenance, gross, fee)] if self.bps and gross else []):
            wrong("the fee is not 1% of what was earned, once" if self.bps else "a direct order paid a fee")
        due = Counter()
        for who, amount in ((order["buyer"], to_buyer), (order["seller"], to_seller), (self.maintenance, fee)):
            due[who] += amount
            if amount and not self._took(tx, self.address, who, amount):
                if order["failed"][who] < amount:
                    wrong(f"{who} neither got {amount} nor has it kept")
                due[who] -= amount
                order["failed"][who] -= amount
                order.setdefault("kept", {})[who] = str(amount)
        if any(order["failed"].values()):
            wrong("more is kept than was due")


def check(chain: Chain) -> dict:
    """Amounts in base units, as text. `agrees` is true only if every order and every balance adds up."""
    parts, orders, problems = [], [], []
    for contract in chain.settlement_contracts():
        for _ in range(10):  # until nothing happened between the events and the balances
            logs = _logs(contract)
            held, kept = contract.balance(contract.deployment.escrow), contract.owed()
            books = _Books(contract, logs)
            each = {who: contract.owed(who) for who in books.kept}
            if _logs(contract) == logs:
                break
        else:
            raise ChainError("the contracts are too busy to compare their books with the balances; try again")
        address = contract.deployment.escrow
        way = WAYS["escrow" if address == chain.base_escrow else next(f for f in WAYS if f != "escrow" and getattr(chain.deployment, f) == address)]
        found = list(books.problems)
        if held != books.open + sum(books.kept.values()) + books.gifts:
            found.append(f"the balance {held} is not what is open and kept")
        if kept != sum(books.kept.values()) or any(each[who] != books.kept[who] for who in each):
            found.append("what the contract keeps for others is not what its events say")
        problems += [f"{way}: {p}" for p in found]
        parts.append({"contract": way, "address": address, "fee_percent": str(contract.fee_bps // 100),
                      "keeps_failed_payments": contract.keeps_payments, "orders": len(books.orders), "open": str(books.open),
                      "kept": str(kept), "sent_without_order": str(books.gifts), "balance": str(held), "agrees": not found})
        for number, o in books.orders.items():
            row = {"order": number, "contract": way, "state": o["state"], "locked": str(o["amount"])}
            if "gross" in o:
                row |= {"back_to_buyer": str(o["amount"] - o["gross"]), "seller_net": str(o["gross"] - o["fee"]),
                        "maintenance_fee": str(o["fee"]), "payments_that_failed_then": o.get("kept", {})}
            orders.append(row)
    return {"coin": chain.asset.view(), "contracts": parts, "orders": orders, "problems": problems, "agrees": not problems}


def waiting(chain: Chain, account: str) -> list[dict]:
    """Where something is kept for this account because a payment to it failed."""
    return [{"escrow": c.deployment.escrow, "amount": str(amount)} for c in chain.settlement_contracts() if (amount := c.owed(account))]


def collect(chain: Chain, account: str | None = None) -> list[dict]:
    """Have all of it sent to its owner, whoever asks. While the coin still refuses the payment, nothing changes."""
    account = account or chain.account.address
    by_address = {c.deployment.escrow: c for c in chain.settlement_contracts()}
    with _COLLECTING:
        return [{**w, "tx": by_address[w["escrow"]].collect(account)} for w in waiting(chain, account)]
