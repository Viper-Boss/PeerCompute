"""Command line for both roles."""

import json
import logging
import os
import signal
import threading
from pathlib import Path
from typing import Annotated

import httpx
import typer
import uvicorn

from . import devchain
from .buyer import BuyerError, BuyerService
from .chain import Chain, ChainError, Deployment
from .config import ProviderConfig, sha256_file
from .local import load_or_create_key, load_or_create_token
from .protocol import NOT_PROOF, ProtocolError
from .provider import ProviderService, admin_app, public_app
from .store import Store

LIMITS = (
    "Test chain only; tokens are worthless. If you reject a delivery the price is split in half; if you stay "
    f"silent the seller is paid. Nobody arbitrates. {NOT_PROOF}"
)

app = typer.Typer(no_args_is_help=True, help="PeerCompute V0.1 prototype. " + LIMITS, pretty_exceptions_enable=False)
dev = typer.Typer(no_args_is_help=True, help="Local test chain.")
provider = typer.Typer(no_args_is_help=True, help="Sell inference from this machine.")
buyer = typer.Typer(no_args_is_help=True, help="Buy inference from a provider.")
app.add_typer(dev, name="dev")
app.add_typer(provider, name="provider")
app.add_typer(buyer, name="buyer")

Rpc = Annotated[str, typer.Option("--rpc", envvar="PEERCOMPUTE_RPC", help="Test chain RPC url.")]
Deployed = Annotated[Path, typer.Option("--deployment", envvar="PEERCOMPUTE_DEPLOYMENT", help="Contract addresses.")]
Home = Annotated[Path, typer.Option("--home", help="Private folder with the test key and orders.")]
RPC, DEPLOYMENT = "http://127.0.0.1:8545", Path("deployment.json")
SELLER_HOME, BUYER_HOME = Path(".peercompute/provider"), Path(".peercompute/buyer")


def show(value) -> None:
    typer.echo(json.dumps(value, indent=2, ensure_ascii=False))


# -- dev --------------------------------------------------------------------------------------------
@dev.command("chain")
def dev_chain(port: int = 8545, deployment: Deployed = DEPLOYMENT):
    """Run a fresh Anvil on 127.0.0.1 and deploy the contracts. Stops with Ctrl+C."""
    process = devchain.start_anvil(port)
    try:
        devchain.deploy(f"http://127.0.0.1:{port}").save(deployment)
        typer.echo(f"test chain on 127.0.0.1:{port}, contract addresses in {deployment}")
        process.wait()
    except KeyboardInterrupt:
        pass
    finally:
        process.terminate()


@dev.command("faucet")
def dev_faucet(address: str, amount: int = 5_000_000, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Give an address worthless test money (base units, 6 decimals)."""
    devchain.faucet(rpc, Deployment.load(deployment), address, amount)
    typer.echo(f"sent {amount} base units of mUSD and 1 test ETH to {address}")


@app.command("hash-file")
def hash_file(path: Path):
    """SHA-256 of a model file, for terms.weights_sha256."""
    typer.echo(sha256_file(path))


# -- provider ---------------------------------------------------------------------------------------
@provider.command("address")
def provider_address(home: Home = SELLER_HOME):
    """Show this provider's test address; creates a throwaway key on first use."""
    typer.echo(load_or_create_key(home).address)


@provider.command("run")
def provider_run(config: Path, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME):
    """Serve quotes and inference on 127.0.0.1 until Ctrl+C."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = ProviderConfig.load(config)
    chain = Chain(rpc, Deployment.load(deployment), load_or_create_key(home))
    service = ProviderService(settings, chain, settings.build_backend(), Store(home / "orders.sqlite"))
    token = load_or_create_token(home)

    def server(application, port: int) -> uvicorn.Server:
        return uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=port, access_log=False))

    public = server(public_app(service), settings.server.public_port)
    admin = server(admin_app(service, token), settings.server.admin_port)
    stop = threading.Event()

    def housekeeping():
        while not stop.wait(5):
            try:
                service.sweep()
            except Exception as error:
                logging.getLogger("peercompute").warning("sweep failed: %s", type(error).__name__)

    threads = [threading.Thread(target=housekeeping), threading.Thread(target=admin.run)]
    for thread in threads:
        thread.start()
    typer.echo(f"seller {service.address}\npublic http://127.0.0.1:{settings.server.public_port}\n{LIMITS}")
    try:
        public.run()
    finally:
        admin.should_exit = True
        stop.set()
        for thread in threads:
            thread.join()


def _admin(method: str, path: str, port: int, home: Path) -> None:
    headers = {"Authorization": f"Bearer {load_or_create_token(home)}"}
    response = httpx.request(method, f"http://127.0.0.1:{port}{path}", headers=headers, trust_env=False)
    response.raise_for_status()
    show(response.json())


AdminPort = Annotated[int, typer.Option("--admin-port")]


@provider.command("status")
def provider_status(admin_port: AdminPort = 8701, home: Home = SELLER_HOME):
    """Balance, order counts and whether orders are accepted."""
    _admin("GET", "/status", admin_port, home)


@provider.command("pause")
def provider_pause(admin_port: AdminPort = 8701, home: Home = SELLER_HOME):
    """Stop taking orders. Funded orders that have not started are refunded; a running one finishes."""
    _admin("POST", "/pause", admin_port, home)


@provider.command("resume")
def provider_resume(admin_port: AdminPort = 8701, home: Home = SELLER_HOME):
    """Take orders again."""
    _admin("POST", "/resume", admin_port, home)


# -- buyer ------------------------------------------------------------------------------------------
def _buyer(rpc: str, deployment: Path, home: Path) -> BuyerService:
    return BuyerService(Chain(rpc, Deployment.load(deployment), load_or_create_key(home)), home)


@buyer.command("address")
def buyer_address(home: Home = BUYER_HOME):
    """Show this buyer's test address; creates a throwaway key on first use."""
    typer.echo(load_or_create_key(home).address)


@buyer.command("info")
def buyer_info(url: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """What a provider offers."""
    show(_buyer(rpc, deployment, home).info(url))


def _deliver(service: BuyerService, purchase, wait: float) -> None:
    verdict = service.collect(purchase, wait)
    receipt = purchase.delivery.receipt
    typer.echo(f"\n--- result ---\n{purchase.delivery.output}\n--------------")
    typer.echo(f"usage reported by provider: {receipt.promptTokens} in, {receipt.completionTokens} out")
    typer.echo("consistency checks: " + ("passed" if verdict.ok else "FAILED: " + "; ".join(verdict.problems)))
    typer.echo(verdict.note)
    if not verdict.ok:
        raise typer.Exit(3)


@buyer.command("buy")
def buyer_buy(
    url: str,
    max_spend: Annotated[int, typer.Option(help="Spending limit in base units of mUSD.")],
    prompt: Annotated[str, typer.Option(help="Prompt text. Visible in shell history; prefer --prompt-file.")] = "",
    prompt_file: Annotated[Path | None, typer.Option(help="Read the prompt from a file.")] = None,
    max_tokens: int = 256,
    temperature: Annotated[float, typer.Option(min=0, max=2)] = 0.0,
    seed: int = 0,
    seller: Annotated[str | None, typer.Option(help="Refuse any other seller address.")] = None,
    weights: Annotated[str | None, typer.Option(help="Refuse offers claiming other weights (SHA-256).")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask before paying or confirming.")] = False,
    wait: float = 300,
    rpc: Rpc = RPC,
    deployment: Deployed = DEPLOYMENT,
    home: Home = BUYER_HOME,
):
    """Get a quote, pay into escrow, receive the result, then confirm or reject it."""
    text = prompt_file.read_text() if prompt_file else prompt
    service = _buyer(rpc, deployment, home)
    offer = service.request_offer(url, max_spend, seller, weights)
    show({"seller": offer.quote.seller, "price": offer.quote.amount, "terms": offer.terms.model_dump(),
          "deliver_within_s": offer.quote.deliveryWindow, "review_within_s": offer.quote.reviewWindow,
          "max_output_tokens_requested": max_tokens})
    typer.echo(LIMITS + " The provider can read your prompt.")
    if not yes:
        typer.confirm(f"Lock {offer.quote.amount} base units of test mUSD?", abort=True)
    purchase = service.fund(url, offer, text, max_tokens, round(temperature * 1000), seed)
    typer.echo(f"order {purchase.order_id}\nfunded in {purchase.fund_tx}")
    _deliver(service, purchase, wait)
    if yes or typer.confirm("Confirm delivery and pay the seller?"):
        typer.echo(f"settled in {service.close('confirm', purchase.order_id)}")
    else:
        typer.echo("Not confirmed. Use `buyer reject` or `buyer confirm`; after the review window the seller is paid.")


@buyer.command("fetch")
def buyer_fetch(order_id: str, wait: float = 300, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """Resume an order after a disconnect. Never pays or runs it twice."""
    service = _buyer(rpc, deployment, home)
    _deliver(service, service.load(order_id), wait)


def _close(action: str):
    def command(order_id: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
        typer.echo(f"{action}: {_buyer(rpc, deployment, home).close(action, order_id)}")

    return command


buyer.command("confirm", help="Accept the delivery and pay the seller.")(_close("confirm"))
buyer.command("reject", help="Refuse the delivery: half back to you, half to the seller.")(_close("reject"))
buyer.command("refund", help="Take the money back after a missed delivery deadline.")(_close("refund"))


@buyer.command("orders")
def buyer_orders(rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """Orders of this buyer with their on-chain state."""
    service = _buyer(rpc, deployment, home)
    show([{"order": i, "state": service.order(i).state, "amount": service.order(i).amount} for i in service.list_ids()])


def main() -> None:
    # Terminate like Ctrl+C, so child processes and servers shut down cleanly.
    signal.signal(signal.SIGTERM, lambda *_: os.kill(os.getpid(), signal.SIGINT))
    try:
        app()
    except (BuyerError, ChainError, ProtocolError, ConnectionError, httpx.HTTPError, ValueError, OSError) as error:
        typer.echo(f"error: {error}", err=True)
        raise SystemExit(1) from None
