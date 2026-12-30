"""The separate programs of `interop` as processes of their own, and a line to them on which things get lost."""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parents[1] / "interop"


class Line:
    """Stands between a program and `target`. What goes wrong is said in `faults`, one entry for each request that fits:
    (part of the path or of the body, "request" | "answer" | "hold" | number of chunks after which the answer breaks off).

    "hold": it did happen, but nobody hears of it, and `held` is set once it did, so that the asking program can be killed.
    """

    def __init__(self, target: str):
        self.target, self.faults, self.seen = target, [], []
        self.held, self.release, self.lock = threading.Event(), threading.Event(), threading.Lock()
        line = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except OSError:  # the other side is gone, as it may be here
                    self.close_connection = True

            def do_GET(self):
                self._pass()

            def do_POST(self):
                self._pass()

            def _pass(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                named, fault = self.path + " " + body.decode("utf-8"), None
                with line.lock:
                    line.seen.append(self.path)
                    if line.faults and line.faults[0][0] in named:
                        fault = line.faults.pop(0)[1]
                self.close_connection = True
                if fault == "request":
                    return self.connection.close()
                kinds = {"content-type": self.headers.get("content-type", "application/json")}
                with httpx.stream(self.command, line.target + self.path, content=body, headers=kinds, timeout=120, trust_env=False) as said:
                    if fault == "hold":
                        said.read()
                        line.held.set()
                        line.release.wait(60)
                        return self.connection.close()
                    if fault == "answer":
                        said.read()
                        return self.connection.close()
                    self.send_response(said.status_code)
                    self.send_header("content-type", said.headers.get("content-type", "application/json"))
                    self.send_header("connection", "close")
                    self.end_headers()
                    for number, chunk in enumerate(said.iter_bytes()):
                        if number == fault:
                            return self.connection.close()
                        self.wfile.write(chunk)

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            # Concurrent short-lived connections need a consistent listen backlog across Python versions.
            request_queue_size = 128

            def handle_error(self, *_):
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


def node(program: str, command: str, options: dict, here: Path = HERE) -> tuple[int, dict, str]:
    done = subprocess.run(["node", str(here / program), command], input=json.dumps(options), capture_output=True, encoding="utf-8", timeout=90)
    return done.returncode, json.loads(done.stdout) if done.stdout.strip() else {}, done.stderr


def begin(program: str, command: str, options: dict) -> subprocess.Popen:
    process = subprocess.Popen(["node", str(HERE / program), command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
    process.stdin.write(json.dumps(options))
    process.stdin.close()
    process.stdin = None  # or `communicate` of Python 3.11 fails: it wants to write to it once more
    return process


def kill(process: subprocess.Popen) -> None:
    """As a crash: it gets no chance to tidy up."""
    process.kill()
    process.wait(20)
    for stream in (process.stdout, process.stderr):
        stream.close()
