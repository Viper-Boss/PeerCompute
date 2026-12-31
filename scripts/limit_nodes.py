"""Limits of both sides for what one order may cost them in a dispute, tried out between separate programs.
买卖双方各自限制每单最多承担的争议损失：独立进程演练。

  uv run python scripts/limit_nodes.py [--json]

SIMULATED: a new local test chain, worthless tokens, a fixed text and no model. Every program has a folder and a key of its own,
and they meet only over HTTP on 127.0.0.1 and on the chain. The drill is a second opinion: what an order can cost is worked out
here from the rules in contracts/src, not with exposure.py, and the money of each order is read from the raw events of that order.

For every refusal it looks for what must not be there: a payment, a transaction, an allowance, a run of the model, a place that is
still kept. A limit only bounds how the money is split. It says nothing about the model or about how good an answer is.

Prints a table, or with --json a report, without a question, an answer, an address or a key. Exits with 0 only if all is as it
should be and everything started here is gone again. About one minute.
"""

import argparse
import http.server
import io
import json
import math
import os
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

import httpx
from demo import free_port, is_open
from gated_model import GatedModel
from hall_nodes import Page
from market_nodes import run
from sample_model import samples
from two_nodes import CONFIG, START, Failed, describe
from usage_nodes import UsageRun

from peercompute import devchain
from peercompute.chain import Chain, Deployment
from peercompute.local import load_or_create_key, write_private
from peercompute.procs import interrupt_on_termination, kill_tree, spawn

QUESTION = "限额演练：你数到几？🧮"
TEXT = "".join(samples()["mixed"]["clusters"]) * 5  # 95 characters, so the last segment is shorter than a step
# Prices that leave an odd number everywhere, so that every halving has a unit over.
PRICE, INPUT, OUTPUT, STEP, MOST = 250_001, 100_003, 400_033, 40, 160
LONGEST = 200  # characters of a question that the sellers take
HOLD = 20  # seconds that a place is kept
HOME = ".peercompute/buyer"


# -- what an order can cost, from the contracts ---------------------------------------------------------------
def _same_json_typed(left: object, right: object) -> bool:
    """Exact recursive JSON equality that distinguishes booleans from integers."""
    if type(left) is not type(right):
        return False
    if left is None or isinstance(left, (bool, int, str)):
        return left == right
    if isinstance(left, float):
        return math.isfinite(left) and math.isfinite(right) and left == right
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json_typed(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            isinstance(k, str) and _same_json_typed(left[k], right[k]) for k in left
        )
    return False


def public_info_hides_limit(
    before: object,
    after: object,
    limit: int,
    expected_addresses: dict[tuple[str, ...], str],
) -> bool:
    """Verify `/v0/info` stayed identical across a private limit change and exposes no limit text/digits.

    Numeric substring collisions are exempted only at an exact known public address path whose value
    matches the independent deployment/party data verbatim. Always returns a bool without echoing values.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        return False
    if not isinstance(before, dict) or not isinstance(after, dict) or not before or not after:
        return False
    if not isinstance(expected_addresses, dict):
        return False
    for addr_path, addr_value in expected_addresses.items():
        if not isinstance(addr_path, tuple) or not addr_path or not all(isinstance(p, str) for p in addr_path):
            return False
        if not isinstance(addr_value, str):
            return False
    if not _same_json_typed(before, after):
        return False
    needle = str(limit)

    def clean(node: object, path: tuple[str, ...]) -> bool:
        if node is None or isinstance(node, bool):
            return True
        if isinstance(node, int):
            return needle not in str(node)
        if isinstance(node, float):
            return math.isfinite(node) and needle not in str(node)
        if isinstance(node, str):
            if "loss" in node.lower():
                return False
            if path in expected_addresses and node == expected_addresses[path]:
                return True
            return needle not in node
        if isinstance(node, list):
            return all(clean(item, (*path, "[]")) for item in node)
        if isinstance(node, dict):
            return all(
                isinstance(key, str) and "loss" not in key.lower() and needle not in key and clean(val, (*path, key))
                for key, val in node.items()
            )
        return False

    return clean(after, ())


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-finite constant")


def _parse_json_response(resp) -> tuple[bool, object]:
    try:
        raw = resp.text
    except (AttributeError, UnicodeDecodeError, ValueError):
        return False, None
    if not isinstance(raw, str):
        return False, None
    try:
        return True, json.loads(raw, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return False, None


def public_info_responses_hide_limit(
    before_resp,
    after_resp,
    limit: int,
    expected_addresses: dict[tuple[str, ...], str],
) -> bool:
    """Validate HTTP 200 JSON `/v0/info` responses and check that neither exposes the private limit."""
    if getattr(before_resp, "status_code", None) != 200 or getattr(after_resp, "status_code", None) != 200:
        return False
    ok_before, before_data = _parse_json_response(before_resp)
    ok_after, after_data = _parse_json_response(after_resp)
    if not ok_before or not ok_after:
        return False
    return public_info_hides_limit(before_data, after_data, limit, expected_addresses)


def charge(asked: int, answered: int, prices: tuple[int, int] = (INPUT, OUTPUT)) -> int:
    """chargeFor: rounded down once, for the sum of both parts."""
    return (prices[0] * asked + prices[1] * answered) // 1000


def rejected(reported: int, sure: int) -> int:
    """_reject of both contracts for use: what both agree on and half of the rest, an odd unit for the buyer."""
    return sure + (reported - sure) // 2


def worst(rule: str, asked: int = len(QUESTION), most: int = MOST, step: int = STEP, prices: tuple[int, int] = (INPUT, OUTPUT),
          price: int = PRICE) -> dict[str, int]:
    """The most that somebody honest loses, by going through all that the contract lets the other one say.

    `silent` and `objects`: the buyer, who is charged for more than arrived. `seller`: it wrote all that it reports."""
    if rule == "fixed":
        # reject: the buyer gets back amount - amount / 2. Nothing of use arrived, or all was well.
        return {"silent": price, "objects": price // 2, "seller": price - price // 2}
    found = {"silent": 0, "objects": 0, "seller": 0}
    # What the buyer has confirmed and so has: nothing at all, or the question with 1, 2, ... characters.
    ways = [(0, 0, most if rule == "metered" else min(step, most))]
    if rule == "staged":
        ways += [(charge(n, c, prices), n, min(c + step, most)) for n in range(1, asked + 1) for c in range(1, most + 1)]
    for sure, question, answer in ways:
        whole = charge(question or asked, answer, prices)
        paid = rejected(whole, sure)
        for name, loss in (("silent", whole - sure), ("objects", paid - sure), ("seller", whole - paid)):
            found[name] = max(found[name], loss)
    return found


# -- a buyer's own program, which uses the classes and no page ------------------------------------------------
def own_program() -> None:
    """One JSON object a line for each order that it is told to make, and one for each answer. It believes nobody."""
    from peercompute.buyer import BuyerService
    from peercompute.metered import MeteredBuyer, StagedBuyer
    from peercompute.protocol import QuoteRequest, SignedQuoteRequest, new_salt, sign

    chain = Chain(os.environ["PEERCOMPUTE_RPC"], Deployment.load(Path("deployment.json")), load_or_create_key(Path(HOME)))

    def buyer(rule: str, market: bool):
        ways, client = chain.market() if market else chain.direct(), httpx.Client(timeout=30, follow_redirects=False, trust_env=False)
        if rule == "fixed":
            return BuyerService(ways, Path(HOME), client=client)
        return StagedBuyer(ways.staged(), Path(HOME), client) if rule == "staged" else MeteredBuyer(ways.metered(), Path(HOME), client)

    def fixed(me, said: dict) -> dict:
        if said["do"] == "buy":
            order = me.fund(said["url"], me.request_offer(said["url"], START, said["seller"]), QUESTION, 32, reserve=True)
        else:
            order = me.load(said["order"])
        print(json.dumps({"paid": order.order_id}), flush=True)
        assert me.collect(order, wait=said.get("wait", 60)).ok
        return {"order": order.order_id}

    def by_use(me, said: dict) -> dict:
        if said["do"] == "buy":
            order = me.buy(said["url"], me.quote(said["url"], said["seller"], len(QUESTION), said.get("most", MOST), START), QUESTION)
        else:
            order = me.record(said["order"])
        print(json.dumps({"paid": order.order_id}), flush=True)
        me.run(order, wait=said.get("wait", 60))
        assert not order.problems
        return {"order": order.order_id}

    def signed(me, said: dict) -> dict:
        """Straight to the seller, without any of the buyer's own checks."""
        asked = QuoteRequest(buyer=me.address, maxInput=len(QUESTION), maxOutput=said.get("most", MOST), issuedAt=int(time.time()), nonce=new_salt())
        body = SignedQuoteRequest(request=asked, signature=sign(asked, me.escrow, me.chain.account)).model_dump()
        got = httpx.post(f"{said['url']}/v0/{said['rule']}/quotes", json=body, trust_env=False, timeout=30)
        return {"status": got.status_code, "error": got.json().get("error"), "words": got.json().get("message")}

    for line in sys.stdin:
        said = json.loads(line)
        me = buyer(said["rule"], said["market"])
        try:
            if said["do"] == "ask":
                done = signed(me, said)
            else:
                done = (fixed if said["rule"] == "fixed" else by_use)(me, said)
                if action := said.get("then"):
                    if action == "confirm" or said["rule"] == "fixed":
                        me.chain.close(action, done["order"])
                    else:
                        me.reject(me.record(done["order"]))
        except Exception as error:  # noqa: BLE001 - it is what the drill wants to know
            done = {"refused": type(error).__name__, "code": getattr(error, "code", None), "words": str(error)}
        print(json.dumps({"done": done}), flush=True)


class Own:
    """That program as the drill sees it."""

    def __init__(self, nodes: "LimitRun", node: str):
        self.nodes, self.node = nodes, node
        self.start()

    def start(self) -> None:
        self.process = self.nodes.start_own(self.node)

    def __call__(self, do: str, rule: str, seller: str, **more) -> dict:
        n = self.nodes
        said = {"do": do, "rule": rule, "market": n.markets[seller], "seller": n.parties[seller], "url": n.lines[seller].url, **more}
        self.process.stdin.write((json.dumps(said) + "\n").encode())
        self.process.stdin.flush()
        paid = {}
        while line := self.process.stdout.readline():
            got = json.loads(line)
            if "done" in got:
                return {**paid, **got["done"]}
            paid = got
        raise Failed("program ended early", "own program")

    def restart(self) -> None:
        kill_tree(self.process)
        self.process.wait(10)
        self.start()


# -- the network ----------------------------------------------------------------------------------------------
_DISCONNECT = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
_READ_POLL = 0.05


class _ReadCancelled(Exception):
    pass


class _CancelReader(io.RawIOBase):
    """Readable socket wrapper that wakes on cancellation even when shutdown() does not unblock recv()."""

    def __init__(self, sock: socket.socket, stop):
        self._sock = sock
        self._stop = stop

    def readable(self) -> bool:
        return True

    def readinto(self, buf) -> int:
        while True:
            if self._stop():
                raise _ReadCancelled()
            try:
                ready, _, failed = select.select([self._sock], [], [self._sock], _READ_POLL)
            except (OSError, ValueError):
                if self._stop():
                    raise _ReadCancelled()
                raise
            if ready or failed:
                if self._stop():
                    raise _ReadCancelled()
                try:
                    return self._sock.recv_into(buf)
                except OSError:
                    if self._stop():
                        raise _ReadCancelled()
                    raise


class Line:
    """Stands between the buyers and one seller. It can lose a request or its answer, or do something at just that moment."""

    def __init__(self, port: int, *, close_timeout: float = 5.0):
        self.rules, self.seen, outer = [], [], self
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._closing = self._closed = False
        self._active = self._handled = 0
        self._active_sockets: set[socket.socket] = set()
        self._active_threads: set[threading.Thread] = set()
        self._active_responses: set[httpx.Response] = set()
        self._close_timeout = close_timeout
        client = httpx.Client(trust_env=False, timeout=90)

        class Handler(http.server.BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.rfile.close()
                self.rfile = io.BufferedReader(_CancelReader(self.connection, lambda: outer._closing))

            def handle_one_request(self):
                self._in_dispatch = False
                try:
                    super().handle_one_request()
                except _ReadCancelled:
                    self.close_connection = True
                except _DISCONNECT:
                    if self._in_dispatch:
                        raise
                    self.close_connection = True

            def do_GET(self):
                self._in_dispatch = True
                self._serve_one()
                self._in_dispatch = False

            do_POST = do_GET

            def _serve_one(self):
                self.close_connection = True
                length = int(self.headers.get("content-length") or 0)
                if length < 0:
                    raise ValueError("negative content-length")
                try:
                    body = self.rfile.read(length) if length else b""
                except (*_DISCONNECT, _ReadCancelled):
                    return
                if len(body) < length:
                    return
                with outer._lock:
                    if outer._closing:
                        return
                    outer.seen.append(self.path)
                    rule = next((r for r in outer.rules if self.path.endswith(r["path"]) and r["skip"] <= 0), None)
                    for r in outer.rules:
                        r["skip"] -= self.path.endswith(r["path"])
                    if rule:
                        outer.rules.remove(rule)
                if rule and rule["lose"] == "request":
                    return
                stream = client.stream(
                    self.command, f"http://127.0.0.1:{port}{self.path}", content=body,
                    headers={"content-type": self.headers.get("content-type") or "application/json"})
                try:
                    got = stream.__enter__()
                except httpx.HTTPError:
                    return
                except RuntimeError as error:
                    if outer._closing and client.is_closed and "client has been closed" in str(error):
                        return
                    raise
                with outer._lock:
                    outer._active_responses.add(got)
                try:
                    if rule:
                        if rule["act"]:
                            try:
                                got.read()
                            except httpx.HTTPError:
                                return
                            rule["act"]()
                        if rule["lose"] == "answer":
                            return
                        try:
                            chunks = [got.content if rule["act"] else got.read()]
                        except httpx.HTTPError:
                            return
                    else:
                        chunks = None
                    try:
                        self.send_response(got.status_code)
                        self.send_header("content-type", got.headers.get("content-type", "application/json"))
                        self.end_headers()
                        for piece in chunks if chunks is not None else got.iter_bytes():
                            self.wfile.write(piece)
                            self.wfile.flush()
                    except (*_DISCONNECT, httpx.HTTPError):
                        return
                finally:
                    with outer._lock:
                        outer._active_responses.discard(got)
                    with suppress(httpx.HTTPError):
                        stream.__exit__(None, None, None)

            def log_message(self, *_):
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def process_request(self, request, client_address):
                with outer._lock:
                    if outer._closing:
                        self.shutdown_request(request)
                        return
                    thread = threading.Thread(target=self.process_request_thread, args=(request, client_address), daemon=True)
                    outer._active += 1
                    outer._active_sockets.add(request)
                    outer._active_threads.add(thread)
                try:
                    thread.start()
                except BaseException:
                    with outer._idle:
                        outer._active_sockets.discard(request)
                        outer._active_threads.discard(thread)
                        outer._active -= 1
                        if outer._active == 0:
                            outer._idle.notify_all()
                    self.shutdown_request(request)
                    raise

            def process_request_thread(self, request, client_address):
                thread = threading.current_thread()
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    with outer._idle:
                        outer._active_sockets.discard(request)
                        if not outer._closing:
                            outer._active_threads.discard(thread)
                        outer._active -= 1
                        outer._handled += 1
                        if outer._active == 0:
                            outer._idle.notify_all()

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port, self.client = self.server.server_port, client
        self.url = f"http://127.0.0.1:{self.port}"
        self._serve_thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._serve_thread.start()

    def at(self, path: str, act=None, lose: str | None = None, skip: int = 0) -> None:
        """At the next request to this path, or the one after so many: do this before its answer goes on, or lose it."""
        with self._lock:
            self.rules.append({"path": path, "act": act, "lose": lose, "skip": skip})

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._closing = True
        deadline = time.monotonic() + self._close_timeout
        self.server.shutdown()
        self._serve_thread.join(timeout=max(0.0, deadline - time.monotonic()))
        self.server.server_close()
        polite_until = min(deadline, time.monotonic() + min(1.0, self._close_timeout / 2))
        with self._idle:
            while self._active > 0 and (left := polite_until - time.monotonic()) > 0:
                self._idle.wait(timeout=left)
            sockets = list(self._active_sockets) if self._active > 0 else []
            responses = list(self._active_responses) if self._active > 0 else []
        for sock in sockets:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        for resp in responses:
            with suppress(httpx.HTTPError):
                resp.close()
        with self._idle:
            while self._active > 0 and (left := deadline - time.monotonic()) > 0:
                self._idle.wait(timeout=left)
            threads = list(self._active_threads)
            self._active_threads.clear()
        for t in threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))
        self.client.close()


# -- the drill --------------------------------------------------------------------------------------------------
class LimitRun(UsageRun):
    # Each part of the drill has a seller and a buyer of its own, so that the parts can run side by side.
    markets = {"ann": True, "bob": True, "dan": False, "hal": True, "lou": False}
    people = {"ann": "amy", "bob": "ben", "dan": "dot", "hal": "eve", "lou": "lee"}
    second, third = "ivy", "kim"  # in front of ann and dan too: a seller accepts little that is not paid from one buyer
    buyers = (*people.values(), second, third)
    secret_count = 20  # twelve keys, five admin tokens, one key of a local address, the question and the answer
    names = ("operator", *people, *buyers)
    scenarios = 20
    price = PRICE

    def set_up(self) -> None:
        self.starting, self.log_of, self.pages, self.open_ports, self.judges, self.lines, self.models = threading.Lock(), {}, [], [], [], {}, {}
        self.now = {}  # the part that each thread is at
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        deployment = Deployment.load(operator / "deployment.json")
        self.plain = Chain(self.env["PEERCOMPUTE_RPC"], deployment)
        self.market = self.plain.market()
        self.parties = {}
        for name in self.names[1:]:
            shutil.copy(operator / "deployment.json", self.nodes[name])
            buys = name in self.buyers
            address = self.parties[name] = load_or_create_key(self.nodes[name] / ".peercompute" / ("buyer" if buys else "provider")).address
            devchain.faucet(self.env["PEERCOMPUTE_RPC"], deployment, address, START if buys else 0)
            (self.nodes[name] / "question.txt").write_text(QUESTION, encoding="utf-8")
        self.ports, self.programs = {n: (free_port(), free_port()) for n in self.people}, {}
        for name in self.people:
            self.models[name], self.lines[name] = GatedModel(TEXT), Line(self.ports[name][0])
            self.configure(name)
            self.start_program(name)
        for name in self.people:
            self.wait_ready(name)
        # The market sends buyers to the line in front of each seller.
        self.together(*(lambda n=n: self.cli(n, "market", "publish", "listed.toml", "chat") for n in ("ann", "bob")))

    def configure(self, name: str) -> None:
        public, admin = self.ports[name]
        text = CONFIG.replace("[server]", "[server]\nrequests_per_minute = 6000").replace(
            "[offer]", f"[offer]\nreservation_ttl = {HOLD}\nmax_concurrency = 3") + f"""
[metered]
input_price = {INPUT}
output_price = {OUTPUT}
max_output_chars = {MOST}
step_chars = {STEP}
confirm_wait = 3
quote_ttl = 20
"""
        for file, port in (("provider.toml", public), ("listed.toml", self.lines[name].port)):
            (self.nodes[name] / file).write_text(text.format(public=port, admin=admin, price=PRICE, model=self.models[name].url), encoding="utf-8")

    def start_program(self, name: str) -> None:
        command = ["provider", "run", "provider.toml", *(["--market"] if self.markets[name] else [])]
        self.programs[name] = (self.start(name, "--orders", "step", *command, prefix="dishonest_seller.py") if name == "lou"
                               else self.start(name, *command))

    def restart_seller(self, name: str) -> None:
        kill_tree(self.programs[name])
        self.programs[name].wait(10)
        self.start_program(name)
        self.wait_ready(name)

    def start_own(self, node: str):
        """Unlike the others this program is talked to, so its output goes to the drill and not into a log."""
        with self.starting:
            process = spawn([sys.executable, str(Path(__file__).resolve()), "--own-program"], cwd=self.nodes[node], env=self.env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.processes.append(process)
        return process

    # -- limits ---------------------------------------------------------------------------------------------------
    def limit(self, buyer: str, most: int | None, silent: bool = True) -> None:
        """The file as a buyer's program keeps it."""
        path = self.nodes[buyer] / HOME / "loss-limit.json"
        if most is None:
            path.unlink(missing_ok=True)
            return
        write_private(path, json.dumps({"version": 1, "most": str(most), "silent": silent}))

    def owner(self, seller: str, method: str, path: str, body: dict | None = None) -> httpx.Response:
        token = next((self.nodes[seller] / ".peercompute/provider").rglob("admin-token")).read_text(encoding="utf-8").strip()
        return httpx.request(method, f"http://127.0.0.1:{self.ports[seller][1]}{path}", json=body, trust_env=False, timeout=60,
                             headers={"authorization": f"Bearer {token}"})

    def max_loss(self, seller: str, most: int | None) -> None:
        version = self.owner(seller, "GET", "/owner").json()["version"]
        said = self.owner(seller, "POST", "/limits", {"version": version, "max_loss": None if most is None else str(most)})
        if said.status_code != 200:
            raise Failed("check failed", "the owner sets a limit", status=said.status_code)

    # -- looking ----------------------------------------------------------------------------------------------------
    def places(self, seller: str) -> int:
        slots = self.owner(seller, "GET", "/status").json()["capacity"]["inference"]
        return slots["used"] + slots["reserved"]

    def look(self, buyer: str, seller: str) -> dict:
        me, allowed = self.parties[buyer], self.plain.token.functions.allowance
        contracts = [*self.plain.contracts(), *self.plain.by_use()]
        return {
            "balance": self.plain.balance(me), "transactions": self.plain.w3.eth.get_transaction_count(me),
            "allowances": sum(allowed(me, c.deployment.escrow).call() for c in contracts), "runs": self.models[seller].calls,
            "payments": len(self.paid(buyer)), "places": self.places(seller)}

    def paid(self, buyer: str) -> list[tuple]:
        """(contract, order) of every payment of this buyer."""
        return [(c, "0x" + bytes(e["args"]["orderId"]).hex()) for c in [*self.plain.contracts(), *self.plain.by_use()]
                for e in c.escrow.events.Funded.get_logs(argument_filters={"buyer": self.parties[buyer]}, from_block=0)]

    def part(self, name: str, seller: str, action) -> None:
        self.results.append(result := {"name": name, "passed": False, "market": self.markets[seller], "checks": {}, "orders": [], "refused": []})
        began, self.now[threading.get_ident()] = time.monotonic(), result

        def check(what: str, passed) -> None:
            result["checks"][what] = bool(passed)
            if not passed:
                raise Failed("check failed", f"{name}: {what}")

        action(check, result)
        result["seconds"], result["passed"] = round(time.monotonic() - began, 1), True

    def refused(self, check, what: str, buyer: str, seller: str, action, code=None, allowance: int = 0, held: int = 0):
        """`action` must be refused for this reason and leave nothing behind. allowance: what remains for a stated reason.
        held: places that nobody could give back, and that end by themselves."""
        before = self.look(buyer, seller)
        said = action()
        reason = said.get("code") or said.get("error") or said.get("refused")
        check(f"{what}: refused as {code}", "order" not in said and (reason == code or self.words_of(code) in str(said.get("words"))))
        with suppress(Failed):
            stop = time.monotonic() + 10
            while (after := self.look(buyer, seller))["places"] > before["places"] + held and time.monotonic() < stop:
                time.sleep(0.1)
        expected = {**before, "allowances": before["allowances"] + allowance, "transactions": before["transactions"] + bool(allowance),
                    "places": before["places"] + held}
        check(f"{what}: nothing paid, sent, allowed, run or kept", after == expected)
        self.now[threading.get_ident()]["refused"].append({"what": what, "code": code, "allowance_left": allowance})
        return said

    @staticmethod
    def words_of(code: str | None) -> str:
        """The buyer's own classes and the command line have words and no code."""
        return {"over_loss_limit": "could cost you"}.get(code, "\0")

    def finished(self, check, result: dict, buyer: str, seller: str, what: str, contract, order: str, gross: int, state: str) -> dict:
        """The money of this one order from its raw events and the transfers of its two transactions."""
        def end():
            now = contract.order(order).state
            return now if now in ("Settled", "Rejected", "Refunded") else None

        check(f"{what}: ends as {state}", self.until(end, "end of an order") == state)
        events, transfers = contract.escrow.events, contract.token.events.Transfer()
        [funded], [closed] = (e.get_logs(argument_filters={"orderId": order}, from_block=0) for e in (events.Funded, events.Closed))
        fees = events.FeePaid.get_logs(argument_filters={"orderId": order}, from_block=0) if self.markets[seller] else []
        locked, back, net = funded["args"]["amount"], closed["args"]["toBuyer"], closed["args"]["toSeller"]
        fee = sum(e["args"]["fee"] for e in fees)

        def moved(event) -> dict:
            logs = [t for t in transfers.get_logs(from_block=event["blockNumber"], to_block=event["blockNumber"])
                    if t["transactionHash"] == event["transactionHash"]]
            return {(t["args"]["from"], t["args"]["to"]): t["args"]["value"] for t in logs if t["args"]["value"]}

        here, me = contract.deployment.escrow, self.parties[buyer]
        paid = {(here, me): back, (here, self.parties[seller]): net, (here, self.plain.deployment.maintenance): fee}
        check(f"{what}: locked is back, net and fee", locked == back + net + fee and locked - back == gross)
        check(f"{what}: fee {'1 percent' if self.markets[seller] else 'none'}", fee == (gross // 100 if self.markets[seller] else 0))
        check(f"{what}: the coins moved like that", moved(funded) == {(me, here): locked} and moved(closed) == {k: v for k, v in paid.items() if v})
        result["orders"].append(row := {"what": what, "ends": state, "locked": locked, "back": back, "net": net, "fee": fee})
        return row

    def goes_through(self, check, result: dict, what: str, buyer: str, seller: str, action, gross: int, state: str, runs: int = 1) -> dict:
        """`action` makes one order and ends it."""
        runs_before, known = self.models[seller].calls, {o for _, o in self.paid(buyer)}
        said = action()
        check(f"{what}: goes through", "refused" not in said and not said.get("error"))
        new = [(c, o) for c, o in self.paid(buyer) if o not in known]
        check(f"{what}: one payment, one run", len(new) == 1 and self.models[seller].calls == runs_before + runs)
        return self.finished(check, result, buyer, seller, what, *new[0], gross, state)

    # -- the hall, fixed price in the market ----------------------------------------------------------------------------
    def hall_quote(self, seller: str, raw: bool = False) -> dict:
        row = next(r for r in self.hall("market")["rows"] if r["node"] == self.ref(seller))
        return self.hall("quotes", {"listing": row["node"], "revision": row["revision"], "budget": str(START)}, None if raw else 200)

    def hall_pay(self, draft: dict) -> dict:
        """Pressing reserve and pay whatever the page shows. The reason if it is refused, at whichever step."""
        if "id" not in draft:
            return draft
        for step, body in (("reserve", {}), ("pay", {"amount": draft["price"], "prompt": QUESTION, "max_tokens": 32, "agreed": True})):
            said = self.hall(f"quotes/{draft['id']}/{step}", body, None)
            if "error" in said:
                return said
        return self.hall_end(draft)

    def hall_end(self, draft: dict) -> dict:
        def over():
            now = self.hall(f"quotes/{draft['id']}")
            return now if now["trouble"] or now["state"] == "failed" else self.hall(f"orders/{draft['order']}") if now["state"] == "paid" else None

        got = self.until(over, "payment or refusal")
        return got["trouble"] if got.get("trouble") else {"order": draft["order"]}

    def hall_buys(self, seller: str, action: str) -> dict:
        said = self.hall_pay(self.hall_quote(seller))
        return self.hall_closes(said, action) if "order" in said else said

    def hall_closes(self, said: dict, action: str) -> dict:
        self.until(lambda: self.hall(f"orders/{said['order']}")["phase"] == "received", "answer")
        self.hall(f"orders/{said['order']}/{action}", {"amount": str(PRICE), "agreed": True})
        return said

    def market_fixed(self) -> None:
        cost, line = worst("fixed"), self.lines["ann"]

        def set_by_page(most, silent=True):
            said = self.hall("limit", {"most": None if most is None else str(most), "silent": silent})
            return said == {"limit": None if most is None else {"most": str(most), "silent": silent}, "damaged": False}

        def buyers_limit(check, result):
            check("no limit at first", self.hall("limit") == {"limit": None, "damaged": False})
            for silent, name in ((True, "silent"), (False, "objects")):
                check("set on the page", set_by_page(cost[name], silent))
                view = self.hall_quote("ann")
                check("the page knows the loss", (view["limit"]["loss"], view["limit"]["fits"]) == (str(cost[name]), True))
                check("the shown loss of both sides", view["exposure"]["worst"] == {
                    "buyer_objects": str(cost["objects"]), "buyer_silent": str(cost["silent"]), "seller": str(cost["seller"])})
                self.goes_through(check, result, f"limit equal, buyer {name}", "amy", "ann", lambda: self.hall_buys("ann", "reject"),
                                  PRICE // 2, "Rejected")
                set_by_page(cost[name] - 1, silent)
                self.refused(check, f"one unit lower, buyer {name}", "amy", "ann", lambda: self.hall_pay(self.hall_quote("ann", raw=True)),
                             "over_loss_limit")

        def sellers_limit(check, result):
            set_by_page(None)
            self.max_loss("ann", cost["seller"])
            self.goes_through(check, result, "limit of the seller equal", "amy", "ann", lambda: self.hall_buys("ann", "confirm"), PRICE, "Settled")
            self.max_loss("ann", cost["seller"] - 1)
            self.refused(check, "limit of the seller one unit lower", "amy", "ann",
                         lambda: self.hall_pay(self.hall_quote("ann", raw=True)), "seller_loss_limit")
            self.max_loss("ann", None)

        def lowered_on_the_way(check, result):
            draft = self.hall_quote("ann")
            self.max_loss("ann", cost["seller"] - 1)
            self.refused(check, "seller lowers after its quote", "amy", "ann", lambda: self.hall_pay(draft), "seller_loss_limit")
            self.max_loss("ann", None)
            draft = self.hall_quote("ann")
            before = self.look("amy", "ann")
            check("reserved", self.hall(f"quotes/{draft['id']}/reserve", {})["state"] == "reserved" and self.places("ann") == before["places"] + 1)
            set_by_page(cost["silent"] - 1)
            said = self.hall(f"quotes/{draft['id']}/pay", {"amount": draft["price"], "prompt": QUESTION, "max_tokens": 32, "agreed": True}, None)
            said = said if "error" in said else self.hall_end(draft)
            check("buyer lowers after the reservation: refused", said["error"] == "over_loss_limit")
            self.until(lambda: self.places("ann") == before["places"], "free place")
            check("buyer lowers after the reservation: nothing left", self.look("amy", "ann") == before)

        def promised(check, result):
            """What the seller has signed stays its word, also if it lowers its limit then."""
            set_by_page(cost["silent"])
            draft = self.hall_quote("ann")
            self.hall(f"quotes/{draft['id']}/reserve", {})
            self.max_loss("ann", 0)
            check("kept", self.places("ann") == 1)

            def go():
                self.hall(f"quotes/{draft['id']}/pay", {"amount": draft["price"], "prompt": QUESTION, "max_tokens": 32, "agreed": True})
                said = self.hall_end(draft)
                return self.hall_closes(said, "confirm") if "order" in said else said

            self.goes_through(check, result, "seller lowers after its reservation", "amy", "ann", go, PRICE, "Settled")
            self.max_loss("ann", None)

        def lowered_last_moment(check, result):
            """Between the allowance and the payment. The allowance is mined by then, and only this buyer can use it."""
            set_by_page(cost["silent"])
            line.at("/v0/reservations", lambda: self.limit("amy", cost["silent"] - 1), skip=2)
            self.refused(check, "lowered after the allowance", "amy", "ann", lambda: self.hall_pay(self.hall_quote("ann")), "over_loss_limit",
                         allowance=PRICE)
            result["left"] = {"allowance": PRICE, "why": "it was mined before the limit was lowered; only this buyer can use it"}
            set_by_page(None)
            before = self.look("amy", "ann")
            self.goes_through(check, result, "the next one uses that allowance", "amy", "ann", lambda: self.hall_buys("ann", "confirm"), PRICE, "Settled")
            check("no allowance left", (self.look("amy", "ann")["allowances"], before["allowances"]) == (0, PRICE))

        def cut_off(check, result):
            self.start_hall(self.second)
            line.at("/v0/reservations", lose="request", skip=2)
            said = self.hall_pay(self.hall_quote("ann"))
            check("connection lost directly before the payment: no payment", said.get("error") and "order" not in said)
            self.until(lambda: not self.places("ann"), "free place")
            after = self.look(self.second, "ann")
            check("only an allowance is left", after["allowances"] == PRICE)
            draft = self.hall_quote("ann")
            self.hall(f"quotes/{draft['id']}/reserve", {})
            kill_tree(self.hall.process)
            self.start_hall(self.second)
            check("the program of the buyer ends after the reservation: nothing paid", {**self.look(self.second, "ann"), "places": 0} == after)
            set_by_page(cost["silent"])
            self.until(lambda: not self.places("ann"), "end of the reservation")
            self.goes_through(check, result, "a following order that fits", self.second, "ann", lambda: self.hall_buys("ann", "confirm"), PRICE, "Settled")

        def damaged(check, result):
            path = self.nodes["amy"] / HOME / "loss-limit.json"
            for what, text in (("half a file", '{"version":1,"most":"9'), ("a later version", '{"version":2,"most":"999999999","silent":true}'),
                               ("a negative number", '{"version":1,"most":"-1","silent":true}'), ("an empty file", "")):
                write_private(path, text)
                check(f"{what}: named as damaged", self.hall("limit") == {"limit": None, "damaged": True})
                self.refused(check, what, "amy", "ann", lambda: self.hall_pay(self.hall_quote("ann", raw=True)), "loss_limit_unreadable")
            check("the owner can put it right on the page", set_by_page(cost["silent"]))
            check("other forms of an amount are not taken", all("error" in self.hall("limit", {"most": m, "silent": True}, None) for m in ("-1", "1.5", "1e9", "")))
            check("and change nothing", self.hall("limit")["limit"] == {"most": str(cost["silent"]), "silent": True})

        def by_use_on_the_page(check, result):
            steps, whole = worst("staged"), charge(len(QUESTION), len(TEXT))
            row = next(r for r in self.hall("market")["rows"] if r["node"] == self.ref("ann"))
            size = {"listing": row["node"], "revision": row["revision"], "input": len(QUESTION), "output": MOST}

            def buys():
                key = os.urandom(16).hex()
                self.hall("streams", {"key": key, "listing": row["node"], "prompt": QUESTION, "max_chars": MOST, "max_spend": str(START), "step": STEP,
                                      "agreed": True})
                said = self.until(lambda: (now := self.hall("streams/request/" + key))["over"] and now, "by-use order of the page")
                if said["trouble"]:
                    return {"code": said["code"]}
                self.hall(f"streams/{said['order']}/confirm", {"agreed": True, "cost": str(whole)})
                return {"order": said["order"]}

            for silent, name in ((True, "silent"), (False, "objects")):
                set_by_page(steps[name] - 1, silent)
                before = self.look("amy", "ann")
                shown = self.hall("streams/exposure", size)
                check("shown before the payment", shown["exposure"]["worst"] == {
                    "buyer_objects": str(steps["objects"]), "buyer_silent": str(steps["silent"]), "seller": str(steps["seller"])})
                check("and that it does not fit", (shown["limit"]["loss"], shown["limit"]["fits"]) == (str(steps[name]), False))
                check("showing it leaves nothing behind", self.look("amy", "ann") == before)
                self.refused(check, f"one unit lower, buyer {name}", "amy", "ann", buys, "over_loss_limit")
                set_by_page(steps[name], silent)
                self.goes_through(check, result, f"limit equal, buyer {name}", "amy", "ann", buys, whole, "Settled")

        for name, action in (("fixed price: limit of the buyer", buyers_limit), ("fixed price: limit of the seller", sellers_limit),
                             ("fixed price: a limit lowered on the way", lowered_on_the_way),
                             ("fixed price: lowered after the reservation", promised),
                             ("fixed price: lowered between allowance and payment", lowered_last_moment),
                             ("damaged limit of the buyer", damaged),
                             ("by use on the page: limit of the buyer", by_use_on_the_page), ("fixed price: cut off, program killed", cut_off)):
            self.part(name, "ann", action)

    def start_hall(self, buyer: str = "amy") -> None:
        self.hall = Page(self.beside(), buyer, "market", "hall", "--no-wallet")

    # -- paid by use in the market -------------------------------------------------------------------------------------
    def ask_api(self, number: str, **ours) -> dict:
        said = self.api.post("/chat/completions", headers={"idempotency-key": number}, json={
            "model": "auto", "messages": [{"role": "user", "content": QUESTION}],
            "peercompute": {"listing": self.ref("bob"), "max_output_chars": MOST, "billing": "metered", **ours}})
        got = said.json()
        if said.status_code != 200:
            return {"error": got["error"]["code"], "status": said.status_code} if isinstance(got.get("error"), dict) else {"error": "other", "status": said.status_code}
        return {"order": got["peercompute"]["order"]}

    def start_api(self) -> None:
        port = free_port()
        self.open_ports.append(port)
        program = self.start("ben", "market", "api", "--max-spend", START, "--budget", START, "--port", port)
        self.wait_for(program, lambda: is_open(port), "local address")
        key = (self.nodes["ben"] / HOME / "api-key").read_text(encoding="utf-8").strip()
        self.api = httpx.Client(base_url=f"http://127.0.0.1:{port}/v1", headers={"authorization": f"Bearer {key}"}, trust_env=False, timeout=90)

    def market_by_use(self) -> None:
        self.together(self.start_api, lambda: setattr(self, "own_ben", Own(self, "ben")))
        cost, whole = worst("staged"), charge(len(QUESTION), len(TEXT))
        numbers = iter(range(100))

        def buys(action):
            def go():
                said = self.ask_api(f"limit-{next(numbers)}")
                if "order" in said:
                    self.api.post(f"/orders/{said['order']}/{action}").raise_for_status()
                return said
            return go

        def buyers_limit(check, result):
            for silent, name in ((True, "silent"), (False, "objects")):
                self.limit("ben", cost[name], silent)
                self.goes_through(check, result, f"limit equal, buyer {name}", "ben", "bob", buys("reject"), whole, "Rejected")
            self.limit("ben", cost["objects"] - 1, False)
            said = self.refused(check, "one unit lower", "ben", "bob", lambda: self.ask_api(f"limit-{next(numbers)}"), "over_loss_limit")
            check("status 402", said["status"] == 402)
            write_private(self.nodes["ben"] / HOME / "loss-limit.json", "[]")
            said = self.refused(check, "damaged", "ben", "bob", lambda: self.ask_api(f"limit-{next(numbers)}"), "loss_limit_unreadable")
            check("status 409", said["status"] == 409)

        def fixed_price(check, result):
            """The same address also buys for a fixed price."""
            fixed = worst("fixed")

            def buys(number):
                return self.ask_api(number, billing="fixed", max_output_chars=None)

            def goes():
                said = buys("fixed-2")
                return self.own_ben("resume", "fixed", "bob", order=said["order"], then="confirm") if "order" in said else said

            self.limit("ben", fixed["silent"] - 1)
            said = self.refused(check, "one unit lower", "ben", "bob", lambda: buys("fixed-1"), "over_loss_limit")
            check("status 402", said["status"] == 402)
            self.limit("ben", fixed["silent"])
            self.goes_through(check, result, "limit equal", "ben", "bob", goes, PRICE, "Settled")

        def key_only(check, result):
            """Whoever has only the key of the local address, a program for example."""
            path = self.nodes["ben"] / HOME / "loss-limit.json"
            self.limit("ben", 1)
            kept = path.read_bytes()
            tried = [self.api.request(m, p, json={"most": None, "silent": True}).status_code
                     for m in ("POST", "PUT", "DELETE") for p in ("/limit", "/limits", "/../api/limit")]
            check("no address of it changes the limit", all(400 <= s < 500 for s in tried))
            check("no field of a request does", all(self.ask_api(f"field-{k}", **{k: None}).get("status") == 400 for k in ("loss_limit", "most", "max_loss")))
            check("the file is as it was", path.read_bytes() == kept)
            self.limit("ben", None)

        def sellers_limit(check, result):
            self.max_loss("bob", cost["seller"])
            self.goes_through(check, result, "limit of the seller equal", "ben", "bob", buys("confirm"), whole, "Settled")
            before_info = httpx.get(f"{self.lines['bob'].url}/v0/info", trust_env=False)
            self.max_loss("bob", cost["seller"] - 1)
            said = self.refused(check, "one unit lower", "ben", "bob", lambda: self.ask_api(f"limit-{next(numbers)}"), "seller_loss_limit")
            check("status 409", said["status"] == 409)
            said = self.refused(check, "a signed request straight to the seller", "ben", "bob", lambda: self.own_ben("ask", "staged", "bob"), "seller_loss_limit")
            check("the answer does not tell the limit", said["status"] == 409 and str(cost["seller"] - 1) not in said["words"])
            said = httpx.post(f"{self.lines['bob'].url}/v0/quotes/{self.parties['ben']}", trust_env=False)
            check("the same for a fixed price", (said.status_code, said.json()["error"]) == (409, "seller_loss_limit"))
            after_info = httpx.get(f"{self.lines['bob'].url}/v0/info", trust_env=False)
            expected_addresses = {
                ("escrow",): self.market.deployment.escrow,
                ("token",): self.market.deployment.token,
                ("seller",): self.parties["bob"],
                ("metered", "escrow"): self.market.metered().deployment.escrow,
                ("staged", "escrow"): self.market.staged().deployment.escrow,
            }
            check("nothing public tells of the limit",
                  public_info_responses_hide_limit(before_info, after_info, cost["seller"] - 1, expected_addresses))
            seen, largest = self.owner("bob", "GET", "/owner").json(), LONGEST
            check("the owner sees what the largest order can cost", seen["limits"] == {"max_loss": str(cost["seller"] - 1), "now": {
                "fixed": {"seller": str(worst("fixed")["seller"]), "fits": False},
                **{rule: {"seller": str(worst(rule, asked=largest)["seller"]), "fits": False, "smallest_fits": True} for rule in ("metered", "staged")}}})
            tried = [{"version": seen["version"], "max_loss": m} for m in ("-1", "1.5", "", 5)] + [{"version": "0" * len(seen["version"]), "max_loss": "5"}]
            check("no other number and no old page changes it", all(400 <= self.owner("bob", "POST", "/limits", t).status_code < 500 for t in tried)
                  and httpx.post(f"http://127.0.0.1:{self.ports['bob'][1]}/limits", json=tried[0], trust_env=False).status_code == 401
                  and self.owner("bob", "GET", "/owner").json()["limits"] == seen["limits"])

        def earlier_rule(check, result):
            old = worst("metered")
            self.max_loss("bob", old["seller"] - 1)
            self.refused(check, "limit of the seller", "ben", "bob", lambda: self.own_ben("ask", "metered", "bob"), "seller_loss_limit")
            self.max_loss("bob", None)
            self.limit("ben", old["silent"] - 1)
            self.refused(check, "limit of the buyer", "ben", "bob", lambda: self.own_ben("buy", "metered", "bob"), "over_loss_limit")
            self.limit("ben", old["silent"])
            self.goes_through(check, result, "limit equal", "ben", "bob", lambda: self.own_ben("buy", "metered", "bob", then="reject"),
                              whole // 2, "Rejected")

        for name, action in (("by use: limit of the buyer", buyers_limit), ("fixed price by the local address: limit of the buyer", fixed_price),
                             ("by use: only the key of the local address", key_only),
                             ("by use: limit of the seller", sellers_limit), ("by use, earlier rule: both limits", earlier_rule)):
            self.part(name, "bob", action)

    # -- without the market --------------------------------------------------------------------------------------------
    def direct(self) -> None:
        own, own_kim = self.together(lambda: Own(self, "dot"), lambda: Own(self, "kim"))
        line = self.lines["dan"]
        fixed, staged, whole = worst("fixed"), worst("staged"), charge(len(QUESTION), len(TEXT))

        def lost_refusal(check, result):
            """The buyer wants to give the place back, and nobody hears it. The place ends by itself, see `last`."""
            self.limit("kim", staged["silent"] - 1)
            line.at("/v0/staged/stop", lose="request")
            self.refused(check, "refused while the connection breaks", "kim", "dan", lambda: own_kim("buy", "staged", "dan"), "over_loss_limit", held=1)

        def by_command(check, result):
            def command(code):
                done = self.cli("dot", "buyer", "buy", line.url, "--max-spend", START, "--prompt-file", "question.txt", "--max-tokens", 32, "--yes", code=code)
                return {"order": "", "words": ""} if code == 0 else {"error": None, "words": done.stderr}

            self.cli("dot", "buyer", "limit", "--most", fixed["silent"])
            self.goes_through(check, result, "limit equal", "dot", "dan", lambda: command(0), PRICE, "Settled")
            self.owner_price("dan", PRICE + 2)
            said = self.refused(check, "the seller asks two units more in a new quote", "dot", "dan", lambda: command(1), "over_loss_limit")
            check("in words, not as an accident", "Traceback" not in said["words"])
            self.owner_price("dan", PRICE)
            self.cli("dot", "buyer", "limit", "--most", fixed["objects"] - 1, "--if-i-object")
            self.refused(check, "one unit lower, buyer objects", "dot", "dan", lambda: command(1), "over_loss_limit")
            self.cli("dot", "buyer", "limit", "--none")
            check("removed", not (self.nodes["dot"] / HOME / "loss-limit.json").exists())

        def by_use(check, result):
            self.limit("dot", staged["silent"])
            line.at("/v0/staged/quotes", lambda: self.limit("dot", staged["silent"] - 1))
            self.refused(check, "lowered while the quote is on its way", "dot", "dan", lambda: own("buy", "staged", "dan"), "over_loss_limit")
            self.limit("dot", staged["silent"])
            self.max_loss("dan", staged["seller"])
            self.goes_through(check, result, "both limits equal", "dot", "dan", lambda: own("buy", "staged", "dan", then="reject"), whole, "Rejected")
            self.max_loss("dan", staged["seller"] - 1)
            file = self.nodes["dan"] / "provider.toml"
            text = file.read_text(encoding="utf-8")
            assert worst("staged", prices=(INPUT, OUTPUT + 25))["silent"] == staged["silent"] + 1
            file.write_text(text.replace(f"output_price = {OUTPUT}", f"output_price = {OUTPUT + 25}"), encoding="utf-8")
            self.restart_seller("dan")
            self.refused(check, "limit of the seller one lower, after a restart", "dot", "dan", lambda: own("ask", "staged", "dan"), "seller_loss_limit")
            self.max_loss("dan", None)
            self.refused(check, "a new price that costs one unit more", "dot", "dan", lambda: own("buy", "staged", "dan"), "over_loss_limit")
            file.write_text(file.read_text(encoding="utf-8").replace(str(OUTPUT + 25), str(OUTPUT)), encoding="utf-8")
            self.restart_seller("dan")

        def paid_before(check, result):
            """Paid, but the question got lost. Then both lower their limits to nothing and start anew."""
            self.limit("dot", None)
            orders = {}
            for rule, path in (("fixed", "/v0/inference"), ("staged", "/v0/staged/start")):
                known, runs = {o for _, o in self.paid("dot")}, self.models["dan"].calls
                for _ in range(20):
                    line.at(path, lose="request")
                own("buy", rule, "dan", wait=1)
                line.rules.clear()
                [new] = [(c, o) for c, o in self.paid("dot") if o not in known]
                check(f"{rule}: paid and not begun", new[0].order(new[1]).state == "Funded" and self.models["dan"].calls == runs)
                orders[rule] = new
            self.limit("dot", 0)
            self.max_loss("dan", 0)
            self.restart_seller("dan")
            own.restart()
            self.refused(check, "a new order", "dot", "dan", lambda: own("buy", "fixed", "dan"), "seller_loss_limit")
            for rule, gross in (("fixed", PRICE // 2), ("staged", whole)):
                runs = self.models["dan"].calls
                said = own("resume", rule, "dan", order=orders[rule][1], then="reject")
                check(f"{rule}: goes on as agreed", said.get("order") == orders[rule][1] and self.models["dan"].calls == runs + 1)
                self.finished(check, result, "dot", "dan", f"{rule}, paid before the limits", *orders[rule], gross, "Rejected")
            self.max_loss("dan", None)

        def last(check, result):
            self.until(lambda: not self.places("dan"), "end of the place whose return was lost")
            self.limit("kim", staged["silent"])
            self.goes_through(check, result, "a following order that fits", "kim", "dan", lambda: own_kim("buy", "staged", "dan", then="confirm"), whole, "Settled")

        # The lost place last: it ends by itself, and on a slow computer that would fall into a comparison of another part.
        for name, action in (("direct: by command, and a dearer quote", by_command), ("direct: by use, limits of both", by_use),
                             ("direct: paid before the limits were lowered", paid_before),
                             ("direct: refused while the connection breaks", lost_refusal), ("direct: the lost place", last)):
            self.part(name, "dan", action)

    def owner_price(self, seller: str, price: int) -> None:
        version = self.owner(seller, "GET", "/owner").json()["version"]
        self.owner(seller, "POST", "/owner/price", {"version": version, "price": str(price)}).raise_for_status()

    # -- whoever lies ----------------------------------------------------------------------------------------------------
    def lies(self, buyer: str, seller: str, lie: str, action: str) -> dict:
        """One order of the program of usage_nodes.py, with the limits of this buyer."""
        market = ["--market"] if self.markets[seller] else []
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("dishonest_buyer.py")), "--orders", lie, "own", *market, "--rpc",
                               self.env["PEERCOMPUTE_RPC"], self.lines[seller].url, self.parties[seller], "question.txt", str(MOST), action],
                              cwd=self.nodes[buyer], env=self.env, capture_output=True, encoding="utf-8", timeout=self.left("lying buyer"), check=False)
        return {"order": json.loads(done.stdout)["order"]} if done.returncode == 0 else {"error": "failed"}

    def liars(self) -> None:
        cost, asked, all_ = worst("staged"), len(QUESTION), len(TEXT)
        true = charge(asked, all_)

        def lying_seller(check, result):
            """It reports a whole step more than it wrote."""
            more = charge(asked, all_ + STEP)
            for silent, action, gross, state in ((False, "dispute", rejected(more, true), "Rejected"), (True, "confirm", more, "Settled")):
                name = "silent" if silent else "objects"
                self.limit("lee", cost[name], silent)
                row = self.goes_through(check, result, f"seller reports a step more, buyer {'pays all' if silent else 'objects'}", "lee", "lou",
                                        lambda action=action: self.lies("lee", "lou", "honest", action), gross, state)
                row |= {"loss": gross - true, "limit": cost[name]}
                check(f"the loss of the buyer stays within its limit, {name}", 0 < row["loss"] <= row["limit"])

        def lying_buyer(check, result):
            self.max_loss("hal", cost["seller"])
            confirmed = charge(asked, all_ - all_ % STEP)
            for lie, wrote, gross in (("unconfirmed", true, rejected(true, confirmed)), ("other-text", charge(asked, STEP), charge(asked, STEP) // 2)):
                row = self.goes_through(check, result, f"buyer {lie}, then rejects", "eve", "hal", lambda lie=lie: self.lies("eve", "hal", lie, "reject"),
                                        gross, "Rejected")
                row |= {"loss": wrote - gross, "limit": cost["seller"]}
                check(f"the loss of the seller stays within its limit, {lie}", 0 < row["loss"] <= row["limit"])
            check("one of them costs exactly the limit", row["loss"] == row["limit"])

        self.together(lambda: self.part("a seller that lies", "lou", lying_seller), lambda: self.part("a buyer that lies", "hal", lying_buyer))

    def run_all(self) -> None:
        self.set_up()

        def fixed():
            self.start_hall()
            self.market_fixed()

        self.together(fixed, self.market_by_use, self.direct, self.liars)

    # -- afterwards --------------------------------------------------------------------------------------------------------
    def books(self) -> dict:
        orders = [o for r in self.results for o in r["orders"]]
        made = sum(len(self.paid(b)) for b in self.buyers)
        published = self.everything_published()
        return {"no_limit_was_published": not any(word in published for word in (b"max_loss", b"loss-limit", b"loss_limit")),
                "every_order_was_looked_at": len(orders) == made, "orders": len(orders),
                "nothing_left_locked": not any(self.plain.balance(c.deployment.escrow) for c in [*self.plain.contracts(), *self.plain.by_use()])}

    def secrets(self) -> list[str]:
        files = [p for node in self.nodes.values() for name in ("test-key", "admin-token", "api-key") for p in node.rglob(name)]
        return [*(p.read_text(encoding="utf-8").strip().removeprefix("0x") for p in files), QUESTION, TEXT]

    def stop_all(self) -> dict:
        for process in self.processes:
            if process.stdin and process.poll() is None:
                process.stdin.close()  # the buyer's own program ends with its input
        done = super().stop_all()
        for thing in (*getattr(self, "lines", {}).values(), *getattr(self, "models", {}).values()):
            thing.close()
        for process in self.processes:
            for pipe in (process.stdin, process.stdout):
                if pipe:
                    pipe.close()
        return done


def exercise(timeout: float) -> dict:
    began = time.monotonic()
    report = run(timeout, LimitRun)
    report["seconds"] = round(time.monotonic() - began, 1)
    if any(s in json.dumps(report, ensure_ascii=False) for s in (QUESTION, TEXT)):
        return {"passed": False, "error": {"category": "private data in the report"}, "scenarios": []}
    return report


def table(report: dict) -> str:
    lines = [f"{'order':58} {'way':7} {'ends':8} {'locked':>7} {'back':>7} {'net':>7} {'fee':>5} {'loss':>6} {'limit':>6}"]
    for r in report["scenarios"]:
        lines.append(f"{'ok' if r['passed'] else 'NO'}  {r['name']}")
        lines += [f"    {o['what']:54} {'market' if r['market'] else 'direct':7} {o['ends']:8} {o['locked']:7} {o['back']:7} {o['net']:7} {o['fee']:5}"
                  f" {o.get('loss', ''):>6} {o.get('limit', ''):>6}" for o in r["orders"]]
        lines += [f"    {o['what']:54} {'market' if r['market'] else 'direct':7} refused  {o['code']}" + ", allowance left" * bool(o["allowance_left"]) for o in r["refused"]]
    return "\n".join([*lines, "passed" if report["passed"] else "FAILED: " + json.dumps(report["error"])])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--own-program", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="the whole report instead of a table")
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    options = parser.parse_args()
    if options.own_program:
        own_program()
        return 0
    try:
        report = exercise(options.timeout)
    except (Exception, KeyboardInterrupt) as error:
        report = {"passed": False, "error": describe(error), "scenarios": []}
    print(json.dumps(report, indent=2) if options.json else table(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
