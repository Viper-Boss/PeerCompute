"""CI-safe VM and optional real-browser UI checks for the seller income snapshot panel."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlparse

import pytest

TEST_KEY = "test-console-key-snapshot-ui"

SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
    "cross-origin-resource-policy": "same-origin",
}

STATIC_FILES = {
    "/": ("console.html", "text/html; charset=utf-8"),
    "/static/ui.css": ("ui.css", "text/css; charset=utf-8"),
    "/static/ui.js": ("ui.js", "text/javascript; charset=utf-8"),
    "/static/case.js": ("case.js", "text/javascript; charset=utf-8"),
    "/static/console.js": ("console.js", "text/javascript; charset=utf-8"),
}

_OPTIONAL_DEP_RE = re.compile(r"^OPTIONAL_DEP_MISSING:(playwright|chromium)\r?$", re.MULTILINE)


def classify_browser_exit(returncode: int, stderr: str) -> str | None:
    """Return missing optional dep name only for exit 78 with an exact marker line."""
    if returncode != 78:
        return None
    matches = set(_OPTIONAL_DEP_RE.findall(stderr or ""))
    if len(matches) != 1:
        return None
    return next(iter(matches))


class _SnapshotTestServer:
    """Loopback-only fixture server controlled by tests/seller_income_snapshot_browser.cjs."""

    def __init__(self, web_dir: Path) -> None:
        self._web_dir = web_dir
        self._lock = threading.Lock()
        self._state: dict | None = None
        self._status = 503
        self._disconnect = False
        self._api_requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _send_bytes(self, code: int, body: bytes, content_type: str | None = None) -> None:
                self.send_response(code)
                for k, v in SECURITY_HEADERS.items():
                    self.send_header(k, v)
                if content_type:
                    self.send_header("content-type", content_type)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _send_json(self, code: int, payload: dict) -> None:
                data = json.dumps(payload).encode("utf-8")
                self._send_bytes(code, data, "application/json")

            def _authorized(self) -> bool:
                return self.headers.get("x-peercompute-key") == TEST_KEY

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path in STATIC_FILES:
                    filename, content_type = STATIC_FILES[parsed.path]
                    body = (outer._web_dir / filename).read_bytes()
                    self._send_bytes(200, body, content_type)
                    return

                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized", "message": "missing key"})
                    return

                if parsed.path == "/__test/stats":
                    with outer._lock:
                        count = outer._api_requests
                    self._send_json(200, {"api_requests": count})
                    return

                if parsed.path == "/api/state":
                    with outer._lock:
                        outer._api_requests += 1
                        disconnect = outer._disconnect
                        status = outer._status
                        state = outer._state
                    if disconnect:
                        self.close_connection = True
                        return
                    if status != 200 or state is None:
                        self._send_json(status if status != 200 else 503, {"error": "unavailable", "message": "offline"})
                        return
                    self._send_json(200, state)
                    return

                if parsed.path == "/api/cases":
                    with outer._lock:
                        outer._api_requests += 1
                    self._send_json(200, {"running": [], "orders": [], "total": 0})
                    return

                self._send_json(404, {"error": "not_found", "message": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path != "/__test/state":
                    self._send_json(404, {"error": "not_found", "message": "not found"})
                    return
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized", "message": "missing key"})
                    return
                length = int(self.headers.get("content-length") or "0")
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                with outer._lock:
                    if "state" in payload:
                        outer._state = payload["state"]
                        outer._status = 200
                        outer._disconnect = False
                    elif "status" in payload:
                        outer._status = int(payload["status"])
                        outer._disconnect = False
                    elif "disconnect" in payload:
                        outer._disconnect = bool(payload["disconnect"])
                self._send_json(200, {"ok": True})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}/#key={TEST_KEY}"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_seller_income_snapshot_vm_without_browser():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    web_dir = Path(str(files("peercompute") / "web"))
    script = Path(__file__).with_name("seller_income_snapshot_vm.cjs")
    done = subprocess.run(
        [node, str(script), str(web_dir)],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, f"stdout:\n{done.stdout}\nstderr:\n{done.stderr}"


def test_optional_browser_error_classification():
    assert classify_browser_exit(78, "OPTIONAL_DEP_MISSING:playwright\n") == "playwright"
    assert classify_browser_exit(78, "OPTIONAL_DEP_MISSING:chromium\r\n") == "chromium"
    assert classify_browser_exit(78, "noise\nOPTIONAL_DEP_MISSING:playwright\n") == "playwright"

    # Everything else must fail loudly (never silently skip).
    assert classify_browser_exit(1, "OPTIONAL_DEP_MISSING:playwright\n") is None
    assert classify_browser_exit(1, "AssertionError [ERR_ASSERTION]: expected 0 to equal 1\n") is None
    assert classify_browser_exit(1, "SyntaxError: Unexpected token\n") is None
    assert classify_browser_exit(78, "") is None
    assert classify_browser_exit(78, "Error: unrelated failure\n") is None
    assert classify_browser_exit(78, "OPTIONAL_DEP_MISSING:unknown\n") is None
    assert classify_browser_exit(78, "OPTIONAL_DEP_MISSING:playwright extra\n") is None
    assert classify_browser_exit(78, "prefix OPTIONAL_DEP_MISSING:chromium\n") is None
    assert classify_browser_exit(0, "OPTIONAL_DEP_MISSING:playwright\n") is None
    assert classify_browser_exit(
        78,
        "OPTIONAL_DEP_MISSING:playwright\nOPTIONAL_DEP_MISSING:chromium\n",
    ) is None


def test_seller_income_snapshot_ui_wide_and_narrow():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    web_dir = Path(str(files("peercompute") / "web"))
    script = Path(__file__).with_name("seller_income_snapshot_browser.cjs")
    server = _SnapshotTestServer(web_dir)
    server.start()
    try:
        done = subprocess.run(
            [node, str(script), server.url],
            capture_output=True,
            encoding="utf-8",
            timeout=90,
            env=os.environ.copy(),
        )
    finally:
        server.close()

    missing_dep = classify_browser_exit(done.returncode, done.stderr)
    if missing_dep:
        pytest.skip(f"optional browser dependency missing: {missing_dep}")
    assert done.returncode == 0, f"stdout:\n{done.stdout}\nstderr:\n{done.stderr}"
