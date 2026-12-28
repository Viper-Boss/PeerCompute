"""Real `provider run` processes on one folder, with a model server that answers only when told to."""

import http.server
import json
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
from conftest import PRICE, START

from peercompute.buyer import BuyerService
from peercompute.procs import kill_tree, spawn, stop

CLI = [sys.executable, "-c", "from peercompute.cli import main; main()"]


@pytest.fixture
def model():
    class Model(http.server.BaseHTTPRequestHandler):
        calls, entered, release = 0, threading.Event(), threading.Event()

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            Model.calls += 1
            Model.entered.set()
            Model.release.wait(60)
            data = json.dumps({"choices": [{"message": {"content": "an answer"}}],
                               "usage": {"prompt_tokens": 1, "completion_tokens": 2}}).encode()
            try:
                self.send_response(200)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass  # the provider was killed

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever).start()
    Model.url = f"http://127.0.0.1:{server.server_port}/v1"
    yield Model
    Model.release.set()
    server.shutdown()
    server.server_close()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Provider:
    def __init__(self, world, model, name):
        self.port, self.log = free_port(), world.tmp / f"{name}.log"
        config, deployment = world.tmp / f"{name}.toml", world.tmp / "deployment.json"
        world.deployment.save(deployment)
        config.write_text(f"""
[server]
public_port = {self.port}
admin_port = {free_port()}
[offer]
price = {PRICE}
[terms]
model = "m"
revision = "r"
weights_sha256 = "none"
quantization = "none"
license = "none"
backend = "openai"
max_prompt_chars = 100
max_output_tokens = 64
[backend]
url = "{model.url}"
model = "m"
""", encoding="utf-8")
        self.command = [*CLI, "provider", "run", str(config), "--rpc", world.rpc, "--deployment", str(deployment),
                        "--home", str(world.tmp / "seller")]

    def __enter__(self):
        self.output = open(self.log, "w", encoding="utf-8")
        self.process = spawn(self.command, stdout=self.output, stderr=subprocess.STDOUT)
        self.url = f"http://127.0.0.1:{self.port}"
        until(lambda: answers(self.url), self.log)
        return self

    def __exit__(self, *_):
        stop(self.process)
        self.output.close()


def answers(url):
    try:
        return httpx.get(url + "/v0/info", trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


def until(ready, log, seconds=30):
    stop_at = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < stop_at, log.read_text(encoding="utf-8")
        time.sleep(0.1)


def start_order(world, provider, model, results, wait):
    buyer = BuyerService(world.chain, world.buyer_home, client=httpx.Client(trust_env=False))
    purchase = buyer.fund(provider.url, buyer.request_offer(provider.url, PRICE), "hello", 32)

    def collect():
        try:
            results.append(buyer.collect(purchase, wait=wait))
        except Exception as error:
            results.append(error)

    thread = threading.Thread(target=collect)
    thread.start()
    assert model.entered.wait(20)
    return purchase, thread


def outcome(world, purchase, model):
    result = (world.chain.order(purchase.order_id).state, world.balances(), model.calls)
    print("OUTCOME state=%s buyer/seller/escrow=%s runs=%s" % result)
    return result


def test_second_process_exits_and_the_running_order_is_delivered(world, model):
    world.provider.store.close()
    results = []
    with Provider(world, model, "first") as first:
        purchase, thread = start_order(world, first, model, results, wait=40)
        same_ports = first.command
        other_ports = Provider(world, model, "second").command
        for command in (same_ports, other_ports):
            second = subprocess.run(command, capture_output=True, text=True, timeout=30)
            assert second.returncode == 1 and "Traceback" not in second.stderr
            assert "another provider is running" in second.stderr
        time.sleep(6)  # at least one sweep of the first instance
        assert world.chain.order(purchase.order_id).state == "Funded"
        model.release.set()
        thread.join()
        assert results[0].ok
        assert outcome(world, purchase, model) == ("Delivered", (START - PRICE, 0, PRICE), 1)


def test_killed_provider_refunds_after_restart(world, model):
    world.provider.store.close()
    results = []
    with Provider(world, model, "first") as first:
        purchase, thread = start_order(world, first, model, results, wait=5)
        kill_tree(first.process)
    assert outcome(world, purchase, model) == ("Funded", (START - PRICE, 0, PRICE), 1)
    with Provider(world, model, "again") as again:
        until(lambda: world.chain.order(purchase.order_id).state == "Refunded", again.log)
        assert outcome(world, purchase, model) == ("Refunded", (START, 0, 0), 1)
    thread.join()
    assert isinstance(results[0], ConnectionError)
