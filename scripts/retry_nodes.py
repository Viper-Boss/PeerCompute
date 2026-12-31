"""Payments whose end is unknown at first: pressed again, looked up, killed and started anew, between separate programs.
付款结果一时不明：再次点击、核对、程序被杀后重启。独立进程演练，检查不重复付款、不重复推理。

  uv run python scripts/retry_nodes.py [--json]

SIMULATED: new local test chains, worthless tokens, a fixed text and no model. Each part has a chain, a seller and a buyer of its own.
Between the buyer's program and the chain is a line that loses an answer or breaks, see chain_line.py, and blocks are held back at the
chain itself. What a page or a program says is compared with the chain: how many transactions the buyer sent, what was paid by which
order, what a contract may still take, how often the model was asked, and which places the seller still keeps.

Prints a table, or with --json a report, without a question, an answer, an address or a key. Exits with 0 only if all is as it
should be and everything started here is gone again. About a minute and a half.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar

import httpx
from chain_line import ChainLine
from demo import CLI, free_port
from gated_model import GatedModel
from hall_nodes import Page
from limit_nodes import (
    HOLD,
    HOME,
    MOST,
    PRICE,
    QUESTION,
    STEP,
    TEXT,
    LimitRun,
    Line,
    charge,
    rejected,
    worst,
)
from market_nodes import run
from two_nodes import START, Failed, describe
from upgrade_nodes import source

from peercompute import devchain
from peercompute.chain import Chain, Deployment
from peercompute.local import load_or_create_key
from peercompute.procs import interrupt_on_termination, kill_tree, spawn

EARLIER = "62aab39"  # the last version without limits
COST, CAP = charge(len(QUESTION), len(TEXT)), charge(len(QUESTION), MOST)
OTHER = "另一个问题：你数到几？"


# -- a buyer's own program, which uses the classes and no page ------------------------------------------------
def own_program(rule: str, market: bool) -> None:
    """One JSON object a line for what it is told to do, and one for each answer. It keeps the folder of a normal buyer."""
    from peercompute.metered import MeteredBuyer, StagedBuyer
    from peercompute.protocol import MeteredOffer, StagedOffer

    chain = Chain(os.environ["PEERCOMPUTE_RPC"], Deployment.load(Path("deployment.json")), load_or_create_key(Path(HOME)))
    way, client = chain.market() if market else chain.direct(), httpx.Client(timeout=30, follow_redirects=False, trust_env=False)
    kind, contract, offered = (StagedBuyer, way.staged(), StagedOffer) if rule == "staged" else (MeteredBuyer, way.metered(), MeteredOffer)
    me = kind(contract, Path(HOME), client)

    def work(said: dict) -> dict:
        if said["do"] == "quote":
            return {"offer": me.quote(said["url"], said["seller"], len(QUESTION), MOST, START).model_dump()}
        if said["do"] == "buy":
            return {"order": me.buy(said["url"], offered.model_validate(said["offer"]), QUESTION).order_id}
        order = me.record(said["order"])
        if said["do"] == "again":  # the same order from its file, as somebody would who does not know how it ended
            order = me.buy(order.url, order.offer, order.sent.prompt)
        elif said["do"] == "read":
            me.run(order, wait=60)
            if order.problems or order.text != TEXT:
                raise ValueError("another answer")
        elif said["do"] == "confirm":
            me.chain.close("confirm", order.order_id)
        elif said["do"] == "reject":
            me.reject(order)
        return {"order": order.order_id}

    for line in sys.stdin:
        try:
            done = work(json.loads(line))
        except Exception as error:  # noqa: BLE001 - it is what the drill wants to know
            done = {"refused": type(error).__name__, "code": getattr(error, "code", None), "words": str(error)}
        print(json.dumps(done), flush=True)


class Own:
    """That program as the drill sees it."""

    def __init__(self, nodes: "RetryRun", rule: str, market: bool):
        self.nodes, self.words = nodes, ("--own-program", rule, *(["--market"] if market else []))
        self.start()

    def start(self) -> None:
        n = self.nodes
        with n.starting:
            self.process = spawn([sys.executable, str(Path(__file__).resolve()), *self.words], cwd=n.nodes["ben"], env=n.env | n.where["ben"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            n.processes.append(self.process)

    def say(self, do: str, **more) -> None:
        said = {"do": do, "seller": self.nodes.parties["sue"], "url": self.nodes.lines["sue"].url, **more}
        self.process.stdin.write((json.dumps(said) + "\n").encode())
        self.process.stdin.flush()

    def hear(self) -> dict:
        if not (line := self.process.stdout.readline()):
            raise Failed("program ended early", "own program")
        return json.loads(line)

    def __call__(self, do: str, **more) -> dict:
        self.say(do, **more)
        return self.hear()

    def kill(self) -> None:
        kill_tree(self.process)
        self.process.wait(10)


# -- one chain with a seller, a buyer and a line between the buyer and the chain --------------------------------
class RetryRun(LimitRun):
    people, buyers, names = {"sue": "ben"}, ("ben",), ("operator", "sue", "ben")
    markets: ClassVar = {"sue": True}
    secret_count = 5  # two keys, the admin token, the question and the answer
    title = ""
    patience = 90  # seconds that a quote holds and a place is kept, long enough to start a program on a slow computer
    all_of_them: ClassVar = []

    def __init__(self, folder: Path, timeout: float):
        super().__init__(folder, timeout)
        self.all_of_them.append(self)

    def set_up(self) -> None:
        self.starting, self.log_of, self.pages, self.open_ports, self.judges = threading.Lock(), {}, [], [], []
        self.now, self.lines, self.models, self.where = {}, {}, {}, {}
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        rpc, deployment = self.env["PEERCOMPUTE_RPC"], Deployment.load(operator / "deployment.json")
        self.plain = Chain(rpc, deployment)
        self.market = self.plain.market()
        self.line = self.lines["chain"] = ChainLine(rpc)  # closed with the others
        self.where["ben"] = {"PEERCOMPUTE_RPC": self.line.url}
        self.parties = {}
        for name in ("sue", "ben"):
            shutil.copy(operator / "deployment.json", self.nodes[name])
            address = self.parties[name] = load_or_create_key(self.nodes[name] / ".peercompute" / ("buyer" if name == "ben" else "provider")).address
            devchain.faucet(rpc, deployment, address, START if name == "ben" else 0)
        self.ports, self.programs = {"sue": (free_port(), free_port())}, {}
        self.models["sue"], self.lines["sue"] = GatedModel(TEXT), Line(self.ports["sue"][0])
        self.configure("sue")
        self.start_program("sue")
        self.wait_ready("sue")
        if self.markets["sue"]:
            self.cli("sue", "market", "publish", "listed.toml", "chat")

    def start(self, node: str, *parts, prefix=None):
        """As usual, only that the buyer has another way to the chain, and perhaps the program of an earlier version."""
        with self.starting:
            self.logs.append(path := self.folder / f"{len(self.logs)}-{node}.log")
            with open(path, "w", encoding="utf-8") as log:
                process = spawn([*CLI, *map(str, parts)], cwd=self.nodes[node], env=self.env | self.where.get(node, {}), stdout=log, stderr=subprocess.STDOUT)
            self.processes.append(process)
            self.log_of[process.pid] = path
            return process

    def configure(self, name: str) -> None:
        super().configure(name)
        for path in (self.nodes[name] / file for file in ("provider.toml", "listed.toml")):
            text = path.read_text(encoding="utf-8")
            path.write_text(text.replace(f"_ttl = {HOLD}\n", f"_ttl = {self.patience}\n"), encoding="utf-8")

    # -- the chain ----------------------------------------------------------------------------------------------
    def ask_chain(self, method: str, *values) -> None:
        self.plain.w3.provider.make_request(method, list(values))

    def hold_blocks(self) -> None:
        self.ask_chain("evm_setIntervalMining", 0)
        self.ask_chain("evm_setAutomine", False)

    def one_block(self) -> None:
        self.ask_chain("evm_mine")

    def let_go(self) -> None:
        """From now on there is a block every second, and no longer one for each transaction."""
        self.ask_chain("evm_setIntervalMining", 1)
        self.one_block()

    def sent(self) -> int:
        """Transactions of the buyer, also those without a block yet."""
        return self.plain.w3.eth.get_transaction_count(self.parties["ben"], "pending")

    def under_way(self, more: int, before: dict) -> None:
        """Until so many are sent that were not when `before` was looked at."""
        self.until(lambda: self.sent() == before["transactions"] + more, "transaction on its way")

    def none_waits(self) -> None:
        self.until(lambda: self.sent() == self.plain.w3.eth.get_transaction_count(self.parties["ben"]), "block for all transactions")

    def broken(self) -> None:
        """The line has lost what it was told to, and what got through before stands in a block."""
        self.until(lambda: self.line.dead, "break of the line")
        self.none_waits()

    def seen(self) -> dict:
        return self.look("ben", "sue")

    def records(self) -> set[str]:
        """Orders that the buyer has written down, whatever became of them."""
        return {p.stem for p in (self.nodes["ben"] / HOME).rglob("0x*.json") if len(p.stem) == 66}

    # -- one order ------------------------------------------------------------------------------------------------
    @contextmanager
    def one_order(self, check, result: dict, what: str, gross: int, state: str = "Settled", transactions: int = 3):
        """Whatever happens inside: one payment, one run, so many transactions, and nothing left behind."""
        before, known, told = self.seen(), {o for _, o in self.paid("ben")}, {}
        yield told
        new = [(c, o) for c, o in self.paid("ben") if o not in known]
        check(f"{what}: one payment", len(new) == 1)
        check(f"{what}: of the order that was named at first", new[0][1] == told["order"])
        row = self.finished(check, result, "ben", "sue", what, *new[0], gross, state)
        self.until(lambda: not self.places("sue"), "free place")
        after = self.seen()
        check(f"{what}: {transactions} transactions", after["transactions"] - before["transactions"] == transactions == self.sent() - before["transactions"])
        check(f"{what}: the model was asked once", after["runs"] - before["runs"] == 1)
        check(f"{what}: no allowance and no place left", (after["allowances"], after["places"]) == (0, 0))
        check(f"{what}: the wallet lacks what it cost", before["balance"] - after["balance"] == gross)
        row["transactions"] = transactions

    @contextmanager
    def nothing_moves(self, check, what: str):
        before, waiting = self.seen(), self.sent()
        yield
        check(f"{what}: nothing sent, paid, allowed, run or kept", (self.seen(), self.sent()) == (before, waiting))


class HallRun(RetryRun):
    """The buyer uses the page of the hall. Everything here is what the page sends and gets."""

    def start_hall(self) -> None:
        self.hall = Page(self.beside(), "ben", "market", "hall", "--no-wallet")

    def restart_hall(self) -> None:
        self.kill_hall()
        self.start_hall()

    def kill_hall(self) -> None:
        kill_tree(self.hall.process)
        self.hall.process.wait(10)

    # -- by use --------------------------------------------------------------------------------------------------------
    def press(self, key: str, question: str = QUESTION) -> dict:
        """The button that starts an order by use."""
        return self.hall("streams", {"key": key, "listing": self.ref("sue"), "prompt": question, "max_chars": MOST, "max_spend": str(START),
                                     "step": STEP, "agreed": True}, None)

    def job(self, key: str) -> dict:
        return self.hall("streams/request/" + key, None, None)

    def over(self, key: str) -> dict:
        return self.until(lambda: (now := self.job(key)).get("over", "error" in now) and now, "end of the work on an order")

    def refusal(self, key: str, question: str = QUESTION) -> tuple[str | None, str | None]:
        """What becomes of a new press that must not lead to a new order: the reason and the order that is named."""
        said = self.press(key, question)
        if "error" not in said:
            said = self.over(key)
        return said.get("error") or said.get("code"), said.get("order") or said.get("blocked_by")

    def same_question(self, check, order: str, use_too: bool = True) -> None:
        """No second order of the other kind, nor of the same."""
        before, draft = self.seen(), self.hall_quote("sue")
        said = self.hall_pay(draft)
        check("the same question for a fixed price is refused", (said.get("error"), said.get("order")) == ("same_question", order))
        if use_too:
            check("and by use", self.refusal("the-same-question") == ("same_question", order))
        self.hall(f"quotes/{draft['id']}/cancel", {})  # a fixed price takes a place before the question is known
        self.until(lambda: self.places("sue") <= before["places"], "end of the other place")
        check("nothing was sent, paid, allowed or run for it", self.seen() == before and self.sent() == before["transactions"])

    def ends(self, order: str, action: str = "confirm", cost: int = COST) -> None:
        self.hall(f"streams/{order}/{action}", {"agreed": True, "cost": str(cost)} if action == "confirm" else {"agreed": True})

    # -- what it says about the money ------------------------------------------------------------------------------------
    def pays(self, check, what: str, said: dict | None, **wanted) -> dict:
        """The `payment` of an answer."""
        payment = (said or {}).get("payment")
        check(f"{what}: it says how the payment stands", isinstance(payment, dict))
        check(f"{what}: {', '.join(f'{k} {v}' for k, v in wanted.items() if k != 'order')}", all(payment[k] == v for k, v in wanted.items()))
        if payment["state"] == "unknown":
            taken = "0" if payment["about"] == "authorisation" else None  # the payment was certainly not sent, or nobody knows
            check(f"{what}: no more is said than is known", payment["charged"] == taken and not payment["final"])
        return payment

    def allowances(self) -> list[dict]:
        """Of both lists, which must say the same."""
        first, second = (self.hall(name)["allowances"] for name in ("orders", "streams"))
        return first if first == second else [{"contract": "the lists differ", "amount": "-1", "order": None}]

    def in_sight(self, check, contract: str, amount: int, order: str) -> None:
        self.restart_hall()
        left = [{k: a[k] for k in ("contract", "amount", "order")} for a in self.allowances()]
        check("the allowance is in sight after a restart", left == [{"contract": contract, "amount": str(amount), "order": order}])

    def adds_up(self, check, what: str) -> None:
        """What the orders are said to have taken is what the wallet lacks, and the allowances are those of the chain."""
        rows, chain = [*self.hall("orders")["orders"], *self.hall("streams")["orders"]], self.seen()
        charged = [r["payment"]["charged"] for r in rows]
        check(f"{what}: every order says what it took", None not in charged)
        check(f"{what}: together what the wallet lacks", sum(map(int, charged)) == START - chain["balance"])
        check(f"{what}: the allowances are those of the chain", sum(int(a["amount"]) for a in self.allowances()) == chain["allowances"])


class MarketBySteps(HallRun):
    title, scenarios = "market, by use in steps", 4

    def run_all(self) -> None:
        self.set_up()
        self.start_hall()
        for name, action in (("only the answer to the payment is lost", self.answer_lost), ("killed while the payment waits for its block", self.killed),
                             ("the line breaks at the payment", self.cut_at_payment), ("two at the same time", self.at_once)):
            self.part(name, "sue", action)

    def answer_lost(self, check, result):
        key = "answer-lost-00001"
        with self.one_order(check, result, "answer lost", COST) as told:
            self.line.lose(2)
            self.press(key)
            said = self.over(key)
            told["order"] = said["order"]
            check("it was found at once", not said["trouble"] and said["text"] == TEXT and self.line.lost == 1)
            self.pays(check, "delivered", said, state="confirmed", order=said["order"], charged=str(CAP), next="decide", final=False)
            self.adds_up(check, "open")
            self.ends(said["order"])
        self.pays(check, "settled", self.job(key), state="confirmed", charged=str(COST), next="none", final=True)
        self.adds_up(check, "settled")

    def cut_at_payment(self, check, result):
        key, old = "cut-at-payment-01", self.records()
        with self.one_order(check, result, "cut at the payment", COST) as told:
            self.line.lose(2, cut=True)
            self.press(key)
            self.broken()
            self.pays(check, "cut", self.over(key), state="unknown", next="look")
            with self.nothing_moves(check, "pressed while the chain is silent"):
                check("a new press is refused", self.refusal("cut-at-payment-02")[0])
                self.press(key)
                self.pays(check, "pressed again", self.over(key), state="unknown")
                listed = self.hall("streams")
                check("the list claims nothing", listed["allowances"] is None and {o["payment"]["state"] for o in listed["orders"]} == {"unknown"})
            [told["order"]] = self.records() - old
            self.line.mend()
            with self.nothing_moves(check, "connected again, and another press while the first order is not delivered"):
                check("until the check nothing is taken", self.refusal("cut-at-payment-04")[0] == "read_only")
                self.hall.connect()
                check("the first order is named", self.refusal("cut-at-payment-03") == ("same_question", told["order"]))
            self.same_question(check, told["order"], use_too=False)
            self.press(key)
            said = self.over(key)
            check("the same press goes on with the same order", (said["order"], said["text"]) == (told["order"], TEXT))
            self.ends(told["order"])
        self.adds_up(check, "settled")

    def killed(self, check, result):
        key = "killed-in-time-01"
        with self.one_order(check, result, "killed", COST) as told:
            before = self.seen()
            self.hold_blocks()
            self.press(key)
            self.under_way(1, before)
            self.one_block()
            self.under_way(2, before)
            self.restart_hall()
            told["order"] = self.pays(check, "after the restart", self.job(key), state="unknown", about="payment")["order"]
            with self.nothing_moves(check, "pressed while the payment waits"):
                for number, question in enumerate((QUESTION, OTHER)):
                    check(f"no new order, question {number + 1}", self.refusal(f"killed-in-time-1{number}", question) == ("maybe_paid", told["order"]))
                check("no order with a fixed price", self.hall_pay(self.hall_quote("sue", raw=True)).get("error") == "maybe_paid")
                self.press(key)
                self.pays(check, "the same press", self.job(key), state="unknown", order=told["order"])
            self.let_go()
            self.press(key)
            said = self.over(key)
            check("the same press goes on with the same order", (said["order"], said["text"]) == (told["order"], TEXT))
            self.ends(told["order"])
        self.adds_up(check, "settled")

    def at_once(self, check, result):
        key = "two-at-once-00001"
        with self.one_order(check, result, "the same press twice", COST) as told:
            self.together(lambda: self.press(key), lambda: self.press(key))
            told["order"] = self.over(key)["order"]
            self.press(key)
            check("a third one finds it, too", self.over(key)["order"] == told["order"])
            self.ends(told["order"])
        with self.one_order(check, result, "the same question in two windows", COST) as told:
            keys = "first-window-0001", "second-window-001"
            self.together(*(lambda key=key: self.press(key) for key in keys))
            said = [j for j in map(self.over, [k for k in keys if "error" not in self.job(k)]) if j["order"]]
            check("one of them was told no", len(said) == 1)
            told["order"] = said[0]["order"]
            self.ends(told["order"])
        self.adds_up(check, "settled")


class MarketAllowance(HallRun):
    title, scenarios = "market, by use, allowed and not paid", 2
    patience = HOLD  # here a place has to end by itself

    def run_all(self) -> None:
        self.set_up()
        self.start_hall()
        for name, action in (("the line breaks at the allowance", self.cut_at_allowance),
                             ("limit lowered after the allowance, and the release is lost", self.lowered)):
            self.part(name, "sue", action)

    def cut_at_allowance(self, check, result):
        key, before = "cut-at-allowance-1", self.seen()
        self.line.lose(1, cut=True)
        self.press(key)
        self.broken()
        self.pays(check, "cut", self.over(key), state="unknown", next="look")
        self.line.mend()
        self.none_waits()
        self.hall.connect()
        now = self.seen()
        check("only the allowance is there", (now["allowances"], now["payments"], now["runs"], now["balance"]) == (
            CAP, before["payments"], before["runs"], before["balance"]))
        said = self.until(lambda: (row := self.job(key))["payment"]["state"] != "unknown" and row, "certainty about the allowance")
        payment = self.pays(check, "mended", said, state="authorised_unpaid", allowance=str(CAP), charged="0")
        self.in_sight(check, "market_staged", CAP, payment["order"])
        self.adds_up(check, "allowed and not paid")
        self.until(lambda: not self.places("sue"), "end of the place")
        with self.one_order(check, result, "the next one uses the allowance", COST, transactions=2) as told:
            self.press("cut-at-allowance-2")
            told["order"] = self.over("cut-at-allowance-2")["order"]
            self.ends(told["order"])
        check("no allowance is shown any more", self.allowances() == [])
        self.adds_up(check, "settled")

    def lowered(self, check, result):
        key = "limit-lowered-001"
        loss, before = worst("staged")["silent"], self.seen()
        self.limit("ben", loss)
        self.lines["sue"].at("/v0/staged/stop", lose="request")
        self.hold_blocks()
        self.press(key)
        self.under_way(1, before)
        self.limit("ben", loss - 1)
        self.let_go()
        payment = self.pays(check, "refused", self.over(key), state="authorised_unpaid", allowance=str(CAP), charged="0", code="over_loss_limit")
        check("an allowance and nothing else", self.seen() == {**before, "allowances": CAP, "transactions": before["transactions"] + 1, "places": 1})
        with self.nothing_moves(check, "pressed again below the limit"):
            check("refused again", self.refusal("limit-lowered-002")[0] == "over_loss_limit")
        self.in_sight(check, "market_staged", CAP, payment["order"])
        self.adds_up(check, "allowed and not paid")
        self.until(lambda: not self.places("sue"), "end of the place")
        self.limit("ben", None)
        with self.one_order(check, result, "the next one uses the allowance", COST, "Rejected", transactions=2) as told:
            self.press("limit-lowered-003")
            told["order"] = self.over("limit-lowered-003")["order"]
            self.ends(told["order"], "reject")  # all of it was confirmed while it was read
        self.adds_up(check, "rejected")


class MarketFixed(HallRun):
    title, scenarios = "market, fixed price", 3

    def run_all(self) -> None:
        self.set_up()
        self.start_hall()
        for name, action in (("fixed price: the line breaks at the payment", self.cut), ("fixed price: killed while the payment waits", self.killed),
                             ("fixed price: limit lowered after the allowance, release lost", self.lowered)):
            self.part(name, "sue", action)

    def pay(self) -> tuple[dict, str]:
        draft = self.hall_quote("sue")
        self.hall(f"quotes/{draft['id']}/reserve", {})
        body = {"amount": draft["price"], "prompt": QUESTION, "max_tokens": 32, "agreed": True}
        self.hall(f"quotes/{draft['id']}/pay", body)
        return body | {"order": draft["order"]}, f"quotes/{draft['id']}"

    def settle(self, order: str) -> None:
        def received():
            now = self.hall(f"orders/{order}")
            if now["phase"] not in ("paying", "working", "received"):
                self.hall(f"orders/{order}/fetch", {})
            return now["phase"] == "received"

        self.until(received, "answer")
        self.hall(f"orders/{order}/confirm", {"amount": str(PRICE), "agreed": True})

    def cut(self, check, result):
        with self.one_order(check, result, "cut at the payment", PRICE) as told:
            self.line.lose(2, cut=True)
            body, draft = self.pay()
            told["order"], this = body["order"], f"orders/{body['order']}"
            self.broken()
            with self.nothing_moves(check, "pressed while the chain is silent"):
                self.pays(check, "cut", self.hall(this), state="unknown", next="look")
                self.hall(draft + "/pay", body, None)
            self.line.mend()
            self.hall.connect()
            said = self.until(lambda: (now := self.hall(this))["payment"]["state"] == "confirmed" and now, "sight of the payment")
            self.pays(check, "mended", said, charged=str(PRICE), final=False)
            self.same_question(check, told["order"])
            self.settle(told["order"])
        self.adds_up(check, "settled")

    def killed(self, check, result):
        with self.one_order(check, result, "killed", PRICE) as told:
            before = self.seen()
            self.hold_blocks()
            body, draft = self.pay()
            told["order"] = body["order"]
            self.under_way(1, before)
            self.one_block()
            self.under_way(2, before)
            self.restart_hall()
            self.pays(check, "after the restart", self.hall(f"orders/{told['order']}"), state="unknown", about="payment")
            with self.nothing_moves(check, "pressed while the payment waits"):
                check("the page finds its order", self.hall(draft + "/pay", body)["order"] == told["order"])
                check("no new order by use", self.refusal("fixed-killed-0001", OTHER) == ("maybe_paid", told["order"]))
            self.let_go()
            self.settle(told["order"])
        self.adds_up(check, "settled")

    def lowered(self, check, result):
        self.patience = HOLD  # the place has to end by itself
        self.configure("sue")
        self.restart_seller("sue")
        loss, before = worst("fixed")["silent"], self.seen()
        self.limit("ben", loss)
        self.hold_blocks()
        body, draft = self.pay()
        self.under_way(1, before)
        self.lines["sue"].at("/v0/reservations", lose="request")  # the next one gives the place back
        self.limit("ben", loss - 1)
        self.let_go()
        self.until(lambda: self.hall(draft)["state"] == "failed", "refusal")
        self.pays(check, "refused", self.hall(f"orders/{body['order']}"), state="authorised_unpaid", allowance=str(PRICE), charged="0", code="over_loss_limit")
        check("an allowance and nothing else", self.seen() == {**before, "allowances": PRICE, "transactions": before["transactions"] + 1, "places": 1})
        self.adds_up(check, "allowed and not paid")
        self.in_sight(check, "market", PRICE, body["order"])
        self.until(lambda: not self.places("sue"), "end of the place")
        self.limit("ben", None)
        with self.one_order(check, result, "the next one uses the allowance", PRICE, transactions=2) as told:
            body, _ = self.pay()
            told["order"] = body["order"]
            self.settle(told["order"])
        self.adds_up(check, "settled")


class OwnRun(RetryRun):
    """A program without a page. Its folder is that of a normal buyer."""

    scenarios = 5
    patience = HOLD

    def run_all(self) -> None:
        self.set_up()
        self.own = Own(self, self.rule, self.markets["sue"])
        for name, action in (("the line breaks at the payment", self.cut), ("killed while the payment waits for its block", self.killed),
                             ("two programs at the same time", self.at_once), ("limit lowered after the allowance, release lost", self.lowered),
                             ("the line breaks at the allowance", self.allowance)):
            self.part(f"{self.title}: {name}", "sue", action)

    def quote(self) -> dict:
        said = self.own("quote")
        if "offer" not in said:
            raise Failed("check failed", "a quote", code=said["code"] or said["refused"])
        return said["offer"]

    def finish(self, order: str, action: str = "confirm") -> None:
        for do in ("read", action):
            if self.own(do, order=order).get("order") != order:
                raise Failed("check failed", f"{do} an order")

    def cut(self, check, result):
        with self.one_order(check, result, "cut at the payment", COST) as told:
            offer = self.quote()
            self.line.lose(2, cut=True)
            check("it says that it does not know", self.own("buy", offer=offer).get("refused") == "Unsure")
            with self.nothing_moves(check, "again while the chain is silent"):
                check("refused", "refused" in self.own("buy", offer=offer))
            self.line.mend()
            told["order"] = self.own("buy", offer=offer)["order"]
            self.finish(told["order"])

    def killed(self, check, result):
        gross = rejected(COST, COST if self.rule == "staged" else 0)  # all was confirmed while it was read, or nothing can be
        with self.one_order(check, result, "killed", gross, "Rejected") as told:
            before, offer = self.seen(), self.quote()
            self.hold_blocks()
            self.own.say("buy", offer=offer)
            self.under_way(1, before)
            self.one_block()
            self.under_way(2, before)
            self.own.kill()
            self.own.start()
            [told["order"]] = self.records() - {o for _, o in self.paid("ben")}
            with self.nothing_moves(check, "again while the payment waits"):
                check("it says that it does not know", all(self.own("again", order=told["order"]).get("refused") == "Unsure" for _ in range(2)))
            self.let_go()
            check("then it finds the payment", self.own("again", order=told["order"]).get("order") == told["order"])
            self.finish(told["order"], "reject")

    def at_once(self, check, result):
        """Two programs in one folder pay for the same quote."""
        with self.one_order(check, result, "two programs", COST) as told:
            offer, second = self.quote(), Own(self, self.rule, self.markets["sue"])
            said = self.together(lambda: self.own("buy", offer=offer), lambda: second("buy", offer=offer))
            check("both name the same order", said[0] == said[1] and "order" in said[0])
            told["order"] = said[0]["order"]
            self.finish(told["order"])

    def lowered(self, check, result):
        loss, before = worst(self.rule)["silent"], self.seen()
        self.limit("ben", loss)
        self.lines["sue"].at(f"/v0/{self.rule}/stop", lose="request")
        offer = self.quote()
        self.hold_blocks()
        self.own.say("buy", offer=offer)
        self.under_way(1, before)
        self.limit("ben", loss - 1)
        self.let_go()
        check("refused", self.own.hear().get("refused") == "OverLossLimit")
        check("an allowance and nothing else", self.seen() == {**before, "allowances": CAP, "transactions": before["transactions"] + 1, "places": 1})
        self.until(lambda: not self.places("sue"), "end of the place")
        self.limit("ben", None)
        with self.one_order(check, result, "the next one uses the allowance", COST, transactions=2) as told:
            told["order"] = self.own("buy", offer=self.quote())["order"]
            self.finish(told["order"])

    def allowance(self, check, result):
        with self.one_order(check, result, "cut at the allowance", COST) as told:
            offer = self.quote()
            self.line.lose(1, cut=True)
            check("it says that it does not know", self.own("buy", offer=offer).get("refused") == "Unsure")
            self.line.mend()
            self.none_waits()
            now = self.seen()
            check("allowed and not paid", (now["allowances"], now["places"]) == (CAP, 1))
            told["order"] = self.own("buy", offer=offer)["order"]  # the same quote is still good, and no second allowance is given
            self.finish(told["order"])


class DirectBySteps(OwnRun):
    title, rule, markets = "direct, by use in steps", "staged", {"sue": False}


class DirectEarlier(OwnRun):
    title, rule, markets = "direct, by the earlier rule", "metered", {"sue": False}


class MarketEarlier(OwnRun):
    title, rule = "market, by the earlier rule", "metered"


class DirectLate(OwnRun):
    title, rule, markets, scenarios = "direct, after the quote", "staged", {"sue": False}, 1

    def run_all(self) -> None:
        self.set_up()
        self.own = Own(self, self.rule, False)
        self.part("a block that comes after the quote is over", "sue", self.block_late)

    def block_late(self, check, result):
        """The program waits for its whole time, and the block comes when the quote is over. So this order is never paid."""
        before, offer = self.seen(), self.quote()
        self.hold_blocks()
        self.own.say("buy", offer=offer)
        self.under_way(1, before)
        self.one_block()
        check("it says that it does not know", self.own.hear().get("refused") == "Unsure")
        sent = self.sent()
        check("nor when it is asked again", self.own("buy", offer=offer).get("refused") == "Unsure")
        check("nothing is sent once more", self.sent() == sent == before["transactions"] + 2)
        self.let_go()
        self.none_waits()
        check("then it is certain", self.own("buy", offer=offer).get("refused") not in (None, "Unsure"))
        self.until(lambda: not self.places("sue"), "end of the place")
        check("an allowance and nothing else", self.seen() == {**before, "allowances": CAP, "transactions": before["transactions"] + 2})
        with self.one_order(check, result, "the next one uses the allowance", COST, transactions=2) as told:
            told["order"] = self.own("buy", offer=self.quote())["order"]
            self.finish(told["order"])


class EarlierHome(HallRun):
    """Orders in several states, made by the hall of an earlier version and then opened by this one."""

    title, scenarios = "a folder of an earlier version", 1

    def run_all(self) -> None:
        self.set_up()
        self.part("orders of the earlier version", "sue", self.moved)

    def moved(self, check, result):
        now, records = self.where["ben"], self.nodes["ben"] / HOME / "staged"
        self.where["ben"] = now | {"PYTHONPATH": str(source(EARLIER, self.folder / "earlier"))}
        self.start_hall()
        orders, start, longer = {}, self.seen(), charge(len(QUESTION) + 2, len(TEXT))
        for number, name in enumerate(("settled", "delivered")):
            self.press(f"earlier-version-{number}", f"{QUESTION} {number}")
            orders[name] = self.over(f"earlier-version-{number}")["order"]
        self.ends(orders["settled"], cost=longer)
        self.until(lambda: self.plain.market().staged().order(orders["settled"]).state == "Settled", "end of an order")
        before = self.seen()
        self.hold_blocks()
        self.press("earlier-version-9")
        self.under_way(1, before)
        self.one_block()
        self.under_way(2, before)
        self.kill_hall()
        files = {p.stem: p.read_bytes() for p in records.glob("0x*.json")}
        [orders["unknown"]] = set(files) - set(orders.values())
        self.where["ben"] = now
        self.start_hall()
        with self.nothing_moves(check, "looking"):
            rows = {r["order"]: r for r in self.hall("streams")["orders"]}
            check("all orders are there", set(rows) == set(orders.values()))
            self.pays(check, "settled", rows[orders["settled"]], state="confirmed", charged=str(longer), final=True)
            self.pays(check, "delivered", rows[orders["delivered"]], state="confirmed", final=False)
            self.pays(check, "unknown", rows[orders["unknown"]], state="unknown", about="payment")
            self.pays(check, "asked for by its key", self.job("earlier-version-9"), state="unknown", order=orders["unknown"])
            check("the answer can be read", self.hall(f"streams/{orders['delivered']}/text")["text"] == TEXT)
            check("a new order is refused", self.refusal("this-version-0001", OTHER) == ("maybe_paid", orders["unknown"]))
        check("the records are as they were", {p.stem: p.read_bytes() for p in records.glob("0x*.json")} == files)
        self.let_go()
        self.press("earlier-version-9")
        check("the same press goes on with the same order", self.over("earlier-version-9")["order"] == orders["unknown"])
        self.adds_up(check, "open")
        for name, action in (("delivered", "reject"), ("unknown", "confirm")):
            self.ends(orders[name], action)
        contract = self.plain.market().staged()
        for name, state, gross in (("settled", "Settled", longer), ("delivered", "Rejected", longer), ("unknown", "Settled", COST)):
            self.finished(check, result, "ben", "sue", name, contract, orders[name], gross, state)
        end = self.seen()
        check("three payments, three runs, nine transactions", tuple(end[k] - start[k] for k in ("payments", "runs", "transactions")) == (3, 3, 9))
        check("no allowance and no place left", (end["allowances"], end["places"]) == (0, 0))
        self.adds_up(check, "settled")


RUNS = (MarketBySteps, MarketAllowance, MarketFixed, DirectBySteps, DirectEarlier, MarketEarlier, DirectLate, EarlierHome)


def exercise(timeout: float, only: str = "") -> dict:
    """All of them side by side. Each has a time limit of its own, so that none is left behind."""
    began, chosen = time.monotonic(), [r for r in RUNS if only in r.__name__]
    with ThreadPoolExecutor(len(chosen)) as pool:
        try:
            done = dict(zip((r.title for r in chosen), pool.map(lambda kind: run(timeout, kind), chosen), strict=True))
        except KeyboardInterrupt:
            for one in RetryRun.all_of_them:  # each cleans up after itself
                one.stop_at = 0
            raise
    ends = [r["cleanup"] for r in done.values() if "cleanup" in r]
    report = {"passed": all(r["passed"] for r in done.values()), "seconds": round(time.monotonic() - began, 1), "parts": done,
              "cleanup": {k: all(e[k] for e in ends) if k == "temporary_folder_removed" else sum(e[k] for e in ends) for k in ends[0]}}
    if any(s in json.dumps(report, ensure_ascii=False) for s in (QUESTION, OTHER, TEXT)):
        return {"passed": False, "error": {"category": "private data in the report"}, "parts": {}}
    return report


def table(report: dict) -> str:
    lines = [f"{'order':62} {'ends':8} {'locked':>7} {'back':>7} {'net':>7} {'fee':>5} {'sent':>4}"]
    for title, part in report["parts"].items():
        lines.append(title)
        for r in part.get("scenarios", ()):
            lines.append(f"  {'ok' if r['passed'] else 'NO'}  {r['name']}")
            lines += [f"      {o['what']:56} {o['ends']:8} {o['locked']:7} {o['back']:7} {o['net']:7} {o['fee']:5} {o.get('transactions', ''):>4}"
                      for o in r["orders"]]
        if not part["passed"]:
            lines.append("  FAILED: " + json.dumps({k: part.get(k) for k in ("error", "books", "logs_are_clean", "listings_are_clean", "cleanup")}))
    return "\n".join([*lines, f"passed in {report['seconds']} s" if report["passed"] else "FAILED"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--own-program", choices=["staged", "metered"], help=argparse.SUPPRESS)
    parser.add_argument("--market", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--only", default="", help="those with this in their name: " + ", ".join(r.__name__ for r in RUNS))
    parser.add_argument("--json", action="store_true", help="the whole report instead of a table")
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    options = parser.parse_args()
    if options.own_program:
        own_program(options.own_program, options.market)
        return 0
    try:
        report = exercise(options.timeout, options.only)
    except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001
        report = {"passed": False, "error": describe(error), "parts": {}}
    print(json.dumps(report, indent=2) if options.json else table(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
