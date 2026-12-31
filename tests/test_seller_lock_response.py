"""Pure stand-in tests for LockedError mapping across seller, console, and buyer HTTP surfaces.

Zero signing, zero Anvil, zero on-chain transactions.
"""

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from peercompute import console as console_mod
from peercompute.chain import ChainError
from peercompute.console import Console, console_app
from peercompute.hall import hall_app
from peercompute.local import LockedError
from peercompute.provider import admin_app
from peercompute.webui import REFUSALS

SENTINEL_PATH = "/synthetic-secret-dir/node-xyz/disputes.lock"
LOCKED_MSG = f"{SENTINEL_PATH} is held by another process"
SECRET_SENTINEL = "SECRET_SENTINEL_DO_NOT_LEAK"
RPC_SENTINEL = "http://secret-rpc-sentinel:8545"
ORDER_ID = "0x" + "11" * 32
TOKEN = "synthetic-admin-token"
AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}
APPEAL_BODY = {"order": ORDER_ID, "entry": "appeal", "text": "check order", "agreed": True}
DISPUTE_BODY = {"entry": "answer", "text": "buyer note", "agreed": True}


class _FakeService:
    paused = False

    def status(self):
        return {"paused": False}

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False


class _FakeOwner:
    def __init__(self, appeal_error: Exception | None = None, cases_error: Exception | None = None):
        self._appeal_error = appeal_error
        self._cases_error = cases_error

    def view(self):
        return {"ok": True}

    def cases(self):
        if self._cases_error is not None:
            raise self._cases_error
        return {"cases": []}

    def appeal(self, wanted):
        if self._appeal_error is not None:
            raise self._appeal_error
        return {"ok": True}


class _FakeHall:
    def __init__(self, enter_error: Exception | None = None):
        self._enter_error = enter_error

    def dispute(self, order_id: str):
        return {"order": order_id}

    def enter(self, order_id: str, wanted):
        if self._enter_error is not None:
            raise self._enter_error
        return {"order": order_id, "ok": True}


def _make_console_client(monkeypatch: pytest.MonkeyPatch, http_client: httpx.Client) -> TestClient:
    monkeypatch.setattr(console_mod, "load_or_create_token", lambda _home: TOKEN)
    return TestClient(console_app(Console(Path("/synthetic-unused-home"), 0, client=http_client)))


def _assert_no_leak(text: str, *sentinels: str) -> None:
    for sentinel in sentinels:
        assert sentinel not in text


async def _raw_asgi_post(app, path: str, payload: dict, headers: dict[str, str]) -> tuple[int, str]:
    body = json.dumps(payload).encode("utf-8")
    raw_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        *[(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    sent_messages: list[dict] = []
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent_messages.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent_messages if m["type"] == "http.response.start")
    chunks = [m.get("body", b"") for m in sent_messages if m["type"] == "http.response.body"]
    return start["status"], b"".join(chunks).decode("utf-8")


def test_seller_direct_appeal_locked_returns_409_no_leak_and_no_reraise(caplog: pytest.LogCaptureFixture):
    app = admin_app(_FakeService(), TOKEN, owner=_FakeOwner(appeal_error=LockedError(LOCKED_MSG)))

    with caplog.at_level(logging.DEBUG):
        response = TestClient(app, raise_server_exceptions=True).post(
            "/owner/appeal", json=APPEAL_BODY, headers=AUTH_HEADERS
        )

    assert response.status_code == 409
    data = response.json()
    assert data["error"] == "locked"
    assert "unsure" not in data
    assert data["message"] == "another process is using this folder"
    _assert_no_leak(response.text, SENTINEL_PATH, "is held by another process")
    _assert_no_leak(caplog.text, SENTINEL_PATH, "is held by another process")

    status, raw_body = asyncio.run(_raw_asgi_post(app, "/owner/appeal", APPEAL_BODY, AUTH_HEADERS))
    assert status == 409
    assert json.loads(raw_body) == {"error": "locked", "message": "another process is using this folder"}
    _assert_no_leak(raw_body, SENTINEL_PATH, "is held by another process")


def test_seller_console_proxy_appeal_locked_returns_409_without_unsure(monkeypatch: pytest.MonkeyPatch):
    admin = admin_app(_FakeService(), TOKEN, owner=_FakeOwner(appeal_error=LockedError(LOCKED_MSG)))
    with TestClient(admin, raise_server_exceptions=False) as backend:
        client = _make_console_client(monkeypatch, backend)
        response = client.post("/api/appeal", json=APPEAL_BODY)

    assert response.status_code == 409
    data = response.json()
    assert data["error"] == "locked"
    assert not data.get("unsure")
    assert data["message"] == REFUSALS["locked"]
    _assert_no_leak(response.text, SENTINEL_PATH, "is held by another process")


def test_seller_cases_read_locked_direct_and_console(monkeypatch: pytest.MonkeyPatch):
    admin = admin_app(_FakeService(), TOKEN, owner=_FakeOwner(cases_error=LockedError(LOCKED_MSG)))

    direct = TestClient(admin, raise_server_exceptions=True).get("/owner/cases", headers=AUTH_HEADERS)
    assert direct.status_code == 409
    direct_data = direct.json()
    assert direct_data["error"] == "locked"
    assert "unsure" not in direct_data
    _assert_no_leak(direct.text, SENTINEL_PATH, "is held by another process")

    with TestClient(admin, raise_server_exceptions=False) as backend:
        client = _make_console_client(monkeypatch, backend)
        proxied = client.get("/api/cases")

    assert proxied.status_code == 409
    proxied_data = proxied.json()
    assert proxied_data["error"] == "locked"
    assert not proxied_data.get("unsure")
    assert proxied_data["message"] == REFUSALS["locked"]
    _assert_no_leak(proxied.text, SENTINEL_PATH, "is held by another process")


def test_buyer_dispute_locked_returns_409_without_unsure():
    app = hall_app(_FakeHall(enter_error=LockedError(LOCKED_MSG)))
    response = TestClient(app, raise_server_exceptions=True).post(
        f"/api/orders/{ORDER_ID}/dispute", json=DISPUTE_BODY
    )

    assert response.status_code == 409
    data = response.json()
    assert data["error"] == "locked"
    assert not data.get("unsure")
    assert data["message"] == REFUSALS["locked"]
    _assert_no_leak(response.text, SENTINEL_PATH, "is held by another process")


def test_runtime_error_stays_500_direct_and_502_unsure_via_console(monkeypatch: pytest.MonkeyPatch):
    admin = admin_app(_FakeService(), TOKEN, owner=_FakeOwner(appeal_error=RuntimeError(f"boom {SECRET_SENTINEL}")))

    direct = TestClient(admin, raise_server_exceptions=False).post(
        "/owner/appeal", json=APPEAL_BODY, headers=AUTH_HEADERS
    )
    assert direct.status_code == 500
    _assert_no_leak(direct.text, SECRET_SENTINEL, "boom")

    with TestClient(admin, raise_server_exceptions=False) as backend:
        client = _make_console_client(monkeypatch, backend)
        proxied = client.post("/api/appeal", json=APPEAL_BODY)

    assert proxied.status_code == 502
    data = proxied.json()
    assert data["error"] == "provider_failed"
    assert data["unsure"] is True
    _assert_no_leak(proxied.text, SECRET_SENTINEL, "boom")


def test_chain_error_stays_503_direct_and_unsure_via_console(monkeypatch: pytest.MonkeyPatch):
    admin = admin_app(_FakeService(), TOKEN, owner=_FakeOwner(appeal_error=ChainError(RPC_SENTINEL)))

    direct = TestClient(admin, raise_server_exceptions=True).post(
        "/owner/appeal", json=APPEAL_BODY, headers=AUTH_HEADERS
    )
    assert direct.status_code == 503
    assert direct.json()["error"] == "chain_unavailable"
    _assert_no_leak(direct.text, RPC_SENTINEL)

    with TestClient(admin, raise_server_exceptions=False) as backend:
        client = _make_console_client(monkeypatch, backend)
        proxied = client.post("/api/appeal", json=APPEAL_BODY)

    assert proxied.status_code == 503
    data = proxied.json()
    assert data["error"] == "chain_unavailable"
    assert data["unsure"] is True
    _assert_no_leak(proxied.text, RPC_SENTINEL)


def test_console_read_timeout_is_503_provider_silent_unsure(monkeypatch: pytest.MonkeyPatch):
    def raise_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout {SECRET_SENTINEL}", request=request)

    with httpx.Client(transport=httpx.MockTransport(raise_timeout)) as backend:
        client = _make_console_client(monkeypatch, backend)
        response = client.post("/api/appeal", json=APPEAL_BODY)

    assert response.status_code == 503
    data = response.json()
    assert data["error"] == "provider_silent"
    assert data["unsure"] is True
    _assert_no_leak(response.text, SECRET_SENTINEL, "timeout")


def test_console_connect_error_is_503_provider_down_not_unsure(monkeypatch: pytest.MonkeyPatch):
    def raise_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {SECRET_SENTINEL}", request=request)

    with httpx.Client(transport=httpx.MockTransport(raise_connect)) as backend:
        client = _make_console_client(monkeypatch, backend)
        response = client.post("/api/appeal", json=APPEAL_BODY)

    assert response.status_code == 503
    data = response.json()
    assert data["error"] == "provider_down"
    assert not data.get("unsure")
    _assert_no_leak(response.text, SECRET_SENTINEL, "refused")


@pytest.mark.parametrize("endpoint,body", [("/api/appeal", APPEAL_BODY), ("/api/pause", {})])
@pytest.mark.parametrize(
    "status,payload",
    [
        (500, {"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"}),
        (502, {"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"}),
        (503, {"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"}),
        (504, {"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"}),
        (200, {"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"}),
        (200, [SECRET_SENTINEL, SENTINEL_PATH]),
    ],
)
def test_console_write_5xx_and_anomalous_200_are_502_unsure_no_retry(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, body: dict, status: int, payload
):
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(status, json=payload)

    with httpx.Client(transport=httpx.MockTransport(respond)) as backend:
        client = _make_console_client(monkeypatch, backend)
        response = client.post(endpoint, json=body)

    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    assert data["unsure"] is True
    _assert_no_leak(response.text, SENTINEL_PATH, SECRET_SENTINEL, "is held by another process")


@pytest.mark.parametrize("endpoint", ["/api/cases", "/api/state"])
@pytest.mark.parametrize(
    "status,payload",
    [
        (500, {"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"}),
        (503, {"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"}),
        (200, {"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"}),
    ],
)
def test_console_read_5xx_and_anomalous_200_locked_are_502_not_unsure_no_retry(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, status: int, payload: dict
):
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(status, json=payload)

    with httpx.Client(transport=httpx.MockTransport(respond)) as backend:
        client = _make_console_client(monkeypatch, backend)
        response = client.get(endpoint)

    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    assert not data.get("unsure")
    _assert_no_leak(response.text, SENTINEL_PATH, SECRET_SENTINEL, "is held by another process")


@pytest.mark.parametrize("method,endpoint,body", [("POST", "/api/appeal", APPEAL_BODY), ("GET", "/api/cases", None)])
def test_console_genuine_409_locked_preserved_without_unsure(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None
):
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(409, json={"error": "locked", "message": f"{SENTINEL_PATH} {SECRET_SENTINEL}"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as backend:
        client = _make_console_client(monkeypatch, backend)
        response = client.request(method, endpoint, json=body)

    assert len(calls) == 1
    assert response.status_code == 409
    data = response.json()
    assert data["error"] == "locked"
    assert not data.get("unsure")
    assert data["message"] == REFUSALS["locked"]
    _assert_no_leak(response.text, SENTINEL_PATH, SECRET_SENTINEL, "is held by another process")


@pytest.mark.parametrize(
    "endpoint,status,body,expected_status,expected_error,expected_unsure",
    [
        ("/api/resume", 503, {"json": {"error": "still_paused"}}, 409, "still_paused", False),
        ("/api/pause", 409, {"json": {"error": "settings_changed"}}, 409, "settings_changed", False),
        ("/api/pause", 418, {"json": {"error": "not known here"}}, 409, "refused", False),
        ("/api/pause", 422, {"json": {"error": "invalid"}}, 422, "bad_settings", False),
        ("/api/pause", 500, {"json": {"error": "invalid"}}, 502, "provider_failed", True),
        ("/api/pause", 503, {"json": {"error": "chain_unavailable"}}, 503, "chain_unavailable", True),
        ("/api/pause", 500, {"text": "Internal Server Error"}, 502, "provider_failed", True),
        ("/api/pause", 200, {"json": {"ok": True}}, 200, None, False),
    ],
)
def test_console_known_refusals_and_normal_ok_preserved(
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    status: int,
    body: dict,
    expected_status: int,
    expected_error: str | None,
    expected_unsure: bool,
):
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(status, **body)

    with httpx.Client(transport=httpx.MockTransport(respond)) as backend:
        client = _make_console_client(monkeypatch, backend)
        response = client.post(endpoint, json={})

    assert len(calls) == 1
    assert response.status_code == expected_status
    data = response.json()
    if expected_error is None:
        assert data == {"ok": True}
    else:
        assert data["error"] == expected_error
        if expected_unsure:
            assert data["unsure"] is True
        else:
            assert not data.get("unsure")
