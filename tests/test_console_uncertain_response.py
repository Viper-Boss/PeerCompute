"""Pure-Python matrix tests ensuring Console.call() fails closed on uncertain responses.

Uses httpx.MockTransport only: zero signing, zero Anvil, zero retries.
"""

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from peercompute import console as console_mod
from peercompute.console import Console, console_app
from peercompute.webui import REFUSALS

TOKEN = "synthetic-admin-token"
SECRET_SENTINEL = "SECRET_SENTINEL_DO_NOT_LEAK"
RAW_PATH_SENTINEL = "/synthetic-secret-dir/node-abc/state.lock"
ORDER_ID = "0x" + "22" * 32
APPEAL_BODY = {"order": ORDER_ID, "entry": "appeal", "text": "check order", "agreed": True}

WRITE_ENDPOINTS = [
    ("POST", "/api/pause", {}),
    ("POST", "/api/appeal", APPEAL_BODY),
]
READ_ENDPOINTS = [
    ("GET", "/api/state", None),
    ("GET", "/api/cases", None),
]
ALL_ENDPOINTS = WRITE_ENDPOINTS + READ_ENDPOINTS


def _make_client(monkeypatch: pytest.MonkeyPatch, backend: httpx.Client) -> TestClient:
    monkeypatch.setattr(console_mod, "load_or_create_token", lambda _home: TOKEN)
    return TestClient(console_app(Console(Path("/synthetic-unused-home"), 0, client=backend)))


def _assert_no_leak(text: str) -> None:
    assert SECRET_SENTINEL not in text
    assert RAW_PATH_SENTINEL not in text


def _call(monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, status: int, response_kwargs: dict):
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(status, **response_kwargs)

    with httpx.Client(transport=httpx.MockTransport(respond)) as backend:
        client = _make_client(monkeypatch, backend)
        response = client.request(method, endpoint, json=body)

    return response, calls


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
@pytest.mark.parametrize(
    "response_kwargs",
    [
        {"json": {"error": "invalid", "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}},
        {"json": {"error": "locked", "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}},
        {"json": {"error": None, "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}},
        {"json": {"error": "", "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}},
        {"json": {"error": 123, "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}},
        {"json": [SECRET_SENTINEL, RAW_PATH_SENTINEL]},
        {"text": f"not json {SECRET_SENTINEL} {RAW_PATH_SENTINEL}"},
    ],
)
def test_anomalous_200_fails_closed_no_retry_no_leak(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, response_kwargs: dict
):
    response, calls = _call(monkeypatch, method, endpoint, body, 200, response_kwargs)
    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
@pytest.mark.parametrize("status", [409, 422, 503])
@pytest.mark.parametrize("bad_error", [None, 123, True, ["locked"], {"code": "locked"}])
def test_non_string_error_fails_closed_without_type_error(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, status: int, bad_error
):
    payload = {"error": bad_error, "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, status, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
@pytest.mark.parametrize("status", [502, 504])
@pytest.mark.parametrize("code", ["paused", "busy", "still_paused", "locked", "inference_failed", "unknown_code"])
def test_502_504_never_confirmed_as_refusal(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, status: int, code: str
):
    payload = {"error": code, "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, status, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
@pytest.mark.parametrize("code", ["still_paused", "locked", "invalid", "unknown_code"])
def test_500_never_confirmed_as_refusal(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, code: str
):
    payload = {"error": code, "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, 500, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
@pytest.mark.parametrize("code", ["locked", "invalid", "unknown_code"])
def test_503_non_refusal_codes_fail_closed(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, code: str
):
    payload = {"error": code, "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, 503, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
@pytest.mark.parametrize("status", [201, 302])
def test_unexpected_non_4xx_non_503_status_fails_closed(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, status: int
):
    payload = {"error": "paused", "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, status, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


def test_genuine_503_still_paused_on_resume_preserved(monkeypatch: pytest.MonkeyPatch):
    payload = {"error": "still_paused", "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, "POST", "/api/resume", {}, 503, {"json": payload})
    assert calls == [("POST", "/resume")]
    assert response.status_code == 409
    data = response.json()
    assert data["error"] == "still_paused"
    assert data["message"] == REFUSALS["still_paused"]
    assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
def test_503_still_paused_on_wrong_route_or_method_is_uncertain(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None
):
    payload = {"error": "still_paused", "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, 503, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize(
    "method,endpoint,body",
    [*WRITE_ENDPOINTS, ("POST", "/api/resume", {}), *READ_ENDPOINTS],
)
@pytest.mark.parametrize(
    "code",
    [
        "settings_changed",
        "bad_settings",
        "still_kept",
        "still_blocked",
        "listing_moved",
        "dispute_already_entered",
        "erased",
        "paused",
        "busy",
        "inference_failed",
        "unconfirmed",
        "no_price",
        "expired",
        "order_used",
    ],
)
def test_503_non_admin_503_codes_are_uncertain(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, code: str
):
    payload = {"error": code, "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, 503, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 502
    data = response.json()
    assert data["error"] == "provider_failed"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
@pytest.mark.parametrize("code", ["locked", "settings_changed"])
def test_genuine_409_refusals_preserved(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None, code: str
):
    payload = {"error": code, "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, 409, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 409
    data = response.json()
    assert data["error"] == code
    assert data["message"] == REFUSALS[code]
    assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
def test_genuine_422_invalid_preserved(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None
):
    payload = {"error": "invalid", "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, 422, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 422
    data = response.json()
    assert data["error"] == "bad_settings"
    assert data["message"] == REFUSALS["bad_settings"]
    assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
@pytest.mark.parametrize(
    "status,payload,expected_error",
    [
        (401, {"error": "unauthorized", "message": SECRET_SENTINEL}, "wrong_folder"),
        (404, {"error": "not_found", "message": SECRET_SENTINEL}, "old_provider"),
        (418, {"error": "unknown", "message": SECRET_SENTINEL}, "refused"),
    ],
)
def test_genuine_401_404_418_preserved(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    endpoint: str,
    body: dict | None,
    status: int,
    payload: dict,
    expected_error: str,
):
    response, calls = _call(monkeypatch, method, endpoint, body, status, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 409
    data = response.json()
    assert data["error"] == expected_error
    assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
def test_503_chain_unavailable_preserved(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None
):
    payload = {"error": "chain_unavailable", "message": f"{SECRET_SENTINEL} {RAW_PATH_SENTINEL}"}
    response, calls = _call(monkeypatch, method, endpoint, body, 503, {"json": payload})
    assert len(calls) == 1
    assert response.status_code == 503
    data = response.json()
    assert data["error"] == "chain_unavailable"
    if method == "POST":
        assert data["unsure"] is True
    else:
        assert not data.get("unsure")
    _assert_no_leak(response.text)


@pytest.mark.parametrize("method,endpoint,body", ALL_ENDPOINTS)
def test_normal_200_ok_preserved(
    monkeypatch: pytest.MonkeyPatch, method: str, endpoint: str, body: dict | None
):
    response, calls = _call(monkeypatch, method, endpoint, body, 200, {"json": {"ok": True}})
    assert response.status_code == 200
    expected_calls = 2 if endpoint == "/api/state" else 1
    assert len(calls) == expected_calls
    if endpoint == "/api/state":
        assert response.json() == {"status": {"ok": True}, "owner": {"ok": True}}
    else:
        assert response.json() == {"ok": True}
