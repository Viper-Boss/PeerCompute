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
from peercompute.metered import MeteredBuyer
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

METERED = {"input_price": 100_000, "output_price": 400_000, "max_output_chars": 1000}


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
    """Loses connections while an answer is read: after so many chunks, for each number in `cuts`."""

    def __init__(self, cuts=()):
        super().__init__()
        self.cuts, self.reads = list(cuts), 0

    def handle_request(self, request):
        response = super().handle_request(request)
        if request.url.path.endswith("/metered/read"):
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


def make_world(rpc, tmp_path, deployment, *, market=True, backend=None, metered=METERED, **offer):
    from peercompute import devchain

    key = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, key.address, 0)
    config = ProviderConfig.model_validate({**CONFIG, "offer": {**CONFIG["offer"], **offer}, "metered": metered})
    w = SimpleNamespace(rpc=rpc, deployment=deployment, seller=key.address, backend=backend or Writer("你好，", "世界", "🙂!"),
                        tmp=tmp_path, config=config, served=None)

    def open_():
        chain = Chain(rpc, deployment, key)
        w.service = ProviderService(config, chain.market() if market else chain, w.backend, Store(tmp_path / "seller" / "orders.sqlite"))
        w.streams, w.served = w.service.streams, Served(public_app(w.service))
        w.url = w.served.url

    def close():
        w.served.stop()
        w.backend.go.set() if hasattr(w.backend, "go") else None
        w.streams and w.streams.wait(5)
        w.service.store.close()

    def buyer(name="buyer", cuts=()):
        account = load_or_create_key(tmp_path / name)
        if not Chain(rpc, deployment, account).balance(account.address):
            devchain.faucet(rpc, deployment, account.address, START)
        chain = Chain(rpc, deployment, account)
        wire = Cutting(cuts)
        made = MeteredBuyer((chain.market() if market else chain).metered(), tmp_path / name, httpx.Client(transport=wire))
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
