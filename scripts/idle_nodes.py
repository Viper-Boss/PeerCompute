"""Acceptance run of selling while idle: made-up signals, and two sellers' programs that share one card.

  uv run python scripts/idle_nodes.py

Like `market_nodes.py`: separate programs on this computer, a new test chain, worthless tokens, no real model. No
device is read; `peercompute dev idle-signals` writes made-up states of a computer. The times are much shorter than
in the example configuration.
"""

import json
import time

from market_nodes import FEE, NET, PRICE
from reservation_nodes import ReservationRun, main
from two_nodes import ANSWER, Failed

from peercompute.procs import interrupt_on_termination, kill_tree

IDLE = """
[idle]
enabled = true
signals_file = "signals.json"
signal_timeout = 3
listing = "chat"
min_vram_gb = 8
max_power_w = 200
max_temperature_c = 70
settle_seconds = 2
min_change_interval = 0
"""


def handoff_ready(status: object) -> bool:
    """True only when the seller is closed, handoff finished, and shared pool is readable and idle."""
    if not isinstance(status, dict):
        return False
    idle = status.get("idle")
    capacity = status.get("capacity")
    load = status.get("load")
    inf = capacity.get("inference") if isinstance(capacity, dict) else None
    pool = load.get("pool") if isinstance(load, dict) else None
    return (
        isinstance(idle, dict)
        and idle.get("open") is False
        and idle.get("handoff_complete") is True
        and idle.get("releasing") is False
        and isinstance(inf, dict)
        and type(inf.get("reserved")) is int
        and inf["reserved"] == 0
        and type(inf.get("pending_releases")) is int
        and inf["pending_releases"] == 0
        and isinstance(pool, dict)
        and type(pool.get("slots")) is int
        and pool["slots"] > 0
        and type(pool.get("reserved")) is int
        and pool["reserved"] == 0
        and type(pool.get("running")) is int
        and pool["running"] == 0
    )


class IdleRun(ReservationRun):
    """Alice sells while idle. Bob always sells and uses the same card."""

    scenarios = 6

    def start_program(self, name: str) -> None:
        if name == "alice" and name not in self.programs:
            path = self.nodes[name] / "provider.toml"
            path.write_text(path.read_text(encoding="utf-8") + IDLE, encoding="utf-8")
            self.signals = None
        super().start_program(name)

    def publish(self, name: str) -> None:
        if name != "alice":  # she never publishes by hand
            super().publish(name)

    def signal(self, *options) -> None:
        if self.signals:
            kill_tree(self.signals)
        self.signals = self.start("alice", "dev", "idle-signals", "signals.json", "--seconds", 500, *options)

    def status(self) -> dict:
        return json.loads(self.cli("alice", "provider", "status", "--admin-port", self.ports["alice"][1]).stdout)

    def wait_open(self, is_open: bool) -> dict:
        def ready():
            status = self.status()
            return status if status["idle"]["open"] is is_open else None

        return self.until(ready, "seller open" if is_open else "seller closed")

    def wait_handoff(self) -> dict:
        def ready():
            status = self.status()
            return status if handoff_ready(status) else None

        return self.until(ready, "seller closed and reservation released")

    def sent(self) -> int:
        return self.plain.w3.eth.get_transaction_count(self.parties["alice"])

    # -- scenarios ----------------------------------------------------------------------------------
    def permitted(self, check):
        self.signal()
        self.until((self.nodes["alice"] / "signals.json").exists, "signals")
        idle = json.loads(self.cli("alice", "provider", "idle-check", "provider.toml").stdout)
        check("idle, but not allowed", idle["obstacles"] == [] and not idle["allowed"] and not self.status()["idle"]["open"])
        check("not listed", self.ref("alice") not in self.listed())
        self.cli("alice", "provider", "idle-allow", "provider.toml", "--yes")
        self.wait_open(True)
        self.until(lambda: self.ref("alice") in self.listed(), "listing")
        check("sells", ANSWER in self.cli("buyer", *self.order("alice")).stdout)
        return {"buyer": -PRICE, "alice": NET, "maintenance": FEE}, {"buyer": 3}, 1

    def owner_returns(self, check):
        before = self.sent()
        service, url, kept = self.hold("rival", "alice")
        self.refused(check, "buyer", "bob")
        self.signal("--owner-active")
        status = self.wait_handoff()
        check("released before the reservation expired", time.time() < kept.expiresAt)
        check("no pending reservation releases", status["capacity"]["inference"]["pending_releases"] == 0)
        check("the other seller has the card at once", ANSWER in self.cli("buyer", *self.order("bob")).stdout)
        done = self.cli("buyer", *self.order("alice"), code=1)
        check("no new order", "not accepting" in done.stderr or "paused" in done.stderr)
        check("no reason is told", not any(w in done.stderr for w in ("owner", "idle", "signal")))
        check("closing needed no transaction", self.sent() == before)
        return {"buyer": -PRICE, "bob": NET, "maintenance": FEE}, {"buyer": 3}, 1

    def while_running(self, check):
        self.signal()
        self.wait_open(True)
        self.model.entered.clear()
        self.model.hold()
        program = self.start("buyer", *self.order("alice"))
        self.wait_for(program, self.model.entered.is_set, "inference")
        self.signal("--owner-active")
        self.wait_open(False)
        self.model.release()
        self.until(lambda: program.poll() is not None, "end of the running order")
        check("the running answer was finished", program.returncode == 0)
        return {"buyer": -PRICE, "alice": NET, "maintenance": FEE}, {"buyer": 3}, 1

    def paid_and_killed(self, check):
        self.signal()
        self.wait_open(True)
        service, url = self.python_buyer("buyer"), f"http://127.0.0.1:{self.ports['alice'][0]}"
        purchase = service.fund(url, service.request_offer(url, PRICE), "a question", 8, reserve=True)
        kill_tree(self.programs["alice"])
        self.signal("--owner-active")
        self.start_program("alice")
        self.wait_ready("alice")
        check("closed after the start", not self.status()["idle"]["open"])
        self.until(lambda: self.market.order(purchase.order_id).state == "Refunded", "refund")
        return {}, {"buyer": 2}, 0

    def signal_lost(self, check):
        self.signal()
        self.wait_open(True)
        kill_tree(self.signals)
        status = self.wait_open(False)
        check("nothing known counts as needed", status["idle"]["reasons"] == ["no fresh signal"])
        return {}, {}, 0

    def card_taken(self, check):
        service, url, kept = self.hold("rival", "bob")
        self.signal()
        self.until(lambda: self.status()["idle"]["reasons"] == ["the shared hardware is in use"], "the card to be seen")
        check("does not open", not self.status()["idle"]["open"])
        service.release(url, kept.orderId)
        self.wait_open(True)
        self.cli("alice", "provider", "idle-revoke")
        self.wait_open(False)
        said = (self.nodes["alice"] / "signals.json").read_text(encoding="utf-8")
        if "simulated" not in said:
            raise Failed("check failed", "signals are marked as made up")
        check("only one transaction for the listing all the time", self.status()["idle"]["listing_changes_today"] == 1)
        return {}, {}, 0

    def run_all(self) -> None:
        self.set_up()
        self.trial("nothing without permission, then listed by itself", self.permitted)
        self.trial("owner returns during a reservation", self.owner_returns)
        self.trial("owner returns during an answer", self.while_running)
        self.trial("paid, not started, seller killed", self.paid_and_killed)
        self.trial("signals lost", self.signal_lost)
        self.trial("shared card taken, permission withdrawn", self.card_taken)


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main(IdleRun, __doc__))
