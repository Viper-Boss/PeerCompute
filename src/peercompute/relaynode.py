"""Relays as programs of their own, and what a buyer hears from several of them.

A relay collects the short-lived statements that sellers sign (see discovery.py) from sellers and from other relays, and
hands them to whoever asks. It has no key, no account, no order and no money, knows no buyer, asks no chain, and keeps
everything in memory: one that is stopped can be replaced by a new, empty one within seconds. Anybody may run one.

A relay can keep something back or repeat something old. It cannot change a statement, because the seller signed it, and
nothing it says is enough to pay: the listing comes from the test chain and the quote from the seller itself. Without any
relay buyers only learn later how full a seller is.

Only on this computer: relays listen on 127.0.0.1 and ask nothing but addresses there that their operator named. A
statement contains an address, too; it is never followed. This does not show that computers on different networks could
find each other: encryption, reaching a computer behind a router and defence against a flood from outside are missing.
"""

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated

import httpx
import typer
import uvicorn
from fastapi import Depends, FastAPI
from pydantic import ValidationError

from .chain import UNREACHABLE, Chain, ChainError, Deployment
from .discovery import FRESH, Announcement, Peer, best
from .local import existing_address, file_lock
from .market import Entry, Listing, read_board
from .provider import BodyLimit, RateLimit, _new_app
from .relay import MOST_AT_ONCE

log = logging.getLogger("peercompute.relaynode")
ADDRESS = r"http://127\.0\.0\.1:([1-9][0-9]{0,4})"
ASK_RELAYS, ASK_SELLERS = 2, 5  # seconds; a seller has a common limit for all who ask it, so it is asked less often
PATIENCE = 3  # seconds for one whole answer, however slowly it drips
LARGEST = 2_000_000  # bytes of one answer
MOST_FROM_ONE = 200  # statements of different listings that one source may fill the memory with
MOST_BAD = 20  # so many bad ones in one answer, and the rest is not read: checking signatures costs time
SET_ASIDE = 60  # seconds for which such a source is not asked again


def address(url: str) -> str:
    found = re.fullmatch(ADDRESS, url.rstrip("/"))
    if not found or int(found[1]) > 65535:
        raise ValueError(f"not an address of this computer, like http://127.0.0.1:8830: {url[:60]!r}")
    return url.rstrip("/")


def new_client() -> httpx.Client:
    return httpx.Client(follow_redirects=False, trust_env=False, headers={"accept-encoding": "identity"})


def ask(client: httpx.Client, url: str) -> list:
    """The statements that a relay or a seller hands out. Raises ConnectionError for anything else."""
    stop, data = time.monotonic() + PATIENCE, bytearray()
    for path in ("/v0/announcements", "/v0/info"):  # a relay, or a seller's own program
        try:
            with client.stream("GET", url + path, timeout=PATIENCE) as response:
                if response.status_code == 404 and path != "/v0/info":
                    continue
                if response.status_code != 200:
                    raise ConnectionError(f"answered {response.status_code}")
                for chunk in response.iter_raw():  # never unpacked: a small answer could become a very large one
                    data += chunk
                    if len(data) > LARGEST or time.monotonic() > stop:
                        raise ConnectionError("too much or too slow")
            said = json.loads(data).get("announcements")
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise ConnectionError(type(error).__name__) from None
        except (ValueError, AttributeError, RecursionError):
            raise ConnectionError("not understood") from None
        if said is not None and not isinstance(said, list):
            raise ConnectionError("not understood")
        return (said or [])[:MOST_AT_ONCE if path == "/v0/info" else 2 * MOST_FROM_ONE]
    raise AssertionError


def read(raw) -> tuple[Announcement, str] | None:
    """A statement and SELLER/NAME of its listing. The signature is checked later, by `Peer.take`."""
    try:
        said = Announcement.model_validate(raw)
        return said, f"{said.beacon.seller}/{Listing.model_validate_json(said.listing).name}"
    except (ValidationError, ValueError, RecursionError):
        return None


# -- the relay ------------------------------------------------------------------------------------------
class RelayNode:
    def __init__(self, contracts: Iterable[str], relays: Sequence[str] = (), sellers: Sequence[str] = (), *, wall=time.time,
                 client: httpx.Client | None = None):
        self.peer, self._lock, self._stop = Peer(set(contracts), wall=wall), threading.Lock(), threading.Event()
        self.sources = {address(u): every for urls, every in ((relays, ASK_RELAYS), (sellers, ASK_SELLERS)) for u in urls}
        self.reached: dict[str, bool] = {}
        self._from: dict[tuple[str, str], str] = {}  # which source first named a listing at a gateway
        self._client, self._threads = client or new_client(), []

    def hear(self, source: str, statements: Iterable) -> bool:
        """Takes in one answer. False if it contained so much that is wrong that the source is set aside for a while."""
        bad = 0
        with self._lock:
            current = {(f"{s.beacon.seller}/{Listing.model_validate_json(s.listing).name}", s.beacon.gateway) for s in self.peer.valid()}
            self._from = {key: first for key, first in self._from.items() if key in current}
            room = MOST_FROM_ONE - sum(first == source for first in self._from.values())
            for raw in statements:
                if (found := read(raw)) is None:
                    result = "unreadable"
                    self.peer.refused[result] = self.peer.refused.get(result, 0) + 1
                else:
                    said, ref = found
                    key = ref, said.beacon.gateway
                    if key not in current and room <= 0:
                        self.peer.refused["too many from one"] = self.peer.refused.get("too many from one", 0) + 1
                        continue
                    result = self.peer.take(said, passed_on=True)
                    if result == "new" and key not in current:
                        current.add(key)
                        self._from[key], room = source, room - 1
                bad += result not in ("new", "known", "older than known", "expired")
                if bad >= MOST_BAD:
                    return False
        return True

    def ask(self, source: str) -> bool:
        try:
            said = ask(self._client, source)
        except ConnectionError as error:
            if self.reached.get(source) is not False:
                log.warning("a source cannot be asked: %s", error)
            self.reached[source] = False
            return True
        self.reached[source] = True
        return self.hear(source, said)

    def start(self) -> None:
        def keep_asking(source: str, every: int) -> None:
            while not self._stop.is_set():
                fine = self.ask(source)
                if not fine:
                    log.warning("a source is set aside for %s s: too much of what it says is wrong", SET_ASIDE)
                self._stop.wait(every if fine else SET_ASIDE)

        # One each: a source that answers slowly does not hold up the others.
        self._threads = [threading.Thread(target=keep_asking, args=one, daemon=True) for one in self.sources.items()]
        for thread in self._threads:
            thread.start()

    def close(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(PATIENCE + 1)
        self._client.close()

    def view(self) -> dict:
        with self._lock:
            said = self.peer.valid()
            return {"relay": 1, "announcements": [s.model_dump() for s in said], "refused": dict(self.peer.refused),
                    "sources": {"named": len(self.sources), "reached": sum(self.reached.values())}}


def relay_app(node: RelayNode, per_minute: int = 600) -> FastAPI:
    """Only reading. There is nothing to send to a relay, so nobody can fill it up or make it fetch something."""
    app, limit = _new_app(), Depends(RateLimit(per_minute))

    @app.get("/v0/announcements", dependencies=[limit])
    def announcements():
        return node.view()

    app.add_middleware(BodyLimit, limit=1000)
    return app


# -- the buyer ------------------------------------------------------------------------------------------
def look(home: Path, contracts: Iterable[str], relays: Sequence[str], sellers: Sequence[str] = (), board: Sequence[Entry] | None = None,
         *, wall=time.time, asking: Callable[[str], list] | None = None) -> dict:
    """What several relays, or sellers themselves, say about the listings of the notice board, and who said what.

    `board` is None if the chain cannot be asked: then nothing can be bought, and this only shows what is claimed. What this
    buyer heard before is remembered in its own folder, if it has one, so that nobody can tell it something older again."""
    sources, listed = [address(u) for u in dict.fromkeys((*relays, *sellers))], None
    if board is not None:
        listed = {e.ref: e for e in board if e.state == "active"}
    answers, client = {}, None if asking else new_client()

    def one(source: str) -> None:
        try:
            answers[source] = asking(source) if asking else ask(client, source)
        except ConnectionError:
            answers[source] = None

    threads = [threading.Thread(target=one, args=(s,)) for s in sources]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if client:
        client.close()
    folder, told, views, heard = home / "relay", [], [], {}
    known_here = existing_address(home) is not None  # otherwise this only looks, and creates nothing
    if known_here:
        folder.mkdir(exist_ok=True)
    with file_lock(folder / "heard.lock", 30) if known_here else nullcontext():
        peer = Peer(set(contracts), wall=wall, path=folder / "heard.sqlite" if known_here else None)
        try:
            for source in sources:
                refused, bad = {}, 0
                for raw in answers[source] or ():
                    found = read(raw)
                    if found is None:
                        result = "unreadable"
                    elif listed is not None and found[1] not in listed:
                        result = "not on the notice board"  # whoever wants to can sign statements about himself
                    else:
                        result = peer.take(found[0], passed_on=True)
                        # An older one is not wrong: this relay is a few seconds behind another.
                        if result in ("new", "known", "older than known"):
                            heard.setdefault(found[1], []).append(source)
                    if result not in ("new", "known"):
                        refused[result] = refused.get(result, 0) + 1
                        bad += result not in ("older than known", "expired", "not on the notice board")
                    if bad >= MOST_BAD:
                        refused["rest not read"] = 1
                        break
                told.append((source, refused))
            rows = peer.view(board)
        finally:
            peer.close()
    for source, refused in told:
        of_this = {ref for ref, by in heard.items() if source in by}
        views.append({"url": source, "reached": answers[source] is not None, "listings": len(of_this), "not_believed": refused,
                      "says_nothing_about": sorted(set(listed or heard) - of_this) if answers[source] is not None else None})
    found = []
    for ref in sorted(listed if listed is not None else {r["listing"] for r in rows}):
        row, entry = best(rows, ref), listed and listed[ref]
        found.append({"listing": ref, "revision": entry and entry.revision, "price": entry and entry.price,
                      **{k: row and row[k] for k in ("state", "age_s", "seats", "free", "free_within_s")},
                      "heard_from": list(dict.fromkeys(heard.get(ref, ()))),
                      "buy_with": entry and entry.price and f"market buy {ref} --revision {entry.revision} --max-spend {entry.price}"})
    return {"chain": "read" if board is not None else "cannot be asked, so nothing can be bought now", "listings": found, "sources": views,
            "remembers_earlier": known_here, "fresh_for_s": FRESH, "notice": "listings and prices come from the test chain; relays only add how full a seller says it is."
                                            " A purchase asks the seller itself and no relay"}


# -- command line ----------------------------------------------------------------------------------------
cli = typer.Typer(no_args_is_help=True, help="Pass on what sellers say about free places. No key, no money, only on this computer.")
From = Annotated[list[str] | None, typer.Option("--relay", help="Address of a relay on this computer. Repeatable.")]
Sellers = Annotated[list[str] | None, typer.Option("--seller", help="Address of a seller on this computer. Repeatable.")]
Deployed = Annotated[Path, typer.Option("--deployment", envvar="PEERCOMPUTE_DEPLOYMENT", help="File with the contract addresses.")]


def _contracts(deployment: Path) -> list[str]:
    known = Deployment.load(deployment)
    return [c for c in (known.market, known.node_market) if c]


@cli.command("run")
def relay_run(
    port: Annotated[int, typer.Option(min=1, max=65535)] = 8830, relays: From = None, sellers: Sellers = None,
    per_minute: Annotated[int, typer.Option(min=1, help="Requests answered per minute, for all together.")] = 600,
    deployment: Deployed = Path("deployment.json"),
):
    """Collect statements from these relays and sellers and hand them on, on 127.0.0.1, until Ctrl+C. Asks no chain."""
    node = RelayNode(_contracts(deployment), relays or (), sellers or ())
    typer.echo(f"relay http://127.0.0.1:{port}\nIt has no key and stores nothing. What it hands on was signed by the sellers and is not checked for truth.")
    node.start()
    try:
        uvicorn.Server(uvicorn.Config(relay_app(node, per_minute), host="127.0.0.1", port=port, access_log=False, log_level="warning",
                                      limit_concurrency=100, timeout_keep_alive=5)).run()
    finally:
        node.close()


@cli.command("look")
def relay_look(
    relays: From = None, sellers: Sellers = None,
    direct: Annotated[bool, typer.Option("--direct", help="Also ask every seller of the notice board itself.")] = False,
    rpc: Annotated[str, typer.Option(envvar="PEERCOMPUTE_RPC")] = "http://127.0.0.1:8545", deployment: Deployed = Path("deployment.json"),
    home: Annotated[Path, typer.Option(help="The buyer's private folder.")] = Path(".peercompute/buyer"),
):
    """What relays say about the current listings, compared with each other and the chain. Buys and signs nothing."""
    contracts, board = _contracts(deployment), None
    try:
        board = read_board(Chain(rpc, Deployment.load(deployment)).market())[0]
    except (ChainError, *UNREACHABLE):
        pass
    asked = [*(sellers or ()), *({e.listing.url for e in board or () if e.state == "active"} if direct else ())]
    typer.echo(json.dumps(look(home, contracts, relays or (), asked, board), indent=2))
