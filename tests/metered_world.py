"""A seller of streaming answers on a real local port, because a test client would hold an answer back until its end."""

import socket
import threading
import time
from types import SimpleNamespace

import httpx
import uvicorn
from conftest import CONFIG, START

from peercompute.backends import BackendError, SimulatedBackend
from peercompute.chain import Chain
from peercompute.config import ProviderConfig
from peercompute.local import load_or_create_key
from peercompute.metered import MeteredBuyer, StagedBuyer
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

METERED = {"input_price": 100_000, "output_price": 400_000, "max_output_chars": 1000}
STEP = {**METERED, "step_chars": 6, "confirm_wait": 3}  # confirmed in steps of six characters


class Writer(SimulatedBackend):
    """Says these pieces. Waits in front of piece `gate_at` until `go` is set, or fails there."""

    def __init__(self, *pieces):
        self.pieces, self.calls, self.gate_at, self.fail_at, self.go = pieces, 0, None, None, threading.Event()
        self.now = self.most = 0

    def stream(self, prompt, max_tokens, temperature, seed):
        self.calls += 1
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            for number, piece in enumerate(self.pieces):
                if number == self.gate_at:
                    assert self.go.wait(20)
                if number == self.fail_at:
                    raise BackendError("broken")
                yield piece
        finally:
            self.now -= 1


class Served:
    def __init__(self, app, port=None):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = port or probe.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.01)
        self.url = f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.server.should_exit = self.server.force_exit = True
        self.thread.join(10)


class Cutting(httpx.HTTPTransport):
    """Loses connections while an answer is read: after so many chunks, for each number in `cuts`.

    lose: for each confirmation of a step what gets lost, "request", "answer" or nothing."""

    def __init__(self, cuts=(), lose=()):
        super().__init__()
        self.cuts, self.reads, self.lose, self.confirmations = list(cuts), 0, list(lose), 0

    def handle_request(self, request):
        lost = None
        if request.url.path == "/v0/staged/confirm":
            self.confirmations += 1
            lost = self.lose.pop(0) if self.lose else None
        if lost == "request":
            raise httpx.ConnectError("lost")
        response = super().handle_request(request)
        if lost == "answer":
            response.close()
            raise httpx.ReadError("lost")
        if request.url.path.endswith(("/metered/read", "/staged/read")):
            self.reads += 1
            if self.cuts:
                response.stream = _Broken(response.stream, self.cuts.pop(0))
        return response


class _Broken(httpx.SyncByteStream):
    def __init__(self, inner, left):
        self.inner, self.left = inner, left

    def __iter__(self):
        chunks = iter(self.inner)
        while self.left > 0:  # does not wait for the seller to say more
            self.left -= 1
            if (chunk := next(chunks, None)) is None:
                return
            yield chunk
        raise httpx.ReadError("cut off")

    def close(self):
        self.inner.close()


def make_world(rpc, tmp_path, deployment, *, market=True, backend=None, metered=METERED, staged=False, **offer):
    """staged: the buyer and `streams` are those that confirm in steps."""
    from peercompute import devchain

    key = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, key.address, 0)
    config = ProviderConfig.model_validate({**CONFIG, "offer": {**CONFIG["offer"], **offer}, "metered": metered})
    w = SimpleNamespace(rpc=rpc, deployment=deployment, seller=key.address, backend=backend or Writer("你好，", "世界", "🙂!"),
                        tmp=tmp_path, config=config, served=None)

    def open_():
        chain = Chain(rpc, deployment, key)
        w.service = ProviderService(config, chain.market() if market else chain, w.backend, Store(tmp_path / "seller" / "orders.sqlite"))
        w.streams, w.served = w.service.staged if staged else w.service.streams, Served(public_app(w.service))
        w.url = w.served.url

    def close():
        w.served.stop()
        w.backend.go.set() if hasattr(w.backend, "go") else None
        for kind in w.service.by_use:
            kind.wait(5)
        w.service.store.close()

    def buyer(name="buyer", cuts=(), lose=(), staged=staged):
        account = load_or_create_key(tmp_path / name)
        if not Chain(rpc, deployment, account).balance(account.address):
            devchain.faucet(rpc, deployment, account.address, START)
        chain = Chain(rpc, deployment, account)
        wire = Cutting(cuts, lose)
        way = chain.market() if market else chain
        made = (StagedBuyer if staged else MeteredBuyer)(way.staged() if staged else way.metered(), tmp_path / name, httpx.Client(transport=wire))
        made.wire = wire
        return made

    def buy(buyer, prompt="hello", most=100, spend=10_000_000, **more):
        return buyer.buy(w.url, buyer.quote(w.url, w.seller, len(prompt), most, spend), prompt, **more)

    def advance(seconds):
        w.streams.chain.w3.provider.make_request("evm_increaseTime", [seconds])
        w.streams.chain.w3.provider.make_request("evm_mine", [])

    w.open, w.close, w.buyer, w.buy, w.advance = open_, close, buyer, buy, advance
    w.closed = lambda: [e["args"] for e in w.streams.chain.escrow.events.Closed.get_logs(from_block=0)]
    w.fees = lambda: w.streams.chain.balance(deployment.maintenance)
    open_()
    return w
