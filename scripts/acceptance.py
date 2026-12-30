"""One command for the whole trade, from the listing to money, dispute and recovery. 一条命令演练整个交易过程。

  uv run python scripts/acceptance.py
  uv run python scripts/acceptance.py --out report --pictures     # also a folder with the report and pictures

Two buyers, three sellers, a relay and a reviewer, each a program of its own as in `no_center_nodes.py`, on 127.0.0.1
with a new test chain, throwaway keys, worthless tokens and a stand-in instead of a model. Everything goes well, the
seller breaks its word, the buyer breaks its word, somebody is cut off, money is refunded, a payment is blocked and
collected later, an appeal is entered, a damaged seller is restored, and in the end both sellers leave. For each of it:
who had how much before and after. In the end every order is compared with the coins that really moved.

SIMULATED: this shows nothing about real models, their quality, real networks or real USDC. The report says so, too.
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from hall_nodes import Page
from market_nodes import FEE, NET, PRICE, run
from no_center_nodes import SETTLED, NoCenterRun
from streaming_nodes import WHOLE
from two_nodes import ANSWER, Failed, describe

from peercompute.chain import ChainError
from peercompute.devchain import find_anvil
from peercompute.procs import interrupt_on_termination, kill_tree

BROWSER = Path(__file__).resolve().parents[1] / "tests" / "acceptance_browser.cjs"
WORDS = {"bob": "the sellers private words", "buyer": "the buyers private words", "reviewer": "the reviewers private words"}
KINDS = {"listing": "挂牌", "normal": "正常", "seller": "卖家违约", "buyer": "买家违约", "cut": "断线", "refund": "退款", "kept": "付款受阻",
         "dispute": "争议", "recovery": "恢复", "leaving": "退出"}
NOT_PROVEN = {
    "model": "没有运行真实模型。回答来自替身程序，无法说明卖家真的运行了所说的模型。页面上标为“实测”的速度，也是替身程序的速度。",
    "quality": "没有评判回答好坏。程序只核对签名、单号、字数和摘要，付款不等于质量合格。",
    "network": "只有一台电脑，全部走 127.0.0.1。没有验证不同网络、家用路由器、真实延迟或攻击流量。",
    "money": "只有本机测试链上的模拟 USDC。没有接入真实 USDC、真实钱包、公共测试网或主网。",
    "contracts": "合约有自动测试，但没有经过独立安全审计。",
    "count": "这里的程序都如实计数。虚报用量由合约测试和 tests/test_streaming.py 覆盖，本次演练没有演示。",
    "people": "没有验证真实身份。同一个人可以有许多地址；World ID 只有模拟。",
}
PICTURES = [  # which page, which tab, name of the file; perhaps a button of one card to press before, and then only a part
    {"page": "hall", "tab": "找算力", "name": "market"},
    {"page": "hall", "tab": "我的订单", "name": "orders"},
    {"page": "hall", "tab": "我的订单", "name": "dispute", "card": "已拒收", "press": "争议中心", "part": ".case"},
    {"page": "hall", "tab": "维护费", "name": "fees"},
    {"page": "console", "tab": None, "name": "seller"},
]
HOME = ".peercompute/provider"


class AcceptanceRun(NoCenterRun):
    names = ("operator", "alice", "bob", "direct", "buyer", "dora", "relay-1", "reviewer")
    readers = ("dora", "alice")
    hall_of = "buyer"
    scenarios = 16
    secret_count = NoCenterRun.secret_count + 1 + len(WORDS)  # the key of the reviewer, and what was written
    pictures: Path | None = None
    tell = staticmethod(lambda text: None)

    def set_up(self) -> None:
        self.tell("正在启动本机模拟链、三个卖家、两个买家和一个转发程序……")
        super().set_up()
        shutil.copy(self.nodes["operator"] / "deployment.json", self.nodes["reviewer"])
        for name, words in WORDS.items():
            (self.nodes[name] / "words.txt").write_text(words, encoding="utf-8")
        self.parties["reviewer"] = self.accounts["reviewer"] = self.cli("reviewer", "dispute", "address").stdout.strip()
        self.cli("operator", "dev", "faucet", self.parties["reviewer"], "--amount", 0)  # only what sending costs
        self.start_relay("relay-1", sellers=[self.seller_url("alice"), self.seller_url("bob")])
        self.start_balances = self.measure()["balances"]

    # -- telling it ---------------------------------------------------------------------------------
    def scene(self, kind: str, title: str, name: str, action, changes: dict, *args, seller: str | None = None, **more) -> None:
        before = self.measure()["balances"]
        try:
            self.scenario(name, action, changes, *args, **more)
        finally:
            result, after = self.results[-1], self.measure()["balances"]
            result |= {"kind": kind, "title": title, "buyer_was": self.who, "seller_was": seller, "balances": {
                n: [before[n], after[n]] for n in (self.who, seller, "maintenance") if n}}
            self.tell(f"{'通过' if result['passed'] else '失败'}  {KINDS[kind]}：{title}")

    # -- scenarios ----------------------------------------------------------------------------------
    def listed_and_quoted(self, check, new_order) -> None:
        relay = self.relay_url("relay-1")
        self.until(lambda: all(r["state"] == "fresh" for r in self.look("dora", relay)["by"].values()), "both sellers at the relay")
        found, said = self.together(self.listed, lambda: self.cli("buyer", "market", "quote", self.ref("alice")).stdout)
        check("both sellers are listed", found == {self.ref("alice"): 1, self.ref("bob"): 1})
        quote = json.loads(said)["estimate"]
        check("total, net and fee are shown before", (quote["buyer_pays_in_total"], quote["seller_net"], quote["maintenance_fee"]) == (PRICE, NET, FEE))

    def bought(self, check, new_order) -> None:
        self.purchase("alice", check)

    def by_use_bought(self, check, new_order) -> None:
        said = self.ask("by use")["peercompute"]
        check("both counted the same", said["counted"] == said["reported"] and said["cost"] == str(WHOLE))
        self.decide(said["order"], "confirm")

    def other_price_than_listed(self, check, new_order) -> None:
        """The listing says less than the seller's program asks."""
        self.other_price("bob", PRICE - 1)
        said = self.cli("buyer", *self.order("bob", 2), code=1).stderr
        check("refused, nothing paid", "nothing was paid" in said or "above the limit" in said)
        self.other_price("bob", PRICE)  # revision 3

    def paid_and_gone(self, check, new_order) -> None:
        """The seller took the order and is never heard of again. Nobody else is needed for the refund."""
        self.model.hold()
        buying = self.start("dora", *self.order("bob", 3))
        self.wait_for(buying, self.model.entered.is_set, "buyer")
        for process in (self.programs["bob"], buying):
            kill_tree(process)
        self.model.release()
        order = new_order()
        self.cli("dora", "buyer", "refund", order, code=1)
        check("not before the time is over", self.buyer_orders()[order] == "Funded")
        self.advance(305)  # well past it: the clock of a computer may be set back a little
        self.cli("dora", "buyer", "refund", order)

    def silent(self, check, new_order) -> None:
        order = self.left_open("alice", new_order)
        self.advance(605)
        self.until(lambda: self.buyer_orders()[order] == "Settled", "claim by the seller")
        check("the seller collected without the buyer", True)

    def left_open(self, seller: str, new_order, revision: int = 1) -> str:
        """The buyer's program is killed while the model is busy. The answer comes when nobody waits for it."""
        self.model.hold()
        buying = self.start(self.who, *self.order(seller, revision))
        self.wait_for(buying, self.model.entered.is_set, "buyer")
        kill_tree(buying)
        self.model.release()
        order = new_order()
        self.until(lambda: self.buyer_orders()[order] == "Delivered", "delivery")
        return order

    def refused_after_reading(self, check, new_order) -> None:
        order = self.ask("refused")["peercompute"]["order"]
        check("what was confirmed is paid", self.decide(order, "reject")["cost"] == str(WHOLE))

    def refused_fixed_price(self, check, new_order) -> None:
        self.start_program("bob")
        self.wait_ready("bob")
        self.disputed = order = self.left_open("bob", new_order, 3)
        self.cli("buyer", "buyer", "fetch", order, "--wait", 30)
        self.cli("buyer", "buyer", "reject", order)

    def buyer_cut_off(self, check, new_order) -> None:
        """In the middle of an answer the buyer loses its program, its page and the relay."""
        check("the first half came before the end", self.begin("cut") == ANSWER[:len(ANSWER) // 2])
        for process in (self.api, self.hall.process):
            kill_tree(process)
        self.kill_relay("relay-1")
        self.model.release()
        self.start_api()
        said = self.ask("cut")
        check("the rest without a gap", said["choices"][0]["message"]["content"] == ANSWER)
        self.decide(said["peercompute"]["order"], "confirm")
        self.hall = Page(self, self.hall_of, "market", "hall")
        check("the page knows its orders again", self.hall("orders/" + self.disputed)["state"] == "Rejected")

    def seller_cut_off(self, check, new_order) -> None:
        self.begin("killed")
        calls = self.model.calls
        kill_tree(self.programs["alice"])
        self.start_program("alice")
        self.model.release()
        self.wait_ready("alice")
        self.until(lambda: self.buyer_orders()[new_order()] == "Refunded", "refund by the seller")
        check("no second inference", self.model.calls == calls)

    def cannot_deliver(self, check, new_order) -> None:
        # The stand-in writes more than this order allows, so the seller must not deliver it and gives the money back.
        self.cli("buyer", *self.order("alice", 1, "--max-tokens", 1), code=1)

    def disputed_order(self, check, new_order) -> None:
        def enter(node: str, command: str, *more) -> None:
            self.cli(node, "dispute", command, self.disputed, "--text-file", "words.txt", *more)

        enter("bob", "appeal")
        enter("buyer", "answer")
        enter("reviewer", "review", "--position", 1)
        console = Page(self, "bob", "provider", "console", "--admin-port", self.ports["bob"][1])
        files = self.hall(f"orders/{self.disputed}/case/evidence", {"with_answer": True})["files"]
        changed = [{**files[0], "output": "another answer"}, *files[1:]]
        for name, given, right in (("the buyer's evidence holds", files, True), ("a changed answer is found out", changed, False)):
            told = console("case-check", {"order": self.disputed, "files": given})
            check(name, len(told["files"]) >= 2 and all(f["fits"] == (right or n > 0) for n, f in enumerate(told["files"])) and told["fault"] == "never decided here")
        kill_tree(console.process)
        seen = json.loads(self.cli("dora", "dispute", "show", self.disputed).stdout)
        check("everybody sees three entries", [e["entry"] for e in seen["entries"]] == ["appeal", "answer", "review"])
        check("an unknown reviewer does not count", seen["reviews_not_counted"] == 1)
        enter("buyer", "withdraw-rejection")
        seen = json.loads(self.cli("dora", "dispute", "show", self.disputed).stdout)
        check("put right, the money stays as it was", (seen["status"], seen["order_state"]) == ("rejection withdrawn", "rejected"))

    def payee_blocked(self, check, new_order) -> None:
        """As the issuer of a real coin could, the simulated one blocks the seller just when the order ends."""
        order = self.ask("blocked")["peercompute"]["order"]
        self.issuer("blacklist", self.parties["alice"])
        before = self.plain.balance(self.parties["alice"])
        self.decide(order, "confirm")
        books = self.settlement()
        check("the order ended, and the rest was paid", self.buyer_orders()[order] == "Settled")
        check("the part of the seller is kept", sum(int(c["kept"]) for c in books["contracts"]) == WHOLE - WHOLE // 100
              and self.plain.balance(self.parties["alice"]) == before)
        self.cli("alice", "market", "collect", "--home", HOME, code=1)
        self.issuer("unBlacklist", self.parties["alice"])
        self.cli("alice", "market", "collect", "--home", HOME)
        check("collected once, nothing is kept any more", json.loads(self.cli("alice", "market", "collect", "--home", HOME).stdout)["collected"] == []
              and sum(int(c["kept"]) for c in self.settlement()["contracts"]) == 0)

    def issuer(self, what: str, *values) -> None:
        coin, w3 = self.plain.token.functions, self.plain.w3
        w3.eth.wait_for_transaction_receipt(coin[what](*values).transact({"from": coin.issuer().call()}))

    def settlement(self) -> dict:
        """Every order against the coins that moved. The command fails if anything does not add up."""
        return json.loads(self.cli("dora", "market", "settlement").stdout)

    def books(self) -> dict:
        both = (("buyer", "buyer"), ("dora", "buyer"), ("alice", "provider"), ("bob", "provider"))
        moved, *own = self.together(self.settlement, *(lambda n=n, r=r: json.loads(self.cli(n, r, "reconcile").stdout) for n, r in both))
        return {**super().books(), "every_order_as_the_coins_moved": moved["agrees"], "orders_compared": len(moved["orders"]),
                "nothing_kept": all(c["kept"] == c["balance"] == "0" for c in moved["contracts"]),
                "own_records_agree": all(o["counts"]["unknown"] == 0 for o in own)}

    def restored(self, check, new_order) -> None:
        """With an open order: stop, upgrade, lose the database, restore, start, and finish the order."""
        order = self.left_open("bob", new_order, 3)
        kill_tree(self.programs["bob"])
        before = self.upgrade("check")
        done = self.upgrade("run")
        check("one order is open, and counted", done["unfinished"] == before["unfinished"] >= 1)
        check("backed up, rehearsed, taken over", done["rehearsal"] is not None and done["before"] == done["now"])
        for file in (self.nodes["bob"] / HOME).glob("orders.sqlite*"):
            file.unlink()
        self.upgrade("restore")
        self.start_program("bob")
        self.wait_ready("bob")
        done = self.cli("buyer", "buyer", "fetch", order, "--wait", 30)
        check("the answer is still there", ANSWER in done.stdout)
        self.cli("buyer", "buyer", "confirm", order)

    def upgrade(self, command: str, node: str = "bob") -> dict:
        return json.loads(self.cli(node, "upgrade", command, HOME).stdout)

    def sellers_leave(self, check, new_order) -> None:
        self.together(*(lambda n=n: self.cli(n, "market", "withdraw", "chat") for n in ("alice", "bob")))
        check("nothing is offered any more", self.listed() == {})
        self.cli("buyer", *self.order("alice"), code=1)
        for name in ("alice", "bob"):
            kill_tree(self.programs[name])
        now = self.together(*(lambda n=n: self.upgrade("check", n) for n in ("alice", "bob")))
        check("no order is left unfinished", [n["unfinished"] for n in now] == [0, 0])

    def run_all(self) -> None:
        self.set_up()
        paid = dict(payments=1, inferences=1, buyer_transactions=3)
        alice, bob = ({**SETTLED, name: NET} for name in ("alice", "bob"))
        by_use = {"buyer": -WHOLE, "alice": WHOLE - WHOLE // 100, "maintenance": WHOLE // 100}
        scene = self.scene
        scene("listing", "两家挂牌，买家查看报价和费用", "listed and quoted", self.listed_and_quoted, {}, seller="alice")
        scene("normal", "固定价成交，买家验收", "bought and accepted", self.bought, alice, "Settled", seller="alice", **paid)
        scene("normal", "按量成交，双方计数一致", "paid by use", self.by_use_bought, by_use, "Settled", seller="alice", **paid)
        scene("normal", "直连成交，不收维护费", "direct, no fee", self.known_seller, {"buyer": -PRICE, "direct": PRICE}, "Settled", seller="direct", **paid)
        scene("seller", "挂低价、要高价，付款前拒绝", "asks more than listed", self.other_price_than_listed, {}, seller="bob")
        scene("seller", "收款后不交付，到期后买家自己取回全款", "paid and never delivered", self.paid_and_gone, {}, "Refunded", seller="bob", who="dora", **paid)
        scene("buyer", "收到后不表态，验收期满卖家自动收款", "silent buyer", self.silent, alice, "Settled", seller="alice",
              **paid | {"buyer_transactions": 2})
        scene("buyer", "按量单读完再拒收，已确认的照付", "refused after reading", self.refused_after_reading, by_use, "Rejected", seller="alice", **paid)
        scene("buyer", "固定价单拒收，双方各担一半", "refused, split", self.refused_fixed_price,
              {"buyer": -125_000, "bob": 123_750, "maintenance": 1_250}, "Rejected", seller="bob", **paid)
        scene("dispute", "卖家申诉，买家说明并更正，款项不变", "appeal and correction", self.disputed_order, {}, seller="bob", buyer_transactions=2)
        scene("cut", "买家中途断线，重连后续读并付款", "buyer cut off", self.buyer_cut_off, by_use, "Settled", seller="alice", **paid)
        scene("cut", "卖家中途断线，重启后自动退款", "seller cut off", self.seller_cut_off, {}, "Refunded", seller="alice",
              **paid | {"buyer_transactions": 2})
        scene("refund", "卖家无法按约定交付，马上全额退款", "cannot deliver", self.cannot_deliver, {}, "Refunded", seller="alice",
              **paid | {"buyer_transactions": 2})
        scene("kept", "卖家账户被冻结，款项留在合约，解冻后领回", "payee blocked", self.payee_blocked, by_use, "Settled", seller="alice", **paid)
        scene("recovery", "带着未结订单升级，数据库损坏后恢复", "upgraded and restored", self.restored, bob, "Settled", seller="bob", **paid)
        if self.pictures:
            self.take_pictures()
        scene("leaving", "两个卖家撤牌退出，没有未结订单", "sellers leave", self.sellers_leave, {}, seller="alice")
        self.end_balances = self.measure()["balances"]

    # -- pictures -----------------------------------------------------------------------------------
    def take_pictures(self) -> None:
        self.tell("正在截图……")
        console = Page(self, "alice", "provider", "console", "--admin-port", self.ports["alice"][1])
        plan = self.folder / "pictures.json"  # with the keys of the pages, so not on the command line
        plan.write_text(json.dumps({"shots": PICTURES, "out": str(self.pictures.resolve()), "private": self.secrets(), "pages": {
            name: f"http://127.0.0.1:{page.port}/#key={page.http.headers['x-peercompute-key']}" for name, page in (("hall", self.hall), ("console", console))}}),
            encoding="utf-8")
        done = subprocess.run(["node", str(BROWSER), str(plan)], capture_output=True, encoding="utf-8", timeout=self.left("pictures"))
        if done.returncode:
            raise Failed("no pictures", "pages in the browser", exit_code=done.returncode)

    def secrets(self) -> list[str]:
        return [*super().secrets(), *WORDS.values()]


# -- the report ---------------------------------------------------------------------------------------
def coins(units: int) -> str:
    """Whole numbers only: 1 simulated USDC is 1000000 units."""
    return f"{'-' if units < 0 else ''}{abs(units) // 1_000_000}.{abs(units) % 1_000_000:06d}"


def totals(nodes: AcceptanceRun) -> dict:
    """From the start to the end. What everybody has together must not change by a single unit."""
    start, end = getattr(nodes, "start_balances", None), getattr(nodes, "end_balances", None)
    if not (start and end):
        return {}
    return {"accounts": {n: [start[n], end[n]] for n in start}, "together": [sum(start.values()), sum(end.values())]}


def markdown(report: dict) -> str:
    def row(*cells) -> str:
        return "| " + " | ".join(map(str, cells)) + " |"

    def moved(pair: list[int]) -> list[str]:
        return [coins(pair[0]), coins(pair[1]), ("+" if pair[1] > pair[0] else "") + coins(pair[1] - pair[0]) if pair[0] != pair[1] else "不变"]

    def whole(pair: list[int] | None) -> str:
        return "{} → {}<br>**{}**".format(*moved(pair)) if pair and pair[0] != pair[1] else f"{coins(pair[0])}<br>不变" if pair else "—"

    names = {"buyer": "买家一", "dora": "买家二", "alice": "卖家甲", "bob": "卖家乙", "direct": "直连卖家", "maintenance": "维护费账户", "reviewer": "复核人"}
    states = {"Settled": "已结算", "Rejected": "已拒收", "Refunded": "已退款", None: "没有新订单"}
    lines = ["模拟 USDC，仅本机测试链。单位：模拟 USDC，没有价值。" + ("全部通过。" if report["passed"] else "**没有全部通过。**"), "",
             row("场景", "订单", "买家：前 → 后", "卖家：前 → 后", "维护费账户：前 → 后", "三方差额合计"), row(*["---"] * 5, "---:")]
    for r in report["scenarios"]:
        if "balances" in r:
            pairs = [r["balances"].get(r["buyer_was"]), r["balances"].get(r["seller_was"]), r["balances"].get("maintenance")]
            lines.append(row(f"{KINDS[r['kind']]}：{r['title']}", states[r["state"]] if r["passed"] else "**失败**", *map(whole, pairs),
                             sum(b - a for a, b in filter(None, pairs))))
    if report.get("totals"):
        lines += ["", row("从头到尾", "开始", "结束", "差"), row("---", *["---:"] * 3)]
        lines += [row(names[n], *moved(p)) for n, p in report["totals"]["accounts"].items() if n in names]
        held = [sum(p[i] for n, p in report["totals"]["accounts"].items() if n not in names) for i in (0, 1)]
        lines += [row("合约里锁着的", *moved(held)), row("合计", *moved(report["totals"]["together"]))]
    return "\n".join([*lines, "", "**没有证明的事：**", "", *(f"- {text}" for text in NOT_PROVEN.values())]) + "\n"


def missing(pictures: bool) -> str | None:
    try:
        find_anvil()
    except ChainError:
        return "缺少本机测试链程序。请先运行：npm ci --prefix contracts"
    if pictures and not (shutil.which("node") and subprocess.run(["node", str(BROWSER), "--check"], capture_output=True).returncode == 0):
        return ("截图需要 Node.js 和 Playwright。请先运行：npm install -g playwright，再运行：playwright install chromium。"
                "不加 --pictures 也能完成演练。")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, default=500, help="seconds until the run is abandoned")
    parser.add_argument("--json", action="store_true", help="print only the report, as JSON")
    parser.add_argument("--out", type=Path, help="folder for report.json and report.md")
    parser.add_argument("--pictures", action="store_true", help="also pictures of both pages into that folder; needs Playwright")
    options = parser.parse_args()
    if options.pictures and not options.out:
        parser.error("--pictures needs --out")
    if lacks := missing(options.pictures):
        print(lacks, file=sys.stderr)
        return 2
    if options.out:
        options.out.mkdir(parents=True, exist_ok=True)
    made = []

    class Watched(AcceptanceRun):
        pictures = options.out if options.pictures else None
        tell = staticmethod((lambda text: None) if options.json else (lambda text: print(text, flush=True)))

        def __init__(self, *args):
            super().__init__(*args)
            made.append(self)

    try:
        report = run(options.timeout, Watched)
        if "scenarios" in report:
            report |= {"totals": totals(made[0]), "simulated": True, "not_proven": NOT_PROVEN}
            together = report["totals"].get("together", [0, 1])
            report["passed"] = report["passed"] and together[0] == together[1]
    except (Exception, KeyboardInterrupt) as error:
        report = {"passed": False, "error": describe(error)}
    text = json.dumps(report, indent=2, ensure_ascii=False)
    readable = markdown(report) if "scenarios" in report else "演练没有完成。\n"
    print(text if options.json else "\n" + readable)
    if not report["passed"] and not options.json:
        print(json.dumps(report["error"], indent=2))
    if options.out:
        (options.out / "report.json").write_text(text + "\n", encoding="utf-8", newline="\n")
        (options.out / "report.md").write_text(readable, encoding="utf-8", newline="\n")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
