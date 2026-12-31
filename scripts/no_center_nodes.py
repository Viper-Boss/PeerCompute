"""Acceptance run without a centre: two buyers, three sellers and replaceable relays, each a program of its own.

  uv run python scripts/no_center_nodes.py
  uv run python scripts/no_center_nodes.py --out report.json     # also save the report

Like `market_nodes.py`: everything on this computer and on 127.0.0.1, every node with its own folder, key and copy of
the contract addresses, a new test chain, worthless tokens, no real model. Relays are stopped, replaced and lie, the pages
are killed, sellers disappear and come back; buyers go on trading with the sellers themselves. The report also lists what
each program listens on and which files it keeps, so that anybody can see that there is no common database.

What everybody still depends on is the test chain. The last scenario shows what is left without it.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

from demo import free_port, is_open
from hall_nodes import Page
from market_nodes import FEE, NET, PRICE, MarketRun, run
from streaming_nodes import WHOLE, StreamingRun
from two_nodes import ANSWER, describe

from peercompute.procs import interrupt_on_termination, kill_tree, spawn

SETTLED = {"buyer": -PRICE, "maintenance": FEE}


class NoCenterRun(StreamingRun):
    names = ("operator", "alice", "bob", "direct", "buyer", "dora", "relay-1", "relay-2", "relay-3", "relay-4", "liar")
    buyers = ("buyer", "dora")
    readers = ("dora", "bob")
    scenarios = 11
    hall_of = "dora"
    secret_count = 14  # as in `streaming_nodes.py`, and the key of the second buyer

    def set_up(self) -> None:
        self.open_ports, self.pages, self.relays, self.who = [], [], {}, "buyer"
        self.of_whom = {}  # which program is what, for the list of files and ports
        MarketRun.set_up(self)
        (self.nodes["dora"] / "deployment.json").write_bytes((self.nodes["operator"] / "deployment.json").read_bytes())
        (self.nodes["dora"] / "prompt.txt").write_bytes((self.nodes["buyer"] / "prompt.txt").read_bytes())
        self.parties["dora"] = self.accounts["dora"] = self.cli("dora", "buyer", "address").stdout.strip()
        self.cli("operator", "dev", "faucet", self.parties["dora"], "--amount", 5_000_000)
        self.accounts |= {"contract by use": self.plain.deployment.staged_market, "contracts by use without fee": self.plain.deployment.staged}
        self.by_use = self.market.by_use()
        self.start_api()
        self.hall = Page(self, self.hall_of, "market", "hall")

    def start(self, node: str, *parts):
        process = super().start(node, *parts)
        self.of_whom[process] = node, " ".join(map(str, parts[:2]))
        return process

    def start_program(self, name: str) -> None:
        config = self.nodes[name] / "provider.toml"
        text = config.read_text(encoding="utf-8")
        if name == "bob" and "publish_load" not in text:  # alice says it through her simulated machines
            config.write_text(text.replace("[server]\n", "[server]\npublish_load = true\n"), encoding="utf-8")
        super().start_program(name)

    def start_relay(self, name: str, *, relays=(), sellers=()) -> str:
        port, node = free_port(), self.nodes[name]
        url = f"http://127.0.0.1:{port}"
        (node / "deployment.json").write_bytes((self.nodes["operator"] / "deployment.json").read_bytes())
        self.open_ports.append(port)
        asked = [x for option, urls in (("--relay", relays), ("--seller", sellers)) for one in urls for x in (option, one)]
        self.relays[name] = self.start(name, "relay", "run", "--port", port, *asked), url
        self.wait_for(self.relays[name][0], lambda: is_open(port), "relay")
        return url

    def relay_url(self, relay: str) -> str:
        return self.relays[relay][1]

    def seller_url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.ports[name][0]}"

    def kill_relay(self, *names: str) -> None:
        for name in names:
            kill_tree(self.relays[name][0])

    def look(self, node: str, *relays: str, options=()) -> dict:
        said = self.cli(node, "relay", "look", *(x for url in relays for x in ("--relay", url)), *options).stdout
        found = json.loads(said)
        names = {self.ref(name): name for name in ("alice", "bob")}
        found["by"] = {names.get(row["listing"], "?"): row for row in found["listings"]}
        found["from"] = {s["url"]: s for s in found["sources"]}
        return found

    # -- measuring ----------------------------------------------------------------------------------
    def buyer_orders(self) -> dict:
        """From the chain. The buyer's own commands say the same, but take seconds to start; the scenarios try them."""
        buyer, found = {"buyer": self.parties[self.who]}, {}
        for contract in (self.market, self.plain, *self.by_use):
            for paid in contract.escrow.events.Funded.get_logs(from_block=0, argument_filters=buyer):
                order = "0x" + bytes(paid["args"]["orderId"]).hex()
                found[order] = contract.order(order).state
        return found

    def measure(self) -> dict:
        sent = self.plain.w3.eth.get_transaction_count(self.parties[self.who]) if "contract by use" in self.accounts else 0
        return super().measure() | {"buyer_transactions": sent}

    def scenario(self, name: str, action, changes: dict, *args, who: str = "buyer", **more) -> None:
        self.who = who
        super().scenario(name, action, {who if n == "buyer" else n: c for n, c in changes.items()}, *args, **more)
        self.results[-1]["buyer_was"] = who

    def purchase(self, seller: str, check, *options, revision: int = 1) -> None:
        now = json.loads(self.cli(self.who, "market", "quote", self.ref(seller)).stdout)
        check("the seller itself says that it is there", (now["now"], now["estimate"]["buyer_pays_in_total"]) == ("available", PRICE))
        done = self.cli(self.who, *self.order(seller, revision), *options)
        check("the buyer received the checked answer", ANSWER in done.stdout and "consistency checks: passed" in done.stdout)

    # -- what the programs use ------------------------------------------------------------------------
    def kept_files(self) -> dict[str, list[str]]:
        """Which kinds of files each node keeps, without the ids in their names."""
        found = {}
        for name, node in self.nodes.items():
            kinds = {re.sub(r"0x[0-9a-f]{40,64}", "ID", str(p.relative_to(node)).replace(os.sep, "/")) for p in node.rglob("*") if p.is_file()}
            found[name] = sorted(re.sub(r"-(wal|shm|journal)$", "", k) for k in kinds)
            found[name] = list(dict.fromkeys(found[name]))
        return found

    def running(self) -> list[dict]:
        """Every running program: where it listens and, where the system tells (Linux), what it has open."""
        found = []
        for process, (node, what) in self.of_whom.items():
            if process.poll() is None:
                found.append({"node": node, "program": what, **self.used_by(process.pid, self.nodes[node])})
        return found

    def used_by(self, pid: int, own: Path) -> dict:
        if not sys.platform.startswith("linux"):
            return {"checked": "not on this system"}
        parents = {}
        for entry in Path("/proc").iterdir():
            try:
                parents[int(entry.name)] = int((entry / "stat").read_text().rpartition(")")[2].split()[1])
            except (ValueError, OSError):
                continue
        family = {pid}
        while more := {child for child, parent in parents.items() if parent in family} - family:
            family |= more
        sockets, writes, foreign = set(), set(), 0
        for member in family:
            handles = Path(f"/proc/{member}/fd")
            for handle in handles.iterdir() if handles.exists() else ():
                try:
                    target = os.readlink(handle)
                    flags = int(re.search(r"flags:\s*(\d+)", Path(f"/proc/{member}/fdinfo/{handle.name}").read_text())[1], 8)
                except (OSError, TypeError):
                    continue
                if match := re.fullmatch(r"socket:\[(\d+)\]", target):
                    sockets.add(match[1])
                elif target.startswith(str(self.folder)) and target.endswith(".log") and Path(target).parent == self.folder:
                    continue  # what this script records of its output
                elif target.startswith(str(own) + os.sep):
                    if flags & 3:
                        writes.add(re.sub(r"0x[0-9a-f]{40,64}", "ID", str(Path(target).relative_to(own))))
                elif target.startswith(str(self.folder)):
                    foreign += 1
        listens, elsewhere = [], 0
        for table in filter(Path.exists, (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))):
            for line in table.read_text().splitlines()[1:]:
                part = line.split()
                if part[9] not in sockets:
                    continue
                here, there = part[1].split(":"), part[2].split(":")
                loopback = "0100007F"
                if part[3] == "0A":
                    listens.append(int(here[1], 16))
                    elsewhere += here[0] != loopback
                elif there[0] not in (loopback, "0" * 24 + loopback):
                    elsewhere += 1
        return {"checked": "open files and sockets", "listens_on_127.0.0.1": sorted(listens), "files_open_for_writing": sorted(writes),
                "files_of_other_nodes_open": foreign, "addresses_outside_this_computer": elsewhere}

    # -- scenarios ----------------------------------------------------------------------------------
    def relays_agree(self, check, new_order) -> None:
        first = self.start_relay("relay-1", sellers=[self.seller_url("alice")])
        second = self.start_relay("relay-2", relays=[first], sellers=[self.seller_url("bob")])
        third = self.start_relay("relay-3", relays=[first, second])

        def known():
            by = self.look("buyer", third)["by"]
            return all(by[n]["state"] == "fresh" for n in ("alice", "bob"))

        self.until(known, "statements of both sellers")
        check("a relay that asks no seller knows both", True)

        def all_say():  # the second one hears of alice only when it asks the first one again, which may be after the third one did
            now = self.look("dora", first, second, third)
            return set(now["by"]["alice"]["heard_from"]) == {first, second, third} and now

        found = self.until(all_say, "all three relays to say who alice is")
        check("the other buyer sees the same", all(r["state"] == "fresh" and r["price"] == PRICE for r in found["by"].values()))
        check("it is known who said it", True)
        used, files = self.running(), self.kept_files()
        self.results[-1] |= {"programs": used, "files": files}
        check("every program is there", {"dev chain", "provider run", "market api", "market hall", "relay run"} == {p["program"] for p in used})
        check("nobody opens files of others", not any(p.get("files_of_other_nodes_open") for p in used))
        check("nobody listens or connects outside this computer", not any(p.get("addresses_outside_this_computer") for p in used))
        check("relays keep nothing", all(files[f"relay-{n}"] == ["deployment.json"] for n in (1, 2, 3)))
        orders = {name for name, kept in files.items() if any("orders" in k or "streams" in k for k in kept)}
        check("order records only with those who trade", orders <= {"alice", "bob", "direct", "buyer", "dora"})
        keys = [name for name, kept in files.items() if any(k.endswith("test-key") for k in kept)]
        check("keys only with those who trade", set(keys) == {"alice", "bob", "direct", "buyer", "dora"})

    def with_relays(self, check, new_order) -> None:
        said = self.look("buyer", self.relay_url("relay-3"))["by"]["alice"]
        check("found through a relay", (said["state"], said["heard_from"]) == ("fresh", [self.relay_url("relay-3")]))
        self.kill_relay("relay-1")  # it was the only one that asked alice, and what it said grows old meanwhile
        self.purchase("alice", check)

    def one_stopped(self, check, new_order) -> None:
        def old():
            by = self.look("buyer", *(self.relay_url(f"relay-{n}") for n in (1, 2, 3)))
            return by if by["by"]["alice"]["state"] != "fresh" else None

        found = self.until(old, "news about alice to grow old")
        check("one is not reached, two are", [found["from"][self.relay_url(f"relay-{n}")]["reached"] for n in (1, 2, 3)] == [False, True, True])
        check("old news is called old", found["by"]["alice"]["state"] in ("old", "expired") and found["by"]["bob"]["state"] == "fresh")
        direct = self.look("buyer", options=["--direct"])["by"]["alice"]
        check("the seller itself still says it", (direct["state"], direct["heard_from"]) == ("fresh", [self.seller_url("alice")]))
        said = self.ask("one relay less")["peercompute"]
        check("paid by use, both counted the same", said["counted"] == said["reported"] and said["cost"] == str(WHOLE))
        check("settled", self.decide(said["order"], "confirm")["state"] == "Settled")

    def dishonest(self, check, new_order) -> None:
        out = self.nodes["liar"] / "addresses.json"
        with open(self.folder / f"{len(self.logs)}-liar.log", "w", encoding="utf-8") as log:
            self.logs.append(Path(log.name))
            liar = spawn([sys.executable, str(Path(__file__).with_name("dishonest_relay.py")), self.relay_url("relay-2"), "--hide", self.parties["bob"],
                          "--out", str(out)], cwd=self.nodes["liar"], env=self.env, stdout=log, stderr=log)
        self.processes.append(liar)
        self.of_whom[liar] = "liar", "dishonest relay"
        self.wait_for(liar, out.exists, "dishonest relay")
        self.lies = json.loads(out.read_text(encoding="utf-8"))
        self.open_ports += [int(url.rpartition(":")[2]) for url in self.lies.values()]
        honest = self.relay_url("relay-2")
        self.other_price("bob", PRICE - 1)  # revision 2; the liar still repeats revision 1
        self.until(lambda: self.look("buyer", honest)["by"]["bob"]["state"] == "fresh", "the new listing")

        def alone(way: str) -> dict:
            return self.look("dora", self.lies[way])

        replay = alone("replay")  # before this buyer hears the new one from anybody else
        check("a replaced listing does not come back", replay["by"]["bob"]["state"] in ("not listed", "expired")
              and replay["by"]["bob"]["free"] is None and replay["sources"][0]["reached"])
        changed, forged, withheld, nonsense, slow = self.together(*(
            lambda way=way: alone(way) for way in ("changed", "forged", "withhold", "nonsense", "slow")))
        prices = {"alice": PRICE, "bob": PRICE - 1}
        everything = (changed, forged, replay, withheld, nonsense, slow)
        check("no lie changes a price or adds a listing", all({n: r["price"] for n, r in f["by"].items()} == prices for f in everything))
        check("a changed price is not believed", set(self.why(changed, "changed")) == {"bad signature"})
        check("a listing of a stranger is not shown", self.why(forged, "forged").get("not on the notice board") == 1)
        check("silence hides nobody", withheld["by"]["bob"]["buy_with"] is not None)
        lies = [url for way, url in self.lies.items() if way != "honest"]
        both, everybody, late = self.together(
            lambda: self.look("dora", self.lies["withhold"], honest), lambda: self.look("buyer", *lies, honest, options=["--direct"])["by"],
            lambda: self.cli("buyer", *self.order("bob", 1), code=1).stderr)
        check("silence is noticed", both["from"][self.lies["withhold"]]["says_nothing_about"] == [self.ref("bob")]
              and both["by"]["bob"]["heard_from"] == [honest])
        check("nonsense and silence are not reached", not (nonsense["sources"][0]["reached"] or slow["sources"][0]["reached"]))
        check("among six liars the truth wins", all((r["state"], r["free"] > 0, r["price"]) == ("fresh", True, prices[n]) for n, r in everybody.items()))
        check("the replaced revision cannot be bought", "the listing changed" in late)
        self.other_price("bob", PRICE)  # revision 3, as in the beginning

    def why(self, found: dict, way: str) -> dict:
        return found["from"][self.lies[way]]["not_believed"]

    def other_price(self, name: str, price: int) -> None:
        text = (self.nodes[name] / "provider.toml").read_text(encoding="utf-8")
        changed = self.nodes[name] / "other.toml"
        changed.write_text(text.replace(f"price = {PRICE}", f"price = {price}"), encoding="utf-8")
        self.cli(name, "market", "publish", "other.toml", "chat")

    def replaced(self, check, new_order) -> None:
        """A new, empty relay takes the place of the first one. It also listens to two liars."""
        fourth = self.start_relay("relay-4", relays=[self.lies["changed"], self.lies["replay"], self.relay_url("relay-2")], sellers=[self.seller_url("alice")])
        self.until(lambda: all(r["state"] == "fresh" for r in self.look("dora", fourth)["by"].values()), "both sellers at the new relay")
        check("the new relay knows both after a moment", True)
        self.purchase("bob", check, revision=3)

    def everything_between_gone(self, check, new_order) -> None:
        """While an order is open: all relays, both programs with pages or addresses, and the buyer's own command."""
        self.model.hold()
        buying = self.start("dora", *self.order("alice"))
        self.wait_for(buying, self.model.entered.is_set, "buyer")
        for process in (buying, self.hall.process, self.api):
            kill_tree(process)
        self.kill_relay("relay-2", "relay-3", "relay-4")
        kill_tree(next(p for p, (node, _) in self.of_whom.items() if node == "liar"))
        left = sorted(p["program"] for p in self.running())
        check("only sellers and the chain are left", left == ["dev chain", "provider run", "provider run", "provider run"])
        self.model.release()
        order = new_order()
        self.until(lambda: self.buyer_orders()[order] == "Delivered", "delivery")
        check("the answer comes from the seller", ANSWER in self.cli("dora", "buyer", "fetch", order).stdout)
        steps = json.loads(self.cli("dora", "buyer", "status", order).stdout)
        check("the order can be looked up", (steps["verified"], steps["state"]) == (True, "Delivered"))
        self.cli("dora", "buyer", "confirm", order)
        self.of_dora = order

    def without_any(self, check, new_order) -> None:
        """A new purchase, paid by use, with no relay and no page at all."""
        check("no relay answers", not any(s["reached"] for s in self.look("buyer", *(url for _, url in self.relays.values()))["sources"]))
        self.start_api()  # the buyer's own program
        order = self.ask("no relay at all")["peercompute"]["order"]
        kill_tree(self.api)
        view = json.loads(self.cli("buyer", "market", "streams", order).stdout)
        check("looked up and counted without it", (view["state"], view["cost"]) == ("Delivered", str(WHOLE)))
        self.cli("buyer", "market", "streams", order, "--do", "confirm")

    def one_seller_gone(self, check, new_order) -> None:
        kill_tree(self.programs["bob"])
        offered, others = self.offers(gone=[self.ref("bob")])
        check("only the other one is offered", set(offered) == {self.ref("alice")} and others.get(self.ref("bob")) == "unreachable")
        self.cli("dora", *self.order("bob", 3), code=1)
        self.purchase("alice", check)

    def restarted(self, check, new_order) -> None:
        """A seller and a page come back from their own files. Nobody else kept anything for them."""
        kill_tree(self.programs["alice"])
        for name in ("alice", "bob"):
            self.start_program(name)
        for name in ("alice", "bob"):
            self.wait_ready(name)
        self.hall = Page(self, "dora", "market", "hall")
        view = self.hall("orders/" + self.of_dora)
        check("the page knows the order again", view["state"] == "Settled" and self.hall(f"orders/{self.of_dora}/answer")["output"] == ANSWER)

        def finished() -> int:
            status = json.loads(self.cli("alice", "provider", "status", "--admin-port", self.ports["alice"][1]).stdout)
            return status["orders"].get("closed", 0) >= 3

        self.until(finished, "the old orders of the seller")
        check("the seller knows its orders again", True)
        self.purchase("bob", check, revision=3)

    def known_seller(self, check, new_order) -> None:
        """No listing, no relay: the buyer was told address and seller, for example by a friend."""
        url = self.seller_url("direct")
        self.cli("buyer", "buyer", "buy", url, "--max-spend", PRICE, "--seller", self.parties["bob"], "--prompt-file", "prompt.txt", "--yes", code=1)
        done = self.cli("buyer", "buyer", "buy", url, "--max-spend", PRICE, "--seller", self.parties["direct"], "--prompt-file", "prompt.txt",
                        "--max-tokens", 32, "--yes")
        check("bought directly", ANSWER in done.stdout)

    def without_the_chain(self, check, new_order) -> None:
        """What everybody depends on. The programs are led to an address where nothing answers."""
        nowhere = ("--rpc", f"http://127.0.0.1:{free_port()}")
        found = self.look("buyer", options=["--seller", self.seller_url("alice"), *nowhere])
        row = found["by"]["alice"]
        check("shown as claimed, not for sale", (row["state"], row["price"], row["buy_with"]) == ("fresh", None, None))
        self.cli("buyer", *self.order("alice"), *nowhere, code=1)
        kept = json.loads(self.cli("dora", "buyer", "orders", "--offline").stdout)["orders"]
        check("own records and answers can still be read", len(kept) == 4 and all(o["viewable"] for o in kept))

    def run_all(self) -> None:
        self.set_up()
        paid = dict(payments=1, inferences=1, buyer_transactions=3)
        alice, bob = ({**SETTLED, name: NET} for name in ("alice", "bob"))
        by_use = {"buyer": -WHOLE, "alice": WHOLE - WHOLE // 100, "maintenance": WHOLE // 100}
        self.scenario("three relays, nothing bought", self.relays_agree, {})
        self.scenario("found through a relay, bought from the seller", self.with_relays, alice, "Settled", **paid)
        self.scenario("one relay stopped, paid by use", self.one_stopped, by_use, "Settled", **paid)
        self.scenario("relays that lie", self.dishonest, {})
        self.scenario("replaced by a new, empty relay", self.replaced, bob, "Settled", who="dora", **paid)
        self.scenario("all relays and pages killed during an order", self.everything_between_gone, alice, "Settled", who="dora", **paid)
        self.scenario("paid by use without any relay", self.without_any, by_use, "Settled", **paid)
        self.scenario("one seller gone", self.one_seller_gone, alice, "Settled", who="dora", **paid)
        self.scenario("seller and page restarted from their own files", self.restarted, bob, "Settled", who="dora", **paid)
        self.scenario("known seller without a listing", self.known_seller, {"buyer": -PRICE, "direct": PRICE}, "Settled", **paid)
        self.scenario("the chain cannot be asked", self.without_the_chain, {})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, default=500, help="seconds until the run is abandoned")
    parser.add_argument("--out", type=Path, help="also write the report into this file")
    options = parser.parse_args()
    try:
        report = run(options.timeout, NoCenterRun)
    except (Exception, KeyboardInterrupt) as error:
        report = {"passed": False, "error": describe(error)}
    text = json.dumps(report, indent=2)
    print(text)
    if options.out:
        options.out.write_text(text + "\n", encoding="utf-8", newline="\n")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
