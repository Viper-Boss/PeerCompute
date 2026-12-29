"""Acceptance run of trade between separate programs and between separate markets.

  uv run python scripts/interop_nodes.py

One new test chain, one worthless token, two markets with contracts, notice boards and maintenance addresses of their
own, and one seller program in each, next to one for direct sales. The buyer is `interop/client.mjs`: a small program for
Node that uses only `interop/format.json` and nothing of the Python code. It was written by the authors of PeerCompute,
because no foreign implementation exists; so this shows that the public format is sufficient, and not that anybody
else has implemented it. One computer, no real model.
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import fields, replace
from pathlib import Path

from demo import answers, free_port, is_open
from eth_utils import to_checksum_address
from two_nodes import ANSWER, CONFIG, PRICE, PROMPT, START, Failed, Run, describe
from upgrade_nodes import BY_USE, FEE, LONGEST, METERED

from peercompute import devchain
from peercompute.chain import Chain, Deployment
from peercompute.procs import interrupt_on_termination, stop

CLIENT = Path(__file__).resolve().parents[1] / "interop" / "client.mjs"
SELLERS = ("seller-a", "seller-b", "direct")
SHARED = ("chain_id", "escrow", "token", "metered")  # by both markets: the token, and the contracts without a fee


class InteropRun(Run):
    names = ("operator", *SELLERS, "client")
    scenarios = 5

    def client(self, options: dict, code: int = 0, command: str = "trade") -> dict | str:
        done = subprocess.run(["node", str(CLIENT), command], input=json.dumps(options), cwd=self.nodes["client"], env=self.env,
                              capture_output=True, encoding="utf-8", timeout=self.left("client"))
        if done.returncode != code:
            print("client:", done.stderr.strip()[-200:], file=sys.stderr)  # its own words, not for the report
            raise Failed("wrong exit code", "client", exit_code=done.returncode, expected=code)
        return done.stderr if code else json.loads(done.stdout)

    def trade(self, market: str = "a", code: int = 0, **more) -> dict | str:
        """`market`: whose contract addresses the client has."""
        return self.client({"rpc": self.rpc, "key": "client-key", "deployment": f"market-{market}.json", "way": "market", "metered": False,
                            "prompt": PROMPT, "maxTokens": 32, "maxOutput": LONGEST, "maxSpend": PRICE, "end": "confirm", **more}, code)

    def set_up(self) -> None:
        self.rpc = self.env["PEERCOMPUTE_RPC"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        file = self.nodes["operator"] / "deployment.json"
        self.wait_for(chain, file.exists, "test chain")
        first = Deployment.load(file)
        second = devchain.extend(self.rpc, replace(first, **{f.name: None for f in fields(first) if f.name not in SHARED}), "0x" + "5a" * 20)
        self.deployments = {"a": first, "b": second}
        self.markets = {name: Chain(self.rpc, d).market() for name, d in self.deployments.items()}
        for name, deployment in self.deployments.items():
            deployment.save(self.nodes["client"] / f"market-{name}.json")
            deployment.save(self.nodes[f"seller-{name}"] / "deployment.json")
        shutil.copy(file, self.nodes["direct"])
        addresses = self.together(*(lambda n=n: self.cli(n, "provider", "address").stdout.strip() for n in SELLERS))
        self.parties = dict(zip(SELLERS, addresses, strict=True)) | {"client": to_checksum_address(self.trade(address=True)["address"])}
        for name, address in self.parties.items():
            self.cli("operator", "dev", "faucet", address, "--amount", START if name == "client" else 0)
        self.ports = {n: (free_port(), free_port()) for n in SELLERS}
        self.programs = {}
        for name, (public, admin) in self.ports.items():
            config = CONFIG.format(public=public, admin=admin, price=PRICE, model=self.model.url) + METERED
            (self.nodes[name] / "provider.toml").write_text(config, encoding="utf-8")
            self.programs[name] = self.start(name, "provider", "run", "provider.toml", *([] if name == "direct" else ["--market"]))
        for name in SELLERS:
            self.wait_for(self.programs[name], lambda n=name: answers(self.url_of(n) + "/v0/info"), "seller")
        self.together(*(lambda n=n: self.cli(n, "market", "publish", "provider.toml", "chat") for n in SELLERS[:2]))

    def url_of(self, seller: str) -> str:
        return f"http://127.0.0.1:{self.ports[seller][0]}"

    def money(self) -> dict[str, int]:
        a, b = self.markets.values()
        held = {n: a.balance(address) for n, address in self.parties.items()}
        held |= {f"maintenance {n}": a.balance(m.maintenance) for n, m in self.markets.items()}
        contracts = [a.deployment.escrow, b.deployment.escrow, a.metered().deployment.escrow, b.metered().deployment.escrow,
                     a.direct().deployment.escrow, a.direct().metered().deployment.escrow]
        return held | {"contracts": sum(map(a.balance, contracts))}

    def scenario(self, name: str, action, changes: dict) -> None:
        result = {"name": name, "passed": False, "checks": {}}
        self.results.append(result)
        began, before, calls = time.monotonic(), self.money(), self.model.calls

        def check(what: str, passed: bool) -> None:
            result["checks"][what] = bool(passed)
            if not passed:
                raise Failed("check failed", what)

        try:
            action(check)
        finally:
            after = self.money()
            result["balance_changes"] = {n: after[n] - before[n] for n in after if after[n] != before[n]}
            result["inferences"], result["seconds"] = self.model.calls - calls, round(time.monotonic() - began, 1)
        check("balance changes", result["balance_changes"] == {k: v for k, v in changes.items() if v})
        result["passed"] = True

    # -- scenarios ----------------------------------------------------------------------------------
    def sold(self, check, said: dict, state: str, cost: int, fee: int) -> None:
        check("answer, receipt and contract agree", said["output"] == ANSWER and said["state"] == state)
        check("the client expected this cost and fee", (int(said["cost"]), int(said["fee"])) == (cost, fee))

    def fixed(self, check) -> None:
        for market in "ab":
            self.sold(check, self.trade(market, listing="chat", save=f"evidence-{market}.json"), "Settled", PRICE, FEE)
        self.sold(check, self.trade(way="direct", url=self.url_of("direct"), seller=self.parties["direct"]), "Settled", PRICE, 0)

    def rejected(self, check) -> None:
        self.sold(check, self.trade(listing="chat", end="reject"), "Rejected", PRICE // 2, PRICE // 2 // 100)

    def by_use(self, check) -> None:
        for market, end, state, cost in (("a", "confirm", "Settled", BY_USE), ("b", "reject", "Rejected", BY_USE // 2)):
            said = self.trade(market, listing="chat", metered=True, end=end)
            check("both sides counted the same", said["counted"] == [len(PROMPT), len(ANSWER)])
            self.sold(check, said, state, cost, cost // 100)
        self.sold(check, self.trade(way="direct", metered=True, url=self.url_of("direct"), seller=self.parties["direct"]), "Settled", BY_USE, 0)

    def gas_prices(self) -> list[int]:
        """What the client offered for each of its transactions."""
        w3, me = self.markets["a"].w3, self.parties["client"]
        blocks = (w3.eth.get_block(n, True) for n in range(w3.eth.block_number + 1))
        return [t["gasPrice"] for b in blocks for t in b["transactions"] if t["from"] == me]

    def never_mixed(self, check) -> None:
        """The client has the contracts of market B and is sent to the seller of market A, and so on."""
        before = self.payments()
        to_a = dict(url=self.url_of("seller-a"), seller=self.parties["seller-a"])
        check("a quote of the other market", "does not fit: market contract" in self.trade("b", 1, **to_a))
        check("a quote by use of the other market", "refused: bad_signature" in self.trade("b", 1, metered=True, **to_a))
        check("a quote with a fee where there should be none", "market contract" in self.trade("a", 1, way="direct", **to_a))
        folder = self.nodes["client"]
        evidence = {n: json.loads((folder / f"evidence-{n}.json").read_text(encoding="utf-8")) for n in "ab"}
        check("a receipt fits its own order", self.client({"kind": "Receipt", **evidence["a"]}, command="check") == {"receipt": "fits"})
        other = {"kind": "Receipt", **evidence["a"], "contract": evidence["b"]["contract"]}
        check("and no other market", "not signed" in self.client(other, 1, "check"))
        swapped = {"kind": "Receipt", **evidence["b"], "receipt": evidence["a"]["receipt"], "signature": evidence["a"]["signature"]}
        check("nor another order", "not signed" in self.client(swapped, 1, "check"))
        check("nothing was paid", self.payments() == before)

    def payments(self) -> int:
        a, b = self.markets.values()
        found = [a, b, a.metered(), b.metered(), a.direct(), a.direct().metered()]
        return sum(len(c.escrow.events.Funded.get_logs(from_block=0)) for c in found)

    def books(self, check) -> None:
        """Each market's own program tells the fees of its own market only, and every receiver has exactly those."""
        a, b = self.together(*(lambda n=n: json.loads(self.cli(f"seller-{n}", "market", "fees").stdout) for n in "ab"))
        expected = {"a": FEE + PRICE // 2 // 100 + BY_USE // 100, "b": FEE + BY_USE // 2 // 100}
        for name, said in (("a", a), ("b", b)):
            check(f"the books of market {name} agree", said["books_agree"] and int(said["booked"]) == int(said["balance"]) == expected[name])
            check(f"its fee went to its own address ({name})", self.markets[name].balance(self.markets[name].maintenance) == expected[name])
        ids = [{r["order"] for r in said["rows"] if r["way"] != "direct" and "without" not in r["way"] and r["booked"] != "0"} for said in (a, b)]
        check("no order is in both", not ids[0] & ids[1] and (len(ids[0]), len(ids[1])) == (3, 2))
        # A client that raises the price which the chain suggests raises the next suggestion with it.
        check("the client's price for gas does not climb", max(self.gas_prices()) <= 3 * 10**9)
        lists = self.together(*(lambda n=n: json.loads(self.cli(f"seller-{n}", "market", "list").stdout)["listings"] for n in "ab"))
        check("each market lists its own seller", [[e["listing"] for e in found] for found in lists] == [
            [f"{self.parties['seller-a']}/chat"], [f"{self.parties['seller-b']}/chat"]])

    def run_all(self) -> None:
        self.set_up()
        net, half = PRICE - FEE, PRICE // 2
        self.scenario("fixed price in two markets and without one", self.fixed, {
            "client": -3 * PRICE, "seller-a": net, "seller-b": net, "direct": PRICE, "maintenance a": FEE, "maintenance b": FEE})
        self.scenario("rejected", self.rejected, {"client": -half, "seller-a": half - half // 100, "maintenance a": half // 100})
        used = BY_USE // 2
        self.scenario("paid by use", self.by_use, {
            "client": -2 * BY_USE - used, "seller-a": BY_USE - BY_USE // 100, "seller-b": used - used // 100, "direct": BY_USE,
            "maintenance a": BY_USE // 100, "maintenance b": used // 100})
        self.scenario("nothing of one market in the other", self.never_mixed, {})
        self.scenario("fees of each market", self.books, {})

    # -- afterwards ---------------------------------------------------------------------------------
    def secrets(self) -> list[str]:
        files = [p for node in self.nodes.values() for name in ("test-key", "admin-token", "client-key") for p in node.rglob(name)]
        return [*(p.read_text(encoding="utf-8").strip().removeprefix("0x") for p in files), PROMPT, ANSWER]

    def stop_all(self) -> dict:
        self.model.release()
        killed = sum(not stop(process) for process in reversed(self.processes))
        self.model.close()
        ports = [self.chain_port, self.model.port, *(p for pair in getattr(self, "ports", {}).values() for p in pair)]
        return {"programs_that_had_to_be_killed": killed, "ports_still_open": sum(map(is_open, ports))}


def run(timeout: float) -> dict:
    report = {"scope": "one computer, loopback only, test tokens, no real model; the other client was written by the same authors",
              "price": PRICE, "fee_percent": 1, "passed": False, "error": None}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        nodes = InteropRun(Path(name), timeout)
        try:
            nodes.run_all()
        except (Exception, KeyboardInterrupt) as error:
            running = [r["name"] for r in nodes.results if not r["passed"]]
            report["error"] = {"scenario": running[-1] if running else None, **describe(error)}
        finally:
            cleanup = nodes.stop_all()
            secrets = nodes.secrets()
            logs = "".join(p.read_text(encoding="utf-8") for p in nodes.logs)
    report["scenarios"] = nodes.results
    # Three keys and three admin tokens of the sellers, the client's key, the prompt and the answer.
    report["logs_are_clean"] = len(secrets) == 9 and not any(s in logs for s in secrets)
    report["cleanup"] = {**cleanup, "temporary_folder_removed": not Path(name).exists()}
    report["passed"] = (report["error"] is None and len(nodes.results) == nodes.scenarios and all(r["passed"] for r in nodes.results)
                        and report["logs_are_clean"] and report["cleanup"] == {
                            "programs_that_had_to_be_killed": 0, "ports_still_open": 0, "temporary_folder_removed": True})
    if any(secret in json.dumps(report) for secret in secrets):
        return {"passed": False, "error": {"category": "private data in the report"}}
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, default=300, help="seconds until the run is abandoned")
    timeout = parser.parse_args().timeout
    try:
        report = run(timeout)
    except (Exception, KeyboardInterrupt) as error:
        report = {"passed": False, "error": describe(error)}
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main())
