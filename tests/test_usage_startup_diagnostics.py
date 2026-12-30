"""Independent tests for safe, allowlisted startup diagnostics in scripts/usage_nodes.py."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import usage_nodes
from two_nodes import Failed

SENTINELS = (
    "SENTINEL_ERR_MSG_9911",
    "Sentinel_0xdeadbeef_TokenLeak",
    "/private/machine/path/secret.key",
    "C:\\Users\\PrivateUser\\secret.json",
    "Traceback (most recent call last)",
    "peercompute provider run --secret",
    "0xdeadbeef00000000000000000000000000000042",
    "54321",
    "alice",
    "carol",
    "dan",
    "erin",
    "buyer",
    "ben",
    "Bearer SENTINEL_TOKEN_777",
    usage_nodes.QUESTION,
    usage_nodes.TEXT,
)

SENSITIVE_DETAIL = " | ".join(SENTINELS[:-2])


def _assert_no_sentinels(report: dict) -> None:
    text = json.dumps(report, ensure_ascii=False)
    for secret in SENTINELS:
        if secret == "buyer":
            # Role-level stage names ("start_buyer_api", "start_buyer_hall") name the side, not a node instance;
            # verify the token does not appear anywhere else in the serialized report.
            scrubbed = text.replace("start_buyer_api", "").replace("start_buyer_hall", "")
            assert secret not in scrubbed, f"sensitive value leaked into report: {secret!r}"
            continue
        assert secret not in text, f"sensitive value leaked into report: {secret!r}"


def test_classify_error_and_stage_allowlist_strip_dynamic_and_sensitive_values():
    cases = [
        (FileNotFoundError(2, SENSITIVE_DETAIL, SENTINELS[2]), "file_not_found"),
        (PermissionError(13, SENSITIVE_DETAIL, SENTINELS[3]), "permission_error"),
        (TimeoutError(SENSITIVE_DETAIL), "timeout_error"),
        (ConnectionError(SENSITIVE_DETAIL), "connection_error"),
        (OSError(5, SENSITIVE_DETAIL), "os_error"),
        (json.JSONDecodeError(SENSITIVE_DETAIL, "doc", 0), "json_error"),
        (httpx.ReadError(SENSITIVE_DETAIL), "http_error"),
        (ValueError(SENSITIVE_DETAIL), "value_error"),
        (TypeError(SENSITIVE_DETAIL), "type_error"),
        (KeyError(SENSITIVE_DETAIL), "key_error"),
        (IndexError(SENSITIVE_DETAIL), "index_error"),
        (AttributeError(SENSITIVE_DETAIL), "attribute_error"),
        (RuntimeError(SENSITIVE_DETAIL), "runtime_error"),
    ]
    for err, expected in cases:
        assert usage_nodes.classify_error(err) == expected

    # Dynamic subclass of a known error maps only to the fixed coarse parent category.
    dynamic_fnf = type(SENTINELS[1], (FileNotFoundError,), {})
    assert usage_nodes.classify_error(dynamic_fnf(SENSITIVE_DETAIL)) == "file_not_found"

    # Completely unknown dynamic exception class falls back strictly to "unknown".
    dynamic_unknown = type(SENTINELS[1], (Exception,), {})
    assert usage_nodes.classify_error(dynamic_unknown(SENSITIVE_DETAIL)) == "unknown"

    # Unlisted stage carrying sensitive values falls back strictly to "unknown".
    with pytest.raises(Failed) as caught:
        usage_nodes.UsageRun._in_stage(
            f"stage/{SENTINELS[2]}:{SENTINELS[7]}",
            lambda: (_ for _ in ()).throw(dynamic_unknown(SENSITIVE_DETAIL)),
        )
    assert caught.value.details == {
        "category": "unexpected error",
        "step": "unknown",
        "stage": "unknown",
        "kind": "unknown",
    }
    _assert_no_sentinels(caught.value.details)

    # Structured Failed and KeyboardInterrupt pass through untouched.
    original = Failed("program ended early", "local address", exit_code=2)
    with pytest.raises(Failed) as passed_failed:
        usage_nodes.UsageRun._in_stage("start_buyer_api", lambda: (_ for _ in ()).throw(original))
    assert passed_failed.value is original

    with pytest.raises(KeyboardInterrupt):
        usage_nodes.UsageRun._in_stage("start_buyer_api", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))


@pytest.mark.parametrize(
    ("target_stage", "exc_factory", "expected_error"),
    [
        (
            "party_address",
            lambda: type(SENTINELS[1], (PermissionError,), {})(SENSITIVE_DETAIL),
            {"scenario": None, "category": "unexpected error", "step": "party_address", "stage": "party_address", "kind": "permission_error"},
        ),
        (
            "publish_listings",
            lambda: RuntimeError(SENSITIVE_DETAIL),
            {"scenario": None, "category": "unexpected error", "step": "publish_listings", "stage": "publish_listings", "kind": "runtime_error"},
        ),
        (
            "start_buyer_api",
            lambda: FileNotFoundError(2, SENSITIVE_DETAIL, SENTINELS[3]),
            {"scenario": None, "category": "unexpected error", "step": "start_buyer_api", "stage": "start_buyer_api", "kind": "file_not_found"},
        ),
        (
            "start_buyer_hall",
            lambda: TypeError(SENSITIVE_DETAIL),
            {"scenario": None, "category": "unexpected error", "step": "start_buyer_hall", "stage": "start_buyer_hall", "kind": "type_error"},
        ),
        (
            "start_seller_console",
            lambda: type(SENTINELS[1], (Exception,), {})(SENSITIVE_DETAIL),
            {"scenario": None, "category": "unexpected error", "step": "start_seller_console", "stage": "start_seller_console", "kind": "unknown"},
        ),
        (
            "start_buyer_api",
            lambda: Failed("program ended early", "local address", exit_code=2),
            {"scenario": None, "category": "program ended early", "step": "local address", "exit_code": 2},
        ),
    ],
)
def test_parallel_startup_injection_pinpoints_stage_and_kind_without_leaks(
    tmp_path, monkeypatch, target_stage, exc_factory, expected_error
):
    fake_deployment = SimpleNamespace(escrow="0x" + "11" * 20, maintenance="0x" + "22" * 20)

    class FakeChain:
        def __init__(self, *_args, **_kwargs):
            pass

        def market(self):
            return self

        def by_use(self):
            return []

    def fake_start(self, node, *parts, prefix=None):
        if node == "operator":
            (self.nodes["operator"] / "deployment.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(pid=1)

    def fake_cli(self, node, *parts, code=0):
        if target_stage == "party_address" and "address" in parts:
            raise exc_factory()
        return SimpleNamespace(stdout="0x" + "33" * 20 + "\n", stderr="", returncode=0)

    def fake_publish(self, _name):
        if target_stage == "publish_listings":
            raise exc_factory()

    def fake_start_buyer(self, _name):
        if target_stage == "start_buyer_api":
            raise exc_factory()
        return SimpleNamespace()

    class FakePage:
        def __init__(self, _beside, _node, *command):
            if target_stage == "start_buyer_hall" and command[:2] == ("market", "hall"):
                raise exc_factory()
            if target_stage == "start_seller_console" and command[:2] == ("provider", "console"):
                raise exc_factory()

    monkeypatch.setattr(usage_nodes.UsageRun, "start", fake_start)
    monkeypatch.setattr(usage_nodes.UsageRun, "wait_for", lambda self, _p, ready, _w: ready())
    monkeypatch.setattr(usage_nodes.Deployment, "load", staticmethod(lambda _path: fake_deployment))
    monkeypatch.setattr(usage_nodes, "Chain", FakeChain)
    monkeypatch.setattr(usage_nodes.UsageRun, "cli", fake_cli)
    monkeypatch.setattr(usage_nodes.devchain, "faucet", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(usage_nodes.UsageRun, "start_seller", lambda self, _name: None)
    monkeypatch.setattr(usage_nodes.UsageRun, "wait_ready", lambda self, _name: None)
    monkeypatch.setattr(usage_nodes.UsageRun, "publish", fake_publish)
    monkeypatch.setattr(usage_nodes.UsageRun, "start_buyer", fake_start_buyer)
    monkeypatch.setattr(usage_nodes, "Page", FakePage)
    monkeypatch.setattr(usage_nodes.UsageRun, "stop_all", lambda self: {"programs_that_had_to_be_killed": 0, "ports_still_open": 0})
    monkeypatch.setattr(usage_nodes.UsageRun, "secrets", lambda self: [])

    report = usage_nodes.exercise(tmp_path / "out", 30, [])
    assert report["passed"] is False
    assert report["scenarios"] == []
    assert report["error"] == expected_error
    assert report["cleanup"] == {
        "programs_that_had_to_be_killed": 0,
        "ports_still_open": 0,
        "temporary_folder_removed": True,
    }
    _assert_no_sentinels(report)
