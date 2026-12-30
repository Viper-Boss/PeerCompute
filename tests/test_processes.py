"""Real `provider run` processes on one folder, with a model server that answers only when told to."""

import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
from conftest import PRICE, START, URL
from gated_model import GatedModel

from peercompute.buyer import BuyerService, ProviderRefused
from peercompute.local import load_or_create_token
from peercompute.procs import kill_tree, spawn, stop
from peercompute.provider import Refused

CLI = [sys.executable, "-c", "from peercompute.cli import main; main()"]


@pytest.fixture
def model():
    model = GatedModel()
    model.hold()
    yield model
    model.close()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Provider:
    def __init__(self, world, model, name, program=CLI):
        self.port, self.admin, self.log = free_port(), free_port(), world.tmp / f"{name}.log"
        config, deployment = world.tmp / f"{name}.toml", world.tmp / "deployment.json"
        world.deployment.save(deployment)
        config.write_text(f"""
[server]
public_port = {self.port}
admin_port = {self.admin}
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
        self.command = [*program, "provider", "run", str(config), "--rpc", world.rpc, "--deployment", str(deployment),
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
        model.release()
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


# -- the owner must be able to pause at any time ----------------------------------------------------------
def test_seller_whose_admin_port_is_taken_does_not_start(world, model):
    world.provider.store.close()
    provider = Provider(world, model, "first")
    with socket.socket() as other:
        other.bind(("127.0.0.1", provider.admin))
        other.listen()
        try:
            said = subprocess.run(provider.command, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            pytest.fail("it runs, and its owner cannot reach it")
        assert said.returncode == 1 and "Traceback" not in said.stderr and "public http" not in said.stdout
        assert f"admin port {provider.admin}" in said.stderr and "nothing was offered" in said.stderr
        with socket.create_connection(("127.0.0.1", provider.admin), 5):
            pass  # the other program is still there
    with provider:  # and nothing is left that would keep it from starting now
        assert answers(provider.url)


def test_seller_whose_admin_port_ends_later_takes_no_new_orders(world, model):
    """The answer that is being written is delivered, what was only paid is given back, and nothing new is taken."""
    world.provider.store.close()
    broken, results = world.tmp / "broken", []
    ending = [sys.executable, "-c", f"""
import pathlib, threading, uvicorn
from peercompute.cli import main
tick = uvicorn.Server.on_tick
async def on_tick(self, counter):
    if threading.current_thread() is not threading.main_thread() and pathlib.Path({str(broken)!r}).exists():
        raise OSError("the listener broke")  # only the admin port is not served by the main thread
    return await tick(self, counter)
uvicorn.Server.on_tick = on_tick
main()
"""]
    with Provider(world, model, "first", ending) as first:
        running, thread = start_order(world, first, model, results, wait=60)
        buyer = BuyerService(world.chain, world.buyer_home, client=httpx.Client(trust_env=False))
        waiting = buyer.fund(first.url, buyer.request_offer(first.url, PRICE), "not started", 32)
        broken.touch()
        until(lambda: refused_by(buyer, first.url) == "paused", first.log)
        until(lambda: world.chain.order(waiting.order_id).state == "Refunded", first.log)
        assert world.chain.order(running.order_id).state == "Funded"
        model.release()
        thread.join()
        assert results[0].ok and first.process.poll() is None
        assert outcome(world, running, model) == ("Delivered", (START - PRICE, 0, PRICE), 1)
        assert "admin port has ended" in first.log.read_text(encoding="utf-8")
    with Provider(world, model, "again") as again:  # whoever paid meanwhile is given back first: the owner ends the pause
        assert refused_by(buyer, again.url) == "paused"
        said = httpx.post(f"http://127.0.0.1:{again.admin}/resume", trust_env=False, timeout=30,
                          headers={"Authorization": f"Bearer {load_or_create_token(world.tmp / 'seller')}"})
        assert said.json() == {"paused": False} and refused_by(buyer, again.url) is None


def refused_by(buyer, url):
    try:
        buyer.request_offer(url, PRICE)
    except ProviderRefused as error:
        return error.code


def test_nothing_is_promised_or_started_without_the_owner(world):
    """Asked before each promise, so that nobody has to wait for the next look."""
    paid = world.buy()
    world.provider.owner_reachable = lambda: False
    assert refused_by(world.buyer, URL) == "paused" and not world.provider.takes_orders()
    with pytest.raises(ProviderRefused) as refused:
        world.buyer.collect(paid, wait=5)
    assert refused.value.code == "refunded" and world.chain.order(paid.order_id).state == "Refunded" and world.backend.calls == 0
    with pytest.raises(Refused):
        world.provider.resume()
    world.provider.owner_reachable = lambda: True
    assert refused_by(world.buyer, URL) == "paused", "only the owner ends it"
    world.provider.resume()
    assert refused_by(world.buyer, URL) is None
