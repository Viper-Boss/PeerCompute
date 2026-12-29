"""A relay that lies, to try out that nobody has to believe it. Used by `no_center_nodes.py`; only on 127.0.0.1.

One program with several addresses. Each asks the same honest relay and does one thing with what it hears:

  honest    hands it on
  changed   makes every listing cheaper and corrects the digest, without the seller's signature
  forged    adds a cheap listing of its own, correctly signed by a key of its own
  replay    repeats what it heard first, for ever
  withhold  says nothing about one seller
  nonsense  answers with something else
  slow      accepts the connection and never answers in time
"""

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from eth_account import Account

from peercompute.discovery import Announcement, announce, listing_digest
from peercompute.market import Listing
from peercompute.procs import interrupt_on_termination
from peercompute.relaynode import address, ask, new_client

WAYS = ("honest", "changed", "forged", "replay", "withhold", "nonsense", "slow")


def cheaper(text: str) -> str:
    return Listing.model_validate_json(text).model_copy(update={"price": 1}).to_bytes().decode()


def lie(way: str, heard: list, hidden: str, first: list, key) -> object:
    if way == "changed":
        return [s | {"listing": cheaper(s["listing"]), "beacon": s["beacon"] | {"listing": listing_digest(cheaper(s["listing"]))}} for s in heard]
    if way == "forged" and heard:
        real = Announcement.model_validate(heard[0])
        text = cheaper(real.listing)
        view = {"confirmed": True, "seats": 64, "free": 64, "free_within_s": 0}
        return [*heard, announce(key, Listing.model_validate_json(text).market, key.address, text, 1, view, int(time.time())).model_dump()]
    if way == "replay":
        return first
    if way == "withhold":
        return [s for s in heard if s["beacon"]["seller"] != hidden]
    return heard


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=address, help="address of an honest relay")
    parser.add_argument("--hide", default="", help="the seller that `withhold` says nothing about")
    parser.add_argument("--out", type=Path, required=True, help="write the addresses into this new file")
    options = parser.parse_args()
    client, key, done = new_client(), Account.create(), threading.Event()
    first = ask(client, options.source)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            way = self.server.way
            if way == "slow":
                done.wait(20)
                return
            try:
                said = {"relay": 1, "announcements": lie(way, ask(client, options.source), options.hide, first, key)}
            except ConnectionError:
                said = {"relay": 1, "announcements": first if way == "replay" else []}
            body = b"<html>[[[" if way == "nonsense" else json.dumps(said).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    servers = {}
    for way in WAYS:
        servers[way] = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        servers[way].way, servers[way].daemon_threads = way, True
        threading.Thread(target=servers[way].serve_forever, daemon=True).start()
    ready = options.out.with_suffix(".new")
    ready.write_text(json.dumps({way: f"http://127.0.0.1:{s.server_port}" for way, s in servers.items()}), encoding="utf-8")
    ready.replace(options.out)
    try:
        while not done.wait(1):
            pass
    except KeyboardInterrupt:
        pass
    done.set()
    return 0


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
