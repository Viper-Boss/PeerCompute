"""Command line for both roles."""

import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Annotated

import httpx
import typer
import uvicorn
from eth_utils import is_address, to_checksum_address
from requests import RequestException
from web3.exceptions import Web3Exception

from . import adaptive, comparison, compat, counterparties, devchain, disputes, failover, idle, losslimit, metering, negotiation, nodes, offline, reconcile, recovery, sampling, selection, settlement, upgrade, usdc, webui, worldid
from . import review as reviewing
from . import market as trading
from .advice import advise, as_text, deadline_view, deadlines, moment, passed
from .api import Requests, api_app
from .buyer import (
    BuyerError,
    BuyerService,
    ProviderRefused,
    Purchase,
    SavedAnswer,
    UnusableRecord,
    check_url,
    recorded_orders,
    stored_purchase,
)
from .chain import FORMATS, UNREACHABLE, Chain, ChainError, Deployment, MarketChain, Order
from .config import ProviderConfig, sha256_file
from .console import Console, console_app
from .exposure import BuyerLimit
from .fees import FeeIndex
from .fleet import SimulatedFleet
from .hall import Hall
from .local import LockedError, existing_address, load_or_create_key, load_or_create_token, read_private, write_private
from .owner import Owner
from .procs import interrupt_on_termination
from .protocol import NOT_PROOF, Objection, ProtocolError, new_salt, salted_digest, sign
from .provider import BodyLimit, ProviderService, admin_app, public_app
from .rebuild import VISIBLE, Rebuild, look_for, private_texts
from .relay import Relay
from .relaynode import cli as relay_cli
from .store import NewerFormat, Store
from .tape import Tape

LIMITS = (
    "Test chain only; tokens are worthless. If you reject a delivery the price is split in half; if you stay "
    f"silent the seller is paid. Nobody arbitrates. {NOT_PROOF}"
)

FEE_RULE = (
    "Orders of the market: 1% of what the seller earns, rounded down, goes to the maintenance address when the order"
    " is settled or rejected. The buyer pays nothing extra, and a refund is complete."
)

app = typer.Typer(no_args_is_help=True, help="PeerCompute V0.1.1 prototype. " + LIMITS, pretty_exceptions_enable=False)
dev = typer.Typer(no_args_is_help=True, help="Local test chain.")
provider = typer.Typer(no_args_is_help=True, help="Sell inference from this machine.")
market = typer.Typer(no_args_is_help=True, help="Find sellers, compare, buy and check the books. " + FEE_RULE)
verifier_cli = typer.Typer(no_args_is_help=True, help="Check operators through World ID and say so on the chain. Optional.")
meter_cli = typer.Typer(no_args_is_help=True, help="Statements of independent meters. TEST ONLY: nothing is measured.")
dispute_cli = typer.Typer(no_args_is_help=True, help="Appeals against rejected orders: an exercise apart from settlement."
                          " No money moves and nobody is found at fault. Texts stay on this computer.")
check_cli = typer.Typer(no_args_is_help=True, help="Spot checks of model behaviour. SIMULATED: no model and no seller is checked.")
buyer = typer.Typer(no_args_is_help=True, help="Buy inference from a provider.")
upgrade_cli = typer.Typer(no_args_is_help=True, help="Move the folder of a seller or a buyer to this version, or get it ready for an"
                          " earlier one. Stop its program first. No order is paid, answered or refunded by this.")
app.add_typer(upgrade_cli, name="upgrade")
app.add_typer(dev, name="dev")
app.add_typer(provider, name="provider")
app.add_typer(buyer, name="buyer")
app.add_typer(market, name="market")
app.add_typer(verifier_cli, name="verifier")
app.add_typer(meter_cli, name="meter")
app.add_typer(dispute_cli, name="dispute")
app.add_typer(check_cli, name="check")
app.add_typer(relay_cli, name="relay")

Rpc = Annotated[str, typer.Option("--rpc", envvar="PEERCOMPUTE_RPC", help="Test chain RPC url.")]
Deployed = Annotated[Path, typer.Option("--deployment", envvar="PEERCOMPUTE_DEPLOYMENT", help="Contract addresses.")]
Home = Annotated[Path, typer.Option("--home", help="Private folder with the test key and orders.")]
RPC, DEPLOYMENT = "http://127.0.0.1:8545", Path("deployment.json")
SELLER_HOME, BUYER_HOME = Path(".peercompute/provider"), Path(".peercompute/buyer")


def show(value) -> None:
    typer.echo(json.dumps(value, indent=2, ensure_ascii=False))


# -- dev --------------------------------------------------------------------------------------------
@dev.command("chain")
def dev_chain(
    port: int = 8545, deployment: Deployed = DEPLOYMENT,
    maintenance: Annotated[str | None, typer.Option(help="Test address for the market's fee. Fixed from then on.")] = None,
):
    """Run a fresh Anvil on 127.0.0.1 and deploy the contracts. Stops with Ctrl+C."""
    process = devchain.start_anvil(port)
    try:
        devchain.deploy(f"http://127.0.0.1:{port}", maintenance).save(deployment)
        typer.echo(f"test chain on 127.0.0.1:{port}, contract addresses in {deployment}")
        while process.poll() is None:  # a plain wait() cannot be interrupted on Windows
            time.sleep(0.2)
        raise ChainError(f"anvil exited with code {process.returncode}")
    except KeyboardInterrupt:
        pass
    finally:
        devchain.stop_anvil(process)


@dev.command("extend")
def dev_extend(out: Path, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Add the contracts that a test chain of an earlier version lacks, and write a new deployment file. The old
    contracts keep their orders, and the old file still works for programs of the earlier version."""
    if out.exists():
        raise ValueError(f"{out} exists already; nothing was changed")
    devchain.extend(rpc, Deployment.load(deployment)).save(out)
    typer.echo(f"contract addresses in {out}; {deployment} was left as it is")


@dev.command("faucet")
def dev_faucet(address: str, amount: int = 5_000_000, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Give an address worthless test money (base units, 6 decimals)."""
    devchain.faucet(rpc, Deployment.load(deployment), address, amount)
    typer.echo(f"sent {amount} base units of the simulated USDC and 1 test ETH to {address}")


@dev.command("coin")
def dev_coin(rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Check the coin and the contracts of the deployment file against the code this program knows. Only reads."""
    known = Deployment.load(deployment)
    chain = Chain(rpc, known)
    pinned = {"escrow": known.escrow, **{c.needed[0]: c.deployment.escrow for c in chain.markets()},
              **{c.field: c.deployment.escrow for c in chain.by_use()}}  # each of them was checked when it was opened
    show({"coin": chain.asset.view(), "settlement_contracts": pinned, "real_usdc": "not usable in this version",
          "public_test_networks": {"enabled": False, "source": usdc.SOURCE, "coins": {
              name: {"chain_id": a.chain_id, "address": a.address} for name, a in usdc.TESTNETS.items()}}})


@dev.command("idle-signals")
def dev_idle_signals(
    file: Path,
    owner_active: Annotated[bool, typer.Option("--owner-active/--owner-away")] = False,
    idle_seconds: float = 3600, other_jobs: int = 0, vram: float = 24, power: float = 50, temperature: float = 40,
    seconds: Annotated[float, typer.Option(help="Keep the file fresh for so long; then the signal is lost.")] = 60,
):
    """TEST ONLY: write a made-up state of a computer for [idle]. Reads nothing from this one."""
    typer.echo("SIMULATED signals, no device is read")
    stop = time.monotonic() + seconds
    while True:
        idle.write_signals(file, at=time.time(), owner_active=owner_active, idle_seconds=idle_seconds, other_jobs=other_jobs,
                           vram_available_gb=vram, power_w=power, temperature_c=temperature)
        if time.monotonic() + 1 > stop:
            break
        time.sleep(1)


@app.command("hash-file")
def hash_file(path: Path):
    """SHA-256 of a model file, for terms.weights_sha256."""
    typer.echo(sha256_file(path))


# -- provider ---------------------------------------------------------------------------------------
def _admin_door(port: int) -> socket.socket:
    """Taken before anything is offered. No other port is chosen: the owner would not find it, and might pause nothing."""
    door = socket.socket()
    try:
        if os.name == "posix":  # free again right after its last program. Under Windows this would share a port in use
            door.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        door.bind(("127.0.0.1", port))
        door.listen()
    except OSError:
        door.close()
        raise ChainError(f"the admin port {port} cannot be used, probably another program has it. Without it the owner could"
                         " not pause this seller, so it does not start; nothing was offered. End the other program, or set"
                         " another admin_port in the section [server]") from None
    return door


@provider.command("address")
def provider_address(home: Home = SELLER_HOME):
    """Show this provider's test address; creates a throwaway key on first use."""
    typer.echo(load_or_create_key(home).address)


@provider.command("run")
def provider_run(
    config: Path, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME,
    through_market: Annotated[bool, typer.Option("--market", help="Settle through the market, which keeps 1%.")] = False,
):
    """Serve quotes and inference on 127.0.0.1 until Ctrl+C."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = ProviderConfig.load(config)
    chain = Chain(rpc, Deployment.load(deployment), load_or_create_key(home))
    if through_market:
        chain = chain.node_market() if settings.node else chain.market()
    if upgrade.needed(home):
        done = upgrade.run(home, chain, deployment)
        typer.echo(f"order records of an earlier version: backed up as {done['backup']}, rehearsed on a copy and taken over")
    elif upgrade.tidy(home, chain):
        typer.echo("all orders from before the upgrade are finished; their backup was deleted")
    backend, store, machines = settings.build_backend(), Store(home / "orders.sqlite"), None
    try:
        door = _admin_door(settings.server.admin_port)
    except ChainError:
        store.close()
        raise
    if rules := settings.fleet:  # after the store, whose lock keeps a second program away from these files, too
        machines = SimulatedFleet(home / "fleet", chain.account, chain.deployment.escrow, seats=rules.seats,
                                  machines=rules.machines, here=rules.here)
        typer.echo("SIMULATED machines: all of them are inside this program; nothing is sent to other computers")
    try:
        service = ProviderService(settings, chain, backend, store, machines and machines.gateway())
    except BaseException:
        door.close()
        raise
    token = load_or_create_token(home)

    def server(application, port: int) -> uvicorn.Server:
        return uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=port, access_log=False))

    public = server(public_app(service), settings.server.public_port)
    admin = server(admin_app(service, token, Owner(service, config, home)), settings.server.admin_port)
    stop = threading.Event()
    if settings.idle and settings.idle.enabled:
        if not through_market:
            door.close()
            service.store.close()
            raise ChainError("[idle] lists and sells through the market: add --market")
        idle.IdleGuard(service, settings, home)

    def watching():
        while not stop.wait(1):
            try:
                if not service.owner_reachable():
                    service.may_sell()  # closes it, although nobody asks for anything
                if guard := service.guard:  # the owner may switch it on or off, or change its rules, meanwhile
                    guard.tick()
            except Exception as error:
                logging.getLogger("peercompute").warning("watching: %s", type(error).__name__)

    def housekeeping():
        while not stop.wait(5):
            try:
                service.sweep()
            except Exception as error:
                logging.getLogger("peercompute").warning("sweep failed: %s", type(error).__name__)

    threads = [threading.Thread(target=run) for run in (housekeeping, watching)]
    reached = threading.Thread(target=admin.run, kwargs={"sockets": [door]})
    service.owner_reachable = lambda: reached.is_alive() and admin.started and not admin.should_exit
    if service.guard:
        typer.echo("SIMULATED idle signals: takes orders only while they say that nobody needs this computer")
    try:
        reached.start()
        while reached.is_alive() and not admin.started:
            time.sleep(0.01)
        if not service.owner_reachable():
            raise ChainError("the admin port did not open, so the owner could not pause this seller; nothing was offered")
        for thread in threads:
            thread.start()
        if service.paused and not service.guard:
            typer.echo("still paused from last time; `provider resume` takes orders again")
        typer.echo(f"seller {service.address}\npublic http://127.0.0.1:{settings.server.public_port}\n{LIMITS}")
        if through_market:
            typer.echo(FEE_RULE)
        public.run()
    finally:
        stop.set()
        for thread in threads:
            if thread.ident:
                thread.join()
        admin.should_exit = True  # last, or the others would take the end of this program for a loss of the owner
        reached.join()
        for kind in service.by_use:
            kind.wait(settings.offer.inference_timeout)
        if machines:
            service.fleet.close()
            machines.close()
        service.store.close()


def _admin(method: str, path: str, port: int, home: Path) -> None:
    headers = {"Authorization": f"Bearer {load_or_create_token(home)}"}
    response = httpx.request(method, f"http://127.0.0.1:{port}{path}", headers=headers, trust_env=False,
                             timeout=60)
    if response.status_code == 503:
        raise ChainError(response.json()["message"])
    response.raise_for_status()
    show(response.json())


@provider.command("idle-allow")
def provider_idle_allow(
    config: Path, home: Home = SELLER_HOME,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask.")] = False,
):
    """Allow selling while this computer is idle, for exactly this configuration. Any change of it needs a new yes."""
    settings, account = ProviderConfig.load(config), load_or_create_key(home)
    if settings.idle is None or not settings.idle.enabled:
        raise ChainError("selling while idle is off; set enabled = true in [idle] first")
    show(settings.idle.model_dump(mode="json"))
    typer.echo("SIMULATED: only the test file named above is read, no real device. Your program will list and withdraw"
               " the offer by itself; when it does so is public on the test chain.")
    if not yes:
        typer.confirm("Allow this?", abort=True)
    idle.allow(home, settings, account.address)
    typer.echo("allowed; `provider idle-revoke` ends it at once")


@provider.command("idle-revoke")
def provider_idle_revoke(home: Home = SELLER_HOME):
    """Take the permission back. A running provider stops taking orders within a second."""
    typer.echo("revoked" if idle.revoke(home) else "nothing was allowed")


@provider.command("idle-check")
def provider_idle_check(config: Path, home: Home = SELLER_HOME):
    """Would it sell right now, and if not, why? Only reads; the answer stays on this computer."""
    settings, address = ProviderConfig.load(config), existing_address(home)
    if settings.idle is None:
        return show({"enabled": False, "would_sell": False})
    found = idle.obstacles(settings.idle, idle.read_signals(settings.idle.signals_file), time.time(), idle.local_minute(),
                           is_open=False)
    permitted = address is not None and idle.allowed(home, settings, address)
    show({"enabled": settings.idle.enabled, "allowed": permitted, "obstacles": found, "simulated_signals": True,
          "would_sell": settings.idle.enabled and permitted and not found})


@provider.command("price")
def provider_price(config: Path, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME):
    """What a configuration would charge this hour and why. Only reads: publishes nothing and starts nothing."""
    settings, chain = ProviderConfig.load(config), _market(rpc, deployment)
    if settings.pricing is None:
        return show({"mode": "fixed", "price": settings.offer.price})
    address = existing_address(home)
    if address is None:
        raise ChainError("no test key in this folder yet; `provider address` creates one")
    offer = settings.offer
    entry = trading.Entry(address, b"", 0, "active", listing=trading.Listing.model_construct(
        terms=settings.terms, delivery_window=offer.delivery_window, review_window=offer.review_window,
        pricing=settings.pricing.rule()))
    entry.basis = Tape(chain).view(address, entry.listing.service)
    entry.price = entry.basis.price(entry.listing.pricing)
    show({**trading.price_view(entry), "automatic_discount_bps": settings.pricing.negotiate_bps,
          "note": "null: no automatic price, so no orders would be taken" if entry.price is None else None})


AdminPort = Annotated[int, typer.Option("--admin-port")]
PagePort = Annotated[int, typer.Option("--port", min=1024, max=65535, help="On 127.0.0.1 only.")]


def _say_if_incomplete(requests: Requests | None) -> None:
    if requests is not None and requests.missing:
        typer.echo("The list of requests (requests.sqlite) is missing from this folder, although `market api` was used with it. Nothing new is"
                   " ordered and no request is repeated: it could be paid twice, and the budget is not known. Earlier orders can still be looked"
                   " at, confirmed, disputed and refunded. Keep this folder as it is and delete nothing. Close this program, put back a copy of"
                   " that file from the same time as the rest of the folder, then start again. An older one leaves out what came after it.", err=True)
        return
    try:
        if requests is not None:
            requests.require_list()
    except webui.Problem:
        typer.echo("The list of requests (requests.sqlite) is not complete: an order by use was paid, or may have been, for a request that is not"
                   " on it. It may be an older copy, or an earlier version of this program began an empty one. Nothing new is ordered and no"
                   " request is repeated: it could be paid twice, and the budget is not known. Earlier orders can still be looked at, confirmed,"
                   " disputed and refunded. The list is not changed or rebuilt. Keep this folder as it is and delete nothing. Close this program,"
                   " save the present file elsewhere, put back a copy from the same time as the orders, then start again.", err=True)
    except (ChainError, *UNREACHABLE):
        pass  # before an order it is asked again


def _open_page(application, port: int, what: str) -> None:
    """Serves one of the local pages until Ctrl+C. The address contains a key that is new each time."""
    gate, key = webui.protect(application, port)
    typer.echo(f"{what}\nhttp://127.0.0.1:{port}/#key={key}\n"
               "Open exactly this address. It is for you only: whoever has it can act for you while this program runs."
               f"\n{LIMITS}")
    webui.serve(gate, port)


@provider.command("console")
def provider_console(port: PagePort = 8812, admin_port: AdminPort = 8701, home: Home = SELLER_HOME):
    """Open the seller's console (in Chinese) for a provider that is running on this computer."""
    _open_page(console_app(Console(home, admin_port)), port, "卖家控制台（仅本机）")


@provider.command("status")
def provider_status(admin_port: AdminPort = 8701, home: Home = SELLER_HOME):
    """Balance, orders, capacity in use, and why no quotes are given if so."""
    _admin("GET", "/status", admin_port, home)


@provider.command("pause")
def provider_pause(admin_port: AdminPort = 8701, home: Home = SELLER_HOME):
    """Stop taking orders. Paid orders that have not started are refunded within seconds; a running one finishes."""
    _admin("POST", "/pause", admin_port, home)


@provider.command("resume")
def provider_resume(admin_port: AdminPort = 8701, home: Home = SELLER_HOME):
    """Take orders again, after marking everything paid during the pause for refund. Needs the test chain."""
    _admin("POST", "/resume", admin_port, home)


def _compare(side, rpc: str, deployment: Path, home: Path, settled: bool) -> None:
    """Prints the comparison. Exit code 1 if anything is unknown, so that a script need not read the words."""
    address = existing_address(home)
    try:
        chain = Chain(rpc, Deployment.load(deployment), address and load_or_create_key(home))
    except (ChainError, *UNREACHABLE) as error:
        typer.echo(f"error: {_unreadable(error)}\nnothing can be told about payments now; no order is taken for unpaid", err=True)
        chain = None
    found = side(home, chain, address)
    if not settled:
        found["orders"] = [entry for entry in found["orders"] if entry["found"] != "settled"]
    typer.echo(_plain_json(found))
    if found["counts"]["unknown"]:
        raise typer.Exit(1)


Everything = Annotated[bool, typer.Option("--all", help="Name the orders that are settled, too.")]


@provider.command("reconcile")
def provider_reconcile(
    settle: Annotated[bool, typer.Option("--settle", help="Give back what was paid for orders missing here.")] = False,
    accept: Annotated[bool, typer.Option("--accept", help="Take new orders although some stay unknown.")] = False,
    restored: Annotated[bool, typer.Option("--restored", help="Before `provider run`: this folder was put back from a backup.")] = False,
    everything: Everything = False, admin_port: Annotated[int, typer.Option("--admin-port")] = 8701,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME,
):
    """Compare every order in this folder with the test chain. Only reads, unless one of the first three is given.

    --settle and --accept are for a running provider. Exit code 1 if anything is unknown."""
    if settle + accept + restored > 1:
        raise typer.BadParameter("one of --settle, --accept and --restored at a time")
    if restored:
        if not (home / upgrade.DATABASE).exists():
            raise upgrade.UpgradeError(f"{home} holds no orders of a seller")
        with upgrade.alone(home):
            recovery.say_restored(home)
        typer.echo("noted; the next `provider run` runs nothing that was paid before it, but gives it back")
        return
    if settle or accept:
        return _admin("POST", f"/recovery/{'settle' if settle else 'accept'}", admin_port, home)
    _compare(reconcile.seller, rpc, deployment, home, everything)


# -- buyer ------------------------------------------------------------------------------------------
def _buyer(rpc: str, deployment: Path, home: Path, key: str = "create", order_id: str | None = None) -> BuyerService:
    """`key`: "create" one if there is none, "require" the one that made the order, or do "without".
    With an order id, the service uses the contract which that order belongs to."""
    if key == "require" and existing_address(home) is None:  # before anything is contacted or created
        raise BuyerError(
            f"no test key in {home}, so nothing can be done with its orders. Check that --home is the folder of the"
            " original buyer and that its test-key file was restored; a new key could not act on them."
            " Nothing was changed. `buyer orders --offline` lists the records in a folder"
        )
    account = None if key == "without" else load_or_create_key(home)
    chain = Chain(rpc, Deployment.load(deployment), account)
    if order_id is not None:
        chain = _contract_of(chain, order_id, _own_record(home, order_id)[0])
    return BuyerService(chain, home)


def _contract_of(chain: Chain, order_id: str, purchase: Purchase | None) -> Chain:
    """Direct orders and those of the market are settled by different contracts. An order id commits to one of
    them, so at most one knows it; which one is in the record, and without a record all can be asked."""
    if purchase is not None:
        return chain.settling(purchase.offer.escrow) or chain
    if chain.order(order_id).state == "None":
        for contract in chain.markets():
            if contract.order(order_id).state != "None":
                return contract
    return chain


@buyer.command("address")
def buyer_address(home: Home = BUYER_HOME):
    """Show this buyer's test address; creates a throwaway key on first use."""
    typer.echo(load_or_create_key(home).address)


@buyer.command("info")
def buyer_info(url: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """What a provider offers."""
    show(_buyer(rpc, deployment, home, "without").info(url))


@buyer.command("history")
def buyer_history(
    seller: str,
    through_market: Annotated[bool, typer.Option("--market", help="Read the market escrow.")] = False,
    rpc: Rpc = RPC,
    deployment: Deployed = DEPLOYMENT,
):
    """Replay local escrow outcomes for a seller, or for the id of a node, with no buyer key or write access.

    Orders for registered nodes are found under the node, all others under the seller."""
    from web3 import Web3

    from .insights import seller_summary

    chain = Chain(rpc, Deployment.load(deployment))
    if re.fullmatch("0x[0-9a-f]{64}", seller):
        show(seller_summary(chain.node_market(), seller))
        return
    if not Web3.is_address(seller):
        raise typer.BadParameter("expected a seller address or a node id")
    show(seller_summary(chain.market() if through_market else chain, Web3.to_checksum_address(seller)))


DO_NOT_ASSUME = "do not assume that it was paid, delivered or refunded"
NO_RECORD = "no record of this order in this folder, so its result cannot be fetched from here"


def _about(saved: SavedAnswer | None) -> str:
    """One line about the copy in the buyer's own record."""
    if saved is None:
        return "no answer is stored on this computer"
    if not saved.viewable:
        return f"an answer is stored on this computer, but {saved.trouble()}"
    return f"an answer received earlier is stored on this computer: `{saved.command}` shows it without any network"


def _options(service: BuyerService, order_id: str, erased: bool = False) -> str:
    """Where a troubled order stands and what the buyer can do. Nothing is decided for them.

    `erased`: the seller just said that the result is gone, so asking again is pointless.
    """
    try:
        record, problem = service.load(order_id), None
    except UnusableRecord as error:
        record, problem = None, str(error)
    except BuyerError:
        record, problem = None, NO_RECORD
    answer = SavedAnswer.of(record)
    saved = _about(answer) if erased or answer else None
    if erased:
        saved = f"the seller has erased the result and cannot send it again; {saved}"
    try:
        order = service.order(order_id)
        chain_time = service.chain.block_time()
        yours = order.state == "None" or order.buyer == service.address
        advice = advise(order, chain_time, record is not None and not erased, yours)
        advice.notes[:0] = [line for line in (problem, saved) if line]
        return as_text(order_id, order, chain_time, advice)
    except (ChainError, *UNREACHABLE):
        return (f"the state of order {order_id} is unknown: test chain unreachable. Do not assume that it was paid,"
                f" delivered or refunded; `buyer status {order_id}` shows it later"
                + (f"\n  {saved}" if saved else ""))


def _deliver(service: BuyerService, purchase, wait: float, *, resume: bool = False, agreed: float | None = None) -> None:
    start = time.monotonic()
    try:
        verdict = service.collect(purchase, wait)
    except (BuyerError, ProtocolError, ConnectionError) as error:
        erased = isinstance(error, ProviderRefused) and error.code == "erased"
        typer.echo(f"error: {error}\n{_options(service, purchase.order_id, erased)}", err=True)
        raise typer.Exit(1) from None
    elapsed = time.monotonic() - start
    if not verdict.ok:  # what failed the checks is not what was bought, so it is not shown
        typer.echo("consistency checks: FAILED: " + "; ".join(verdict.problems))
        typer.echo("the answer that was just received is not shown. Nothing was confirmed; the decision is yours")
        typer.echo(_options(service, purchase.order_id))
        raise typer.Exit(3)
    receipt = purchase.delivery.receipt
    typer.echo(f"\n--- result ---\n{purchase.delivery.output}\n--------------")
    typer.echo(f"usage reported by provider: {receipt.promptTokens} in, {receipt.completionTokens} out")
    typer.echo("consistency checks: passed")
    typer.echo(verdict.note)
    show({"fetch_seconds" if resume else "collect_seconds": round(elapsed, 6),
          "effective_reported_output_tokens_per_s": (
              round(receipt.completionTokens / elapsed, 3) if elapsed > 0 and not resume else None),
          "ttft_ms": None, "decode_tokens_per_s": None,
          "measurement": "includes retries and verification, non-streaming" if not resume else "retrieval only",
          **({} if resume else {
              "measured_by_you": {
                  "waited_for_a_slot_s": round(purchase.busy_seconds, 3), "inference_s": None,
                  "end_to_end_s": agreed and round(start + elapsed - agreed, 3), "samples": 1},
              "reported_by_seller": service.seller_times(purchase),
              "measured_at": moment(int(time.time())),
              "why_unknown": "ttft_ms needs a streaming answer; only the seller sees when inference begins and ends"})})


@buyer.command("buy")
def buyer_buy(
    url: str,
    max_spend: Annotated[int, typer.Option(help="Spending limit in base units of the simulated USDC.")],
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
    text = prompt_file.read_text(encoding="utf-8-sig") if prompt_file else prompt
    service = _buyer(rpc, deployment, home)
    offer = service.request_offer(url, max_spend, seller, weights)
    info = service.info(url)
    can_reserve = compat.agree(info, "reservation") is not None
    if not can_reserve:
        typer.echo("this seller runs an earlier version and cannot reserve a slot: a paid order may have to wait")
    _purchase(service, url, offer, text, max_tokens, temperature, seed, yes, wait, reserve=can_reserve,
              schedule=comparison.schedule(info, int(time.time())))


def _purchase(service, url, offer, text, max_tokens, temperature, seed, yes, wait, *, entry=None, priced=None, reserve=True, instead_of=None, **costs) -> None:
    """From an offer that was checked to the end of the order: show it, ask, pay, receive, ask again."""
    show({"seller": offer.quote.seller, "price": offer.quote.amount, "terms": offer.terms.model_dump(),
          "deliver_within_s": offer.quote.deliveryWindow, "review_within_s": offer.quote.reviewWindow,
          "max_output_tokens_requested": max_tokens, "in_a_dispute": losslimit.compare(service.home, offer.quote), **costs})
    service.require_loss_limit(offer.quote)
    typer.echo(LIMITS + " The provider can read your prompt.")
    if not yes:
        typer.confirm(f"Lock {offer.quote.amount} base units of the simulated USDC?", abort=True)
    agreed = time.monotonic()
    recheck = (lambda: trading.recheck(service, entry, offer, priced)) if entry else None
    guard = (lambda new: failover.guard(service.chain, service.home, text, offer.quote.seller, new, instead_of)) if entry else None
    purchase = service.fund(url, offer, text, max_tokens, round(temperature * 1000), seed,
                            before_payment=recheck, reserve=reserve, guard=guard, instead_of=instead_of)
    typer.echo(f"order {purchase.order_id}\nfunded in {purchase.fund_tx}")
    _deliver(service, purchase, wait, agreed=agreed)
    if yes or typer.confirm("Confirm delivery and pay the seller?"):
        typer.echo(f"settled in {_send(service, 'confirm', purchase.order_id)}")
    else:
        typer.echo("Not confirmed. " + _options(service, purchase.order_id))


@buyer.command("limit")
def buyer_limit(
    most: Annotated[int | None, typer.Option(min=0, help="Most that one order may cost you in a dispute, in base units of the simulated USDC.")] = None,
    if_i_object: Annotated[bool, typer.Option("--if-i-object", help="With --most: count only what is lost although you object in time."
                                              " Without it, what is lost if you say nothing counts, too.")] = False,
    none: Annotated[bool, typer.Option("--none", help="Take the limit away.")] = False,
    home: Home = BUYER_HOME,
):
    """Show or set what one order may cost you at most because of what the seller says about it. Larger ones are refused
    before anything is paid, whatever program orders from this folder. Orders that are paid already stay as they are.

    It is a limit for the split of the money. It says nothing about the model or the quality of an answer."""
    if none and (most is not None or if_i_object) or if_i_object and most is None:
        raise typer.BadParameter("give --most N, with or without --if-i-object, or --none, or nothing to look")
    if none:
        losslimit.save(home, None)
    elif most is not None:
        load_or_create_key(home)  # as every order does. The folder must be one of a buyer, or a new one
        losslimit.save(home, BuyerLimit(most, not if_i_object))
    show(losslimit.view(home))


@buyer.command("release")
def buyer_release(order_id: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """Give back the slot reserved for an order that you will not pay, for example after a crash."""
    service = _buyer(rpc, deployment, home, "require", order_id)
    if (state := service.order(order_id).state) != "None":
        raise BuyerError(f"the order is {state}, not unpaid; the reservation was left alone")
    service.release(service.load(order_id).url, order_id)
    typer.echo("released; nothing was paid. A new purchase needs a new quote")


@buyer.command("fetch")
def buyer_fetch(order_id: str, wait: float = 300, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """Resume an order after a disconnect. Never pays or runs it twice."""
    service = _buyer(rpc, deployment, home, "require", order_id)
    _deliver(service, service.load(order_id), wait, resume=True)


def _send(service: BuyerService, action: str, order_id: str) -> str:
    try:
        return service.close(action, order_id)
    except ChainError as error:
        typer.echo(f"error: {error}\n{_options(service, order_id)}", err=True)
        raise typer.Exit(1) from None


def _close(action: str):
    def command(order_id: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
        typer.echo(f"{action}: {_send(_buyer(rpc, deployment, home, 'require', order_id), action, order_id)}")

    return command


buyer.command("confirm", help="Accept the delivery and pay the seller.")(_close("confirm"))
buyer.command("reject", help="Refuse the delivery: half back to you, half to the seller.")(_close("reject"))
buyer.command("refund", help="Take the money back after a missed delivery deadline.")(_close("refund"))


@buyer.command("reconcile")
def buyer_reconcile(
    settle: Annotated[bool, typer.Option("--settle", help="Take back what is paid and overdue, also for orders missing here.")] = False,
    accept: Annotated[bool, typer.Option("--accept", help="You have read the report: buy again although paid orders are missing here.")] = False,
    everything: Everything = False, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """Compare every order in this folder with the test chain. Only reads, unless --settle or --accept is given.

    Never confirms, rejects or pays anything. Exit code 1 if anything is unknown."""
    if settle and accept:
        raise typer.BadParameter("--settle or --accept, one at a time")
    if settle or accept:
        chain = _buyer(rpc, deployment, home, "require").chain
        show(reconcile.accept_buyer(home, chain) if accept else {"taken_back": reconcile.settle_buyer(chain, chain.account.address)})
        return
    _compare(reconcile.buyer, rpc, deployment, home, everything)


@buyer.command("orders")
def buyer_orders(
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
    offline: Annotated[bool, typer.Option("--offline", help="Only list what is stored here; no network.")] = False,
):
    """Orders of this buyer with their on-chain state; with --offline, the records on this computer instead.

    Only reads, and needs no key. Exit code 1 if any order could not be verified, as with `buyer status`."""
    if offline:
        view, code = _stored_orders(home)
        typer.echo(_plain_json(view))
        raise typer.Exit(code)
    try:
        service = _buyer(rpc, deployment, home, "without")
    except (ChainError, *UNREACHABLE, ValueError, TypeError) as error:
        typer.echo(f"error: {_unreadable(error)}\n`buyer orders --offline` lists the records without the chain", err=True)
        raise typer.Exit(1) from None
    if recorded_orders(service.home) is None and existing_address(service.home) is None:
        raise BuyerError(f"neither order records nor a test key in {service.home}; is --home right? Nothing was created")
    entries = [_listed(service, order_id) for order_id in service.list_ids()]
    typer.echo(_plain_json(entries))
    if existing_address(service.home) is None:
        typer.echo("no test key in this folder: its orders can be read, but nothing can be done with them", err=True)
    if any(entry.get("verified") is False for entry in entries):
        raise typer.Exit(1)


def _listed(service: BuyerService, order_id: str) -> dict:
    """What the chain says about one order. Further fields only if something is wrong with it."""
    purchase, problem, _ = _own_record(service.home, order_id)
    try:
        chain = _contract_of(service.chain, order_id, purchase)
        order = chain.order(order_id)
        reason = _not_known(order, purchase, chain.deployment.escrow)
    except (ChainError, *UNREACHABLE, ValueError, TypeError) as error:
        reason = _unreadable(error)
    if reason is None:
        return {"order": order_id, "state": order.state, "amount": order.amount,
                **({"verified": True, "problem": problem} if problem else {})}
    return {"order": order_id, "state": None, "amount": purchase and purchase.offer.quote.amount, "verified": False,
            "problem": "; ".join(filter(None, (f"cannot be verified: {reason}", problem, DO_NOT_ASSUME)))}


def _own_record(home: Path, order_id: str) -> tuple[Purchase | None, str | None, str]:
    """The record if it can be used, otherwise what is wrong with it; and its status in one word."""
    try:
        purchase = stored_purchase(home, order_id)
    except UnusableRecord as error:  # what the chain says is still worth showing
        return None, str(error), "unusable"
    return (purchase, None, "ok") if purchase else (None, NO_RECORD, "missing")


def _unreadable(error: Exception) -> str:
    if isinstance(error, ChainError):
        return str(error)
    if isinstance(error, UNREACHABLE):  # includes a missing deployment file
        return "the test chain or the file with its contract addresses cannot be read"
    return "the file with the contract addresses is damaged"


def _not_known(order: Order, purchase: Purchase | None, escrow: str) -> str | None:
    """Why the chain's "no such order" says nothing about this one; None if the answer can be relied on."""
    if order.state != "None":
        return None
    if purchase is None:
        return "the test chain does not know this order either"
    if purchase.offer.escrow != escrow:
        return "the order was made with another escrow contract than the configured one"
    if purchase.fund_tx is not None:
        return "a payment is recorded here, but this test chain does not know it; probably another or a new chain"
    return None


def _stored_orders(home: Path) -> tuple[dict, int]:
    """One entry per order record, whatever is wrong with others. Needs no key and no deployment file."""
    view = {"offline": True, "folder_found": False, "orders": [], "other_files": 0, "notes": []}
    found = recorded_orders(home)
    if found is None:
        view["notes"].append("there is no folder with order records here; is --home right?")
        return view, 1
    ids, view["other_files"] = found
    view["folder_found"] = True
    for order_id in ids:
        entry = {"order": order_id, "record_status": "ok", "result_received": None, "viewable": False, "command": None}
        try:
            purchase = stored_purchase(home, order_id)
        except UnusableRecord as error:
            entry.update(record_status="unusable", problem=str(error))
        else:
            if purchase is None:  # removed since the folder was listed
                continue
            entry["result_received"] = purchase.delivery is not None
            if saved := SavedAnswer.of(purchase):
                entry.update(viewable=saved.viewable, command=saved.command)
        view["orders"].append(entry)
    view["notes"].append("only files on this computer were read: this does not say whether an order was paid, delivered"
                         " or settled; `buyer status ORDER_ID` asks the chain")
    if view["other_files"]:
        view["notes"].append("other files in the folder were ignored; a record must be named ORDER_ID.json")
    if home != BUYER_HOME and view["orders"]:
        view["notes"].append("add the same --home to the commands shown")
    return view, 0


@buyer.command("result")
def buyer_result(
    order_id: str,
    show_output: Annotated[bool, typer.Option("--show", help="Print the answer itself, too.")] = False,
    home: Home = BUYER_HOME,
):
    """The answer already stored on this computer. Reads one local file; uses no network, not even the chain."""
    view, code = _stored_result(order_id, show_output, home)
    typer.echo(_plain_json(view))
    raise typer.Exit(code)


def _stored_result(order_id: str, show_output: bool, home: Path) -> tuple[dict, int]:
    """Exit codes as for `buyer fetch`: 1 if there is no answer to look at, 3 if it does not pass the checks."""
    view = {"order": order_id, "record_status": "ok", "result_received": None, "locally_consistent": None,
            "problems": [], "checks_when_received": None, "viewable": False, "chain_verified": False, "usage_reported_by_seller": None,
            "meaning": None, "notes": []}
    try:
        purchase = stored_purchase(home, order_id)
    except UnusableRecord as error:
        view.update(record_status="unusable", meaning=str(error))
        return view, 1
    if purchase is None:
        view.update(record_status="missing", meaning="no record of this order in this folder")
        return view, 1
    view["result_received"] = purchase.delivery is not None
    if purchase.delivery is None:
        view.update(meaning="no answer is stored on this computer",
                    notes=[f"`buyer status {order_id}` shows whether it can still be fetched from the seller"])
        return view, 1
    receipt, saved = purchase.delivery.receipt, SavedAnswer.of(purchase)
    view.update(saved.fields(), problems=saved.problems)
    if not saved.viewable:
        view.update(meaning=f"an answer is stored, but {saved.trouble()}, so it is not shown")
        return view, 3
    view.update(
        usage_reported_by_seller={"prompt": receipt.promptTokens, "completion": receipt.completionTokens},
        meaning="an answer is stored, and it is the one the seller signed for this order and request",
        notes=["the chain was not asked: neither the seller's commitment there nor any payment is verified here;"
               f" `buyer status {order_id}` asks for the state of the order", NOT_PROOF],
    )
    if show_output:
        view["output"] = purchase.delivery.output
    else:
        view["notes"].insert(0, "add --show to print the answer")
    return view, 0


def _plain_json(value) -> str:
    """JSON in which nothing can steer the terminal or reorder the text, and nothing is lost on the way out."""
    encoding = sys.stdout.encoding or "utf-8"

    def plain(character: str) -> str:
        if character == "\n":  # layout; line breaks inside strings are escaped already
            return character
        safe = unicodedata.category(character) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")
        try:
            character.encode(encoding)
        except UnicodeEncodeError:
            safe = False
        return character if safe else json.dumps(character)[1:-1]

    return "".join(map(plain, json.dumps(value, indent=2, ensure_ascii=False)))


@buyer.command("status")
def buyer_status(order_id: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """One order: amount, state, deadlines and what you can do next. Only reads; asks neither seller nor model."""
    view = _status(order_id, rpc, deployment, home)
    show(view)
    if not view["verified"]:
        raise typer.Exit(1)


def _status(order_id: str, rpc: str, deployment: Path, home: Path) -> dict:
    """`verified` is true only if the test chain knows the order. Without that, only what is recorded is shown."""
    purchase, problem, record_status = _own_record(home, order_id)
    mine = existing_address(home)
    quote = purchase and purchase.offer.quote
    view = {
        "order": order_id, "verified": False, "state": None, "amount": quote and quote.amount, "chain_time": None,
        "deadlines": {}, "meaning": None, "next_steps": [], "later_steps": [], "notes": [],
        "record_status": record_status,
        "local_record": purchase and {
            "payment_noted": purchase.fund_tx is not None, "result_received": purchase.delivery is not None},
        "local_result": None,
    }
    if saved := SavedAnswer.of(purchase):
        view["local_result"] = {**saved.fields(), "command": saved.command}
        view["notes"].append(_about(saved))
    if problem:
        view["notes"].append(problem)
    try:
        chain = _contract_of(Chain(rpc, Deployment.load(deployment)), order_id, purchase)
        order = chain.order(order_id)
        chain_time = chain.block_time()
    except (ChainError, *UNREACHABLE, ValueError, TypeError) as error:
        problem = _unreadable(error)
    else:
        view["chain_time"] = {"unix": chain_time, "local": moment(chain_time)}
        problem = _describe(view, order, chain_time, purchase, mine, chain.deployment.escrow)
    if problem:
        view["meaning"] = f"cannot be verified: {problem}"
        view["notes"].append(DO_NOT_ASSUME)
    return view


def _describe(view: dict, order: Order, chain_time: int, purchase, mine: str | None, escrow: str) -> str | None:
    """Fill in what the chain says. Returns why that says nothing about this order, if so."""
    if reason := _not_known(order, purchase, escrow):
        return reason
    if order.state == "None":
        pay_by = purchase.offer.quote.expiresAt
        late = passed(pay_by, chain_time)
        view.update(verified=True, state="None", deadlines={"payment": deadline_view(pay_by, chain_time)},
                    meaning="not paid: this test chain has no payment for it"
                            + (", and the quote has expired" if late else ""))
        view["notes"].append("nothing is locked; a new purchase needs a new quote" if late else
                             "nothing is locked; a purchase that is still running may pay until the payment deadline")
        return None
    advice = advise(order, chain_time, purchase is not None, order.buyer == mine if mine else None)
    view.update(
        verified=True, state=order.state, amount=order.amount, meaning=advice.meaning,
        deadlines={name: deadline_view(at, chain_time) for name, at in deadlines(order).items()},
    )
    for key, steps in (("next_steps", advice.now), ("later_steps", advice.later)):
        view[key] = [{"command": f"{command} {view['order']}", "effect": effect} for command, effect in steps]
    view["notes"] += advice.notes
    return None


@buyer.command("speaks")
def buyer_speaks(url: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """What this seller can do, in which versions, and what both sides know. Asks for no quote and pays nothing."""
    show(compat.describe(_buyer(rpc, deployment, home, "without").info(url)))


# -- versions ---------------------------------------------------------------------------------------
Folder = Annotated[Path, typer.Argument(help="Private folder of the seller or the buyer, for example .peercompute/provider.")]


def _owned(rpc: str, deployment: Path, home: Path) -> Chain:
    if existing_address(home) is None:
        raise ValueError(f"no test key in {home}")
    return Chain(rpc, Deployment.load(deployment), load_or_create_key(home))


@upgrade_cli.command("check")
def upgrade_check(home: Folder, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Orders and money in this folder as the contracts tell it, and how far an upgrade is. Changes nothing."""
    said, now = upgrade.journal(home), upgrade.account(home, _owned(rpc, deployment, home))
    show({"upgrade": said and said["step"], **upgrade.counts(now), "money": now["sums"], "block": now["block"]})


@upgrade_cli.command("run")
def upgrade_run(home: Folder, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Back up, rehearse on a copy, take over, compare. After an interruption the same command goes on."""
    show(upgrade.run(home, _owned(rpc, deployment, home), deployment))


@upgrade_cli.command("rollback")
def upgrade_rollback(
    home: Folder, out: Annotated[Path, typer.Argument(help="Where to write the deployment file for the earlier version.")],
    format: Annotated[int, typer.Option(help="Format of that file: 3 for 709e59c, 4 for af4d387, 5 for ca8bd23, see the documentation.")] = 4,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT,
):
    """Get the folder ready for an earlier version. Keeps every order; refused while one is open that it cannot finish."""
    show(upgrade.rollback(home, _owned(rpc, deployment, home), deployment, format, out))


@upgrade_cli.command("restore")
def upgrade_restore(home: Folder, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Bring back the database of a seller from the backup. Only if it is damaged or gone."""
    show(upgrade.restore(home, _owned(rpc, deployment, home)))


@upgrade_cli.command("forget")
def upgrade_forget(home: Folder, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Delete the backups, which may hold questions and answers. Only once all orders are finished."""
    show({"deleted": upgrade.forget(home, _owned(rpc, deployment, home))})


@upgrade_cli.command("deployment")
def upgrade_deployment(
    out: Path, format: Annotated[int, typer.Option(help="3 for 709e59c, 4 for af4d387, 5 for ca8bd23, see the documentation.")] = 4,
    deployment: Deployed = DEPLOYMENT,
):
    """Write the contract addresses for a program of an earlier version, which refuses fields it does not know."""
    if out.exists() or format not in FORMATS:
        raise ValueError(f"{out} exists already" if out.exists() else f"formats are {min(FORMATS)} to {max(FORMATS)}")
    Deployment.load(deployment).save(out, format)
    typer.echo(f"written to {out}, format {format}")


# -- market -----------------------------------------------------------------------------------------
ServiceName = Annotated[str, typer.Argument(help="Name of the service: a to z, 0 to 9 and -.")]
Lifetime = Annotated[int, typer.Option(min=60, max=30 * 86400 - 60, help="Seconds until the listing expires.")]
FOUND_ONLY = "listings are unverified claims and only help to find a seller; a purchase checks the seller's signed quote"


def _market(rpc: str, deployment: Path, home: Path | None = None, key: bool = False) -> MarketChain:
    return Chain(rpc, Deployment.load(deployment), load_or_create_key(home) if key else None).market()


Verifiers = Annotated[Path | None, typer.Option(
    "--verifiers", envvar="PEERCOMPUTE_VERIFIERS", help="File naming the World ID verifiers you trust.")]
ORDERING = (
    "sellers that do not fit your filters or take no orders are left out; then nodes whose operator is certified by a"
    " verifier you trust come first; within each group the highest score, then the lowest total price"
)


EvidenceFiles = Annotated[list[Path] | None, typer.Option(
    "--evidence", help="File with statements of a meter; needs --verifiers with the meters you trust. Repeatable.")]


def _evidence(files: list[Path] | None, verifiers: Path | None) -> list[metering.Evidence]:
    if files and not verifiers:
        raise typer.BadParameter("--evidence needs --verifiers: a file naming the meters you trust")
    return [metering.Evidence.load(path) for path in files or ()]


def _reviewers(verifiers: Path | None) -> list[str]:
    return worldid.Trust.load(verifiers).reviewers if verifiers else []


def _checked(chain: MarketChain, verifiers: Path | None) -> dict[str, worldid.Certification]:
    if verifiers is None or not chain.deployment.node_market:
        return {}
    return worldid.certifications(chain.node_market(), worldid.Trust.load(verifiers))


def _valid(checked: dict[str, worldid.Certification]) -> set[str]:
    return {node for node, found in checked.items() if found.status == "certified"}


NOT_CHECKED = {"status": "not certified", "meaning": "optional; such a node can be used like any other"}


@market.command("register")
def market_register(config: Path, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME):
    """Publish the [node] section of a configuration: a lasting node id and the hardware you declare.

    Repeat it after every change; earlier versions remain visible. Existing listings must then be published again."""
    chain = _market(rpc, deployment, home, key=True).node_market()
    show(nodes.register(chain, ProviderConfig.load(config)))


@market.command("node")
def market_node(node: str, verifiers: Verifiers = None, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """One node: declared configurations with the time each applied, certification, and how its orders ended."""
    chain = _market(rpc, deployment).node_market()
    versions = nodes.read_nodes(chain).get(node)
    if versions is None:
        raise BuyerError("no such node")
    checked, record = _checked(chain, verifiers).get(node), comparison.History(chain, chain.height(), _reviewers(verifiers))
    typer.echo(_plain_json({
        "node": node, "seller": versions[0].seller, "operator_check": checked.view() if checked else NOT_CHECKED,
        "configurations": [
            {"version": v.version, "pool": v.pool, "from": moment(v.since), "until": v.until and moment(v.until),
             "declared_hardware": v.hardware and v.hardware.model_dump(exclude={"version"})} for v in versions],
        "record": {"this_node": record.record(node),
                   "whole_seller": record.record(versions[0].seller, settled=False)},
        "adverse_events": [{"block": b, "log_index": i, "state": s} for b, i, s in sorted(record.events[node])],
        "notice": "hardware is declared by the seller and not verified; orders without a node count for the seller only",
    }))


@market.command("certify-request")
def market_certify_request(
    config: Path, verifier: Annotated[str, typer.Option(help="Address of the verifier's service.")],
    out: Annotated[Path, typer.Option(help="Private file for the request.")],
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME,
):
    """Optional World ID check, step 1: ask a verifier for a challenge about your node."""
    chain = _market(rpc, deployment, home, key=True).node_market()
    node = nodes.current_binding(chain, ProviderConfig.load(config)).node
    request = _asker(chain, home)._call("POST", check_url(verifier) + "/v0/challenges", {"node": node})
    message = worldid.message_of(request, chain)
    write_private(out, json.dumps(request, indent=2))
    typer.echo(worldid.SIMULATED if message.environment == 1 else "real World ID request")
    typer.echo(f"valid until {moment(request['expires_at'])}; saved in {out}")


@market.command("certify-submit")
def market_certify_submit(
    request: Path, result: Path, verifier: Annotated[str, typer.Option(help="Address of the verifier's service.")],
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME,
):
    """Step 2: sign the challenge with the seller's key and hand in the result that World ID gave for it."""
    chain = _market(rpc, deployment, home, key=True).node_market()
    message = worldid.message_of(json.loads(request.read_text(encoding="utf-8")), chain)
    body = {"nonce": message.nonce, "signature": sign(message, chain.deployment.attestations, chain.account),
            "result": json.loads(result.read_text(encoding="utf-8"))}
    show(_asker(chain, home)._call("POST", check_url(verifier) + "/v0/certifications", body, timeout=60))


# -- verifier ---------------------------------------------------------------------------------------
VERIFIER_HOME = Path(".peercompute/verifier")


@verifier_cli.command("address")
def verifier_address(home: Home = VERIFIER_HOME):
    """This verifier's test address, which buyers have to name to trust it."""
    typer.echo(load_or_create_key(home).address)


def _verifier(config: Path, rpc: str, deployment: Path, home: Path) -> worldid.VerifierService:
    chain = _market(rpc, deployment, home, key=True).node_market()
    return worldid.VerifierService(worldid.VerifierConfig.load(config), chain, home)


@verifier_cli.command("run")
def verifier_run(config: Path, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = VERIFIER_HOME):
    """Answer sellers on 127.0.0.1 until Ctrl+C."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    service = _verifier(config, rpc, deployment, home)
    environment, port = service.config.environment, service.config.port
    typer.echo(f"verifier {service.address}, environment {environment}, http://127.0.0.1:{port}")
    if environment == "test":
        typer.echo(worldid.SIMULATED)
    try:
        uvicorn.run(worldid.verifier_app(service), host="127.0.0.1", port=port, access_log=False)
    finally:
        service.close()


@verifier_cli.command("revoke")
def verifier_revoke(config: Path, node: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = VERIFIER_HOME):
    """Take back what this verifier said about a node. Stop `verifier run` first."""
    service = _verifier(config, rpc, deployment, home)
    try:
        typer.echo(f"revoked in {service.revoke(node)}")
    finally:
        service.close()


@verifier_cli.command("simulate")
def verifier_simulate(
    request: Path, person: Annotated[str, typer.Option(help="Any made-up name; never a real one.")],
    out: Annotated[Path, typer.Option(help="Private file for the result.")], home: Home = VERIFIER_HOME,
):
    """TEST ONLY: stand in for the World ID app. Works only for the test verifier with this same folder."""
    asked = json.loads(request.read_text(encoding="utf-8"))
    if asked.get("environment") != "test":
        raise BuyerError("this request is for a real check, which cannot be simulated")
    if existing_address(home) is None:
        raise BuyerError(f"no verifier in {home}")
    write_private(out, json.dumps(worldid.simulator(home).prove(asked, person)))
    typer.echo(worldid.SIMULATED)


# -- meter ------------------------------------------------------------------------------------------
METER_HOME = Path(".peercompute/meter")


@meter_cli.command("address")
def meter_address(home: Home = METER_HOME):
    """This meter's test address, which buyers have to name to trust it."""
    typer.echo(load_or_create_key(home).address)


@meter_cli.command("simulate")
def meter_simulate(
    node: str,
    times: Annotated[float, typer.Option(min=0, max=100, help="Output as a multiple of the conservative capacity.")],
    out: Annotated[Path, typer.Option(help="New file for the statements.")],
    hours: Annotated[int, typer.Option(min=1, max=24, help="For how many of the last complete hours.")] = 3,
    ceiling: Annotated[list[int] | None, typer.Option(min=1, max=10**6, help="Tokens per second of one model of the pool;"
                                                      " once for each, for hardware with several models.")] = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = METER_HOME,
):
    """TEST ONLY: make up what a meter would have found for the pool of a node. Nothing is measured."""
    chain = _market(rpc, deployment).node_market()
    block = chain.height()
    versions = nodes.read_nodes(chain, block).get(node)
    if versions is None:
        raise BuyerError("no such node")
    made = metering.simulate(trading.pool_configs(chain, block), versions[-1].pool, times, hours, chain.block_time(),
                             chain.deployment.nodes, load_or_create_key(home), tuple(ceiling or ()))
    with out.open("x", encoding="utf-8", newline="\n") as file:
        file.write(made.model_dump_json())
    typer.echo(metering.SIMULATED)


@market.command("publish")
def market_publish(
    config: Path, name: ServiceName, lifetime: Lifetime = 86400,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME,
):
    """List what a provider configuration offers, or replace the listing of that name. Public on the test chain."""
    chain, settings = _market(rpc, deployment, home, key=True), ProviderConfig.load(config)
    if settings.node:
        chain = chain.node_market()
    listing = trading.listing_from(settings, name, chain)
    typer.echo(_plain_json(trading.publish(chain, listing, lifetime)))


@market.command("renew")
def market_renew(
    name: ServiceName, lifetime: Lifetime = 86400,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME,
):
    """Give a listing, expired or not, more time without changing what it says."""
    chain = _market(rpc, deployment, home, key=True)
    entry = trading.own_listing(chain, name)
    if entry.listing is None:
        raise BuyerError(f"the listing is {entry.state}; use `market publish`")
    typer.echo(_plain_json(trading.publish(chain, entry.listing, lifetime)))


@market.command("withdraw")
def market_withdraw(name: ServiceName, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME):
    """Take a listing off the market. Quotes already signed stay valid; `provider pause` stops those, too."""
    chain = _market(rpc, deployment, home, key=True)
    entry = trading.own_listing(chain, name)
    if entry.state == "withdrawn":
        raise BuyerError("the listing is withdrawn already")
    show({"withdrawn": name, "revision": entry.revision + 1, "tx": chain.withdraw(entry.service, entry.revision + 1)})


@market.command("list")
def market_list(
    model: Annotated[str, typer.Option(help="Only models whose name contains this.")] = "",
    max_price: Annotated[int | None, typer.Option(help="Only up to this price in base units.")] = None,
    seller: Annotated[str | None, typer.Option(help="Only this seller address.")] = None,
    available: Annotated[bool, typer.Option("--available/--unchecked", help="Ask the sellers and leave out those"
                                            " that take no orders, or show all without asking.")] = True,
    verifiers: Verifiers = None, evidence: EvidenceFiles = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT,
):
    """Current listings. Needs no key, places no order and takes no place with a seller.

    Nodes certified by a verifier you trust come first, then the best score, then the lowest price. You choose; nothing is bought."""
    files, chain = _evidence(evidence, verifiers), _market(rpc, deployment)
    entries, replaced = trading.read_board(chain)
    checked, block = _checked(chain, verifiers), chain.height()
    valid, record = _valid(checked), comparison.History(chain, block, _reviewers(verifiers), files)
    bound = chain.node_market() if chain.deployment.node_market else None
    capacity = comparison.Capacity(bound, block, record.time, files=files,
                                   trust=worldid.Trust.load(verifiers) if verifiers else None)
    active = trading.choose(entries)
    scores = {e.ref: record.score(e, e.node in valid, capacity.factor(e.node)) for e in active}
    found = trading.choose(entries, model, max_price, seller, valid, scores)
    known, now = capacity.known, [None] * len(found)
    if available:
        now = trading.availabilities(_asker(chain), found)
    ignored = {state: sum(e.state == state for e in entries) for state in ("expired", "withdrawn", "invalid")}
    typer.echo(_plain_json({
        "listings": [
            {"listing": e.ref, "revision": e.revision, "price": e.price, "pricing": trading.price_view(e), "capacity": e.listing.capacity,
             **({"now": state} if state else {}), "expires_at": moment(e.expires_at), "url": e.listing.url,
             "terms": e.listing.terms.model_dump(), **_trust_view(e, checked, record, known, capacity)}
            for e, state in zip(found, now, strict=True) if state in (None, "available")
        ],
        "not_taking_orders": [{"listing": e.ref, "now": state} for e, state in zip(found, now, strict=True)
                              if state not in (None, "available")],
        "without_a_price": [e.ref for e in entries if e.state == "active" and e.price is None],
        "why_no_price": {e.ref: trading.price_view(e)["status"] for e in entries if e.state == "active" and e.price is None},
        "ignored": {**ignored, "replaced_revisions": replaced},
        "evidence": capacity.account,
        "ordering": ORDERING,
        "notice": FOUND_ONLY,
    }))


def _write_new(path: Path, evidence: metering.Evidence) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as file:
        file.write(evidence.model_dump_json())


@meter_cli.command("correct")
def meter_correct(
    files: Annotated[list[Path], typer.Argument(help="Files with statements of this meter.")],
    reason: Annotated[int, typer.Option(min=1, max=len(metering.CORRECTIONS), help="; ".join(f"{k}: {v}" for k, v in metering.CORRECTIONS.items()))],
    out: Annotated[Path, typer.Option(help="New file with the old statements and the corrections.")],
    hour: Annotated[int | None, typer.Option(help="Only the statements about this hour (Unix time).")] = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = METER_HOME,
):
    """Take back wrong statements. The originals stay in the file; buyers who read it no longer count them."""
    chain = _market(rpc, deployment).node_market()
    made = metering.correct([metering.Evidence.load(f) for f in files], reason, chain.block_time(), chain.deployment.nodes,
                            load_or_create_key(home), hour)
    _write_new(out, made)
    typer.echo(f"{len(made.corrections)} corrections; no statement was removed")


@market.command("review")
def market_review(listing: str, verifiers: Verifiers = None, evidence: EvidenceFiles = None,
                  rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Why a listing has its score: history, trades between the same addresses, measurements, corrections, objections.

    Shows ranges and periods, no buyers and no orders. It never decides that somebody cheated."""
    files = _evidence(evidence, verifiers)
    typer.echo(_plain_json(reviewing.review(_market(rpc, deployment), listing, evidence=files,
                                            trust=worldid.Trust.load(verifiers) if verifiers else None)))


@market.command("object")
def market_object(
    reason: Annotated[int, typer.Option(min=1, max=len(metering.OBJECTIONS), help="; ".join(f"{k}: {v}" for k, v in metering.OBJECTIONS.items()))],
    text_file: Annotated[Path, typer.Option(help="Your reasons. Only a salted digest is written into the new file.")],
    out: Annotated[Path, typer.Option(help="New file for buyers.")],
    evidence: Annotated[list[Path] | None, typer.Option(help="Object to what these files say about your pools.")] = None,
    order: Annotated[str | None, typer.Option(help="Object to the rejection of this order.")] = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME,
):
    """As a seller, put on record that you disagree. It changes no score and moves no money; the original stays."""
    if bool(evidence) == bool(order):
        raise typer.BadParameter("name either --evidence or --order")
    account, chain, text = load_or_create_key(home), _market(rpc, deployment), text_file.read_text(encoding="utf-8-sig")
    files = [metering.Evidence.load(f) for f in evidence or ()]
    if order:
        found = _contract_of(chain, order, None).order(order)
        if (found.state, found.seller) != ("Rejected", account.address):
            raise BuyerError("this is not a rejected order of yours")
    about = [order] if order else reviewing.statements_about(chain, files, account.address)
    if not about:
        raise BuyerError("these files say nothing about your pools")
    made, now = [], chain.block_time()
    for what in about:
        salt = new_salt()
        said = Objection(seller=account.address, kind=int(bool(order)), about=what, reason=reason,
                         text=salted_digest(salt, text), issuedAt=now)
        write_private(home / "objections" / f"{said.text}.json", json.dumps({"about": what, "salt": salt, "text": text}))
        made.append(metering.SignedObjection(objection=said, signature=sign(said, chain.deployment.market, account)))
    independence = tuple(i for f in files for i in f.independence)
    _write_new(out, metering.Evidence(
        version=3 if independence else 2, independence=independence, hours=tuple(h for f in files for h in f.hours), corrections=tuple(c for f in files for c in f.corrections),
        objections=(*(o for f in files for o in f.objections), *made)))
    typer.echo(f"{len(made)} objections. Your text and its salt stay in {home / 'objections'}")


@market.command("independent")
def market_independent(
    seller: str, customer: str, out: Annotated[Path, typer.Option(help="New file for buyers who trust you as a reviewer.")],
    evidence: Annotated[Path | None, typer.Option(help="Take over everything from this file.")] = None,
    take_back: Annotated[bool, typer.Option("--take-back", help="Say that they are not independent after all.")] = False,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = Path(".peercompute/reviewer"),
):
    """As a reviewer: a customer is independent of a seller although the chain shows business the other way round.

    Its orders then raise the score again, for readers who trust your address. The link and all statements stay visible."""
    if not all(is_address(a) for a in (seller, customer)):
        raise typer.BadParameter("name two addresses")
    _write_new(out, counterparties.state(_market(rpc, deployment), load_or_create_key(home), to_checksum_address(seller),
                                         to_checksum_address(customer), not take_back, evidence and metering.Evidence.load(evidence)))
    typer.echo("signed; nothing was removed")


def _trust_view(entry, checked: dict, record: comparison.History, known: dict,
                capacity: comparison.Capacity | None = None) -> dict:
    """Identity and performance side by side, never mixed into one."""
    found, node = checked.get(entry.node), None
    if entry.node:
        version = known[entry.node][-1]
        node = {"id": entry.node, "configuration": version.version, "pool": version.pool,
                "declared_hardware": version.hardware and version.hardware.model_dump(exclude={"version"})}
    first = found is not None and found.status == "certified"
    factor = capacity.factor(entry.node) if capacity else 1.0
    return {
        "node": node,
        "operator_check": found.view() if found else NOT_CHECKED,
        "listed_first": "its operator is certified by a verifier you trust" if first else None,
        # Of 100, neutral 47.5. Quality and time to the first token are not measured, so they count as neutral.
        "score": record.score(entry, first, factor) if record.of(entry)[0] or factor < 1 else None,
        **({"capacity_evidence": capacity.view(entry.node, record.score(entry, first))} if capacity else {}),
        "record": {"this_node": record.record(entry.node) if entry.node else None,
                   "whole_seller": record.record(entry.seller, settled=False)},
    }


def _asker(chain: MarketChain, home: Path = BUYER_HOME) -> BuyerService:
    """Listed sellers are on this computer, so no proxy from the environment may see or answer the request."""
    return BuyerService(chain, home, client=httpx.Client(timeout=30, follow_redirects=False, trust_env=False))


@market.command("compare")
def market_compare(
    model: str = "",
    max_price: Annotated[int | None, typer.Option(min=0, help="Base units of the simulated USDC.")] = None,
    probe: Annotated[bool, typer.Option("--probe", help="Ask listed local providers for current load.")] = False,
    demo: Annotated[bool, typer.Option("--demo", help="Use only synthetic examples without a chain.")] = False,
    html: Annotated[Path | None, typer.Option(help="Save a new, offline .html file.")] = None,
    verifiers: Verifiers = None, evidence: EvidenceFiles = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT,
):
    """Compare listings and seller histories. No keys, quotes, reservations or payments."""
    if html and html.suffix.lower() != ".html":
        raise typer.BadParameter("the output must be an .html file")
    if demo:
        if probe or verifiers or evidence:
            raise typer.BadParameter("the demo cannot be combined with --probe, --verifiers or --evidence")
        result = comparison.demo()
        result["rows"] = [r for r in result["rows"] if model.casefold() in r["model"].casefold()
                          and (max_price is None or r["price"] <= max_price)]
    else:
        files, chain = _evidence(evidence, verifiers), _market(rpc, deployment)
        service = _asker(chain) if probe else None
        try:
            result = comparison.compare(chain, service, model=model, max_price=max_price, evidence=files,
                                        trust=worldid.Trust.load(verifiers) if verifiers else None)
        finally:
            if service:
                service.http.close()
    if html is None:
        typer.echo(_plain_json(result))
    else:
        page = comparison.render(result)
        with html.open("x", encoding="utf-8", newline="\n") as file:
            file.write(page)
        typer.echo("Offline report saved. No funds were moved.")


@market.command("quote")
def market_quote(listing: str, verifiers: Verifiers = None, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """What an order would cost whom. An estimate: it signs nothing, pays nothing and takes no place."""
    chain = _market(rpc, deployment)
    entry = trading.find(trading.read_board(chain)[0], listing)
    known = nodes.read_nodes(chain.node_market()) if chain.deployment.node_market else {}
    chain = chain.settling(entry.listing.market)
    state, info, _ = comparison._probe(_asker(chain), entry)
    typer.echo(_plain_json({
        "listing": entry.ref, "revision": entry.revision, "now": state,
        "schedule": comparison.schedule(info, int(time.time())) if info else None,
        "pricing": trading.price_view(entry),
        "estimate": trading.costs(chain, entry.price) if entry.price else None, "terms": entry.listing.terms.model_dump(),
        "deliver_within_s": entry.listing.delivery_window, "review_within_s": entry.listing.review_window,
        **_trust_view(entry, _checked(chain, verifiers), comparison.History(chain, chain.height(), _reviewers(verifiers)), known),
        "notice": FOUND_ONLY,
        "buy_with": f"market buy {entry.ref} --revision {entry.revision} --max-spend {entry.price}" if entry.price else None,
    }))


@market.command("preview")
def market_preview(listing: str, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """The price of this hour, computed here from the chain, next to what the seller says. Only reads.

    Exit code 1 if the two differ."""
    chain = _market(rpc, deployment)
    entry = trading.find(trading.read_board(chain)[0], listing)
    mine, rule = trading.price_view(entry), entry.listing.pricing
    said = _asker(chain)._call("GET", f"{entry.listing.url}/v1/price", timeout=5) if rule else None
    same = rule is None or [said.get(k) for k in ("rule_digest", "period", "block", "block_hash", "price")] == [
        rule.digest(), entry.basis.period, entry.basis.block, entry.basis.block_hash,
        str(entry.price) if entry.price else None]
    typer.echo(_plain_json({"listing": entry.ref, "revision": entry.revision, "price": entry.price, "computed_here": mine,
                            "seller_says": said, "same": same, "notice": "no quote was asked for and nothing is reserved"}))
    if not same:
        raise typer.Exit(1)


@market.command("negotiate")
def market_negotiate(
    listing: Annotated[str, typer.Argument(help="SELLER/NAME as shown by `market list`.")],
    revision: Annotated[int, typer.Option(help="The revision you looked at.")],
    max_spend: Annotated[int, typer.Option(help="Never bid more than this. The seller learns your bids; the last one may reach this limit.")],
    start: Annotated[int | None, typer.Option(min=1, help="First bid; without it, 90% of the price of the hour.")] = None,
    rounds: Annotated[int, typer.Option(min=1, max=negotiation.ROUNDS)] = negotiation.ROUNDS,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """Agree on a lower price with the seller's program. Pays nothing: the result is a quote that is locked for a
    short time, and `market buy --locked` asks you before it is paid. Exit code 4 if there is no agreement."""
    chain = _market(rpc, deployment, home, key=True)
    entry = trading.at_revision(chain, listing, revision)
    chain = chain.settling(entry.listing.market)
    priced, steps = negotiation.negotiate(_asker(chain, home), entry, max_spend, Tape(chain), start, rounds)
    if priced is None:
        typer.echo(_plain_json({"agreed": False, "steps": steps, "paid": False}))
        raise typer.Exit(4)
    order_id, quote = negotiation.keep_lock(home, entry, priced, steps), priced.offer.quote
    typer.echo(_plain_json({
        "agreed": True, "order": order_id, "steps": steps, "price": quote.amount, "price_of_the_hour": priced.tag.listAmount, "paid": False,
        "locked_until": moment(quote.expiresAt), "costs": trading.costs(chain, quote.amount),
        "buy_with": f"market buy {entry.ref} --revision {entry.revision} --max-spend {quote.amount} --locked {order_id}"}))


@market.command("buy")
def market_buy(
    listing: Annotated[str, typer.Argument(help="SELLER/NAME as shown by `market list`.")],
    revision: Annotated[int, typer.Option(help="The revision you looked at. Any later change is refused.")],
    max_spend: Annotated[int, typer.Option(help="Spending limit in base units of the simulated USDC, fee included.")],
    prompt: Annotated[str, typer.Option(help="Prompt text. Visible in shell history; prefer --prompt-file.")] = "",
    prompt_file: Annotated[Path | None, typer.Option(help="Read the prompt from a file.")] = None,
    max_tokens: int = 256,
    temperature: Annotated[float, typer.Option(min=0, max=2)] = 0.0,
    seed: int = 0,
    instead_of: Annotated[str | None, typer.Option(help="The ended order that this one replaces, see `market switch`.")] = None,
    same_question: Annotated[bool, typer.Option("--same-question", help="With --instead-of: ask what that order asked.")] = False,
    locked: Annotated[str | None, typer.Option(help="Pay the price agreed on with `market negotiate`; its order id.")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask before paying or confirming.")] = False,
    wait: float = 300,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """Buy from exactly this listing. Never changes to another seller; other `buyer` commands work as usual after."""
    text = prompt_file.read_text(encoding="utf-8-sig") if prompt_file else prompt
    if same_question and (not instead_of or text):
        raise typer.BadParameter("--same-question needs --instead-of and no other prompt")
    chain, replaced = _market(rpc, deployment, home, key=True), {}
    if instead_of:
        old = failover.standing(chain, home, instead_of)
        if not old.ended:
            raise failover.Blocked(old.code, instead_of, old.wait)
        replaced = {"instead_of": {"order": old.order, "state": old.state, "seller": old.seller, "came_back": old.back}}
    if same_question:
        text = stored_purchase(home, instead_of).sent.prompt
    entry = trading.at_revision(chain, listing, revision)
    chain = chain.settling(entry.listing.market)
    service, priced = _asker(chain, home), None
    if locked:
        priced = negotiation.locked(service, entry, locked, max_spend, Tape(chain))
    elif entry.listing.pricing:
        priced = negotiation.request_priced(service, entry, max_spend, Tape(chain))
    offer = priced.offer if priced else service.request_offer(entry.listing.url, max_spend, entry.seller)
    trading.check_against_listing(offer, entry, priced)
    info = service.info(entry.listing.url)
    if compat.agree(info, "reservation") is None:
        raise BuyerError("this seller runs an earlier version that cannot reserve a slot; nothing was paid")
    typer.echo(FEE_RULE)
    _purchase(service, entry.listing.url, offer, text, max_tokens, temperature, seed, yes, wait,
              entry=entry, priced=priced, instead_of=instead_of, **({"replaces": replaced["instead_of"]} if replaced else {}),
              costs=trading.costs(chain, offer.quote.amount),
              pricing={**trading.price_view(entry), "locked_until": moment(offer.quote.expiresAt),
                       **({"price_of_the_hour": priced.tag.listAmount} if priced else {})},
              schedule=comparison.schedule(info, int(time.time())))


def _pick(chain, home, wish: selection.Wish, verifiers, evidence) -> dict:
    files, service = _evidence(evidence, verifiers), _asker(chain, home)
    try:
        report = comparison.compare(chain, service, evidence=files, trust=worldid.Trust.load(verifiers) if verifiers else None)
    finally:
        service.http.close()
    rows = {row["node"]: row for row in report["rows"]}
    found = selection.select(report["rows"], wish, int(time.time()), report["block"], report["unpriced"])
    for view in found["chosen"]:
        row = rows[view["node"]]
        view |= {"model": row["model"], "price": row["price"], "score": None if row["new"] else row["score"],
                 "history": "none yet; this is not a good record" if row["new"] else "see `market review`",
                 "buy_with": f"market buy {view['node']} --revision {row['revision']} --max-spend {row['price']}"}
    return {"wish": {"model": wish.model or None, "max_spend": wish.budget, "max_seconds": wish.max_seconds,
                     "allow_unmeasured": wish.allow_unmeasured}, "block": report["block"], **found,
            "quote": "none was asked for; a quote states how long it is valid before you pay",
            "order": "what does not fit is left out first; then certified operators, score, price", "notice": FOUND_ONLY}


MaxSeconds = Annotated[int | None, typer.Option(min=1, help="Longest acceptable time from the payment to the answer.")]
Unmeasured = Annotated[bool, typer.Option("--allow-unmeasured", help="Keep sellers whose time is unknown, after the others.")]


@market.command("pick")
def market_pick(
    max_spend: Annotated[int, typer.Option(min=1, help="Spending limit for the whole order, fee included.")],
    model: str = "", max_seconds: MaxSeconds = None, allow_unmeasured: Unmeasured = False,
    verifiers: Verifiers = None, evidence: EvidenceFiles = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """Which offers fit, best first, and why each of the others does not. Pays nothing and asks for no quote.

    Exit code 4 if none fits."""
    found = _pick(_market(rpc, deployment), home, selection.Wish(model, max_spend, max_seconds, allow_unmeasured), verifiers, evidence)
    typer.echo(_plain_json(found))
    if not found["chosen"]:
        raise typer.Exit(4)


@market.command("switch")
def market_switch(
    order_id: str,
    max_spend: Annotated[int | None, typer.Option(min=1, help="Without it, the price of the first order.")] = None,
    model: Annotated[str | None, typer.Option(help="Without it, the model of the first order.")] = None,
    max_seconds: MaxSeconds = None, allow_unmeasured: Unmeasured = False,
    verifiers: Verifiers = None, evidence: EvidenceFiles = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """Whether an order has ended for certain, and only then other sellers for it. Never pays or sends anything:
    `market buy --instead-of` does, after you agreed to the new seller and quote. Exit code 4 if it may not be replaced."""
    chain = Chain(rpc, Deployment.load(deployment), load_or_create_key(home) if existing_address(home) else None).market()
    old = failover.standing(chain, home, order_id)
    view = {"order": order_id, "state": old.state, "standing": old.code, "may_be_replaced": old.ended,
            "came_back": old.back, "seconds_left": old.wait}
    if not old.ended:
        typer.echo(_plain_json(view | {"why_not": str(failover.Blocked(old.code, order_id)), "next": f"buyer status {order_id}"}))
        raise typer.Exit(4)
    purchase = failover.record(home, order_id)
    terms = purchase and purchase.offer.terms.model
    wish = selection.Wish(terms or "" if model is None else model, max_spend or old.amount, max_seconds, allow_unmeasured, old.seller)
    found = _pick(chain, home, wish, verifiers, evidence)
    for choice in found["chosen"]:
        choice["buy_with"] += f" --instead-of {order_id} --same-question" + (
            f" --max-tokens {purchase.sent.request.maxTokens}" if purchase else "")
    typer.echo(_plain_json(view | found))


@market.command("hall")
def market_hall(
    port: PagePort = 8811, verifiers: Verifiers = None, evidence: EvidenceFiles = None,
    simulate_segments: Annotated[bool, typer.Option("--simulate-segments", help=(
        "SIMULATED: listings are passed on between two network segments inside this program, which the page can cut apart."))] = False,
    simulated_wallet: Annotated[bool, typer.Option("--wallet/--no-wallet", help=(
        "SIMULATED: a program of its own holds the test key and asks before every payment. Without it this program signs by itself."))] = True,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """Open the buyer's trading hall (in Chinese) in a browser on this computer: compare, pay, accept or reject.

    Without the test chain it starts read only and shows the last bill that was read here."""
    files, named = _evidence(evidence, verifiers), Deployment.load(deployment)
    trust = worldid.Trust.load(verifiers) if verifiers else None

    def make(allowed) -> Hall:
        who = offline.account(home, rpc, deployment, allowed, simulated_wallet)
        try:
            chain = Chain(rpc, named, who).market()
            relay = Relay(home, [c for c in (named.market, named.node_market) if c]) if simulate_segments else None
            return Hall(chain, home, trust=trust, evidence=files, relay=relay, client=httpx.Client(timeout=30, follow_redirects=False, trust_env=False))
        except BaseException:
            if simulated_wallet:
                who.close()
            raise

    door = offline.Door(home, rpc, named, make)
    try:
        door.start()
        _say_if_incomplete(door.hall and door.hall.streams)
        _open_page(door, port, "买家交易大厅（仅本机）" + ("" if door.hall else "：连不上测试链，离线只读\nRead only: the test chain does not answer. "
                   "The page shows the last bill that was read. Nothing is signed or paid. Press “重新连接并核对 Connect and check” there."))
    finally:
        door.close()


@market.command("api")
def market_api(
    max_spend: Annotated[int, typer.Option(min=1, help="Most that one request may cost, in base units of the simulated USDC.")],
    budget: Annotated[int, typer.Option(min=1, help="Most that all requests of this folder may cost together, earlier ones included.")],
    port: PagePort = 8813, verifiers: Verifiers = None, evidence: EvidenceFiles = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """One local address for programs: POST /v1/chat/completions, with streaming. Needs its key and an Idempotency-Key."""
    files, chain = _evidence(evidence, verifiers), _market(rpc, deployment, home, key=True)
    requests = Requests(chain, home, budget=budget, trust=worldid.Trust.load(verifiers) if verifiers else None, evidence=files,
                        client=httpx.Client(timeout=30, follow_redirects=False, trust_env=False))
    _say_if_incomplete(requests)
    key = home / "api-key"
    if not key.exists():
        write_private(key, secrets.token_urlsafe(32), exclusive=True)
    typer.echo(f"http://127.0.0.1:{port}/v1\nThe key is in {key}. It is for you only: whoever has it can spend up to the budget."
               f"\nAt most {max_spend} for one request and {budget} for all. Nothing is confirmed by itself.\n{LIMITS}")
    try:
        webui.serve(BodyLimit(api_app(requests, read_private(key).strip(), port, max_spend), 1_000_000), port)
    finally:
        requests.close()


@market.command("streams")
def market_streams(
    order: Annotated[str | None, typer.Argument(help="Only this order.")] = None,
    do: Annotated[str | None, typer.Option("--do", help="stop, confirm, dispute (by the count of this computer), reject or refund.")] = None,
    show_text: Annotated[bool, typer.Option("--show", help="Also print the answer.")] = False,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """Your orders paid by use: both counts, the speed, and what they cost. Decides about one with --do."""
    requests = Requests(_market(rpc, deployment, home, key=True), home, client=httpx.Client(timeout=30, follow_redirects=False, trust_env=False))
    _say_if_incomplete(requests)
    try:
        if do and (order is None or do not in ("stop", "confirm", "dispute", "reject", "refund")):
            raise BuyerError("name one order and one of: stop, confirm, dispute, reject, refund")
        view = requests.act(order, do) if do else requests.view(order) if order else requests.streams()
        if order and show_text:
            view["text"] = requests.text(order)["text"]
        typer.echo(_plain_json(view))
    except webui.Problem as error:
        raise BuyerError(error.message) from None
    finally:
        requests.close()


@market.command("fees")
def market_fees(rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """The maintenance fees, order by order, and what left the maintenance address. Only reads. Exit code 1 if
    something does not add up."""
    view = FeeIndex(_market(rpc, deployment)).view()
    typer.echo(_plain_json(view))
    if not view["books_agree"]:
        raise typer.Exit(1)


@market.command("rebuild")
def market_rebuild(
    details: Annotated[Path | None, typer.Option(help="Also write every order and every entry of a dispute to this file. Not for passing on.")] = None,
    private: Annotated[list[Path] | None, typer.Option(
        help="Folder of a buyer or seller: search the whole chain for the questions, answers and statements kept there. Repeatable.")] = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT,
):
    """Orders, disputes, volume and fees, rebuilt from the chain alone and checked block by block. Only reads. The weekly
    figures leave out what is too small to share. Exit code 1 if events are missing or a private text was found."""
    chain = _market(rpc, deployment)
    found = Rebuild(chain).result()
    said = {k: v for k, v in found.items() if k not in ("orders", "entries")} | {"visible_on_the_chain_anyway": VISIBLE}
    if details:
        write_private(details, _plain_json(found))
    if private:
        said["private_texts"] = look_for(chain, [t for home in private for t in private_texts(home)])
    typer.echo(_plain_json(said))
    if private and said["private_texts"]["found"]:
        raise typer.Exit(1)


@market.command("ledger")
def market_ledger(
    order: Annotated[str | None, typer.Option(help="Only this order.")] = None,
    party: Annotated[str | None, typer.Option(help="Only orders of this buyer or seller address.")] = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT,
):
    """Who got what, rebuilt from the chain each time. Only reads. Exit code 1 if the books do not add up."""
    view = trading.ledgers(_market(rpc, deployment), order, party)
    typer.echo(_plain_json(view))
    if not view["books_agree"]:
        raise typer.Exit(1)


@market.command("settlement")
def market_settlement(rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Every order in every contract against the simulated coins that really moved. Only reads. Exit code 1 if something
    does not add up."""
    view = settlement.check(_market(rpc, deployment))
    typer.echo(_plain_json(view))
    if not view["agrees"]:
        raise typer.Exit(1)


@market.command("collect")
def market_collect(
    account: Annotated[str | None, typer.Option(help="For this address instead of your own. The money always goes to its owner.")] = None,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """Have payments sent that failed when an order ended, for example because the coin was paused. Costs only gas."""
    from web3 import Web3

    if account and not Web3.is_address(account):
        raise BuyerError("that is no address")
    show({"collected": settlement.collect(_market(rpc, deployment, home, key=True), account and Web3.to_checksum_address(account))})


# -- appeals ----------------------------------------------------------------------------------------
TextFile = Annotated[Path, typer.Option(help="Your words. They stay in your folder; only a salted digest becomes public.")]


def _enter(kind: str, order: str, text_file: Path, rpc: str, deployment: Path, home: Path, position: int = 0,
           output=disputes._OMITTED) -> None:
    if text_file.stat().st_size > 4 * disputes.MAX_TEXT + 3:
        raise BuyerError(f"a text of at most {disputes.MAX_TEXT} characters is needed")
    extra = {} if output is disputes._OMITTED else {"output": output}
    show(disputes.submit(_market(rpc, deployment, home, key=True), home, kind, order,
                         text_file.read_text(encoding="utf-8-sig"), position, **extra))


@dispute_cli.command("appeal")
def dispute_appeal(order: str, text_file: TextFile, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME):
    """As the seller: put on the chain that you disagree with a rejection. Once for each order; pays nothing back."""
    _enter("appeal", order, text_file, rpc, deployment, home)


@dispute_cli.command("answer")
def dispute_answer(
    ctx: typer.Context,
    order: str, text_file: TextFile,
    with_answer: Annotated[bool, typer.Option(help="Keep the received answer in the same file, for a reviewer.")] = False,
    rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME,
):
    """As the buyer: your side of an appeal. Voluntary; silence is not an admission."""
    if with_answer:
        saved = SavedAnswer.of(purchase := stored_purchase(home, order))
        if not (saved and saved.viewable):
            raise BuyerError("there is no answer here that passed the checks")
        output = purchase.delivery.output, purchase.delivery.output_salt
    elif (source := ctx.get_parameter_source("with_answer")) is not None and source.name == "DEFAULT":
        output = disputes._OMITTED
    else:
        output = None
    _enter("answer", order, text_file, rpc, deployment, home, output=output)


Position = Annotated[int, typer.Option(min=0, max=3, help="1: against the rejection; 2: for it; 3: unclear.")]


@dispute_cli.command("review")
def dispute_review(order: str, position: Position, text_file: TextFile, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT,
                   home: Home = Path(".peercompute/reviewer")):
    """As neither of the two sides: what you make of an appeal. It counts only for readers who trust your address."""
    _enter("review", order, text_file, rpc, deployment, home, position)


@dispute_cli.command("correct")
def dispute_correct(order: str, position: Annotated[int, typer.Option(min=0, max=3, help="As for `review`; 0 takes it back.")],
                    text_file: TextFile, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = Path(".peercompute/reviewer")):
    """As a reviewer: put your review right. The earlier entry stays visible."""
    _enter("review-correction", order, text_file, rpc, deployment, home, position)


@dispute_cli.command("withdraw-appeal")
def dispute_withdraw_appeal(order: str, text_file: TextFile, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = SELLER_HOME):
    """As the seller: end your appeal. There is no second one."""
    _enter("appeal-withdrawal", order, text_file, rpc, deployment, home)


@dispute_cli.command("withdraw-rejection")
def dispute_withdraw_rejection(order: str, text_file: TextFile, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT, home: Home = BUYER_HOME):
    """As the buyer: say that the rejection was a mistake. The money stays split; the original entry stays, too."""
    _enter("rejection-withdrawal", order, text_file, rpc, deployment, home)


@dispute_cli.command("address")
def dispute_address(home: Home = Path(".peercompute/reviewer")):
    """This reviewer's test address, which readers have to name to trust it."""
    typer.echo(load_or_create_key(home).address)


@dispute_cli.command("show")
def dispute_show(order: str, verifiers: Verifiers = None, rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """The public entries about an order. Needs no key. Reviews count only from `reviewers` in the file of --verifiers."""
    show(disputes.public_view(_market(rpc, deployment), order, worldid.Trust.load(verifiers) if verifiers else None))


@dispute_cli.command("examine")
def dispute_examine(order: str, files: list[Path], rpc: Rpc = RPC, deployment: Deployed = DEPLOYMENT):
    """Whether texts you were given are those entered on the chain, and whether the answers shown agree."""
    show(disputes.examine(_market(rpc, deployment), order, [disputes.Statement.load(f) for f in files]))


# -- spot checks ------------------------------------------------------------------------------------
@check_cli.command("simulate")
def check_simulate(
    out: Annotated[list[Path] | None, typer.Option(help="New file for the report: .md for people, otherwise JSON. Can be repeated.")] = None,
    seed: Annotated[int, typer.Option(min=0)] = sampling.SEED,
    checks: Annotated[int, typer.Option(min=20, max=500, help="Checks for each scenario.")] = 200,
    size: Annotated[int, typer.Option(min=10, max=200, help="Samples in one check.")] = 40,
    price: Annotated[int, typer.Option(min=1, help="Assumed price of one order in base units.")] = sampling.PRICE,
):
    """Try spot checks on rule-based stand-ins: how often would they be wrong, and what would they cost?

    Needs no chain, no key and no seller. No model runs, and no result proves which model a seller runs."""
    for path in out or ():
        if path.exists():
            raise BuyerError(f"{path} exists already")
    report = sampling.study(seed, checks, size, price)
    for path in out or ():
        sampling.save(report, path)
    if not out:
        typer.echo(sampling.markdown(report))
    typer.echo(sampling.SIMULATED, err=True)


@check_cli.command("stages")
def check_stages(
    out: Annotated[list[Path] | None, typer.Option(help="New file for the report: .md or .svg for people, otherwise JSON. Can be repeated.")] = None,
    checks: Annotated[int, typer.Option(min=20, max=adaptive.CHECKS, help="Checks for each scenario; fewer are the first ones.")] = adaptive.CHECKS,
    seed: Annotated[int, typer.Option(min=0)] = adaptive.SEED,
):
    """Compare fixed spot checks with one that asks in stages, on the same simulated answers.

    The limits are fixed before the blind samples are made. Needs no chain, no key and no seller; no model runs."""
    for path in out or ():
        if path.exists():
            raise BuyerError(f"{path} exists already")
    report = adaptive.study(seed, checks)
    for path in out or ():
        adaptive.save(report, path)
    if not out:
        typer.echo(adaptive.markdown(report))
    typer.echo(sampling.SIMULATED, err=True)


def main() -> None:
    interrupt_on_termination()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # a console that lacks a character must not fail a paid order
    try:
        app()
    except (RequestException, Web3Exception) as error:  # the message may quote the RPC url
        typer.echo(f"error: test chain unreachable: {type(error).__name__}", err=True)
        raise SystemExit(1) from None
    except (BuyerError, ChainError, ProtocolError, LockedError, NewerFormat, upgrade.UpgradeError, httpx.HTTPError, ValueError, OSError) as error:
        typer.echo(f"error: {error}", err=True)
        raise SystemExit(1) from None
