"""Rebuild the books from the chain alone, while the node leaves out events, repeats them, or changes its mind.

  uv run python scripts/rebuild_check.py [--out report.json] [--seed 24]

One program, one new local test chain, made-up accounts and worthless tokens. No model runs, and nobody is asked for an
answer: orders are paid, delivered and closed directly at the contracts, with invented texts. Prints a JSON report, and
exits with 0 only if every trial ended as expected. Less than a minute.
"""

import argparse
import json
import random
import socket
import sys
from pathlib import Path

from eth_account import Account
from eth_utils import keccak

from peercompute import devchain, rebuild
from peercompute.chain import Chain
from peercompute.config import ProviderConfig
from peercompute.disputes import Statement
from peercompute.fees import Incomplete
from peercompute.protocol import (
    CHAIN_ID,
    NOWHERE,
    UNIT,
    Binding,
    MeteredQuote,
    Offer,
    Progress,
    Quote,
    StagedQuote,
    digest,
    new_salt,
    salted_digest,
    sign,
    units,
)
from peercompute.rebuild import MONDAY, WEEK, Rebuild, look_for

WAYS = ("market", "direct", "node", "metered", "direct metered", "staged", "direct staged")
TERMS = {"model": "simulated", "revision": "none", "weights_sha256": "none", "quantization": "none", "license": "none",
         "backend": "simulated", "max_prompt_chars": 100, "max_output_tokens": 64}


class Street:
    """Many made-up buyers and sellers who trade directly at the contracts, so that a week full of orders takes seconds."""

    def __init__(self, rpc: str, buyers: int = 12, sellers: int = 6, seed: int = 24):
        self.dice, self.texts = random.Random(seed), []
        self.deployment = devchain.deploy(rpc)
        self.chain = Chain(rpc, self.deployment).market()
        self.w3 = self.chain.w3
        self.rpc("anvil_setIntervalMining", 0)  # a block for each transaction, and none in between
        self.rpc("anvil_setAutomine", True)
        self.buyers, self.sellers = ([Account.from_key(keccak(text=f"{seed} {role} {n}")) for n in range(many)]
                                     for role, many in (("buyer", buyers), ("seller", sellers)))
        self.reviewer = Account.from_key(keccak(text=f"{seed} reviewer"))
        by_use = {c.deployment.escrow: c for c in self.chain.by_use()}
        d = self.deployment
        self.contracts = dict(zip(WAYS, (self.chain, self.chain.direct(), self.chain.node_market(), by_use[d.metered_market],
                                         by_use[d.metered], by_use[d.staged_market], by_use[d.staged]), strict=True))
        for person in (*self.buyers, *self.sellers, self.reviewer):
            self.rpc("anvil_impersonateAccount", person.address)
            self.rpc("anvil_setBalance", person.address, hex(10**20))
        for buyer in self.buyers:
            self.send(self.w3.eth.accounts[0], self.chain.token.functions.mint(buyer.address, 10**12))
            for contract in self.contracts.values():
                self.send(buyer, contract.token.functions.approve(contract.deployment.escrow, 10**12))
        nodes = self.contracts["node"].nodes
        for seller in self.sellers:
            self.send(seller, nodes.functions.configure(keccak(text="card"), keccak(text="pool"), 1, b"{}"))

    def rpc(self, method: str, *params):
        said = self.w3.provider.make_request(method, list(params))
        if "error" in said:
            raise RuntimeError(f"{method}: {said['error']}")
        return said["result"]

    def send(self, who, call, mine: bool = True) -> None:
        tx = call.transact({"from": getattr(who, "address", who), "gas": 600_000})
        if mine and self.w3.eth.wait_for_transaction_receipt(tx)["status"] != 1:
            raise RuntimeError(f"{call.fn_name} failed")

    def until(self, moment: int) -> None:
        self.rpc("evm_setNextBlockTimestamp", moment)
        self.rpc("evm_mine")

    def monday(self) -> int:
        """Goes on to the next Monday, 00:00 UTC."""
        now = self.chain.block_time()
        self.until(now - (now - MONDAY) % WEEK + WEEK)
        return self.chain.block_time()

    def paid(self, way: str = "market", buyer=None, seller=None, amount: int = 250_000) -> dict:
        buyer, seller = buyer or self.dice.choice(self.buyers), seller or self.dice.choice(self.sellers)
        contract, escrow = self.contracts[way], self.contracts[way].deployment.escrow
        text = f"made-up question {len(self.texts)} 编造的问题", f"made-up answer {len(self.texts)} 编造的回答"
        self.texts += text
        terms = ProviderConfig.model_validate({"offer": {"price": 1}, "terms": TERMS}).terms
        salt = new_salt()
        common = {"buyer": buyer.address, "seller": seller.address, "token": self.deployment.token, "termsHash": terms.hash(),
                  "expiresAt": self.chain.block_time() + 3600, "deliveryWindow": 3600, "reviewWindow": 3600, "nonce": new_salt()}
        use = {"unit": UNIT, "inputPrice": 100_000, "outputPrice": 400_000, "maxInput": 100, "maxOutput": 2000}
        node = contract.nodes.functions.nodeId(seller.address, keccak(text="card")).call() if way == "node" else None
        if way == "node":
            binding = Binding(node="0x" + bytes(node).hex(), version=1)
            quote = Quote(amount=amount, **common | {"termsHash": Offer.model_construct(terms=terms, binding=binding).terms_hash()})
        elif way in ("market", "direct"):
            quote = Quote(amount=amount, **common)
        else:
            quote = (StagedQuote(step=200, patience=30, node=NOWHERE, **use, **common) if "staged" in way else MeteredQuote(**use, **common))
        values, signature = tuple(quote.model_dump().values()), sign(quote, escrow, seller)
        call = contract.escrow.functions
        self.send(buyer, call.fundBound(values, signature, terms.hash(), node, 1) if way == "node" else call.fund(values, signature))
        return {"way": way, "contract": contract, "id": digest(quote, escrow), "buyer": buyer, "seller": seller, "salt": salt, "text": text}

    def deliver(self, order: dict) -> dict:
        contract, call, (question, answer) = order["contract"], order["contract"].escrow.functions, order["text"]
        said, count = salted_digest(order["salt"], answer), (units(question), units(answer))
        if "staged" in order["way"]:
            seen = Progress(orderId=order["id"], inputUnits=count[0], outputUnits=5, textDigest=salted_digest(order["salt"], answer[:5]))
            made = call.deliver(order["id"], said, *count, (seen.inputUnits, seen.outputUnits, seen.textDigest),
                                sign(seen, contract.deployment.escrow, order["buyer"]))
        else:
            made = call.deliver(order["id"], said, *(count if "metered" in order["way"] else ()))
        self.send(order["seller"], made)
        return order

    def trade(self, end: str = "confirm", **more) -> dict:
        """end: confirm, reject, dispute (counted less), or refund."""
        order = self.paid(**more)
        call = order["contract"].escrow.functions
        if end == "refund":
            self.send(order["seller"], call.refund(order["id"]))
            return order
        self.deliver(order)
        if end == "dispute" or end == "reject" and "metered" in order["way"]:
            self.send(order["buyer"], call.dispute(order["id"], units(order["text"][0]), 5) if end == "dispute" else call.dispute(order["id"], 0, 0))
        else:
            self.send(order["buyer"], call[end](order["id"]))
        return order

    def say(self, who: str, kind: str, order: dict, position: int = 0) -> None:
        """An entry of a dispute. The text stays here, as in the real program."""
        by, escrow = self.reviewer if who == "reviewer" else order[who], order["contract"].deployment.escrow
        text = f"made-up statement {len(self.texts)} 编造的说明"
        self.texts.append(text)
        said = Statement(order=order["id"], escrow=escrow, by=by.address, kind=kind, position=position, text=text, salt=new_salt()).digest()
        names = self.deployment
        address = names.staged_disputes if "staged" in order["way"] else names.disputes
        call = next(r for a, r in Rebuild(self.chain)._registers.items() if a == address).functions
        self.send(by, {"appeal": lambda: call.appeal(escrow, order["id"], said), "answer": lambda: call.answer(order["id"], said),
                       "review": lambda: call.review(order["id"], position, said),
                       "review-correction": lambda: call.correctReview(order["id"], position, said),
                       "appeal-withdrawal": lambda: call.withdrawAppeal(order["id"], said),
                       "rejection-withdrawal": lambda: call.withdrawRejection(escrow, order["id"], said)}[kind]())

    def one_of_each(self) -> list[dict]:
        """Every contract and every end, and disputes of all kinds."""
        made = [self.trade(end, way=way) for way in WAYS for end in ("confirm", "reject", "refund")]
        made += [self.trade("dispute", way=way) for way in WAYS if "metered" in way or "staged" in way]
        self.paid("market")  # these stay open
        self.deliver(self.paid("staged"))
        market, node, staged, direct = (next(o for o in made if o["way"] == way and self.state(o) == "Rejected") for way in ("market", "node", "staged", "direct"))
        for order in (market, staged):
            self.say("seller", "appeal", order)
            self.say("buyer", "answer", order)
            self.say("reviewer", "review", order, 1)
            self.say("reviewer", "review-correction", order, 3)
        self.say("buyer", "rejection-withdrawal", staged)
        self.say("buyer", "rejection-withdrawal", direct)  # without an appeal
        self.say("seller", "appeal", node)
        self.say("seller", "appeal-withdrawal", node)
        return made

    @staticmethod
    def state(order: dict) -> str:
        return order["contract"].order(order["id"]).state


class Forgetful:
    """Leaves out events that `lose` names, in lists of events and, if `also_receipts`, everywhere."""

    def __init__(self, street: Street, lose, also_receipts: bool = False):
        self.eth, self.lose, self.also_receipts = street.w3.eth, lose, also_receipts

    def __enter__(self):
        logs, receipts = self.eth.get_logs, self.eth.get_block_receipts
        self.eth.get_logs = lambda wanted: [log for log in logs(wanted) if not self.lose(log)]
        if self.also_receipts:
            self.eth.get_block_receipts = lambda block: [{**r, "logs": [log for log in r["logs"] if not self.lose(log)]} for r in receipts(block)]
        return self

    def __exit__(self, *_):
        del self.eth.get_logs
        self.eth.__dict__.pop("get_block_receipts", None)


def trials(street: Street) -> list[dict]:
    found = []

    def report(name: str, passed: bool, **more) -> None:
        found.append({"trial": name, "passed": bool(passed), **more})

    index, seen = Rebuild(street.chain), []
    street.one_of_each()
    first = index.result()
    fresh = Rebuild(street.chain).result()
    report("rebuilt twice", first["digest"] == fresh["digest"], orders=len(fresh["orders"]), entries=len(fresh["entries"]), blocks=fresh["block"] + 1)

    logs = street.w3.eth.get_logs({"fromBlock": 0, "toBlock": fresh["block"]})
    kinds = {(log["address"], bytes(log["topics"][0])): log for log in logs}  # one of each contract and event
    chosen, repaired = [*kinds.values(), *street.dice.sample(logs, 10)], []
    for log in chosen:
        with Forgetful(street, lambda one, log=log: (one["blockNumber"], one["logIndex"]) == (log["blockNumber"], log["logIndex"])):
            again = Rebuild(street.chain).result()
        repaired.append(again["digest"] == fresh["digest"] and again["blocks_read_again"] > 0)
    report("one event left out, of every contract and kind", all(repaired), events=len(logs), kinds=len(kinds), tried=len(chosen),
           noticed_and_repaired=sum(repaired))
    with Forgetful(street, lambda _: True):
        report("no list of events at all", Rebuild(street.chain).result()["digest"] == fresh["digest"])
    sample, refused = street.dice.sample(logs, 12), 0
    for log in sample:
        with Forgetful(street, lambda one, log=log: (one["blockNumber"], one["logIndex"]) == (log["blockNumber"], log["logIndex"]), True):
            try:
                Rebuild(street.chain).result()
            except Incomplete:
                refused += 1
    report("left out in the receipts as well: no result", refused == len(sample), tried=len(sample), refused=refused)

    eth, whole = street.w3.eth, street.w3.eth.get_logs
    eth.get_logs = lambda wanted: street.dice.sample(three := whole(wanted) * 3, len(three))
    report("three times each, in any order", Rebuild(street.chain).result()["digest"] == fresh["digest"])
    del eth.get_logs

    usual, same = rebuild.SPAN, 0
    for rebuild.SPAN in (1, 7, 64):
        same += Rebuild(street.chain).result()["digest"] == fresh["digest"]
    rebuild.SPAN = usual
    report("read in pieces of 1, 7 and 64 blocks", same == 3)

    again = 0
    for _ in range(4):
        mark = street.rpc("evm_snapshot")
        street.trade("confirm")
        order = street.trade("reject", way="staged")
        street.say("seller", "appeal", order)
        seen.append(index.result()["digest"])
        street.rpc("evm_revert", mark)
        street.trade("refund", way="node")
        for _ in range(street.dice.randrange(12)):  # shorter than, as long as, or longer than what it replaces
            street.rpc("evm_mine")
        again += index.result()["digest"] == Rebuild(street.chain).result()["digest"] != seen[-1]
    report("blocks replaced", again == 4 == index.rollbacks, rollbacks=index.rollbacks)

    for week in range(2):
        street.monday()
        for n in range(24 if week == 0 else 19):  # one order too few in the second one
            street.trade("reject" if n % 4 == 0 else "confirm", buyer=street.buyers[n % 12], seller=street.sellers[n % 6], amount=200_000 + n)
    street.monday()
    said = index.result()
    rows = [r for r in said["weeks"]["rows"] if r["side"] == "market"][-2:]
    report("a small week is withheld", [r["withheld"] for r in rows] == [False, True], weeks=rows)
    searched = look_for(street.chain, street.texts)
    report("no made-up text is on the chain", not searched["found"], texts=searched["texts"], transactions=searched["transactions_searched"])
    report("rebuilt twice at the end", said["digest"] == Rebuild(street.chain).result()["digest"], orders=len(said["orders"]))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--seed", type=int, default=24)
    options = parser.parse_args()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = devchain.start_anvil(port)
    try:
        found = trials(Street(f"http://127.0.0.1:{port}", seed=options.seed))
    finally:
        devchain.stop_anvil(process)
    report = {"seed": options.seed, "chain": CHAIN_ID, "simulated": True, "passed": all(t["passed"] for t in found), "trials": found}
    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if options.out:
        options.out.write_text(text + "\n", encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
