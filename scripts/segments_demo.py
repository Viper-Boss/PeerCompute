"""Two simulated network segments: who has a free seat, who may sell it, and what happens when they are cut apart.

  uv run python scripts/segments_demo.py

Everything happens inside this one program: the machines, the peers, the clock and the network between them. No real
connection is made, no chain is used and no money exists. Prints a JSON report and exits with 0 only if nothing was
sold twice and nothing old was believed.
"""

import json
import secrets
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from eth_account import Account

from peercompute import discovery, market
from peercompute.fleet import NoMajority, SimulatedFleet
from peercompute.protocol import Terms

ESCROW, MACHINES, SEATS, ROUNDS, CALLERS = "0x" + "11" * 20, 5, 3, 20, 12
START = 1_800_000_000


def order() -> str:
    return "0x" + secrets.token_hex(32)


def main() -> int:
    seller, clock, steps = Account.create(), SimpleNamespace(now=START), []

    def step(name: str, passed: bool, **numbers) -> None:
        steps.append({"step": name, "passed": bool(passed), **numbers})
        print(name, file=sys.stderr, flush=True)  # tells a slow run from one that hangs

    terms = Terms(model="simulated", revision="none", weights_sha256="none", quantization="none", license="none", backend="simulated",
                  max_prompt_chars=100, max_output_tokens=10)
    listing = market.Listing(version=1, name="chat", url="http://127.0.0.1:9000", market=ESCROW, price=1000, capacity=SEATS,
                             delivery_window=60, review_window=60, terms=terms)
    board = [market.Entry(seller.address, b"", 1, "active", listing=listing)]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        fleet = SimulatedFleet(Path(folder), seller, ESCROW, seats=SEATS, machines=MACHINES, here=3, wall=lambda: clock.now)
        gates = [fleet.gateway(n) for n in range(MACHINES)]
        left, right = gates[0], gates[4]  # one in each segment
        near, far = (discovery.Peer(ESCROW, wall=lambda: clock.now) for _ in range(2))

        def sell(gate, name=None, seconds=60):
            try:
                return gate.take(name or order(), clock.now + seconds)
            except NoMajority:
                return None

        def say(gate, number: int):
            return discovery.announce(seller, ESCROW, address, listing.to_bytes().decode(), number, gate.view(), clock.now, digest)

        address, digest = Account.create().address, fleet.members.digest()
        try:
            # 1. Many callers at every gateway at once.
            most = refused = 0
            for _ in range(ROUNDS):
                ready = threading.Barrier(CALLERS)

                def grab(n, ready=ready):
                    name = order()
                    ready.wait()
                    return gates[n % MACHINES], name, sell(gates[n % MACHINES], name)

                with ThreadPoolExecutor(CALLERS) as pool:
                    got = list(pool.map(grab, range(CALLERS)))
                most = max(most, sum(bool(proof) for *_, proof in got))
                refused += sum(not proof for *_, proof in got)
                for gate, name, _ in got:
                    gate.give_back(name)
            step("concurrent requests for the same seats", 0 < most <= SEATS and left.view()["free"] == SEATS, rounds=ROUNDS,
                 callers=CALLERS, seats=SEATS, most_sold_at_once=most, refused=refused)

            # 2. News travels, and gets old.
            first = say(left, 1)
            near.take(first)
            near.exchange(far)
            [row] = far.view(board)
            step("both segments hear of it", row["state"] == "fresh" and row["free"] == SEATS, age_s=row["age_s"], free=row["free"])

            # 3. Cut apart. Three machines are on the left, two on the right.
            kept = order()
            promised = sell(left, kept, 40)
            fleet.wires.cut = True
            small, big = sell(right), sell(left)
            step("cut apart: only the side with the majority sells", promised and big and not small, left=left.view()["free"],
                 right=right.view()["free"], right_confirmed=right.view()["confirmed"])
            clock.now += 5
            near.take(say(left, 2))
            clock.now += discovery.FRESH
            [row] = far.view(board)
            step("without news the number counts as old", row["state"] == "old" and not row["may_ask"], age_s=row["age_s"])

            # 4. No side has a majority any more.
            fleet.wires.down.add(fleet.keys[1].address)
            lonely = sell(left)
            view = left.view()
            step("no majority anywhere: nothing is sold", lonely is None and not view["confirmed"] and view["free"] is None)
            fleet.wires.down.clear()

            # 5. Together again. The seats sold on the left still count for the right.
            fleet.wires.cut = False
            for gate in gates:
                gate.tidy()
            near.exchange(far)
            extra = [proof for _ in range(SEATS + 2) if (proof := sell(right))]
            step("together again: seats sold meanwhile are not sold twice", len(extra) == SEATS - 2, still_kept=2, sold_after=len(extra))
            step("the newer number wins on both sides", near.view(board) == far.view(board) and far.view(board)[0]["free"] == 1,
                 free=far.view(board)[0]["free"])

            # 6. A recorded statement is played back.
            again = [far.take(first)]
            clock.now += discovery.LONGEST
            again.append(discovery.Peer(ESCROW, wall=lambda: clock.now).take(first))
            step("a recorded listing is refused", again == ["older than known", "expired"], answers=again)
        finally:
            for thing in (*gates, fleet):
                thing.close()
    report = {"scope": "one program, simulated machines and network, no money", "machines": MACHINES, "steps": steps,
              "passed": len(steps) == 8 and all(s["passed"] for s in steps)}
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
