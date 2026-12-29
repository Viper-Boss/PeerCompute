"""Acceptance run of answers that are paid by use, and of a seller with machines in two simulated segments.

  uv run python scripts/streaming_nodes.py

Like `market_nodes.py`: separate programs on this computer, a new test chain, worthless tokens, no real model. A
caller uses the local address of `market api`; the caller, that program and the seller are cut off or killed while an
answer is written. The machines of the seller and the network between them exist only inside its program.
Different counts of both sides cannot be shown here, because these programs count honestly; see tests/test_streaming.py.
"""

import json

import httpx
from demo import free_port, is_open
from hall_nodes import Page
from market_nodes import FEE, NET, PRICE, MarketRun, main
from two_nodes import ANSWER, PROMPT

from peercompute.procs import interrupt_on_termination, kill_tree

INPUT, OUTPUT, LONGEST = 100_000, 400_000, 100  # prices for 1000 characters, and the most characters of an answer


def cost(characters: int) -> int:
    return (INPUT * len(PROMPT) + OUTPUT * characters) // 1000


WHOLE = cost(len(ANSWER))
HALF = cost(len(ANSWER) // 2)


class StreamingRun(MarketRun):
    scenarios = 9
    secret_count = 13  # and the key of the local address, and those of the three simulated machines
    more = {"alice": f"""
[metered]
input_price = {INPUT}
output_price = {OUTPUT}
max_output_chars = 200
[fleet]
simulated = true
seats = 1
machines = 3
here = 1
"""}

    def set_up(self) -> None:
        self.open_ports = []
        super().set_up()
        self.accounts |= {"contract by use": self.plain.deployment.staged_market, "contract by use, earlier rule": self.plain.deployment.metered_market,
                          "contracts by use without fee": self.plain.deployment.staged}
        self.by_use = self.market.by_use()
        self.start_api()
        self.pages = []
        self.console = Page(self, "alice", "provider", "console", "--admin-port", self.ports["alice"][1])

    def start_api(self) -> None:
        self.api_port = free_port()
        self.open_ports.append(self.api_port)
        self.api = self.start("buyer", "market", "api", "--max-spend", PRICE, "--budget", 4 * PRICE, "--port", self.api_port)
        self.wait_for(self.api, lambda: is_open(self.api_port), "local address")
        key = (self.nodes["buyer"] / ".peercompute/buyer/api-key").read_text(encoding="utf-8").strip()
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.api_port}/v1", headers={"authorization": f"Bearer {key}"},
                                 trust_env=False, timeout=60)

    def body(self, seller: str = "alice", stream: bool = False, **ours) -> dict:
        ours = {"listing": self.ref(seller), "max_output_chars": LONGEST, **ours}
        return {"model": "auto", "messages": [{"role": "user", "content": PROMPT}], "stream": stream,
                "peercompute": {k: v for k, v in ours.items() if v is not None}}

    def ask(self, key: str, status: int = 200, **more) -> dict:
        said = self.http.post("/chat/completions", json=self.body(**more), headers={"idempotency-key": key})
        return said.json() if said.status_code == status else {"other status": said.status_code}

    def begin(self, key: str) -> str:
        """Reads the first half, then goes away."""
        self.model.hold()
        heard = ""
        with self.http.stream("POST", "/chat/completions", json=self.body(stream=True), headers={"idempotency-key": key}) as said:
            for line in said.iter_lines():
                if line.startswith("data: {"):
                    heard += json.loads(line[6:])["choices"][0]["delta"].get("content") or ""
                if len(heard) >= len(ANSWER) // 2:
                    return heard
        return heard

    def decide(self, order: str, action: str, status: int = 200) -> dict:
        said = self.http.post(f"/orders/{order}/{action}")
        return said.json() if said.status_code == status else {"other status": said.status_code}

    def buyer_orders(self) -> dict:
        by_use = json.loads(self.cli("buyer", "market", "streams").stdout)["orders"]
        return super().buyer_orders() | {o["order"]: o["state"] for o in by_use}

    def measure(self) -> dict:
        found = super().measure()
        if "contract by use" in self.accounts:
            found["payments"] += sum(len(c.escrow.events.Funded.get_logs(from_block=0)) for c in self.by_use)
        return found

    # -- scenarios ----------------------------------------------------------------------------------
    def answered(self, check, new_order) -> None:
        said = self.ask("answered")
        self.first, ours = said, said["peercompute"]
        check("the whole answer", said["choices"][0]["message"]["content"] == ANSWER)
        check("both sides counted the same", ours["counted"] == ours["reported"] and ours["cost"] == str(WHOLE))
        check("the limit is known", ours["cap"] == str(cost(LONGEST)))
        check("the first character and the speed were measured", ours["first_ms"] >= 0)
        [row] = self.console("state")["status"]["staged"]["orders"]
        check("the seller sees the same", (row["charge"], row["cap"], row["first_ms"] >= 0) == (ours["cost"], ours["cap"], True))
        check("paid by use", self.decide(ours["order"], "confirm")["state"] == "Settled")

    def repeated(self, check, new_order) -> None:
        check("the same key, the same order", self.ask("answered")["choices"] == self.first["choices"])
        check("deciding twice changes nothing", self.decide(self.first["peercompute"]["order"], "confirm")["already"])

    def interrupted_reader(self, check, new_order) -> None:
        check("the first half came before the end", self.begin("cut") == ANSWER[:len(ANSWER) // 2])
        kill_tree(self.api)
        self.model.release()
        self.start_api()
        said = self.ask("cut")
        check("the rest without a gap", said["choices"][0]["message"]["content"] == ANSWER)
        self.advance(601)  # and then nobody decides
        self.until(lambda: self.buyer_orders()[new_order()] == "Settled", "claim by the seller")

    def seller_killed(self, check, new_order) -> None:
        self.begin("killed")
        kill_tree(self.programs["alice"])
        self.start_program("alice")
        self.model.release()
        self.wait_ready("alice")

    def stopped(self, check, new_order) -> None:
        self.begin("stopped")
        order = new_order()
        self.decide(order, "stop")
        self.model.release()
        said = self.ask("stopped")
        check("only what had been written", (said["peercompute"]["finish"], said["peercompute"]["cost"]) == ("stopped", str(HALF)))
        self.decide(order, "confirm")

    def rejected(self, check, new_order) -> None:
        order = self.ask("rejected")["peercompute"]["order"]
        # Read to the end, and so confirmed: a rejection is recorded, but takes nothing back.
        check("what was confirmed is paid", self.decide(order, "reject")["cost"] == str(WHOLE))
        check("nothing more afterwards", self.decide(order, "confirm", 409)["error"]["code"] == "not_now")

    def too_expensive(self, check, new_order) -> None:
        check("above the limit of the request", self.ask("dear", 402, max_spend=cost(LONGEST) - 1)["error"]["code"] == "over_budget")
        check("above the limit of the start", self.ask("dear", 402, max_spend=PRICE + 1)["error"]["code"] == "over_budget")

    def segments(self, check, new_order) -> None:
        seats = self.console("state")["status"]["fleet"]
        check("the free seat is confirmed", (seats["confirmed"], seats["free"], seats["simulated"]) == (True, 1, True))
        check("cut off from the majority", not self.console("fleet", {"cut": True})["confirmed"])
        check("no order without a sure seat", self.ask("segments", 503)["error"]["code"] in ("no_offer", "unconfirmed"))
        check("back together", self.console("fleet", {"cut": False})["confirmed"])

    def fixed_price(self, check, new_order) -> None:
        said = self.ask("fixed", seller="alice", max_output_chars=None, billing="fixed")
        check("one price, tokens as the seller says", said["peercompute"]["billing"] == "fixed" and said["usage"]["completion_tokens"] == 2)
        self.cli("buyer", "buyer", "confirm", said["peercompute"]["order"])

    def run_all(self) -> None:
        self.set_up()
        paid = dict(payments=1, inferences=1)

        def split(price: int) -> dict:
            return {"buyer": -price, "alice": price - price // 100, "maintenance": price // 100}

        self.scenario("answer paid by use", self.answered, split(WHOLE), "Settled", buyer_transactions=3, **paid)
        self.scenario("same request again", self.repeated, {})
        self.scenario("caller gone and program killed in the middle", self.interrupted_reader, split(WHOLE), "Settled", buyer_transactions=2, **paid)
        self.scenario("seller killed in the middle", self.seller_killed, {}, "Refunded", buyer_transactions=2, **paid)
        self.scenario("stopped in the middle", self.stopped, split(HALF), "Settled", buyer_transactions=3, **paid)
        self.scenario("rejected", self.rejected, split(WHOLE), "Rejected", buyer_transactions=3, **paid)
        self.scenario("above a limit", self.too_expensive, {})
        self.scenario("two segments", self.segments, {})
        self.scenario("fixed price next to it", self.fixed_price, {"buyer": -PRICE, "alice": NET, "maintenance": FEE}, "Settled",
                      buyer_transactions=3, **paid)

    # -- afterwards ---------------------------------------------------------------------------------
    def books(self) -> dict:
        first, second = self.together(*(lambda n=n: json.loads(self.cli(n, "market", "fees").stdout) for n in self.readers))
        fees = sum(r["maintenance_fee"] for r in self.results)
        return {
            "same_for_everybody": all(first[k] == second[k] for k in ("booked", "balance", "locked", "rows")),
            "add_up": first["books_agree"] and second["books_agree"], "orders": first["rows_total"], "fees_booked": int(first["booked"]),
            "fees_match_the_balance": int(first["booked"]) == fees == int(first["balance"]), "nothing_left_locked": first["locked"] == "0"}

    def secrets(self) -> list[str]:
        keys = [p.read_text(encoding="utf-8").strip() for p in self.nodes["buyer"].rglob("api-key")]
        return super().secrets() + keys

    def stop_all(self) -> dict:
        done = super().stop_all()
        done["ports_still_open"] += sum(map(is_open, [*self.open_ports, *(p.port for p in getattr(self, "pages", ()))]))
        return done


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main(StreamingRun, __doc__))
