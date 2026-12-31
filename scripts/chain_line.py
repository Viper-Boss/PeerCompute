"""A line between one program and the test chain that loses or holds what a test tells it to. For the simulated chain only.

Lost is either the answer to a transaction, so that it is on the chain and the program does not know, or the transaction itself.
With `cut` nothing gets through from then on, until `mend`. Another process says so to the small control address:

  GET                                                  {"sent": 2, "lost": 1, "held": 0, "dead": false, "waiting": []}
  POST {"do": "lose", "nth": 2, "cut": true}           the answer to the second transaction from now on, and all that follows
  POST {"do": "lose", "what": "request"}               the next transaction never gets to the chain
  POST {"do": "cut"} or {"do": "mend"}
  POST {"do": "hold"} and {"do": "release"}            the next transaction waits here, before it gets to the chain
  POST {"do": "hold", "method": "eth_getTransactionCount", "what": "answer"}    the chain has answered, and the program waits for it

With two programs, each on a line of its own, a hold decides who is first: "held" says that one of them has come so far. A program
gives up after ten seconds. What it sent is still held then, and gets to the chain with the release: late, as it can happen.

Whoever makes the line may add more words, as hall_demo.py does with "restart". Blocks are held back at the chain itself:
evm_setAutomine and evm_setIntervalMining.
"""

import json
import threading
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class ChainLine:
    def __init__(self, target: str, more: dict | None = None):
        """target: the address of the chain. more: words for the control address and what they do with the rest of the message."""
        self.target, self.more = target.removeprefix("http://"), more or {}
        self.sent = self.lost = 0  # transactions that got through to the chain, and those of which something was lost
        self.dead, self._waiting, self._holds, self._lock = False, [], [], threading.Lock()
        self._servers = [self._serve(self._passes()), self._serve(self._controls())]
        self.url, self.control = (f"http://127.0.0.1:{s.server_port}" for s in self._servers)

    def lose(self, nth: int = 1, *, cut: bool = False, what: str = "answer") -> None:
        """Of the nth transaction from now on. May be said several times."""
        if what not in ("answer", "request") or type(nth) is not int or nth < 1:
            raise ValueError("what: answer or request; nth: 1 or more")
        with self._lock:
            self._waiting.append({"nth": nth, "cut": cut, "what": what})

    def hold(self, nth: int = 1, *, method: str = "eth_sendRawTransaction", what: str = "request") -> None:
        """The nth call of this method from now on waits until `release`: before it gets to the chain, or its answer."""
        if what not in ("answer", "request") or type(nth) is not int or nth < 1 or type(method) is not str:
            raise ValueError("what: answer or request; nth: 1 or more; method: a name")
        with self._lock:
            self._holds.append({"nth": nth, "method": method, "what": what, "here": False, "go": threading.Event()})

    def release(self) -> None:
        with self._lock:
            holds, self._holds = self._holds, []
        for one in holds:
            one["go"].set()

    def cut(self) -> None:
        self.dead = True

    def mend(self) -> None:
        """Everything gets through again, and nothing more is lost or held."""
        with self._lock:
            self.dead, self._waiting = False, []
        self.release()

    def state(self) -> dict:
        with self._lock:
            return {"sent": self.sent, "lost": self.lost, "held": sum(h["here"] for h in self._holds), "dead": self.dead,
                    "waiting": [dict(w) for w in self._waiting]}

    def close(self) -> None:
        self.release()
        for server in self._servers:
            server.shutdown()
            server.server_close()

    # -- the two addresses ----------------------------------------------------------------------------
    @staticmethod
    def _serve(handler) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return server

    def _next(self) -> dict | None:
        """What is to happen to the transaction that is here now."""
        with self._lock:
            for one in self._waiting:
                one["nth"] -= 1
            now = [w for w in self._waiting if not w["nth"]]
            self._waiting = [w for w in self._waiting if w["nth"]]
            self.lost += bool(now)
            return now[0] if now else None

    def _stays(self, methods: list) -> dict | None:
        """The hold that is meant for this call. Counted once, when the call comes."""
        with self._lock:
            for one in self._holds:
                if not one["here"] and one["method"] in methods:
                    one["nth"] -= 1
                    if not one["nth"]:
                        return one
        return None

    def _wait(self, hold: dict | None, what: str) -> None:
        if hold and hold["what"] == what:
            with self._lock:
                hold["here"] = True
            hold["go"].wait()

    def _passes(self):
        line = self

        class Handler(Quiet):
            near = None  # the way on to the chain, kept as long as the program keeps its own

            def on(self, said: bytes, sends: bool) -> bytes:
                """Passes a request on. Only one that changes nothing is repeated, if the chain has closed the connection meanwhile."""
                kept = self.near is not None and not sends
                if sends or self.near and f"{self.near.host}:{self.near.port}" != line.target:  # `target` may be set to another chain
                    self.leave()
                try:
                    self.near = self.near or HTTPConnection(line.target, timeout=60)
                    self.near.request("POST", "/", said, {"content-type": "application/json"})
                    return self.near.getresponse().read()
                except (OSError, HTTPException):
                    self.leave()
                    if not kept:
                        raise
                return self.on(said, sends)

            def leave(self):
                if self.near:
                    self.near.close()
                self.near = None

            def finish(self):
                self.leave()
                super().finish()

            def silent(self):
                self.close_connection = True  # it ends without an answer

            def do_POST(self):
                said = self.body()
                if line.dead:
                    return self.silent()
                asked = json.loads(said)
                methods = [a.get("method") for a in (asked if isinstance(asked, list) else [asked])]
                sends, hold = "eth_sendRawTransaction" in methods, line._stays(methods)
                fault = line._next() if sends else None
                line._wait(hold, "request")
                if fault and fault["what"] == "request":
                    line.dead = line.dead or fault["cut"]
                    return self.silent()
                try:
                    answer = self.on(said, sends)
                except (OSError, HTTPException):  # the chain itself is gone
                    return self.silent()
                if sends:
                    with line._lock:
                        line.sent += 1
                if fault:
                    line.dead = line.dead or fault["cut"]
                    return self.silent()
                line._wait(hold, "answer")
                self.answer(answer)

        return Handler

    def _controls(self):
        line = self

        class Handler(Quiet):
            def do_GET(self):
                self.answer(json.dumps(line.state()).encode())

            def do_POST(self):
                try:
                    if self.headers.get("content-type") != "application/json":  # no page of another site can send this unasked
                        raise ValueError("send application/json")
                    said = json.loads(self.body())
                    words = {"lose": line.lose, "cut": line.cut, "mend": line.mend, "hold": line.hold, "release": line.release,
                             **line.more}
                    done = words[said.pop("do")](**said)
                except (KeyError, TypeError, ValueError, AttributeError) as error:
                    return self.answer(json.dumps({"error": repr(error)}).encode(), 400)
                self.answer(json.dumps({**line.state(), **(done or {})}).encode())

        return Handler


class Quiet(BaseHTTPRequestHandler):
    # Connections are kept. A new one for every question uses up the ports of a Windows computer within minutes.
    protocol_version, disable_nagle_algorithm = "HTTP/1.1", True

    def body(self) -> bytes:
        promised = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(promised)
        if len(body) < promised:
            raise ConnectionResetError("the program at the other end was stopped while it asked")
        return body

    def answer(self, body: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except OSError:  # the program at the other end was stopped
            self.close_connection = True

    def log_message(self, *_):
        pass
