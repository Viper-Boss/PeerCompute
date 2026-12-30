"""The money of every single order, read from the raw events of the chain and compared with what every program says.

Nothing of the accounts of the programs is used to judge them: events are taken as the node gives them and decoded here, the
shares are worked out here from the written rules, and an order is followed by its own transactions. Each order is looked at
in the block before its end, in the block of the end and many blocks later, and after blocks were taken back and replaced.
"""

from collections import Counter
from dataclasses import dataclass, replace

import httpx
import pytest
from eth_utils import keccak
from metered_world import METERED, Writer, make_world
from usdc_settlement import COUNTED, SEEN, TERMS, USED, Run

from peercompute import casefile, devchain, reconcile, settlement
from peercompute.buyer import BuyerService
from peercompute.chain import Chain
from peercompute.fees import FeeIndex
from peercompute.hall import Hall
from peercompute.income import Income
from peercompute.metered import MeteredBuyer
from peercompute.protocol import Progress, Quote, SignedProgress, StagedQuote, sign
from peercompute.rebuild import Rebuild

MARKET = ("market", "node_market", "metered_market", "staged_market")
DIRECT = ("escrow", "metered", "staged")
STATES = ("None", "Funded", "Delivered", "Settled", "Refunded", "Rejected")
EVENTS = {"0x" + keccak(text=text).hex(): text.split("(")[0] for text in (
    "Transfer(address,address,uint256)", "Funded(bytes32,address,address,uint256,uint64)", "Closed(bytes32,uint8,uint256,uint256)",
    "FeePaid(bytes32,address,uint256,uint256)", "Owed(bytes32,address,uint256)", "Withdrawn(address,uint256)")}


# -- the chain itself ---------------------------------------------------------------------------------
def ask(w3, method, *args):
    said = w3.provider.make_request(method, list(args))
    assert "result" in said, said
    return said["result"]


@dataclass(frozen=True)
class Event:
    name: str
    at: int  # the contract. Addresses and numbers of orders are plain numbers here
    tx: str
    block: int
    words: tuple[int, ...]


def number(text) -> int:
    return int(text, 16)


def raw(w3) -> list[Event]:
    """Every event of a payment, in the order in which they happened."""
    found = []
    for log in ask(w3, "eth_getLogs", {"fromBlock": "0x0", "toBlock": "latest"}):
        if name := EVENTS.get(log["topics"][0]):
            data = log["data"][2:]
            words = [*log["topics"][1:], *(data[i:i + 64] for i in range(0, len(data), 64))]
            found.append(Event(name, number(log["address"]), log["transactionHash"], number(log["blockNumber"]), tuple(map(number, words))))
    return found


def state_of(w3, escrow: str, order: str, block: int | None = None) -> str:
    """As the contract itself has it: the seventh word of getOrder."""
    call = {"to": escrow, "data": "0x" + keccak(text="getOrder(bytes32)")[:4].hex() + order[2:]}
    said = ask(w3, "eth_call", call, "latest" if block is None else hex(block))[2:]
    return STATES[number(said[6 * 64:7 * 64])]


# -- the written rules --------------------------------------------------------------------------------
@dataclass(frozen=True)
class Due:
    """What has to happen with the money of one order."""

    order: int
    escrow: int
    buyer: int
    seller: int
    maintenance: int  # 0 for a direct order
    locked: int
    state: str
    earned: int = 0  # before the fee
    kept: frozenset = frozenset()  # whose payment failed at the end and was collected later

    @property
    def fee(self) -> int:
        """1% of what the seller earned, rounded down to a whole unit of 0.000001. Nothing for a direct order."""
        return self.earned // 100 if self.maintenance else 0

    @property
    def shares(self) -> tuple[int, int, int]:
        return self.locked - self.earned, self.earned - self.fee, self.fee


def audit(events: list[Event], orders: list[Due]) -> list[str]:
    """Order by order, by its own transactions. The three shares are compared one by one, each with its transfer."""
    wrong = []
    of = lambda name, order: [e for e in events if e.name == name and e.words[0] == order]  # noqa: E731
    moved = lambda e: Counter((t.words[0], t.words[1], t.words[2]) for t in events if (t.name, t.tx) == ("Transfer", e.tx))  # noqa: E731
    for due in orders:
        def say(what, due=due):
            wrong.append(f"{due.order:#x} {what}")

        paid, ended = of("Funded", due.order), of("Closed", due.order)
        if len(paid) != 1 or len(ended) != 1:
            say(f"paid {len(paid)} times, ended {len(ended)} times")
            continue
        [paid], [end] = paid, ended
        if paid.at != due.escrow or paid.words[1:4] != (due.buyer, due.seller, due.locked) or moved(paid) != {(due.buyer, due.escrow, due.locked): 1}:
            say("locked something else")
        back, net, fee = due.shares
        if back + net + fee != due.locked or min(due.shares) < 0:
            say("the shares are not the lock")
        if (STATES[end.words[1]], *end.words[2:]) != (due.state, back, net):
            say("ended otherwise")
        if [e.words[1:] for e in of("FeePaid", due.order)] != ([(due.maintenance, due.earned, fee)] if due.maintenance and due.earned else []):
            say("another fee")
        owed = Counter({e.words[1]: e.words[2] for e in of("Owed", due.order)})
        each = {due.buyer: back, due.seller: net, **({due.maintenance: fee} if due.maintenance else {})}
        if owed != {who: amount for who, amount in each.items() if who in due.kept and amount}:
            say("kept something else")
        if moved(end) != {(due.escrow, who, amount): 1 for who, amount in each.items() if amount and who not in due.kept}:
            say("did not pay everybody his share")
        for who, amount in owed.items():  # collected before anything else was kept for the same account
            taken = next((e for e in events if e.name == "Withdrawn" and (e.at, e.words[0]) == (due.escrow, who) and e.block > end.block), None)
            if taken is None or taken.words[1] != amount or moved(taken) != {(due.escrow, who, amount): 1}:
                say("what was kept was not paid out later")
    known = {due.order for due in orders}
    return wrong + [f"unknown order {e.words[0]:#x}" for e in events if e.name in ("Funded", "Closed", "FeePaid", "Owed") and e.words[0] not in known]


def totals(events: list[Event], orders: list[Due], balances: dict[int, int], start: dict[int, int]) -> list[str]:
    """The weaker check that is not enough: all balances, all fees, and nothing lost or made."""
    has, wrong = Counter(start), []
    for e in events:
        if e.name == "Transfer" and e.words[0]:
            has[e.words[0]] -= e.words[2]
            has[e.words[1]] += e.words[2]
    if any(has[who] != amount for who, amount in balances.items()):
        wrong.append("a balance")
    ends, fees = ([e for e in events if e.name == name] for name in ("Closed", "FeePaid"))
    if sum(sum(e.words[2:]) for e in ends) + sum(e.words[3] for e in fees) != sum(e.words[3] for e in events if e.name == "Funded"):
        wrong.append("the sum")
    if sum(e.words[3] for e in fees) != sum(due.fee for due in orders):
        wrong.append("the fees")
    if Counter(e.words[1] for e in ends) != Counter(STATES.index(due.state) for due in orders):
        wrong.append("the number of ends")
    return wrong


# -- every contract, every end --------------------------------------------------------------------------
class Watch(Run):
    """The orders of `usdc_settlement.py`, one step at a time, and all programs that say something about them."""

    def __init__(self, rpc: str):
        super().__init__(rpc)
        self.w3 = self.chains["buyer"].w3
        ask(self.w3, "evm_setIntervalMining", 0)  # a block for each transaction, and none in between
        ask(self.w3, "evm_setAutomine", True)
        self.books = {who: self.chains[who].market() for who in ("buyer", "seller")}
        self.rebuilt, self.fees = Rebuild(self.books["buyer"]), FeeIndex(self.books["buyer"])  # they follow along
        self.done, self.count = [], 0

    def begin(self, field: str, deliver: bool):
        """(number, contract, what is known of it so far, what the answer costs in full, what is owed if it is rejected)"""
        self.count += 1  # a little more each time, so that no two orders move the same amounts
        fixed = field in ("escrow", "market", "node_market")
        quote, order, signature = self.offer(field, **({"amount": 1_234_567 + self.count} if fixed else {}))
        buyer, seller, wrote = self.at("buyer", field), self.at("seller", field), 370 + self.count
        price = lambda read, written: (1000 * read + 2469 * written) // 1000  # noqa: E731
        locked = quote.amount if isinstance(quote, Quote) else price(97, 462)
        buyer.approve(locked)
        buyer._send(self.paying(field, quote, signature))
        if fixed:
            whole, sure = locked, 0
        else:
            whole, sure = price(USED, wrote), price(USED, SEEN) if isinstance(quote, StagedQuote) else 0
        if deliver and fixed:
            seller.deliver(order, TERMS)
        elif deliver:
            said = Progress(orderId=order, inputUnits=USED, outputUnits=SEEN, textDigest=TERMS)
            more = (SignedProgress(progress=said, signature=sign(said, buyer.deployment.escrow, self.buyer)),) if sure else ()
            seller.deliver_use(order, TERMS, USED, wrote, *more)
        due = Due(number(order), number(buyer.deployment.escrow), number(self.buyer.address), number(self.seller.address),
                  number(self.maintenance) if field in MARKET else 0, locked, "Delivered" if deliver else "Funded")
        return order, field, due, whole, sure

    def end(self, begun, how: str) -> Due:
        order, field, due, whole, sure = begun
        there, earned, state = self.at("buyer", field).escrow.functions, 0, "Rejected"
        if how in ("confirm", "claim"):
            earned, state = whole, "Settled"
        elif how == "counted less":  # of an answer paid by use: what both agree on, and half of the rest
            agreed = (1000 * USED + 2469 * (SEEN + 10 if sure else COUNTED)) // 1000
            earned = agreed + (whole - agreed) // 2
        elif how in ("reject", "reject while paused"):
            earned = sure + (whole - sure) // 2
        else:
            state = "Refunded"
        by_use = "metered" in field
        sender, call = {
            "confirm": ("buyer", there.confirm), "claim": ("stranger", there.claim), "refund": ("seller", there.refund),
            "late refund": ("stranger", there.refund), "counted less": ("buyer", lambda o: there.dispute(o, USED, SEEN + 10 if sure else COUNTED)),
        }.get(how, ("buyer", (lambda o: there.dispute(o, 0, 0)) if by_use else getattr(there, "reject", None)))
        if how == "reject while paused":
            self.issuer_does("pause")
        self.at(sender, field)._send(call(order))
        parties = {due.buyer, due.seller, *([due.maintenance] if due.maintenance else [])}
        return replace(due, state=state, earned=earned, kept=frozenset(parties if how == "reject while paused" else ()))

    def collect(self, field: str) -> None:
        self.issuer_does("unpause")
        for who in (self.buyer.address, self.seller.address, *([self.maintenance] if field in MARKET else [])):
            self.at("stranger", field).collect(who)

    def says(self, order: str, field: str, sides, rebuilt: bool) -> dict:
        """Everybody's word about one order: its state and, once it ended, (back to the buyer, net of the seller, fee)."""
        said = {"contract": (state_of(self.w3, getattr(self.deployment, field), order),)}
        for side in sides:
            case = casefile.view(self.books[side], order, side, {"buyer": self.buyer, "seller": self.seller}[side].address)
            final = case["final"]
            assert final is None or final["adds_up"]
            said[f"case of the {side}"] = case["state"], *(int(final[k]) for k in ("back", "seller_net", "fee") if final)
        if rebuilt:
            row = next(r for r in self.rebuilt.result()["orders"] if r["order"] == order)
            said["rebuilt"] = row["state"], *(row[k] for k in ("back", "seller_net", "fee") if row["closed_at"])
        return said

    def reports(self) -> dict[str, dict]:
        """The three accounts of all orders: the settlement report, the fees, and everything rebuilt anew."""
        books, fees, anew = settlement.check(self.books["seller"]), self.fees.view(), Rebuild(self.books["seller"]).result()
        assert books["agrees"] and fees["books_agree"], (books["problems"], fees["orders_that_do_not_add_up"])
        return {
            "settlement": {o["order"]: (o["state"], *(int(o[k]) for k in ("back_to_buyer", "seller_net", "maintenance_fee") if k in o)) for o in books["orders"]},
            "fees": {o["order"]: (o["state"], *(int(o[k]) for k in ("back_to_buyer", "seller_net", "booked") if o.get(k) is not None)) for o in fees["rows"]},
            "rebuilt anew": {o["order"]: (o["state"], *(o[k] for k in ("back", "seller_net", "fee") if o["closed_at"])) for o in anew["orders"]}}

    def agree(self, order: str, field: str, due: Due, sides=("buyer", "seller"), rebuilt=True) -> None:
        for who, word in self.says(order, field, sides, rebuilt).items():
            assert word == ((due.state,) if who == "contract" or due.state in ("Funded", "Delivered") else (due.state, *due.shares)), (field, who, due)


@pytest.fixture
def watch(rpc):
    return Watch(rpc)


@pytest.mark.parametrize("fields", [("market", "metered", "staged"), ("node_market", "escrow", "metered_market", "staged_market")])
def test_each_order_ends_once_and_the_same_for_everybody(watch, fields):
    """Before, at and long after its end. One order of each contract ends, that block is taken back, and it ends otherwise."""
    done = []

    def finish(begun, how, taken_back=False):
        order, field, before = begun[:3]
        watch.agree(order, field, before, ("seller",), rebuilt=taken_back)
        due = watch.end(begun, how)
        [end] = [e for e in raw(watch.w3) if e.name == "Closed" and e.words[0] == due.order]
        address = getattr(watch.deployment, field)
        assert [state_of(watch.w3, address, order, end.block + n) for n in (-1, 0)] == [before.state, due.state]
        watch.agree(order, field, due)
        if due.kept:
            watch.collect(field)
            watch.agree(order, field, due, ("seller",), rebuilt=False)  # the end is the same, whenever its payment arrives
        done.append((order, field, due))

    late = [(watch.begin(field, deliver), how) for field in fields for deliver, how in ((True, "claim"), (False, "late refund"))]
    for field in fields:
        for how in ("confirm", "reject", "refund", "reject while paused", *(("counted less",) if "metered" in field or "staged" in field else ())):
            finish(watch.begin(field, how != "refund"), how)
        begun = watch.begin(field, True)
        mark = ask(watch.w3, "evm_snapshot")
        gone = watch.end(begun, "confirm")
        watch.agree(*begun[:2], gone, ("buyer",))
        assert ask(watch.w3, "evm_revert", mark)
        finish(begun, "reject", taken_back=True)  # it says first that everybody takes the order for open again
    watch.later(605)
    for begun, how in late:
        finish(begun, how)

    events, orders = raw(watch.w3), [due for _, _, due in done]
    assert audit(events, orders) == []
    free = [due for due in orders if not due.maintenance]
    assert all(due.fee == 0 for due in free) and all(due.fee == 0 for due in orders if due.state == "Refunded")
    assert all(due.fee * 100 <= due.earned < (due.fee + 1) * 100 for due in orders if due.maintenance), "1%, rounded down"
    assert any(due.earned % 100 for due in orders if due.maintenance) and any((due.locked - due.earned) % 2 for due in orders), "the rounding was needed"
    watch.later(8 * 86400)
    ask(watch.w3, "anvil_mine", hex(8))
    reports = watch.reports()
    for order, field, due in done:
        watch.agree(order, field, due, ("buyer",), rebuilt=False)
        assert {name: said[order] for name, said in reports.items()} == dict.fromkeys(reports, (due.state, *due.shares))
    assert all(len(said) == len(done) for said in reports.values()) and raw(watch.w3) == events, "nothing more happened"


# -- two mistakes that hide each other --------------------------------------------------------------------
def test_mistakes_that_cancel_out_are_found_per_order(watch, monkeypatch):
    """One seller gets a little less for one order and as much more for another; or two orders have changed their ends."""
    begun = [watch.begin("market", True) for _ in range(3)]
    orders = [watch.end(b, how) for b, how in zip(begun, ("confirm", "confirm", "reject"), strict=True)]
    events = raw(watch.w3)
    people = {number(a): watch.chains["buyer"].balance(a) for a in (watch.buyer.address, watch.seller.address, watch.maintenance, watch.deployment.market)}
    start = {number(watch.buyer.address): 100_000_000}
    assert audit(events, orders) == totals(events, orders, people, start) == []
    first, second, third = orders

    of_tx = {e.tx: next(due for due in orders if due.order == e.words[0]) for e in events if e.name == "Closed"}

    def moved(event, who, by):
        """So many units more or less in this event and in the transfer that belongs to it."""
        def rule(e):
            more = by.get(of_tx.get(e.tx), 0)
            if e.name == event:
                return replace(e, words=(*e.words[:3], e.words[3] + more))
            return replace(e, words=(*e.words[:2], e.words[2] + more)) if e.name == "Transfer" and e.words[1] == who else e
        return rule

    def swapped(e):  # the end of the first order stands for the third and the other way round
        other = {first.order: third.order, third.order: first.order}
        return replace(e, words=(other.get(e.words[0], e.words[0]), *e.words[1:])) if e.name in ("Closed", "FeePaid") else e

    for rule, hurt in ((moved("Closed", first.seller, {first: -7, second: 7}), (first, second)),
                       (moved("FeePaid", first.maintenance, {first: -1, second: 1}), (first, second)), (swapped, (first, third))):
        told = [rule(e) for e in events]
        assert told != events and totals(told, orders, people, start) == [], "a check of all totals sees nothing"
        assert {p.split()[0] for p in audit(told, orders)} == {f"{due.order:#x}" for due in hurt}

    # The settlement report of the program goes order by order as well, and finds the same.
    real, market = settlement._logs, watch.deployment.market
    changed = {f"0x{first.order:064x}": -7, f"0x{second.order:064x}": 7}

    def tampered(contract):
        logs = [{**e, "args": dict(e["args"])} for e in real(contract)]
        if contract.deployment.escrow == market:
            ends = {e["transactionHash"]: changed.get("0x" + bytes(e["args"]["orderId"]).hex(), 0) for e in logs if e["event"] == "Closed"}
            for e in logs:
                by = ends.get(e["transactionHash"], 0)
                if e["event"] == "Closed":
                    e["args"]["toSeller"] += by
                elif e["event"] == "Transfer" and e["args"]["to"] == watch.seller.address:
                    e["args"]["value"] += by
        return logs

    assert settlement.check(watch.books["buyer"])["agrees"]
    monkeypatch.setattr(settlement, "_logs", tampered)
    found = settlement.check(watch.books["buyer"])["problems"]
    assert len(found) == 2 and all("shares do not follow" in p for p in found) and all(any(n in p for p in found) for n in changed)


# -- the real programs, each with its own records -----------------------------------------------------------
class Model(Writer):
    """Counts the answers at a fixed price as well."""

    def generate(self, *args):
        self.calls += 1
        return super().generate(*args)


@pytest.mark.parametrize("market", [True, False])
def test_programs_follow_when_the_end_is_replaced(rpc, tmp_path, market):
    """A seller and buyers with their own folders. The end of an order is in a block that is taken back; it then ends otherwise."""
    pieces = [f"{n}🙂你好。" for n in range(8)]
    w = make_world(rpc, tmp_path, devchain.deploy(rpc), market=market, backend=Model(*pieces), staged=True,
                   metered={**METERED, "output_price": 400_300, "step_chars": 6, "confirm_wait": 3}, price=250_101)
    try:
        by_steps = w.buyer()
        plain = Chain(rpc, w.deployment, by_steps.chain.account)
        way, home, seller_home = plain.market() if market else plain, tmp_path / "buyer", tmp_path / "seller"
        books, address, w3 = plain.market(), by_steps.address, plain.w3
        ask(w3, "evm_setIntervalMining", 0)
        ask(w3, "evm_setAutomine", True)
        fixed, by_use = BuyerService(way, home, client=httpx.Client()), MeteredBuyer(way.metered(), home, httpx.Client())
        bought = fixed.fund(w.url, fixed.request_offer(w.url, 250_101), "hello", 32)
        assert fixed.collect(bought, wait=20).ok
        steps = by_steps.run(w.buy(by_steps))
        used = by_use.run(by_use.buy(w.url, by_use.quote(w.url, w.seller, 5, 100, 10_000_000), "hello"))
        pages, index, income, fees = Hall(books, home, client=httpx.Client()), Rebuild(books), Income(w.service.chain, w.seller), FeeIndex(books)
        price = lambda written: (100_000 * 5 + 400_300 * written) // 1000  # noqa: E731
        whole, locked = price(40), price(100)
        services = {bought.order_id: (fixed, 250_101), steps.order_id: (by_steps, locked), used.order_id: (by_use, locked)}
        dues = {i: Due(number(i), number(s.chain.deployment.escrow), number(address), number(w.seller), number(w.deployment.maintenance) if market else 0, amount, "Delivered")
                for i, (s, amount) in services.items()}

        def everybody_says(order: str, due: Due) -> None:
            over, service = due.state != "Delivered", services[order][0]
            assert state_of(w3, service.chain.deployment.escrow, order) == due.state
            if service is fixed:
                assert service.order(order).state == due.state
                page = pages.order(order)
                assert page["state"] == due.state
                if over:
                    said = page["outcomes"]["confirm" if due.state == "Settled" else "reject"]
                    assert tuple(int(said[k]) for k in ("back", "seller", "fee")) == due.shares
                held = casefile.of_purchase(fixed.load(order))
            else:
                stream = service.record(order)
                page = service.view(stream)
                assert page["state"] == due.state and (not over or (int(page["back"]), int(page["cost"]) - int(page["fee"]), int(page["fee"])) == due.shares)
                held = casefile.of_stream(stream)
            for said in (casefile.view(books, order, "buyer", address, held, home),
                         casefile.view(w.service.chain, order, "seller", w.seller, casefile.of_seller(w.service, order), seller_home)):
                assert said["state"] == due.state
                assert (said["final"] is not None) == over
                assert not over or tuple(int(said["final"][k]) for k in ("back", "seller_net", "fee")) == due.shares
            [row] = [r for r in index.result()["orders"] if r["order"] == order]
            assert (row["state"], *((row["back"], row["seller_net"], row["fee"]) if over else ())) == (due.state, *(due.shares if over else ()))
            for report in (reconcile.buyer(home, books, address), reconcile.seller(seller_home, w.service.chain, w.seller)):
                [found] = [o for o in report["orders"] if o["order"] == order]
                assert (found["chain"], found["found"], found["why"]) == (due.state, "settled" if over else "open", None)
            table = "orders" if service is fixed else service_table[order]
            [record] = [r for r in w.service.store.states(table) if r["id"] == order]
            assert record["state"] == ("closed" if over else "done")

        service_table = {steps.order_id: w.service.staged.table, used.order_id: w.service.streams.table}
        rejected = {bought.order_id: 250_101 // 2, steps.order_id: whole, used.order_id: whole // 2}  # everything was confirmed in steps
        ends = {bought.order_id: ("confirm", "reject"), steps.order_id: ("reject", "confirm"), used.order_id: ("reject", "claim")}

        def finish(order: str, how: str) -> Due:
            service = services[order][0]
            if how == "claim":
                w.advance(65)
            elif how == "reject" and service is not fixed:
                service.reject(service.record(order))
            else:
                service.chain.close(how, order)
            w.service.sweep()  # the seller looks after its orders, and collects what is due
            full = 250_101 if service is fixed else whole
            return replace(dues[order], state="Rejected" if how == "reject" else "Settled", earned=rejected[order] if how == "reject" else full)

        ended = []
        for order, (first, then) in ends.items():
            everybody_says(order, dues[order])
            mark = ask(w3, "evm_snapshot")
            everybody_says(order, finish(order, first))
            assert ask(w3, "evm_revert", mark)
            w.service.sweep()
            everybody_says(order, dues[order])
            due = finish(order, then)
            everybody_says(order, due)
            ended.append(due)
        events = raw(w3)
        assert audit(events, ended) == []
        w.advance(200)  # the seller erases the answers now. Its records are complete all the same, not from an older backup
        ask(w3, "anvil_mine", hex(8))
        w.service.sweep()
        for order, due in zip(ends, ended, strict=True):
            everybody_says(order, due)
        assert raw(w3) == events, "nobody sent anything more"
        arrived = sum(e.words[2] for e in events if e.name == "Transfer" and e.words[1] == number(w.seller) and e.words[0])
        assert int(income.view()["earned"]["net"]) == arrived == sum(due.shares[1] for due in ended)
        assert int(fees.view()["booked"]) == sum(due.fee for due in ended) and (sum(due.fee for due in ended) > 0) == market
        assert w.backend.calls == 3, "no model ran again"
        pages.close()
    finally:
        w.close()
