import contextlib
from types import SimpleNamespace

import pytest
from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient

from peercompute import devchain
from peercompute.backends import SimulatedBackend
from peercompute.buyer import BuyerService
from peercompute.chain import Chain
from peercompute.config import ProviderConfig
from peercompute.local import load_or_create_key
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

URL = "http://127.0.0.1"
PRICE = 250_001  # odd, so the rejection split is visible
START = 5_000_000
DEPLOYER = "0x" + "de" * 20  # a chain started again with this one has the same contracts, and no orders
CONFIG = {
    "server": {"requests_per_minute": 1000},
    "offer": {
        "price": PRICE,
        "quote_ttl": 60,
        "delivery_window": 60,
        "review_window": 60,
        "result_ttl": 100,
        "inference_timeout": 5,
    },
    "terms": {
        "model": "simulated",
        "revision": "none",
        "weights_sha256": "none",
        "quantization": "none",
        "license": "none",
        "backend": "simulated",
        "max_prompt_chars": 100,
        "max_output_tokens": 64,
    },
}


@pytest.fixture(scope="session", autouse=True)
def one_loop():
    """For all requests of all test clients. Else each request makes an event loop of its own, which takes a port on Windows,
    and a test that asks until something is over uses up the ports there."""
    with start_blocking_portal() as portal, pytest.MonkeyPatch.context() as patch:
        patch.setattr(TestClient, "_portal_factory", lambda client: contextlib.nullcontext(client.portal or portal))
        yield


class CountingBackend(SimulatedBackend):
    calls = 0

    def generate(self, *args):
        self.calls += 1
        return super().generate(*args)


@pytest.fixture(scope="session", autouse=True)
def wallets(tmp_path_factory):
    """Programs that share a wallet line up in a folder of the user, see desk.py. Those of the tests have one of their own."""
    with pytest.MonkeyPatch.context() as change:
        change.setenv("PEERCOMPUTE_WALLETS", str(tmp_path_factory.mktemp("wallets")))
        yield


@contextlib.contextmanager
def running_chain(port=None):
    process = devchain.start_anvil(port)
    try:
        yield process.rpc_url
    finally:
        devchain.stop_anvil(process)


@pytest.fixture
def rpc():
    with running_chain() as url:
        yield url


@pytest.fixture
def empty_chain(world):
    """The same contracts at the same addresses, without any order."""
    with running_chain() as url:
        assert devchain.deploy(url, deployer=DEPLOYER) == world.deployment
        yield url


@pytest.fixture
def world(rpc, tmp_path):
    """One provider and one buyer, each with its own key, sharing a fresh chain."""
    deployment = devchain.deploy(rpc, deployer=DEPLOYER)
    seller_home, buyer_home = tmp_path / "seller", tmp_path / "buyer"
    seller_key, buyer_key = load_or_create_key(seller_home), load_or_create_key(buyer_home)
    devchain.faucet(rpc, deployment, seller_key.address, 0)
    devchain.faucet(rpc, deployment, buyer_key.address, START)
    backend = CountingBackend()

    def provider(**offer):
        config = ProviderConfig.model_validate({**CONFIG, "offer": {**CONFIG["offer"], **offer}})
        chain = Chain(rpc, deployment, seller_key)
        return ProviderService(config, chain, backend, Store(seller_home / "orders.sqlite"))

    service = provider()
    chain = Chain(rpc, deployment, buyer_key)
    w = SimpleNamespace(
        rpc=rpc, deployment=deployment, provider=service, new_provider=provider, backend=backend, chain=chain,
        seller=seller_key.address, buyer_address=buyer_key.address, tmp=tmp_path, buyer_home=buyer_home,
        http=TestClient(public_app(service), base_url=URL),
    )
    w.buyer = BuyerService(chain, buyer_home, client=w.http)
    w.balances = lambda: tuple(
        chain.balance(a) for a in (buyer_key.address, seller_key.address, deployment.escrow)
    )

    def advance(seconds):
        """To be past a deadline, go 5 seconds further, not 1: a computer may set its clock back a little meanwhile."""
        chain.w3.provider.make_request("evm_increaseTime", [seconds])
        chain.w3.provider.make_request("evm_mine", [])

    def buy(prompt="hello", max_tokens=32):
        return w.buyer.fund(URL, w.buyer.request_offer(URL, PRICE), prompt, max_tokens)

    def restart(**offer):
        """Stop the provider and start another one on the same folder, as after a crash or a new configuration."""
        w.provider.store.close()
        w.provider = provider(**offer)
        w.http = w.buyer.http = TestClient(public_app(w.provider), base_url=URL)
        return w.provider

    w.advance, w.buy, w.restart = advance, buy, restart
    return w
