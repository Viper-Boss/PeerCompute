"""Input limits, network exposure and configuration."""

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import CONFIG, URL
from fastapi.testclient import TestClient

from peercompute.backends import BackendError, OpenAIBackend
from peercompute.buyer import BuyerError, check_url
from peercompute.chain import ChainError, connect
from peercompute.config import ProviderConfig, sha256_file
from peercompute.protocol import digest
from peercompute.provider import admin_app, public_app

ROOT = Path(__file__).resolve().parent.parent


def test_wrong_chain_id_is_refused(rpc, tmp_path):
    port = int(rpc.rsplit(":", 1)[1])
    connect(rpc).provider.make_request("anvil_setChainId", [1])
    with pytest.raises(ChainError, match="refusing chain id 1"):
        connect(f"http://127.0.0.1:{port}")


def test_python_and_solidity_agree_on_the_order_id(world):
    offer = world.buyer.request_offer(URL, 10**9)
    onchain = world.chain.escrow.functions.orderIdOf(tuple(offer.quote.model_dump().values())).call()
    assert "0x" + bytes(onchain).hex() == digest(offer.quote, world.deployment.escrow)


def test_oversized_and_malformed_requests(world):
    assert world.http.post("/v0/inference", content=b"x" * 20_000).status_code == 413

    def endless():
        for _ in range(100):
            yield b"x" * 1000

    assert world.http.post("/v0/inference", content=endless()).status_code == 413
    assert world.http.post("/v0/inference", json={"command": "id"}).status_code == 422
    assert world.http.post("/v0/quotes/not-an-address").status_code == 422
    with pytest.raises(BuyerError, match="prompt must have"):
        world.buy("x" * 101)
    with pytest.raises(BuyerError, match="output length"):
        world.buy(max_tokens=65)


def test_public_surface_is_fixed(world):
    def paths(app):
        return sorted(r.path for r in app.routes)

    assert paths(public_app(world.provider)) == [
        "/v0/inference", "/v0/info", "/v0/quotes/{buyer}", "/v0/reservations", "/v0/result",
        "/v0/timing", "/v1/bids", "/v1/price", "/v1/quotes/{buyer}",
    ]
    for path in ("/status", "/pause", "/docs", "/openapi.json", "/v1/chat/completions"):
        assert world.http.get(path).status_code == 404


def test_rate_limit(world):
    world.provider.config.server.requests_per_minute = 3
    http = TestClient(public_app(world.provider), base_url=URL)
    assert [http.get("/v0/info").status_code for _ in range(4)] == [200, 200, 200, 429]


def test_admin_needs_token(world):
    http = TestClient(admin_app(world.provider, "secret"), base_url=URL)
    assert http.post("/pause").status_code == 401
    assert http.post("/pause", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert not world.provider.paused
    good = {"Authorization": "Bearer secret"}
    assert http.post("/pause", headers=good).json() == {"paused": True}
    assert world.http.get("/v0/info").json()["accepting"] is False
    assert http.post("/resume", headers=good).json() == {"paused": False}
    assert http.get("/status", headers=good).json()["seller"] == world.seller


@pytest.mark.parametrize(
    "url",
    ["http://example.com", "http://192.168.1.5:8700", "ftp://127.0.0.1", "https://user:pw@example.com",
     "https://example.com/?x=1", "file:///etc/passwd", "127.0.0.1:8700"],
)
def test_buyer_refuses_unsafe_urls(url):
    with pytest.raises(BuyerError):
        check_url(url)


def test_buyer_accepts_https_and_loopback():
    assert check_url("https://node.example.ts.net/") == "https://node.example.ts.net"
    assert check_url("http://127.0.0.1:8700") == "http://127.0.0.1:8700"


def test_model_server_must_be_local():
    with pytest.raises(ValueError, match="this machine"):
        OpenAIBackend("http://169.254.169.254/v1", "m", 1)


def test_config_errors(tmp_path):
    weights = tmp_path / "w.gguf"
    weights.write_bytes(b"weights")
    raw = {**CONFIG, "backend": {"weights_file": str(weights)}}
    with pytest.raises(ValueError, match="weights_file does not match"):
        ProviderConfig.model_validate(raw).build_backend()
    raw["terms"] = {**CONFIG["terms"], "weights_sha256": sha256_file(weights)}
    ProviderConfig.model_validate(raw).build_backend()
    for bad in ({"delivery_window": 30, "inference_timeout": 20}, {"result_ttl": 60, "review_window": 600}, {"prise": 1}):
        with pytest.raises(ValueError):
            ProviderConfig.model_validate({**CONFIG, "offer": {**CONFIG["offer"], **bad}})
    for name in ("simulated", "qwen", "pricing", "idle"):
        example = ProviderConfig.load(ROOT / f"config/provider.{name}.toml")
        assert example.idle is None or not example.idle.enabled, "nobody sells while idle just by using an example"


@pytest.fixture
def model_server():
    state = {"status": 200, "body": {}, "seen": None}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            state["seen"] = (self.path, json.loads(self.rfile.read(int(self.headers["content-length"]))))
            data = json.dumps(state["body"]).encode()
            self.send_response(state["status"])
            self.send_header("content-length", str(len(data)))
            if state["status"] == 302:
                self.send_header("location", "http://127.0.0.1:1/")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/v1"
    yield state
    server.shutdown()
    server.server_close()


def test_openai_adapter(model_server):
    backend = OpenAIBackend(model_server["url"], "m", 5)
    good = {"choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}
    model_server["body"] = good
    made = backend.generate("p", 7, 0.5, 42)
    assert (made.output, made.prompt_tokens, made.completion_tokens) == ("hi", 3, 1)
    path, body = model_server["seen"]
    assert path == "/v1/chat/completions"
    assert (body["max_tokens"], body["temperature"], body["seed"], body["stream"]) == (7, 0.5, 42, False)
    empty = {**good, "choices": [{"message": {"content": " "}}]}
    for status, reply in ((500, good), (302, good), (200, {}), (200, empty)):
        model_server.update(status=status, body=reply)
        with pytest.raises(BackendError):
            backend.generate("p", 7, 0.5, 42)


def test_committed_artifacts_match_the_contracts():
    if not (ROOT / "contracts/out").exists() and "CI" not in os.environ:
        pytest.skip("run `npm run build` in contracts/ first")
    done = subprocess.run([sys.executable, ROOT / "scripts/sync_artifacts.py", "--check"], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr

