"""Disconnect handling, truncated-body rejection, bounded shutdown, and visible errors in limit_nodes.Line."""

import contextlib
import http.server
import io
import socket
import struct
import threading
import time

import httpx
import pytest
from limit_nodes import Line


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _make_upstream(*, entered: threading.Event | None = None, release: threading.Event | None = None, after_headers=False):
    calls: list[tuple[str, str, bytes]] = []
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length else b""
            with lock:
                calls.append((self.command, self.path, body))

            def pause():
                if entered is not None:
                    entered.set()
                if release is not None:
                    release.wait(5)

            if not after_headers:
                pause()
            try:
                reply = b'{"ok":true}'
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(reply)))
                self.end_headers()
                if after_headers:
                    pause()
                self.wfile.write(reply)
            except OSError:
                pass

        do_POST = do_GET

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return server, thread, calls


def _stop_upstream(server, thread, release: threading.Event | None = None) -> None:
    if release is not None:
        release.set()
    server.shutdown()
    thread.join(timeout=2)
    server.server_close()


def test_line_client_rst_and_truncated_body_are_silent_and_never_forwarded_or_consume_rules():
    server, thread, calls = _make_upstream()
    line = Line(server.server_port)
    buf = io.StringIO()
    try:
        line.at("/v0/test", lose="request")
        with contextlib.redirect_stderr(buf):
            # 1. TCP RST mid-body
            sock = socket.create_connection(("127.0.0.1", line.port), timeout=2)
            try:
                sock.sendall(b"POST /v0/test HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 50\r\n\r\npartial")
                assert _wait_until(lambda: line._active == 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            finally:
                sock.close()
            assert _wait_until(lambda: getattr(line, "_handled", 0) == 1 and line._active == 0)

            # 2. TCP FIN truncated body
            sock = socket.create_connection(("127.0.0.1", line.port), timeout=2)
            try:
                sock.sendall(b"POST /v0/test HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 50\r\n\r\n12345")
                assert _wait_until(lambda: line._active == 1)
                sock.shutdown(socket.SHUT_WR)
                sock.recv(64)
            finally:
                sock.close()
            assert _wait_until(lambda: getattr(line, "_handled", 0) == 2 and line._active == 0)

            # 3. TCP RST mid-request-line
            sock = socket.create_connection(("127.0.0.1", line.port), timeout=2)
            try:
                sock.sendall(b"POST /v0/")
                assert _wait_until(lambda: line._active == 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            finally:
                sock.close()
            assert _wait_until(lambda: getattr(line, "_handled", 0) == 3 and line._active == 0)

            assert buf.getvalue() == ""
            assert calls == []
            assert line.seen == []
            assert len(line.rules) == 1

            # 4. First valid request consumes the lose="request" rule and is dropped.
            with pytest.raises(httpx.HTTPError):
                httpx.post(f"{line.url}/v0/test", content=b'{"ok":1}', timeout=2, trust_env=False)
            assert len(line.rules) == 0
            assert line.seen == ["/v0/test"]
            assert calls == []

            # 5. Second valid request reaches upstream intact.
            reply = httpx.post(f"{line.url}/v0/test", content=b'{"ok":2}', timeout=2, trust_env=False)
            assert reply.status_code == 200
            assert calls == [("POST", "/v0/test", b'{"ok":2}')]
            assert buf.getvalue() == ""
    finally:
        line.close()
        _stop_upstream(server, thread)


def test_line_close_drains_inflight_handler_without_closed_client_error_or_deadlock():
    # Part A: active handler finishes cleanly before the shared client is closed.
    entered, release = threading.Event(), threading.Event()
    server, thread, calls = _make_upstream(entered=entered, release=release)
    line = Line(server.server_port)
    buf = io.StringIO()
    got = []
    try:
        with contextlib.redirect_stderr(buf):
            def send():
                got.append(httpx.post(f"{line.url}/v0/slow", content=b'{"x":1}', timeout=5, trust_env=False))

            worker = threading.Thread(target=send, daemon=True)
            worker.start()
            assert entered.wait(5)

            closer = threading.Thread(target=line.close, daemon=True)
            closer.start()
            assert _wait_until(lambda: getattr(line, "_closing", False) is True)
            assert closer.is_alive(), "close() must wait for the in-flight handler before closing client"

            release.set()
            closer.join(timeout=5)
            worker.join(timeout=5)
            assert not closer.is_alive()
            assert not worker.is_alive()
            assert got and got[0].status_code == 200
            assert line._active == 0
            assert not line._serve_thread.is_alive()
            assert buf.getvalue() == ""

            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", line.port), timeout=1)
            line.close()  # idempotent
    finally:
        release.set()
        line.close()
        _stop_upstream(server, thread, release)

    # Part B: stalled client mid-body is boundedly interrupted without deadlock or forwarding.
    server2, thread2, calls2 = _make_upstream()
    line2 = Line(server2.server_port, close_timeout=0.4)
    line2.at("/v0/stall", lose="request")
    buf2 = io.StringIO()
    sock = socket.create_connection(("127.0.0.1", line2.port), timeout=2)
    try:
        with contextlib.redirect_stderr(buf2):
            sock.sendall(b"POST /v0/stall HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 100\r\n\r\nabc")
            assert _wait_until(lambda: line2._active == 1)
            [handler_thread] = line2._workers
            began = time.monotonic()
            line2.close()
            elapsed = time.monotonic() - began
            assert elapsed < 2.0
            assert line2._active == 0
            assert not handler_thread.is_alive()
            assert calls2 == []
            assert line2.seen == []
            assert len(line2.rules) == 1
            assert buf2.getvalue() == ""
    finally:
        sock.close()
        line2.close()
        _stop_upstream(server2, thread2)


class _NoOpShutdown:
    """Simulates Winsock cross-thread shutdown(SD_BOTH) failing to wake a blocked reader."""

    def shutdown(self, how: int) -> None:
        pass


@pytest.mark.parametrize("after_headers", [False, True])
def test_line_stops_even_while_the_seller_is_silent(after_headers, capfd):
    entered, release = threading.Event(), threading.Event()
    server, thread, calls = _make_upstream(entered=entered, release=release, after_headers=after_headers)
    line = Line(server.server_port, close_timeout=0.6)
    try:
        with socket.create_connection(("127.0.0.1", line.port), timeout=2) as sock:
            sock.sendall(b"GET /stall HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert entered.wait(3)
            [worker] = line._workers
            line.close()
            assert not worker.is_alive() and not line._active
            assert calls == [("GET", "/stall", b"")]
            assert capfd.readouterr().err == ""
    finally:
        release.set()
        line.close()
        _stop_upstream(server, thread)


@pytest.mark.parametrize(
    ("case", "payload"),
    [
        ("mid-body", b"POST /v0/stall HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 100\r\n\r\nabc"),
        ("mid-request-line", b"POST /v0/"),
    ],
)
def test_line_close_cancels_blocked_read_even_when_shutdown_does_not_wake_reader(case: str, payload: bytes):
    server, thread, calls = _make_upstream()
    line = Line(server.server_port, close_timeout=0.4)
    line.at("/v0/stall", lose="request")
    buf = io.StringIO()
    sock = socket.create_connection(("127.0.0.1", line.port), timeout=2)
    try:
        with contextlib.redirect_stderr(buf):
            sock.sendall(payload)
            assert _wait_until(lambda: line._active == 1 and len(line._active_sockets) == 1), case
            [handler_thread] = line._workers
            with line._lock:
                line._active_sockets = {_NoOpShutdown()}
            began = time.monotonic()
            line.close()
            elapsed = time.monotonic() - began
            assert elapsed < 2.0, case
            assert line._active == 0, case
            assert not handler_thread.is_alive(), case
            assert calls == [], case
            assert line.seen == [], case
            assert len(line.rules) == 1, case
            assert buf.getvalue() == "", case
    finally:
        sock.close()
        line.close()
        _stop_upstream(server, thread)


def test_line_completes_slow_chunked_request_across_read_poll_intervals():
    server, thread, calls = _make_upstream()
    line = Line(server.server_port)
    buf = io.StringIO()
    parts = [
        b"POST /v0/",
        b"slow-ok HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 14\r\n\r\n",
        b'{"slow":',
        b" true}",
    ]
    try:
        with contextlib.redirect_stderr(buf):
            with socket.create_connection(("127.0.0.1", line.port), timeout=5) as sock:
                sock.settimeout(5)
                for idx, part in enumerate(parts):
                    sock.sendall(part)
                    if idx + 1 < len(parts):
                        time.sleep(0.12)
                chunks = []
                while data := sock.recv(4096):
                    chunks.append(data)
            raw = b"".join(chunks)
            head, _, body = raw.partition(b"\r\n\r\n")
            assert b"200" in head.splitlines()[0]
            assert body == b'{"ok":true}'
            assert calls == [("POST", "/v0/slow-ok", b'{"slow": true}')]
            assert line.seen == ["/v0/slow-ok"]
            assert buf.getvalue() == ""
    finally:
        line.close()
        _stop_upstream(server, thread)


def test_line_unexpected_exceptions_stay_visible_on_stderr():
    server, thread, calls = _make_upstream()
    line = Line(server.server_port)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stderr(buf):
            def raise_permission():
                raise PermissionError("unexpected-os-error")

            def raise_runtime():
                raise RuntimeError("unexpected-runtime-error")

            line.at("/v0/err-os", act=raise_permission)
            with pytest.raises(httpx.HTTPError):
                httpx.get(f"{line.url}/v0/err-os", timeout=2, trust_env=False)
            assert _wait_until(lambda: "PermissionError" in buf.getvalue())

            line.at("/v0/err-rt", act=raise_runtime)
            with pytest.raises(httpx.HTTPError):
                httpx.get(f"{line.url}/v0/err-rt", timeout=2, trust_env=False)
            assert _wait_until(lambda: "RuntimeError" in buf.getvalue())

            before_calls = len(calls)
            with socket.create_connection(("127.0.0.1", line.port), timeout=2) as sock:
                sock.sendall(b"POST /v0/bad-cl HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: abc\r\n\r\n")
                sock.recv(64)
            assert _wait_until(lambda: "ValueError" in buf.getvalue())
            assert len(calls) == before_calls

            # Callback raising disconnect-subclass errors must NOT be silently swallowed.
            def raise_reset():
                raise ConnectionResetError("callback-reset-bug")

            def raise_pipe():
                raise BrokenPipeError("callback-pipe-bug")

            line.at("/v0/err-reset", act=raise_reset)
            with pytest.raises(httpx.HTTPError):
                httpx.get(f"{line.url}/v0/err-reset", timeout=2, trust_env=False)
            assert _wait_until(lambda: "callback-reset-bug" in buf.getvalue() and "ConnectionResetError" in buf.getvalue())

            line.at("/v0/err-pipe", act=raise_pipe)
            with pytest.raises(httpx.HTTPError):
                httpx.get(f"{line.url}/v0/err-pipe", timeout=2, trust_env=False)
            assert _wait_until(lambda: "callback-pipe-bug" in buf.getvalue() and "BrokenPipeError" in buf.getvalue())

            # Arbitrary RuntimeError from client.stream.__enter__ while closing must NOT be swallowed.
            real_stream = line.client.stream

            class BrokenStream:
                def __enter__(self):
                    raise RuntimeError("unexpected-closing-stream-bug")

                def __exit__(self, *_):
                    return False

            def broken_stream(*args, **kwargs):
                line._closing = True
                return BrokenStream()

            line.client.stream = broken_stream
            try:
                with pytest.raises(httpx.HTTPError):
                    httpx.get(f"{line.url}/v0/err-stream", timeout=2, trust_env=False)
                assert _wait_until(
                    lambda: "unexpected-closing-stream-bug" in buf.getvalue() and "RuntimeError" in buf.getvalue()
                )
            finally:
                line._closing = False
                line.client.stream = real_stream
    finally:
        line.close()
        _stop_upstream(server, thread)
