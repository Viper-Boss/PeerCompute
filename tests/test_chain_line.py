"""Short-body disconnect handling, valid forwarding, visible errors, and target switching in scripts/chain_line.py."""

import contextlib
import http.client
import http.server
import io
import json
import socket
import threading
import time

from chain_line import ChainLine


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _make_stub(label: str = "stub"):
    calls: list[dict] = []
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b""
            payload = json.loads(raw)
            with lock:
                calls.append(payload)
            reply = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"), "result": label}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return server, thread, calls


def _stop_stub(server, thread) -> None:
    server.shutdown()
    thread.join(timeout=2)
    server.server_close()


def _port(url: str) -> int:
    return int(url.rsplit(":", 1)[1])


def _send_raw_and_drain(port: int, content_length: int, body: bytes) -> bytes:
    """Sends a raw HTTP/1.1 POST, half-closes write side, and reads until the server closes."""
    req = (
        f"POST / HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {content_length}\r\n"
        f"\r\n"
    ).encode() + body
    with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
        sock.settimeout(2)
        sock.sendall(req)
        sock.shutdown(socket.SHUT_WR)
        chunks = []
        while data := sock.recv(4096):
            chunks.append(data)
    return b"".join(chunks)


def test_empty_and_truncated_bodies_are_silent_and_not_forwarded():
    server, thread, calls = _make_stub()
    line = ChainLine(f"http://127.0.0.1:{server.server_port}")
    buf = io.StringIO()
    try:
        port = _port(line.url)
        with contextlib.redirect_stderr(buf):
            assert _send_raw_and_drain(port, 92, b"") == b""
            assert _send_raw_and_drain(port, 92, b'{"jsonrpc":') == b""
        assert buf.getvalue() == ""
        assert len(calls) == 0
        assert line.sent == 0
    finally:
        line.close()
        _stop_stub(server, thread)


def test_valid_read_and_send_raw_transaction_are_forwarded_once():
    server, thread, calls = _make_stub("ok")
    line = ChainLine(f"http://127.0.0.1:{server.server_port}")
    buf = io.StringIO()
    conn = http.client.HTTPConnection("127.0.0.1", _port(line.url), timeout=2)
    try:
        read_req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode()
        send_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_sendRawTransaction", "params": ["0x00"]}).encode()
        with contextlib.redirect_stderr(buf):
            for body in (read_req, send_req):
                conn.request("POST", "/", body, {"content-type": "application/json"})
                resp = conn.getresponse()
                raw = resp.read()
                assert resp.status == 200
                assert json.loads(raw)["result"] == "ok"
        assert len(calls) == 2
        assert [c["method"] for c in calls] == ["eth_blockNumber", "eth_sendRawTransaction"]
        assert line.sent == 1
        assert buf.getvalue() == ""
    finally:
        conn.close()
        line.close()
        _stop_stub(server, thread)


def test_complete_malformed_json_is_not_swallowed():
    server, thread, calls = _make_stub()
    line = ChainLine(f"http://127.0.0.1:{server.server_port}")
    buf = io.StringIO()
    try:
        port = _port(line.url)
        with contextlib.redirect_stderr(buf):
            assert _send_raw_and_drain(port, 5, b"notjs") == b""
            assert _wait_until(lambda: "JSONDecodeError" in buf.getvalue())
        assert "JSONDecodeError" in buf.getvalue()
        assert len(calls) == 0
        assert line.sent == 0
    finally:
        line.close()
        _stop_stub(server, thread)


def test_target_switch_reconnects_kept_connection():
    server_a, thread_a, calls_a = _make_stub("chain-a")
    server_b, thread_b, calls_b = _make_stub("chain-b")
    line = ChainLine(f"http://127.0.0.1:{server_a.server_port}")
    buf = io.StringIO()
    conn = http.client.HTTPConnection("127.0.0.1", _port(line.url), timeout=2)
    try:
        req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode()
        with contextlib.redirect_stderr(buf):
            conn.request("POST", "/", req, {"content-type": "application/json"})
            resp_a = conn.getresponse()
            assert resp_a.status == 200
            assert json.loads(resp_a.read())["result"] == "chain-a"

            line.target = f"127.0.0.1:{server_b.server_port}"

            conn.request("POST", "/", req, {"content-type": "application/json"})
            resp_b = conn.getresponse()
            assert resp_b.status == 200
            assert json.loads(resp_b.read())["result"] == "chain-b"
        assert len(calls_a) == 1
        assert len(calls_b) == 1
        assert line.sent == 0
        assert buf.getvalue() == ""
    finally:
        conn.close()
        line.close()
        _stop_stub(server_a, thread_a)
        _stop_stub(server_b, thread_b)
