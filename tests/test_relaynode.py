"""Relays as separate programs: what they pass on, what they refuse, and what a buyer makes of several of them."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from eth_utils import to_checksum_address
from fastapi.testclient import TestClient
from test_discovery import ESCROW, NOW, SELLER, THIEF, VIEW, listing, net  # noqa: F401

from peercompute import market as trading
from peercompute.discovery import LONGEST, announce
from peercompute.local import load_or_create_key
from peercompute.relaynode import (
    MOST_AT_ONCE,
    MOST_BAD,
    MOST_FROM_ONE,
    RelayNode,
    address,
    ask,
    look,
    relay_app,
)

A, B, C, SHOP = (f"http://127.0.0.1:{port}" for port in (9101, 9102, 9103, 9001))


@pytest.fixture
def web(net):  # noqa: F811
    """Addresses that answer what is put there. Nothing real is opened."""
    said: dict[str, object] = {}
    for entry in net.board:
        entry.price = entry.listing.price  # as `read_board` computes it

    def whole(value) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))

    def answer(request: httpx.Request) -> httpx.Response:
        at = f"http://127.0.0.1:{request.url.port}"
        there = said.get(at)
        if there is None:
            raise httpx.ConnectError("nobody")
        if isinstance(there, RelayNode):
            return whole(there.view()) if request.url.path == "/v0/announcements" else httpx.Response(404)
        kind, statements = there
        if (request.url.path == "/v0/info") != (kind == "seller"):
            return httpx.Response(404)
        return whole({"announcements": statements})

    def client():
        return httpx.Client(transport=httpx.MockTransport(answer))

    def node(at, relays=(), sellers=()):
        said[at] = RelayNode([ESCROW], relays, sellers, wall=lambda: net.clock.now, client=client())
        return said[at]

    def seen(home, *relays, board=net.board, sellers=()):
        return look(home, [ESCROW], relays, sellers, board, wall=lambda: net.clock.now, asking=lambda url: ask(client(), url))

    return SimpleNamespace(said=said, node=node, seen=seen, net=net)


def raw(*statements):
    return [s.model_dump() for s in statements]


@pytest.fixture
def home(tmp_path):
    load_or_create_key(tmp_path / "buyer")
    return tmp_path / "buyer"


def test_statements_travel_over_two_relays_and_one_can_be_replaced(web, home):
    net = web.net  # noqa: F811
    web.said[SHOP] = "seller", raw(net.say(1))
    first, second = web.node(A, sellers=[SHOP]), web.node(B, relays=[A])
    assert first.ask(SHOP) and second.ask(A)
    [row] = web.seen(home, B)["listings"]
    assert (row["state"], row["free"], row["heard_from"], row["revision"], row["price"]) == ("fresh", 1, [B], 1, net.board[0].price)
    del web.said[A]  # stopped
    net.clock.now += 5
    web.said[SHOP] = "seller", raw(net.say(2, {**VIEW, "free": 0}))
    assert second.ask(A) and second.reached[A] is False
    empty = web.node(C, relays=[A], sellers=[SHOP])  # knows nothing, and what it asks first is gone
    empty.ask(A)
    empty.ask(SHOP)
    found = web.seen(home, A, B, C)
    assert [(s["reached"], s["listings"]) for s in found["sources"]] == [(False, 0), (True, 1), (True, 1)]
    assert (found["listings"][0]["free"], found["listings"][0]["age_s"]) == (0, 0), "the newest one counts, whoever says it"


def test_nobody_is_needed(web, home, tmp_path):
    [row] = web.seen(home, A, B)["listings"]
    assert (row["state"], row["heard_from"], row["free"]) == (None, [], None), "unknown, not zero"
    assert row["buy_with"] == f"market buy {web.net.board[0].ref} --revision 1 --max-spend {row['price']}", "the chain is enough"
    web.said[SHOP] = "seller", raw(web.net.say(1))
    assert web.seen(home, sellers=[SHOP])["listings"][0]["heard_from"] == [SHOP]
    stranger = tmp_path / "nobody"
    found = web.seen(stranger, sellers=[SHOP])
    assert found["listings"][0]["state"] == "fresh" and not found["remembers_earlier"] and not stranger.exists()


def test_without_the_chain_nothing_is_offered_for_sale(web, home):
    web.said[A] = "relay", raw(web.net.say(1))
    found = web.seen(home, A, board=None)
    [row] = found["listings"]
    assert (row["price"], row["buy_with"], row["heard_from"]) == (None, None, [A]) and "nothing can be bought" in found["chain"]


def test_a_dishonest_relay_changes_nothing(web, home):
    net = web.net  # noqa: F811
    good, cheap = net.say(5), listing(price=1).to_bytes().decode()
    [honest] = raw(good)
    text = honest | {"listing": cheap}
    fits = honest | {"listing": cheap, "beacon": honest["beacon"] | {"listing": raw(net.say(5, said=listing(price=1)))[0]["beacon"]["listing"]}}
    freer = honest | {"beacon": honest["beacon"] | {"free": 2, "sequence": 9}}
    own = raw(net.say(9, seller=THIEF, gate=THIEF.address, said=listing(price=1)))[0]
    web.said[A] = "relay", [text, fits, freer, own, {"beacon": 1}, "x", None, honest]
    found = web.seen(home, A)
    [row], [source] = found["listings"], found["sources"]
    assert (row["state"], row["price"], row["free"]) == ("fresh", net.board[0].price, 1)
    assert source["not_believed"] == {"does not fit together": 1, "bad signature": 2, "not on the notice board": 1, "unreadable": 3}
    # Another price that the seller signed itself, but that is not on the notice board.
    web.said[A] = "relay", raw(net.say(10, said=listing(price=1)))
    [row] = web.seen(home, A)["listings"]
    assert (row["state"], row["price"], row["free"]) == ("not listed", net.board[0].price, None)


def test_old_statements_do_not_come_back(web, home):
    net = web.net  # noqa: F811
    old, new = net.say(1), net.say(2, {**VIEW, "free": 0})
    web.said[A], web.said[B] = ("relay", raw(old)), ("relay", raw(new))
    assert web.seen(home, B)["listings"][0]["free"] == 0
    found = web.seen(home, A)  # a new program of the same buyer, which remembers
    assert found["listings"][0]["free"] == 0 and found["sources"][0]["not_believed"] == {"older than known": 1}
    net.clock.now += LONGEST
    found = web.seen(home, A, B)
    assert found["listings"][0]["state"] == "expired" and [s["not_believed"] for s in found["sources"]] == 2 * [{"expired": 1}]


def test_what_is_kept_back_is_noticed_with_a_second_source(web, home):
    net = web.net  # noqa: F811
    other = trading.Entry(SELLER.address, b"b", 1, "active", listing=listing(name="b"))
    both = raw(net.say(1), net.say(1, said=listing(name="b")))
    web.said[A], web.said[B] = ("relay", both[:1]), ("relay", both)
    found = web.seen(home, A, B, board=[*net.board, other])
    assert [s["says_nothing_about"] for s in found["sources"]] == [[other.ref], []]
    assert {r["listing"]: r["heard_from"] for r in found["listings"]} == {net.board[0].ref: [A, B], other.ref: [B]}


def test_one_source_cannot_fill_a_relay(web):
    net = web.net  # noqa: F811
    crowd = [announce(SELLER, ESCROW, to_checksum_address(f"0x{n + 1:040x}"), listing().to_bytes().decode(), 1, VIEW, NOW) for n in range(MOST_FROM_ONE + 20)]
    node = web.node(A, relays=[B, C])
    assert node.hear(B, raw(*crowd))
    assert node.peer.refused == {"too many from one": 20} and len(node.view()["announcements"]) == MOST_FROM_ONE
    assert node.hear(C, raw(net.say(1, seller=THIEF))) and len(node.view()["announcements"]) == MOST_FROM_ONE + 1
    assert node.hear(B, raw(crowd[0], announce(SELLER, ESCROW, crowd[0].beacon.gateway, listing().to_bytes().decode(), 2, VIEW, NOW)))
    assert node.peer.refused["too many from one"] == 20, "news about what it named before is still taken"
    net.clock.now += LONGEST
    assert node.hear(B, raw(net.say(2))) and len(node.view()["announcements"]) == 1, "and room again when they are over"


def test_a_source_that_only_says_wrong_things_is_set_aside(web):
    [honest] = raw(web.net.say(1))
    wrong = [honest | {"beacon": honest["beacon"] | {"free": 0, "sequence": n}} for n in range(MOST_BAD + 5)]
    node = web.node(A, relays=[B])
    assert not node.hear(B, [*wrong, honest]) and node.view()["announcements"] == []
    assert node.peer.refused == {"bad signature": MOST_BAD}, "the rest was not read"
    assert node.hear(C, [honest]) and len(node.view()["announcements"]) == 1


def test_a_relay_only_answers_and_only_so_often(web):
    node = web.node(A, relays=[B])
    node.hear(B, raw(web.net.say(1)))
    asked = TestClient(relay_app(node, per_minute=5))
    said = asked.get("/v0/announcements").json()
    assert len(said["announcements"]) == 1 and said["sources"] == {"named": 1, "reached": 0}
    assert B not in json.dumps(said), "it does not tell whom it asks"
    assert [asked.request(m, "/v0/announcements").status_code for m in ("POST", "PUT", "DELETE")] == 3 * [405]
    assert asked.get("/v0/info").status_code == asked.get("/docs").status_code == 404
    assert [asked.get("/v0/announcements").status_code for _ in range(5)] == [200, 200, 200, 200, 429]


@pytest.mark.parametrize("url", ["http://example.com:80", "http://127.0.0.1", "https://127.0.0.1:9", "http://127.0.0.1:99999",
                                 "http://127.0.0.1:9@example.com", "http://127.0.0.1:9/x", "http://localhost:9", "file:///etc/hosts"])
def test_only_addresses_of_this_computer(url):
    with pytest.raises(ValueError, match="not an address of this computer"):
        address(url)


class Rude(BaseHTTPRequestHandler):
    def do_GET(self):
        how = self.server.how
        if how == "elsewhere":
            self.send_response(302)
            self.send_header("location", "http://127.0.0.1:9/")
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        try:
            if how == "huge":
                for _ in range(400):
                    self.wfile.write(b" " * 100_000)
            elif how == "slow":
                for _ in range(200):
                    self.wfile.write(b" ")
                    time.sleep(0.1)
            else:
                self.wfile.write(how.encode())
        except OSError:
            pass  # hung up, as it should

    def log_message(self, *_):
        pass


@pytest.mark.parametrize("how", ["huge", "slow", "elsewhere", "[]", "{", '{"announcements": 5}', "[" * 100_000, "null"])
def test_rude_answers(how, monkeypatch):
    monkeypatch.setattr("peercompute.relaynode.PATIENCE", 1)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Rude)
    server.how, server.daemon_threads = how, True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    began = time.monotonic()
    try:
        why = {"huge": "too much or too slow", "slow": "too much or too slow", "elsewhere": "answered 302"}.get(how, "not understood")
        with httpx.Client(trust_env=False) as client, pytest.raises(ConnectionError, match=why):
            ask(client, f"http://127.0.0.1:{server.server_port}")
        assert time.monotonic() - began < 5
    finally:
        server.shutdown()
        server.server_close()


def test_a_seller_hands_over_only_so_many(web):
    many = raw(*(web.net.say(1, said=listing(name=f"n{n}")) for n in range(MOST_AT_ONCE + 5)))
    web.said[SHOP] = "seller", many
    node = web.node(A, sellers=[SHOP])
    node.ask(SHOP)
    assert len(node.view()["announcements"]) == MOST_AT_ONCE
