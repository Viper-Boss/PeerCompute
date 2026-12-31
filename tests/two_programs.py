"""Two real programs of a buyer that pay from one simulated wallet, each with a line of its own to the test chain.

Which of them is first is never left to luck: a line holds a call until the other program has come so far, see chain_line.py."""

import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import httpx
from chain_line import ChainLine
from conftest import START
from demo import CLI, free_port, is_open
from metered_world import METERED, Writer, make_world
from test_api import publish

from peercompute import devchain
from peercompute.chain import Chain
from peercompute.local import load_or_create_key
from peercompute.procs import kill_tree, spawn, stop

SPEND = 50_000
CAP = 40_500  # what an order by use locks for a question of five characters


def until(ready, seconds=60, what="this"):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := ready():
            return found
        time.sleep(0.05)
    raise AssertionError(f"waited {seconds} s for {what}")


class Program:
    """The hall as a process, used the way its page does."""

    def __init__(self, world, home, *, desk, wallet=False):
        self.world, self.home, self.line, self.wallet = world, home, ChainLine(world.rpc), wallet
        self.env = {**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "PEERCOMPUTE_RPC": self.line.url, "PEERCOMPUTE_WALLETS": str(desk)}
        self.log = world.tmp / f"hall-{len(world.programs)}.log"
        world.programs.append(self)
        self.start()

    def start(self):
        """Without waiting, so that several of them begin at the same time."""
        self.port, self._http = free_port(), None
        with open(self.log, "w", encoding="utf-8") as out:
            self.process = spawn([*CLI, "market", "hall", "--port", str(self.port), "--home", str(self.home), "--deployment", str(self.world.places),
                                  "--wallet" if self.wallet else "--no-wallet"], cwd=self.world.tmp, env=self.env, stdout=out, stderr=subprocess.STDOUT)

    @property
    def http(self):
        if self._http is None:
            until(lambda: is_open(self.port) or self.process.poll() is not None, what="the page")
            assert self.process.poll() is None, self.log.read_text(encoding="utf-8")
            key = re.search(r"#key=(\S+)", self.log.read_text(encoding="utf-8"))[1]
            self._http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}/api/", trust_env=False, timeout=60, headers={"x-peercompute-key": key})
        return self._http

    def end(self, kill=False):
        kill_tree(self.process) if kill else stop(self.process)

    def close(self):
        self.line.close()
        self.end()

    def said(self, path, body=None, status=200):
        got = self.http.get(path) if body is None else self.http.post(path, json=body)
        assert status is None or got.status_code == status, got.text
        return got.json()

    def held(self):
        """Until this program has come to the call that its line holds."""
        until(lambda: self.line.state()["held"], what="the call that is held")

    def waits(self, kind="staged"):
        """Until its order has a record, which is written after all checks and before the wallet is asked for its turn. It still sends nothing."""
        until(lambda: list((self.home / kind).glob("0x*.json")), what="the record")
        time.sleep(1)
        assert self.line.state()["sent"] == 0, "it does not wait"

    def agree(self):
        """What a person does who agrees to all that the simulated wallet asks."""
        asked = self.said("wallet")["wallet"]["pending"]
        if asked and asked["state"] == "waiting":
            self.said("wallet/decide", {"id": asked["id"], "mark": asked["mark"], "agreed": True}, None)
        return asked

    # -- one order by use, and one with a fixed price: a key each, whatever becomes of it ---------------------
    def row(self, path, shop, *body):
        """A seller that is silent for three seconds is left out, which on a busy computer happens to one that is well. So it is looked for again."""
        return until(lambda: next((r for r in self.said(path, *body)["rows"] if r["seller"] == self.world.shops[shop].seller), None), 30, "the offer of the seller")

    def ask(self, key, prompt="hello", status=200, *, shop=0):
        row = self.row("pick", shop, {})
        return self.said("streams", {"key": key.ljust(16, "-"), "listing": row["node"], "prompt": prompt, "max_chars": 100, "max_spend": str(SPEND),
                                     "step": row["metered"].get("step", 0), "agreed": True}, status)

    def look(self, key):
        return self.said("streams/request/" + key.ljust(16, "-"))

    def over(self, key, seconds=60):
        return until(lambda: (now := self.look(key))["over"] and now, seconds, "the end of an order by use")

    def fixed(self, prompt="fixed", status=200, *, shop=0):
        row = self.row("market", shop)
        draft = self.said("quotes", {"listing": row["node"], "revision": row["revision"], "budget": str(START)})
        draft = self.said(f"quotes/{draft['id']}/reserve", {})
        return self.said(f"quotes/{draft['id']}/pay", {"amount": draft["price"], "prompt": prompt, "max_tokens": 32, "agreed": True}, status)["order"]

    def fixed_over(self, order, seconds=60):
        return until(lambda: (now := self.said("orders/" + order))["payment"]["next"] != "wait" and now, seconds, "the end of an order with a fixed price")


class Counting(Writer):
    """Counts the answers in one piece as well."""

    def generate(self, *asked):
        self.calls += 1
        return super().generate(*asked)


class TwoWorld:
    """Two sellers, one wallet of a buyer, and as many programs as a test wants. Two sellers, because each of them keeps
    only one place at a time for a buyer who has not paid."""

    def __init__(self, rpc, tmp_path, **offer):
        self.rpc, self.tmp, self.programs, self.deployment = rpc, tmp_path, [], devchain.deploy(rpc)
        self.shops = []
        for name in ("shop", "other shop"):
            (tmp_path / name).mkdir()
            self.shops.append(make_world(rpc, tmp_path / name, self.deployment, staged=True, backend=Counting("你好，", "世界", "🙂!"),
                                         metered={**METERED, "step_chars": 6, "confirm_wait": 20}, **{"max_concurrency": 4, **offer}))
            publish(self.shops[-1])
        self.price = self.shops[0].config.offer.price
        self.places = tmp_path / "deployment.json"
        self.deployment.save(self.places)
        self.key = self.wallet("one")
        self.chain = Chain(rpc, self.deployment, self.key).market()
        self.who, self.by_use = self.key.address, self.chain.staged()

    def wallet(self, name):
        key = load_or_create_key(self.tmp / name)
        devchain.faucet(self.rpc, self.deployment, key.address, START)
        return key

    def program(self, folder="one", *, desk="wallets", wallet=False):
        """folder: another one gets a copy of the test key. desk: programs with the same one can agree about the wallet."""
        home = self.tmp / folder
        if not home.exists():
            home.mkdir(mode=0o700)
            shutil.copy(self.tmp / "one" / "test-key", home)
        return Program(self, home, desk=self.tmp / desk, wallet=wallet)

    def close(self):
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(Program.close, self.programs))
        for shop in self.shops:
            shop.close()

    # -- the chain, asked directly ----------------------------------------------------------------------------
    def do(self, method, *values):
        said = self.chain.w3.provider.make_request(method, list(values))
        assert "error" not in said, said
        return said["result"]

    def allow(self, contract, amount):
        contract.approve(amount)

    @contextmanager
    def no_blocks(self):
        self.do("evm_setIntervalMining", 0)
        self.do("evm_setAutomine", False)
        try:
            yield
        finally:
            self.do("evm_setAutomine", True)
            self.do("evm_mine")

    def sent(self, who=None):
        return self.chain.w3.eth.get_transaction_count(who or self.who, "pending")

    def paid(self, who=None):
        """The orders that this wallet has paid, whatever program did."""
        return ["0x" + bytes(e["args"]["orderId"]).hex() for c in self.chain.settlement_contracts()
                for e in c.escrow.events.Funded.get_logs(argument_filters={"buyer": who or self.who}, from_block=0)]

    def missing(self, who=None):
        return START - self.chain.balance(who or self.who)

    def kept(self):
        """Places that each seller keeps for orders without an answer yet."""
        return [shop.service.status()["capacity"]["inference"]["reserved"] for shop in self.shops]

    def runs(self):
        """How often a model was asked, simulated of course."""
        return sum(shop.backend.calls for shop in self.shops)
