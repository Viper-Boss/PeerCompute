"""One command that accepts the buyer's page in a real browser, wide and narrow, and compares it with the chain.
一条命令完成买家页面的真实浏览器验收：桌面和窄屏，逐项与测试链对账，结束后只清理自己启动的东西。

  uv run python scripts/browser_acceptance.py [--width 1280] [--width 390] [--more] [--pictures FOLDER] [--json]

SIMULATED: a new local test chain, simulated wallets, worthless tokens, invented questions and no model. For each width it starts
hall_demo.py and then flow_browser.cjs, which clicks through the page as a person does. What the page says in the end is compared here
with the chain, which is read directly: transactions of the buyer, one payment per order, every amount, and where every coin went.
--more also runs payment, retry, shared, offline, wallet and windows from tests/*_browser.cjs, each with a demo of its own.

Exits with 0 if everything that was asked for ran and agrees, with 1 if something is wrong, and with 2 if it could not be checked:
Node.js, Playwright or its browser is missing, or it was interrupted. It installs nothing.

Whatever happens, it ends the programs that it started, with everything below them, and removes its own folder. It knows them by their
number and the time of their start, never by a name or a port, and touches nothing else. Only if it is killed hard itself, nobody is left
to do that: the next run says which folder was left behind, and leaves it alone.
"""

import argparse
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path

import httpx
from bill_nodes import Node
from demo import is_open

from peercompute.local import LockedError, existing_address, file_lock
from peercompute.procs import WINDOWS, kill_tree, spawn, stop

ROOT = Path(__file__).resolve().parent.parent
DEMO = [sys.executable, str(ROOT / "scripts" / "hall_demo.py")]
TESTS = ROOT / "tests"
WIDTHS = (1280, 390)
FLOW = ["--wallet", "--line"]
MORE = {"payment": ["--line"], "retry": ["--line"], "shared": ["--line", "--wallet"], "offline": ["--history", "--line"], "wallet": ["--wallet"], "windows": []}
LEAST_STEPS, LEAST_PAYMENTS = 6, 3  # a run that did less than this did not do what it is for
RECOVERY_PATHS = frozenset({"manual_lookup", "auto_confirmed"})
PREFIX, LOCK, MARK = "peercompute-acceptance-", "in-use.lock", "PEERCOMPUTE_ACCEPTANCE_RUN"
LAST = 25  # lines of each program that are shown after a failure
PATIENCE = 15  # seconds that a program has to end by itself
CONTRACTS = {"escrow": False, "market": True, "node_market": True, "metered": False, "metered_market": True, "staged": False, "staged_market": True}
MISSING = {
    "node": "没有找到 Node.js。请先安装 Node.js 22 或更新的版本。 Node.js was not found. Install version 22 or later.",
    "playwright": "没有找到 Playwright。请运行 npm install -g playwright ，或用 NODE_PATH 指明它所在的 node_modules。 "
                  "Playwright was not found. Run: npm install -g playwright , or name its node_modules in NODE_PATH.",
    "browser": "Playwright 的 Chromium 没有安装，或启动不了。请运行 npx playwright install chromium ；Linux 上缺系统库时再加 --with-deps 。 "
               "Chromium of Playwright is not installed or does not start. Run: npx playwright install chromium (on Linux with --with-deps if libraries are missing).",
    "tests": "这份代码里缺少 tests/ 下的浏览器测试。 The tests for the browser below tests/ are missing in this copy of the code."}


class Wrong(Exception):
    """It ran, and something is not as it should be."""

    def __init__(self, step: str, expected: str, came: object = None):
        super().__init__(step)
        self.details = {"step": step, "expected": expected, **({} if came is None else {"came": came})}


class Unchecked(Exception):
    """It could not be found out."""

    def __init__(self, what: str):
        super().__init__(what)
        self.what = what


class Asked:
    """Ctrl+C and the like are only noted, and looked for wherever this program waits. So none can come between the start of a program and
    the note that it was started, and none can break the cleaning up off."""

    def __init__(self):
        self.to_stop = False

    def listen(self) -> None:
        def note(*_):
            self.to_stop = True

        for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
            if hasattr(signal, name) and not (name == "SIGHUP" and signal.getsignal(signal.SIGHUP) == signal.SIG_IGN):  # as `nohup` wants it
                signal.signal(getattr(signal, name), note)


# -- the programs that belong to this run -------------------------------------------------------------------------
def everybody() -> dict[int, tuple[int, str]] | None:
    """All programs of this computer: number -> (number of the one that started it, when). Both together name one program for good."""
    found = {}
    if sys.platform.startswith("linux"):
        for entry in os.scandir("/proc"):
            if entry.name.isdigit():
                with suppress(OSError, ValueError):
                    said = Path(entry.path, "stat").read_text(errors="replace").rpartition(")")[2].split()
                    if said[0] not in "ZX":
                        found[int(entry.name)] = int(said[1]), said[19]
        return found
    if WINDOWS:
        return None
    ps = shutil.which("ps") or next((p for p in ("/bin/ps", "/usr/bin/ps") if os.access(p, os.X_OK)), None)
    if ps is None:
        return None
    try:
        done = subprocess.run([ps, "-A", "-o", "pid=,ppid=,state=,lstart="], capture_output=True, encoding="utf-8", errors="replace")
    except OSError:
        return None
    if done.returncode != 0:
        return None
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        pid, parent, state, *when = parts
        if state[0] != "Z":
            with suppress(ValueError):
                found[int(pid)] = int(parent), " ".join(when)
    return found


class Own:
    """What this run has started, with everything below it, also when the one in between has ended."""

    every = 0.25 if sys.platform.startswith("linux") else 2  # seconds between two looks

    def __init__(self, mark: str):
        self.mark, self.tops, self.known, self.listening, self.ports = mark, [], {}, {}, set()
        self.elsewhere, self.looks, self._next = Counter(), 0, 0.0

    def start(self, command: list, log: Path, folder: Path, env: dict) -> subprocess.Popen:
        with open(log, "w", encoding="utf-8") as out:
            process = spawn([*map(str, command)], cwd=folder, env=env | {MARK: self.mark}, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        self.tops.append(process)
        self.look(True)
        return process

    def look(self, now: bool = False) -> None:
        """Again and again while the programs run."""
        if not now and time.monotonic() < self._next:
            return
        there = self.alive()
        self._next = time.monotonic() + self.every
        if there and sys.platform.startswith("linux"):
            self.looks += 1
            self._sockets(there)

    def alive(self, orphans: bool = False) -> set[int]:
        """Those that still run. orphans: also looks for programs that were never seen, by the mark that all of them inherit."""
        table = everybody()
        if table is None:
            return {p.pid for p in self.tops if p.poll() is None}
        found = {pid for pid, when in self.known.items() if pid in table and table[pid][1] == when}
        found |= {p.pid for p in self.tops if p.poll() is None and p.pid in table}
        if orphans and sys.platform.startswith("linux"):
            for pid in table.keys() - found - {os.getpid()}:
                with suppress(OSError):
                    if f"{MARK}={self.mark}".encode() in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
                        found.add(pid)
        while more := {pid for pid, (parent, _) in table.items() if parent in found} - found:
            found |= more
        self.known |= {pid: table[pid][1] for pid in found}
        return found

    def _sockets(self, pids: set[int]) -> None:
        """Who they listen for and who they talk to."""
        mine = set()
        for pid in pids:
            with suppress(OSError):
                for handle in os.scandir(f"/proc/{pid}/fd"):
                    with suppress(OSError):
                        mine.add(os.readlink(handle.path))
        for kind in ("tcp", "tcp6", "udp", "udp6"):
            for here, there, state, inode in sockets(kind):
                if f"socket:[{inode}]" not in mine:
                    continue
                if state == "0A" and kind.startswith("tcp"):
                    self.listening[inode] = here[1]
                elif there[1] and not there[0].is_loopback:
                    self.elsewhere[f"{kind[:3]} port {there[1]}"] += 1

    def open_ports(self) -> int:
        """Of those that they had. If somebody else has taken one meanwhile, that is not ours."""
        if sys.platform.startswith("linux"):
            return sum(inode in self.listening for kind in ("tcp", "tcp6") for _, _, state, inode in sockets(kind) if state == "0A")
        return sum(map(is_open, self.ports))

    def end(self) -> dict:
        """Asks first, the one started last first of all, and kills what does not go."""
        killed = 0
        for process in reversed(self.tops):
            self.alive()
            killed += not stop(process, PATIENCE)
        waited = time.monotonic() + 5  # what the programs have told to end may need a moment more
        while (left := self.alive(orphans=True)) and time.monotonic() < waited:
            time.sleep(0.1)
        killed += len(left)
        until = time.monotonic() + 15
        while left and time.monotonic() < until:
            for process in self.tops:
                if process.pid in left:
                    kill_tree(process)
            for pid in self.alive(orphans=True) if not WINDOWS else ():
                with suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
            time.sleep(0.1)
            left = self.alive(orphans=True)
        until = time.monotonic() + 5
        while (ports := self.open_ports()) and time.monotonic() < until:
            time.sleep(0.1)
        return {"programs_killed": killed, "programs_left": len(left), "ports_still_open": ports}


def sockets(kind: str) -> list[tuple]:
    """(own address, the other one, state, inode) of each line of the kernel's table."""
    def address(text: str) -> tuple:
        host, port = text.split(":")
        raw = b"".join(bytes.fromhex(host[n:n + 8])[::-1 if sys.byteorder == "little" else 1] for n in range(0, len(host), 8))
        ip = ipaddress.ip_address(raw)
        return getattr(ip, "ipv4_mapped", None) or ip, int(port, 16)

    try:
        lines = Path("/proc/net", kind).read_text().splitlines()[1:]
    except OSError:
        return []
    return [(address(p[1]), address(p[2]), p[3], p[9]) for p in map(str.split, lines)]


# -- the chain, read directly ----------------------------------------------------------------------------------------
class Books:
    """All orders of the buyer and all coins, from the events and balances. The hall is not asked."""

    def __init__(self, urls: dict):
        home = Path(urls["home"])
        self.node, self.buyer = Node(urls["chain"]), existing_address(home)
        said = json.loads((home.parent.parent / "deployment.json").read_text(encoding="utf-8"))
        self.token, self.maintenance = said["token"], said["maintenance"]
        self.contracts = {said[name]: with_fee for name, with_fee in CONTRACTS.items()}
        if self.buyer is None or len(self.contracts) != len(CONTRACTS):
            raise Wrong("the demo", "a buyer with a wallet, and seven contracts")

    def coins(self, who: str) -> int:
        return self.node.call(self.token, "balanceOf(address)", who)

    def read(self) -> dict:
        last, orders, kept = self.node.number("eth_blockNumber"), {}, Counter()
        for contract, with_fee in self.contracts.items():
            for e in self.node.read(contract, last):
                if e["event"] == "Funded" and e["buyer"] == self.buyer:
                    new = {"payments": 0, "seller": e["seller"], "way": "market" if with_fee else "direct", "contract": contract, "locked": 0, "ends": 0,
                           "back": 0, "seller_net": 0, "fee": 0}
                    order = orders.setdefault(e["order"], new)
                    order["payments"] += 1
                    order["locked"] += e["amount"]
                elif e["event"] == "Closed" and e["order"] in orders:
                    orders[e["order"]]["ends"] += 1
                    orders[e["order"]]["back"] += e["to_buyer"]
                    orders[e["order"]]["seller_net"] += e["to_seller"]
                elif e["event"] == "FeePaid" and e["order"] in orders:
                    orders[e["order"]]["fee"] += e["fee"]
                elif e["event"] == "Owed":
                    kept[contract] += e["amount"]
                elif e["event"] == "Withdrawn":
                    kept[contract] -= e["amount"]
        return {"orders": orders, "kept": kept, "sent": self.node.number("eth_getTransactionCount", self.buyer, "latest"),
                "waiting": self.node.number("eth_getTransactionCount", self.buyer, "pending"), "buyer": self.coins(self.buyer), "maintenance": self.coins(self.maintenance),
                "sellers": {s: self.coins(s) for s in {o["seller"] for o in orders.values()}}, "contracts": {c: self.coins(c) for c in self.contracts},
                "allowed": sum(self.node.call(self.token, "allowance(address,address)", self.buyer, c) for c in self.contracts)}

    def settled(self) -> dict:
        """The same, once nothing of the buyer waits for its block any more."""
        until = time.monotonic() + 10
        while (now := self.read())["sent"] != now["waiting"] and time.monotonic() < until:
            time.sleep(0.2)
        return now


def fair(now: dict) -> dict[str, bool]:
    """What holds for whatever was done with a buyer who began with nothing on record."""
    over = [o for o in now["orders"].values() if o["ends"]]
    return {
        "every order was paid once and ended at most once": all(o["payments"] == 1 and o["ends"] <= 1 for o in now["orders"].values()),
        "what was locked went to the buyer, the seller and maintenance": all(o["locked"] == o["back"] + o["seller_net"] + o["fee"] for o in over),
        "maintenance gets 1% in the market and nothing of direct orders": all(
            o["fee"] == ((o["locked"] - o["back"]) // 100 if o["way"] == "market" else 0) for o in over),
        "the contracts hold what is open and what they keep": sum(now["contracts"].values()) == sum(
            o["locked"] for o in now["orders"].values() if not o["ends"]) + sum(now["kept"].values()),
        "nothing waits for a block": now["sent"] == now["waiting"]}


def compare(before: dict, now: dict, said: dict) -> dict[str, bool]:
    """The page against the chain. said: the report of the browser."""
    new = {i: o for i, o in now["orders"].items() if i not in before["orders"]}
    page = {row["id"]: row for row in said["orders"]}
    paid = {i: row for i, row in page.items() if row["state"] in ("settled", "open")}

    def as_chain(row: dict, order: dict) -> bool:
        wanted = {"locked": order["locked"], **({k: order[k] for k in ("back", "seller_net", "fee")} if order["ends"] else {})}
        return row["way"] == order["way"] and (row["state"] == "settled") == bool(order["ends"]) and all(row[k] == str(v) for k, v in wanted.items())

    cost = sum(o["locked"] - o["back"] for o in new.values())  # with what is locked still
    return fair(now) | {
        "the page and the chain know the same number of transactions": now["sent"] - before["sent"] == said["expected"]["transactions"] == said["steps"][-1]["sent"],
        "and the same number of payments": len(new) == said["expected"]["payments"] == sum(o["payments"] for o in new.values()),
        "the page lists each paid order once, and no other as paid": len(page) == len(said["orders"]) and paid.keys() == new.keys(),
        "every amount on the page is that of the chain": paid.keys() == new.keys() and all(as_chain(row, new[i]) for i, row in paid.items()),
        "the buyer lacks what the orders cost": before["buyer"] - now["buyer"] == cost,
        "each seller has what its orders brought": all(  # the sellers of the demo begin with nothing
            has == sum(o["seller_net"] for o in now["orders"].values() if o["seller"] == seller) for seller, has in now["sellers"].items()),
        "maintenance has its fees": now["maintenance"] - before["maintenance"] == sum(o["fee"] for o in new.values()),
        "no contract may take more": now["allowed"] == 0}


# -- the run ------------------------------------------------------------------------------------------------------------
class Acceptance:
    def __init__(self, options):
        self.options, self.stop_at, self.asked = options, time.monotonic() + options.timeout, Asked()
        self.parts, self.ends, self.report = [], [], {}

    # -- waiting ------------------------------------------------------------------------------------------------------
    def wait(self, own: Own, ready, what: str, seconds: float = float("inf")):
        """Until `ready` says something. Every wait of this program goes through here."""
        until = min(self.stop_at, time.monotonic() + seconds)
        while not (said := ready()):
            if self.asked.to_stop:
                raise Unchecked("interrupted")
            if time.monotonic() > until:
                raise Wrong(what, "done in time", "still not done")
            own.look()
            time.sleep(0.05)
        return said

    # -- what is needed -----------------------------------------------------------------------------------------------
    def tools(self, folder: Path) -> None:
        """Node.js, Playwright and its browser, or what is missing. The browser is really started once."""
        if (node := shutil.which("node")) is None:
            raise Unchecked("node")
        self.node = [node]
        if not all((TESTS / f"{name}_browser.cjs").exists() for name in ("flow", *(MORE if self.options.more else ()))):
            raise Unchecked("tests")
        places = [Path(p) for p in os.environ.get("NODE_PATH", "").split(os.pathsep) if p] + [ROOT / "node_modules"]
        if not any((p / "playwright").is_dir() for p in places) and (npm := shutil.which("npm")):
            with suppress(OSError, subprocess.TimeoutExpired):
                if said := subprocess.run([npm, "root", "-g"], capture_output=True, encoding="utf-8", timeout=30, stdin=subprocess.DEVNULL).stdout.strip():
                    places.append(Path(said))
        self.modules = next((str(p) for p in places if (p / "playwright").is_dir()), None)
        if self.modules is None:
            raise Unchecked("playwright")
        own, log = self.begin(folder / "browser"), folder / "browser.log"
        probe = own.start([*self.node, "-e", "require('playwright').chromium.launch().then(b => b.close()).catch(() => process.exit(1))"], log, folder, self.env(folder / "browser"))
        self.wait(own, lambda: probe.poll() is not None, "the start of the browser", 60)
        self.finish(own)
        if probe.returncode:
            raise Unchecked("browser")

    def env(self, folder: Path) -> dict:
        """Nothing from outside may lead a program elsewhere, and all that they write lies in our folder."""
        kept = {k: v for k, v in os.environ.items() if not k.upper().startswith("PEERCOMPUTE_") and k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy")}
        return kept | {"PYTHONUTF8": "1", **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(folder)), **({"NODE_PATH": self.modules} if getattr(self, "modules", None) else {})}

    # -- one demo and one browser ----------------------------------------------------------------------------------------
    def begin(self, folder: Path) -> Own:
        folder.mkdir()
        self.own = Own(self.mark)
        self.ends.append(self.own)
        return self.own

    def finish(self, own: Own) -> dict:
        self.ends.remove(own)
        done = own.end()
        for name, n in done.items():
            self.cleanup[name] += n
        return done

    def part(self, name: str, folder: Path, options: list, command, judge) -> dict:
        """command(urls): what the browser does. judge(books, before, process): what has to hold in the end, the report grows meanwhile."""
        began, part = time.monotonic(), {"name": name, "passed": False}
        self.parts.append(part)
        self.now, self.logs, self.private = part, {}, set()
        own = self.begin(folder)
        try:
            urls_file, env = folder / "urls.json", self.env(folder)
            self.logs["demo"] = folder / "demo.log"
            demo = own.start([*DEMO, *options, "--json", urls_file], self.logs["demo"], folder, env)

            def told():
                if demo.poll() is not None:
                    raise Wrong("the start of the demo", "it runs", f"it ended with {demo.returncode}")
                with suppress(OSError, ValueError):
                    return json.loads(urls_file.read_text(encoding="utf-8"))

            urls = self.wait(own, told, "the start of the demo", 240)
            self.home = Path(urls["home"])
            own.ports |= {int(p) for p in re.findall(r"http://127\.0\.0\.1:(\d+)", json.dumps(urls))}
            books = Books(urls)
            before = books.settled()
            self.logs["browser"] = folder / "browser.log"
            browser = own.start([*self.node, *command(urls_file, folder)], self.logs["browser"], ROOT, env)

            def over():
                if demo.poll() is not None:
                    raise Wrong("the demo", "it runs until the browser is done", f"it ended with {demo.returncode}")
                return browser.poll() is not None

            self.wait(own, over, "the browser")
            judge(books, before, browser.returncode)
            if own.elsewhere:
                raise Wrong("connections of the programs", "only to this computer", dict(own.elsewhere))
            part["passed"] = True
        except httpx.HTTPError as error:
            raise Wrong("the test chain", "it answers", type(error).__name__) from None
        finally:
            self.read_private()
            part["sockets"] = {"looked_at": own.looks > 0, "looks": own.looks, "to_other_computers": dict(own.elsewhere)}
            self.finish(own)
            part["seconds"] = round(time.monotonic() - began, 1)
        return part

    def flow(self, folder: Path, width: int) -> None:
        report, pictures = folder / "report.json", self.pictures(str(width))

        def command(urls: Path, _) -> list:
            return [TESTS / "flow_browser.cjs", urls, "--width", width, "--report", report, *(["--pictures", pictures] if pictures else [])]

        def judge(books: Books, before: dict, code: int) -> None:
            part = self.now
            try:
                said = json.loads(report.read_text(encoding="utf-8"))
                part["steps"] = [{"name": self.clean(s["name"]), "sent": int(s["sent"]), "seconds": s["seconds"]} for s in said["steps"]]
                part["orders"] = [{k: row[k] for k in ("kind", "way", "state", "locked", "back", "seller_net", "fee")} for row in said["orders"]]
                outside, local, failed = [str(h) for h in said["requests"]["outside"]], int(said["requests"]["local"]), said["failed"]
                as_wanted = said["passed"] is True and said["width"] == width and type(said["expected"]["payments"]) is type(said["expected"]["transactions"]) is int
                bad = any(row["id"][:2] != "0x" for row in said["orders"])
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                raise Wrong("the report of the browser", "complete", f"exit code {code}, {type(error).__name__}") from None
            part["requests"] = {"local": local, "outside": [self.clean(h) for h in outside]}
            if outside:
                raise Wrong("requests of the browser", "only to the programs of this run", part["requests"]["outside"])
            if code or failed or not as_wanted or bad:
                raise Wrong(self.clean(str(failed or "the end of the browser")), "it goes through", f"exit code {code}")
            if len(said["steps"]) < LEAST_STEPS or said["expected"]["payments"] < LEAST_PAYMENTS or not local:
                raise Wrong("the steps of the browser", f"at least {LEAST_STEPS} steps and {LEAST_PAYMENTS} payments",
                            f"{len(said['steps'])} steps, {said['expected']['payments']} payments, {local} requests")
            if "recovery_path" not in said:
                part["recovery_path"] = None
            elif type(said["recovery_path"]) is str and said["recovery_path"] in RECOVERY_PATHS:
                part["recovery_path"] = said["recovery_path"]
            else:
                raise Wrong("the report of the browser", "a known recovery path", "unknown recovery path")
            now = books.settled()
            checks = part["chain_agrees"] = compare(before, now, said)
            new = [o for i, o in now["orders"].items() if i not in before["orders"]]
            part["chain"] = {"transactions": now["sent"] - before["sent"], "payments": len(new), "buyer_paid": before["buyer"] - now["buyer"],
                             "sellers_got": sum(o["seller_net"] for o in new), "maintenance_got": now["maintenance"] - before["maintenance"]}
            if wrong := [what for what, holds in checks.items() if not holds]:
                raise Wrong("the page against the chain", "; ".join(wrong), part["chain"])

        self.part(f"{width}", folder, FLOW, command, judge)

    def existing(self, folder: Path, name: str) -> None:
        pictures = self.pictures(name)

        def judge(books: Books, _, code: int) -> None:
            if code:
                raise Wrong(f"tests/{name}_browser.cjs", "it goes through", f"exit code {code}")
            checks = self.now["chain_agrees"] = fair(books.settled())
            if wrong := [what for what, holds in checks.items() if not holds]:
                raise Wrong("the chain afterwards", "; ".join(wrong))

        self.part(name, folder, MORE[name], lambda urls, _: [TESTS / f"{name}_browser.cjs", urls, *([pictures] if pictures else [])], judge)

    def pictures(self, name: str) -> Path | None:
        if self.options.pictures is None:
            return None
        folder = self.options.pictures.resolve() / name
        folder.mkdir(parents=True)
        return folder

    # -- what may be told --------------------------------------------------------------------------------------------------
    def read_private(self) -> None:
        """What was asked and the key of this demo, before they are gone: neither may stand in what is told of a failure."""
        def questions(said) -> None:
            if isinstance(said, dict):
                for name, value in said.items():
                    if isinstance(value, str) and name in ("prompt", "output", "text") and len(value) > 3:
                        self.private.add(value)
                    questions(value)
            elif isinstance(said, list):
                for value in said:
                    questions(value)

        home = getattr(self, "home", None)
        for path in home.rglob("0x*.json") if home and home.is_dir() else ():
            with suppress(OSError, ValueError):
                questions(json.loads(path.read_text(encoding="utf-8")))

    def clean(self, text: str) -> str:
        """Without keys, addresses, numbers of orders, questions, or places on this computer."""
        for said in sorted(self.private, key=len, reverse=True):
            for written in (said, json.dumps(said)[1:-1], json.dumps(said, ensure_ascii=False)[1:-1]):
                text = text.replace(written, "<text>")
        text = re.sub(r"key=[\w.~-]+", "key=<key>", text)
        text = re.sub(r"\b(?:0x)?[0-9a-fA-F]{40,}\b", "<hex>", text)
        text = text.replace("file://", "")
        for place in sorted({str(p) for p in (tempfile.gettempdir(), Path(tempfile.gettempdir()).resolve(), ROOT, Path.home())}, key=len, reverse=True):
            if len(place) > 3:  # not the root itself
                for written in (place, json.dumps(place)[1:-1], place.replace("\\", "/")):
                    text = text.replace(written, "…")
        return re.sub(r"""(?:…|\b[A-Za-z]:|(?<![\w:/.<…]))[\\/]+(?:[^\s\\/:"'()<>|]+[\\/]+)+""", "…/", text)

    def last_lines(self) -> dict:
        found = {}
        for name, log in getattr(self, "logs", {}).items():
            with suppress(OSError):
                found[name] = [self.clean(line)[:300] for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()][-LAST:]
        return found

    # -- from the start to the end ---------------------------------------------------------------------------------------------
    def left_behind(self) -> list[Path]:
        """Folders of runs that were killed hard. Whoever still works holds the lock of its folder."""
        found = []
        for folder in sorted(Path(tempfile.gettempdir()).glob(PREFIX + "*")):
            if (folder / LOCK).is_file():
                try:
                    with file_lock(folder / LOCK, wait=0):
                        found.append(folder)
                except (LockedError, OSError):
                    continue
        return found

    def run(self) -> tuple[int, dict]:
        began, code, error = time.monotonic(), 1, None
        self.asked.listen()
        self.cleanup, self.private = Counter(programs_killed=0, programs_left=0, ports_still_open=0), set()
        old = self.left_behind()
        for folder in old:
            print(f"以前的一次验收被强行结束，留下了文件夹 {folder} 。这次没有动它。请确认里面的程序都已结束，再自己删除。\n"
                  f"An earlier run was killed and left this folder behind: {folder} . It was not touched. Make sure that its programs have ended, then remove it yourself.",
                  file=sys.stderr)
        base = Path(tempfile.mkdtemp(prefix=PREFIX))
        self.mark = base.name
        try:
            with file_lock(base / LOCK, wait=0):
                try:
                    self.tools(base)
                    for width in self.options.width:
                        self.say(f"正在验收 {width} 像素宽……  Checking at a width of {width} pixels …")
                        self.flow(base / f"width-{width}", width)
                    for name in MORE if self.options.more else ():
                        self.say(f"正在运行 {name}……  Running {name} …")
                        self.existing(base / name, name)
                    code = 0
                except Unchecked as unchecked:
                    code, error = 2, {"category": unchecked.what}
                except Wrong as wrong:
                    error = {"category": "wrong", **wrong.details, "at": self.parts[-1]["name"] if self.parts else "preparation", "last_lines": self.last_lines()}
                except Exception as unexpected:  # noqa: BLE001 - its words may hold anything
                    trace = unexpected.__traceback__
                    while trace.tb_next and trace.tb_next.tb_frame.f_code.co_filename == __file__:
                        trace = trace.tb_next
                    error = {"category": "unexpected error", "kind": type(unexpected).__name__, "line": trace.tb_lineno, "last_lines": self.last_lines()}
                finally:
                    for own in list(self.ends):
                        self.finish(own)
        finally:
            gone = self.remove(base)
        cleanup = {**self.cleanup, "folder_removed": gone}
        if cleanup["programs_left"] or cleanup["ports_still_open"] or not gone:
            code, error = 1, error or {"category": "wrong", "step": "cleaning up", "expected": "no program, no open port and no folder left"}
        word = {0: "passed", 1: "failed", 2: "could not be checked"}[code]
        return code, {"scope": "one computer, loopback only, simulated wallets, test tokens, no model", "result": word, "passed": code == 0, "error": error, "parts": self.parts,
                      "cleanup": cleanup, "folders_of_earlier_runs": len(old), "seconds": round(time.monotonic() - began, 1)}

    @staticmethod
    def remove(folder: Path) -> bool:
        """Only this one, which was made here. On Windows a file can be held for a moment after its program has ended."""
        for _ in range(50):
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                return True
            time.sleep(0.2)
        return False

    def say(self, what: str) -> None:
        if not self.options.json:
            print(what, flush=True)


def coins(units) -> str:
    return "-" if units is None else f"{int(units) / 1_000_000:.6f}"


def table(report: dict) -> str:
    lines = []
    for part in report["parts"]:
        lines.append(f"{'ok' if part['passed'] else 'NO'}  {part['name'] + ' px' if part['name'].isdigit() else part['name']}, {part.get('seconds')} s")
        lines += [f"      {s['sent']:3} tx  {s['seconds']:>6} s  {s['name']}" for s in part.get("steps", ())]
        if part.get("orders"):
            lines.append(f"      {'order':8} {'way':7} {'state':8} {'locked':>10} {'back':>10} {'net':>10} {'fee':>10}")
            lines += [f"      {o['kind']:8} {o['way'] or '-':7} {o['state']:8} " + " ".join(f"{coins(o[k]):>10}" for k in ("locked", "back", "seller_net", "fee")) for o in part["orders"]]
        if "chain" in part:
            c = part["chain"]
            lines.append(f"      chain: {c['transactions']} transactions, {c['payments']} payments; buyer -{coins(c['buyer_paid'])}, sellers +{coins(c['sellers_got'])}, "
                         f"maintenance +{coins(c['maintenance_got'])} (test tokens)")
        for what, holds in part.get("chain_agrees", {}).items():
            lines.append(f"      {'ok' if holds else 'NO'}  {what}")
        if "requests" in part:
            lines.append(f"      requests of the browser: {part['requests']['local']} to this computer, {len(part['requests']['outside'])} elsewhere")
        if said := part.get("sockets"):
            lines.append("      connections of the programs: " + (f"looked at {said['looks']} times, {len(said['to_other_computers'])} to other computers" if said["looked_at"] else
                         "not looked at on this system"))
    if error := report["error"]:
        for name, said in error.get("last_lines", {}).items():
            lines += [f"--- last lines of the {name}", *said]
        lines.append(MISSING.get(error["category"]) or {"interrupted": "已中断，没有验收完。 Interrupted, so not everything was checked."}.get(error["category"]) or
                     "FAILED: " + json.dumps({k: v for k, v in error.items() if k != "last_lines"}, ensure_ascii=False))
    c = report["cleanup"]
    lines.append(f"cleanup: {c['programs_left']} programs left, {c['programs_killed']} had to be killed, {c['ports_still_open']} ports open, "
                 f"folder {'removed' if c['folder_removed'] else 'NOT removed'}")
    return "\n".join([*lines, f"{report['result']} in {report['seconds']} s"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--width", type=int, action="append", help="width of the page in pixels, may be given several times (default: 1280 and 390)")
    parser.add_argument("--more", action="store_true", help="also the tests " + ", ".join(MORE) + ", one after the other")
    parser.add_argument("--pictures", type=Path, metavar="FOLDER", help="keep pictures in this new or empty folder")
    parser.add_argument("--json", action="store_true", help="the whole report instead of a table")
    parser.add_argument("--timeout", type=float, help="seconds until the run is given up (default: 900, with --more 2700)")
    options = parser.parse_args()
    options.width = list(dict.fromkeys(options.width or WIDTHS))
    options.timeout = options.timeout or (2700 if options.more else 900)
    if any(not 320 <= w <= 4000 for w in options.width):
        parser.error("--width: from 320 to 4000")
    if options.pictures and options.pictures.exists() and (not options.pictures.is_dir() or any(options.pictures.iterdir())):
        parser.error("--pictures: a new or an empty folder, nothing is overwritten")
    code, report = Acceptance(options).run()
    print(json.dumps(report, indent=2, ensure_ascii=False) if options.json else table(report))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
