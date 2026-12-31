"""The buyer's hall without the test chain: it starts, shows the last bill that was read, and does nothing else.

Between the page and the hall stands a door. Without a chain there is no hall behind it at all: no key is loaded, no wallet is
started, and whatever is not looking is refused. If the chain is lost later, the door closes: the hall can still be looked at, but
nothing is asked of it that has an effect, and its account signs nothing.

It opens only when the user asks, and only after everything was looked at again: that it is the same chain, that the contracts are
the right ones, that it is the same wallet, and that every order that was paid is still there with the same end. Nothing is tried again
by itself, and no payment is ever repeated: whatever was begun before the door closed is over, even if it was not finished. An order whose payment is unknown stays unknown until somebody looks at it.

The bill is kept per wallet, chain and contracts. It holds what the bill shows: no question, no answer, no key.
"""

import json
import re
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Literal

from eth_utils import is_checksum_address, keccak
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from web3 import HTTPProvider, Web3

from . import bill, statement
from .advice import passed
from .chain import UNREACHABLE, Chain, ChainError, Deployment, NotSigned
from .hall import PAGES, Body, Hall, OrderId, hall_app
from .history import AMOUNTS, DAMAGED, LATEST, SIZES, Bill, Pages, Records
from .local import existing_address, load_or_create_key, read_private, write_private
from .protocol import CHAIN_ID, STATES
from .recovery import FOLDERS, on_record
from .wallet import WalletAccount
from .webui import Problem, new_app

FOLDER, VERSION = "offline", 1
FILES = 10  # a test chain that is made anew each day leaves one each time; the oldest go
FRESH = 600  # seconds after which a kept bill is called out of date
PATIENCE = 3  # seconds for the question whether the chain is there
AGAIN = 10  # seconds between two bills that are kept while somebody only looks
LINK = "x-peercompute-link"  # on every answer, so that the page notices at once
WITH_A_FEE = ("market", "node_market", "metered_market", "staged_market")
CLOSED = "this program is not connected and checked"  # looked for in webui.PHRASES
# Which opening of the door a request came through. It goes along into the threads of the hall (copy_context). Without it nothing is signed.
BEGUN: ContextVar[object | None] = ContextVar("begun", default=None)

# Why the door is closed: for the page, in both languages. None of these did anything.
WHY = {
    "unreachable": ("连不上测试链。", "The test chain does not answer."),
    "other_chain": ("这个地址后面是另一条测试链，与原来核对过的不是同一条。已保持只读。确实要用这条链，请关闭程序后重新启动。",
                    "Another test chain is behind this address, not the one that was checked before. Still read only. If you do want this chain, close the program and start it again."),
    "other_contracts": ("测试链上的合约与部署文件不一致，没有通过核对。已保持只读。",
                        "The contracts on the test chain are not those of the deployment file. Still read only."),
    "other_wallet": ("这个文件夹里的测试钱包不是原来的那一个。已保持只读。请关闭程序后检查。",
                     "The test wallet in this folder is not the one from before. Still read only. Close the program and look at the folder."),
    "wallet_moved": ("模拟钱包已退出，或换到了别的账户或链。已保持只读。请关闭程序后重新启动。",
                     "The simulated wallet has ended or was switched to another account or chain. Still read only. Close the program and start it again."),
    "orders_differ": ("测试链上的订单与之前核对过的不一致：有付过款的订单不见了，或结果变了。已保持只读，没有付款。请关闭程序后运行 buyer reconcile 核对。",
                      "The orders on the test chain are not as they were: a paid order is gone, or its end is another one. Still read only, nothing was paid. Close the program and run buyer reconcile."),
    "incomplete": ("测试链给出的订单记录不完整，或正在变化，这次没有核对完。已保持只读，可以稍后再核对。",
                   "The test chain gave an incomplete history, or it was changing, so the check did not finish. Still read only. Try again later."),
}
READ_ONLY = "现在是离线只读，不能下单、付款、签名或改动订单。这次操作没有执行，也不会自动重试。请先点“重新连接并核对”。"
STEPS = ("chain", "contracts", "wallet", "orders")


class Silent(Exception):
    """No answer from the chain."""


def contracts_of(deployment: Deployment) -> str:
    """Names one coin with all contracts around it."""
    named = {k: v for k, v in vars(deployment).items() if v is not None}
    return "0x" + keccak(json.dumps(named, sort_keys=True).encode()).hex()


# -- the bill that was read last ------------------------------------------------------------------------------------
def _hash(value) -> bool:
    return isinstance(value, str) and re.fullmatch("0x[0-9a-f]{64}", value) is not None


def _moment(value) -> bool:
    return type(value) is int and 0 <= value < LATEST


def _none_or(check: Callable) -> Callable:
    return lambda value: value is None or check(value)


def _word(value) -> bool:
    return isinstance(value, str) and re.fullmatch("[a-z_]{1,40}", value) is not None


_amount = _none_or(lambda value: isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 78)
ROW = {
    "order": _hash, "contract": _none_or(is_checksum_address), "kind": lambda v: v in FOLDERS.values(),
    "way": lambda v: v in ("market", "direct", None), "seller": _none_or(is_checksum_address),
    "model": _none_or(lambda v: isinstance(v, str) and len(v) <= 200), "at": _none_or(_moment),
    "at_is": lambda v: v in ("paid", "quote_until", None), "state": lambda v: v in ("settled", "open", "unpaid", "unknown"),
    "chain": lambda v: v is None or v in STATES, **dict.fromkeys((*AMOUNTS, "at_most"), _amount), "why": _none_or(_word), "record": _word,
}
FIELDS = {"version": lambda v: v == VERSION and type(v) is int, "address": is_checksum_address, "chain_id": lambda v: v == CHAIN_ID, "genesis": _hash,
          "contracts": _hash, "block": _moment, "as_of": _moment, "saved_at": _moment, "others": _moment, "rows": lambda v: isinstance(v, list)}


def _mark(said: dict) -> str:
    """Against damage, not against somebody who writes into this folder."""
    return "0x" + keccak(json.dumps(said, sort_keys=True, ensure_ascii=True).encode()).hex()


class Kept:
    """The last bill of one wallet, on one chain, with one set of contracts. Never one for another."""

    def __init__(self, home: Path, address: str, deployment: Deployment):
        self.folder, self.address, self.contracts = Path(home) / FOLDER, address, contracts_of(deployment)

    def save(self, found: Bill, genesis: str) -> None:
        said = {"version": VERSION, "address": self.address, "chain_id": CHAIN_ID, "genesis": genesis, "contracts": self.contracts,
                "block": found.block, "as_of": found.as_of, "saved_at": int(time.time()), "others": found.others, "rows": found.rows}
        name = keccak(text=f"{self.address} {CHAIN_ID} {genesis} {self.contracts}").hex()[:32]
        write_private(self.folder / f"{name}.json", json.dumps(said | {"mark": _mark(said)}, ensure_ascii=True))
        for old in sorted(self.folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[FILES:]:
            old.unlink(missing_ok=True)

    @staticmethod
    def _read(path: Path) -> dict:
        said = json.loads(read_private(path))
        mark = said.pop("mark")
        if mark != _mark(said) or said.keys() != FIELDS.keys() or not all(check(said[name]) for name, check in FIELDS.items()):
            raise ValueError
        for row in said["rows"]:
            if row.keys() != ROW.keys() or not all(check(row[name]) for name, check in ROW.items()):
                raise ValueError
        return said | {"all": bill.sums(said["rows"])}

    def load(self) -> tuple[dict | None, int, int]:
        """The newest that belongs to this wallet and these contracts; how many belong elsewhere; how many cannot be read."""
        mine, elsewhere, damaged = [], 0, 0
        for path in self.folder.glob("*.json"):
            try:
                said = self._read(path)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OSError):
                damaged += 1
                continue
            if (said["address"], said["contracts"]) == (self.address, self.contracts):
                mine.append(said)
            else:
                elsewhere += 1
        mine.sort(key=lambda s: s["saved_at"])
        return (mine[-1] if mine else None), elsewhere + len(mine[:-1]), damaged


class LastBill(Records, Pages):
    """What can be said without the chain: the kept bill as it was, and as unknown whatever may have happened since."""

    def __init__(self, home: Path, address: str, deployment: Deployment, said: dict | None):
        Records.__init__(self, home)
        Pages.__init__(self, address)
        self.deployment, self.said = deployment, said

    def recorded(self) -> int | None:
        """By the names of the files alone: the page asks for it often, and reading a held file may take seconds."""
        try:
            return len(set().union(*on_record(self.home).values()))
        except OSError:
            return None

    def collect(self) -> Bill:
        if self.said is None:
            raise Problem("no_cache", "本机没有这个钱包、这条链和这组合约的账单缓存，所以没有账单可看。这不表示没有订单或没有花费："
                          + ("本机记录现在读不了。" if (n := self.recorded()) is None else f"本机记录里有 {n} 单，要连上测试链才能核对。"), 503)
        self._unread.clear()
        here, rows = self._records(), []
        for row in self.said["rows"]:
            notes = here.pop(row["order"], {})
            # Certainly unpaid is only what could not be paid any more when the chain was read. The others may have been paid since.
            if row["state"] == "unpaid" and not (row["at"] is not None and passed(row["at"], self.said["as_of"])):
                row = self._unknown(row["order"], notes) if notes else {**row, **dict.fromkeys(AMOUNTS), "state": "unknown", "why": "unreachable", "chain": None}
            rows.append(row)
        others = 0
        for order_id, notes in here.items():
            buyers = {n.buyer for n in notes.values() if n is not DAMAGED}
            if buyers and self.buyer not in buyers:
                others += 1
            else:
                rows.append(self._unknown(order_id, notes))
        rows.sort(key=lambda row: -(row["at"] or 0))  # those that were kept stay among themselves as they were
        return Bill(rows, self.said["block"], self.said["as_of"], max(others, self.said["others"]), bill.sums(rows))

    def _unknown(self, order_id: str, notes: dict) -> dict:
        """An order in this folder of which the kept bill knows nothing certain."""
        read = {kind: n for kind, n in notes.items() if n is not DAMAGED}
        kind = next(iter(read or notes))
        note = read.get(kind)
        fields = [k for k, v in vars(self.deployment).items() if note and v == note.escrow]
        at = note.until if note and note.until < LATEST else None
        return {"order": order_id, "contract": note and note.escrow, "kind": kind, "seller": note and note.seller, "model": note and note.model,
                "way": None if not fields else "market" if fields[0] in WITH_A_FEE else "direct", "at": at, "at_is": None if at is None else "quote_until",
                "state": "unknown", "chain": None, **dict.fromkeys(AMOUNTS), "at_most": str(max(n.amount for n in read.values())) if read else None,
                "why": "unreachable", "record": "differs" if len(notes) > 1 else "kept" if note else "unreadable"}


def differences(old: list[dict], new: list[dict]) -> list[str]:
    """Orders that contradict what was read before. An order may go on, but what was paid stays paid and an end is an end."""
    now, found = {row["order"]: row for row in new}, []
    before = {row["order"]: row for row in old}
    for order, was in before.items():
        if was["at_is"] != "paid":
            continue
        row = now.get(order)
        same = row is not None and row["at_is"] == "paid" and (row["contract"], row["seller"]) == (was["contract"], was["seller"])
        if same and was["state"] == "settled":
            same = row["state"] == "settled" and all(row[k] == was[k] for k in ("chain", "locked", "cost", "seller_net", "fee"))
        elif same and was["state"] == "open":
            same = row["state"] in ("open", "settled") and row["locked"] == was["locked"] and not (was["chain"] == "Delivered" and row["chain"] == "Funded")
        if not same:
            found.append(order)
    # A payment that stood in a block once and that this chain does not know: said before, or a sign of another chain.
    return found + [row["order"] for row in new if row["why"] == "not_on_the_chain" and before.get(row["order"], {}).get("why") != "not_on_the_chain"]


class Held:
    """A test key that signs only while the door is open."""

    def __init__(self, account, allowed: Callable[[], None]):
        self._account, self.allowed, self.address = account, allowed, account.address

    def sign_transaction(self, tx: dict):
        self.allowed()
        return self._account.sign_transaction(tx)

    def sign_message(self, message):
        self.allowed()
        return self._account.sign_message(message)


class Door:
    """`make` builds the hall as a start with the chain does. Its account has to ask `allowed` before it signs."""

    def __init__(self, home: Path, rpc: str, deployment: Deployment, make: Callable[[Callable[[], None]], Hall]):
        self.home, self.rpc, self.deployment, self.make = Path(home), rpc, deployment, make
        self.address = existing_address(self.home)
        self._w3 = Web3(HTTPProvider(rpc, request_kwargs={"timeout": PATIENCE}, exception_retry_configuration=None))
        self.hall = self._behind = self.kept = self.last = None
        self.state, self.since, self.why, self.genesis = "offline", int(time.time()), "unreachable", None
        self.checked: dict | None = None
        self._seen: Bill | None = None  # the last one that was read while the door was open
        self._lock, self._checking = threading.RLock(), threading.Lock()
        self._wanted, self._read_at, self._over = threading.Event(), 0.0, False
        self._opening: object | None = None  # another one each time the door opens
        self.app = self._pages()

    # -- the chain ------------------------------------------------------------------------------------------------
    def ask(self) -> str:
        """The first block of the chain that answers now, or Silent. One question, and no second one."""
        try:
            if self._w3.eth.chain_id != CHAIN_ID:
                return ""
            return "0x" + bytes(self._w3.eth.get_block(0)["hash"]).hex()
        except (*UNREACHABLE, ValueError, KeyError, TypeError):
            raise Silent from None

    def allowed(self) -> None:
        """For whoever signs. What was begun before the door closed is over, also after it was opened again: nobody pressed anything since."""
        begun = BEGUN.get()
        if self.state != "online" and begun is None:
            raise NotSigned(CLOSED + "; nothing was signed")
        if self.state != "online" or begun is not self._opening:
            raise NotSigned("begun before the connection was checked; nothing was signed")

    def start(self) -> None:
        """With the chain as ever. Without it only if this folder already has a wallet: nothing is created offline."""
        try:
            self.ask()
        except Silent:
            if self.address is None:
                raise ChainError("cannot reach test chain, and this folder has no wallet yet; start the test chain first") from None
            self.kept = Kept(self.home, self.address, self.deployment)
            said, self.elsewhere, self.damaged = self.kept.load()
            self.last = LastBill(self.home, self.address, self.deployment, said)
            self.genesis = said and said["genesis"]
            return
        self._open(self.make(self.allowed))

    def _open(self, hall: Hall) -> None:
        self.address = hall.address
        self.kept = self.kept or Kept(self.home, self.address, self.deployment)
        self.genesis = "0x" + hall.chain._first_block.hex()
        hall.history.keep = self._keep
        with self._lock:
            if self.hall is not hall:
                self.hall, self._behind = hall, hall_app(hall)
                threading.Thread(target=self._keeping, name="offline", daemon=True).start()
            self.state, self.why, self.since, self._opening = "online", None, int(time.time()), object()
        self._wanted.set()

    def look(self) -> bool:
        """Whether the door is open, after a look at the chain. It closes here, but never opens."""
        if self.state != "online":
            return False
        try:
            why = None if self.ask() == self.genesis else "other_chain"
        except Silent:
            why = "unreachable"
        with self._lock:
            if why and self.state == "online":
                self.state, self.why, self.since = "lost", why, int(time.time())
            return self.state == "online"

    # -- opening it again -------------------------------------------------------------------------------------------
    def check(self) -> dict:
        """Asked for by the user. Looks at everything and opens only if all of it is right. Pays nothing and repeats nothing."""
        if not self._checking.acquire(blocking=False):
            raise Problem("busy", "正在核对，请稍等。", 409)
        try:
            if self.look():
                return self.view()
            done, orders = [], None
            try:
                orders = self._check(done)
                self.why = None
            except _Not as no:
                self.why = no.code
            self.checked = {"at": int(time.time()), "passed": self.why is None, "orders": orders,
                            "steps": [{"step": s, "ok": True if s in done else False if s == STEPS[len(done)] else None} for s in STEPS]}
            return self.view()
        finally:
            self._checking.release()

    def _check(self, done: list) -> dict:
        try:
            genesis = self.ask()
        except Silent:
            raise _Not("unreachable") from None
        if not genesis or self.genesis and genesis != self.genesis:
            raise _Not("other_chain")
        done.append("chain")
        try:
            Chain(self.rpc, self.deployment).market().settlement_contracts()  # each is looked at while it is built
        except UNREACHABLE:
            raise _Not("unreachable") from None
        except ChainError:
            raise _Not(self._silent() or "other_contracts") from None
        done.append("contracts")
        try:
            address = existing_address(self.home)
        except (ValueError, OSError):
            address = None
        if address != self.address:
            raise _Not("other_wallet")
        hall = self.hall
        try:
            hall = hall or self.make(self.allowed)
            if hall.address != self.address:
                raise _Not("other_wallet")
            if hall.wallet:
                held = hall.wallet.view()
                if held["chain_id"] != CHAIN_ID or held["accounts"][held["account"]] != self.address:
                    raise _Not("wallet_moved")
                hall.wallet.forget()
            done.append("wallet")
            before = self._seen.rows if self._seen else self.last.said["rows"] if self.last and self.last.said else None
            try:
                now = hall.history.collect()
            except Problem as problem:
                raise _Not({"other_chain": "other_chain"}.get(problem.code, self._silent() or "incomplete")) from None
            if before is not None and differences(before, now.rows):  # with nothing to compare it is a first start
                raise _Not("orders_differ")
            done.append("orders")
            self._open(hall)
            self._keep(now)
            return {"all": len(now.rows), "open": now.all["open"]["orders"], "unknown": now.all["unknown"]["orders"],
                    "new": None if before is None else len({r["order"] for r in now.rows} - {r["order"] for r in before})}
        except BaseException as error:
            if hall is not None and hall is not self.hall:
                self._end(hall)
            if isinstance(error, _Not):
                raise
            if isinstance(error, NotSigned):  # from the simulated wallet
                raise _Not(self._silent() or "wallet_moved") from None
            if isinstance(error, (ChainError, *UNREACHABLE)):
                raise _Not(self._silent() or "incomplete") from None
            raise

    def _silent(self) -> str | None:
        try:
            self.ask()
        except Silent:
            return "unreachable"
        return None

    # -- keeping the bill --------------------------------------------------------------------------------------------
    def _keep(self, found: Bill) -> None:
        with self._lock:
            if self.state != "online":  # what a chain says that was not checked must not replace what was checked
                return
            self._seen, self._read_at = found, time.monotonic()
            with suppress(OSError):  # without it the hall works as well, only not offline
                self.kept.save(found, self.genesis)

    def _keeping(self) -> None:
        """Reads the bill anew soon after something was done or looked at. Only then, and it only reads."""
        while self._wanted.wait() and not self._over:
            time.sleep(1)
            self._wanted.clear()
            if self.state == "online":
                with suppress(Exception):
                    self.hall.history.collect()

    @staticmethod
    def _end(hall: Hall) -> None:
        hall.close()
        if hall.wallet:
            hall.wallet.close()

    def close(self) -> None:
        self._over = True
        self._wanted.set()
        if self.hall:
            if self.look():
                with suppress(Exception):
                    self.hall.history.collect()
            self._end(self.hall)

    # -- for the page -----------------------------------------------------------------------------------------------
    def view(self) -> dict:
        said, cache = self.last and self.last.said, None
        if self.hall is None and said:
            age = int(time.time()) - said["saved_at"]
            cache = {"block": said["block"], "as_of": said["as_of"], "saved_at": said["saved_at"], "age_s": max(0, age), "chain": said["genesis"],
                     "old": "unclear" if age < -5 else "fresh" if age <= FRESH else "stale"}
        why = self.why and {"code": self.why, "message": WHY[self.why][0], "english": WHY[self.why][1]}
        return {"state": self.state, "since": self.since, "address": self.address, "why": why, "cache": cache,
                "records": self.last.recorded() if self.hall is None and self.last else None,  # not None is no promise that these are all
                "other_caches": getattr(self, "elsewhere", 0), "damaged_caches": getattr(self, "damaged", 0), "checked": self.checked}

    def _pages(self) -> FastAPI:
        app = new_app(PAGES)

        @app.get("/api/link")
        def link():
            self.look()
            return self.view()

        @app.post("/api/link/check")
        def check(_wanted: Body):
            return self.check()

        @app.get("/api/bill")
        def last(state: Literal[bill.FILTERS["state"]] = "all", way: Literal[bill.FILTERS["way"]] = "all", by: Literal[bill.FILTERS["by"]] = "all",
                 size: Annotated[int, Query(ge=SIZES[0], le=SIZES[1])] = 25, page: Annotated[int, Query(ge=1, le=10**9)] = 1,
                 snapshot: Annotated[str | None, Query(max_length=64)] = None):
            return self.last.open(state, way, by, size, page, snapshot)

        @app.get("/api/orders/{order}/money")
        def money(order: OrderId):
            if (said := statement.kept(self.last, order)) is None:
                raise Problem("no_record", "缓存的账单和本机记录里都没有这一单。连上测试链才能核对，这不表示没有付款。", 404)
            return said

        @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
        def closed(request: Request, rest: str):
            raise Problem("read_only", READ_ONLY if request.method != "GET" else "连不上测试链，这一页现在看不了。这不表示没有数据。", 503)

        return app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/api/"):
            return await self.app(scope, receive, send)
        behind = self._behind

        async def marked(message):
            if message["type"] == "http.response.start":
                if message["status"] == 503 and self.state == "online":  # the reason may be the chain
                    await run_in_threadpool(self.look)
                message = {**message, "headers": [*message.get("headers", ()), (LINK.encode(), self.state.encode())]}
            await send(message)

        if behind is None or path == "/api/link" or path.startswith("/api/link/"):
            return await self.app(scope, receive, marked)
        looking, opening = scope["method"] in ("GET", "HEAD"), self._opening if self.state == "online" else None
        if not looking and not await run_in_threadpool(self.look):
            return await JSONResponse({"error": "read_only", "message": READ_ONLY, "retry_after_s": None}, 503)(scope, receive, marked)
        begun = BEGUN.set(opening)
        try:
            await behind(scope, receive, marked)
        finally:
            BEGUN.reset(begun)
        if not looking or time.monotonic() - self._read_at > AGAIN:
            self._wanted.set()


class _Not(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def account(home: Path, rpc: str, deployment: Path, allowed: Callable[[], None], simulated_wallet: bool):
    """The one that pays. Either kind signs only while the door is open."""
    if not simulated_wallet:
        return Held(load_or_create_key(home), allowed)
    held = WalletAccount.open(home, rpc, deployment)
    held.allowed = allowed
    return held
