"""Programs that end anywhere, and folders that are put back: is anything run, paid, delivered or given back twice?

  uv run python scripts/recovery_lab.py [--seed 22] [--older 8] [--workers 4] [--out report.json]

One buyer's program for others (`market serve`) and one seller, both the real ones of this version, talk over local HTTP and
trade on a new local test chain: worthless tokens, invented text, no model. Each thing that one of them does and that lasts
is a step: a line in its database, a record, a request, a transaction, a piece of the answer. In every trial the program of
one side ends right after one of these steps, without any chance to tidy up, and starts again with what is on the disk.

- crash: with the folder as it was at that step. Every step of every kind of order and of both sides is tried.
- older: with the folder as it was at an earlier step, chosen by the seed.

Then the client repeats its request with the same key, both sides are compared with the chain, and whatever is held back is
settled by the owner. Afterwards one more, new request has to go through. At the end every coin is counted.
Exits with 0 only if nothing happened twice and all money adds up. A few minutes.
"""

import argparse
import asyncio
import contextlib
import json
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import uvicorn

from peercompute import buyer as fixed_side
from peercompute import devchain, metered, reconcile, recovery
from peercompute import market as trading
from peercompute.api import Requests, Wish
from peercompute.backends import Generation, SimulatedBackend
from peercompute.buyer import BuyerService
from peercompute.chain import Chain
from peercompute.config import ProviderConfig
from peercompute.local import load_or_create_key, write_private
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store
from peercompute.webui import Problem, explain

SIDES, KINDS = ("buyer", "seller"), ("fixed", "metered", "staged")
START, PRICE = 9_000_000, 250_001
PIECES = ("模拟", "回答", "，没", "有运", "行任", "何模", "型。")
CONFIG = {
    "server": {"requests_per_minute": 100_000},
    "offer": {"price": PRICE, "quote_ttl": 60, "delivery_window": 120, "review_window": 60, "result_ttl": 100, "inference_timeout": 20,
              "max_concurrency": 4},
    "metered": {"input_price": 100_000, "output_price": 400_000, "max_output_chars": 200, "step_chars": 6, "confirm_wait": 5},
    "terms": {"model": "simulated", "revision": "none", "weights_sha256": "none", "quantization": "none", "license": "none",
              "backend": "simulated", "max_prompt_chars": 100, "max_output_tokens": 64},
}


class Ended(RuntimeError):
    """The program is gone. Whatever still runs of it here reaches neither the disk nor anybody else."""


class Steps:
    """Counts what one side does. After step `keep` its folder is copied, and after step `end` it does nothing any more."""

    def __init__(self, home: Path, copy: Path, keep: int | None = None, end: int | None = None):
        self.home, self.copy, self.keep, self.end = home, copy, keep, end
        self.names, self.over, self.lock = [], threading.Event(), threading.RLock()

    def alive(self) -> None:
        if self.over.is_set():
            raise Ended

    def did(self, name: str) -> None:
        with self.lock:
            self.alive()
            self.names.append(name)
            if len(self.names) == (self.end if self.keep is None else self.keep):
                copy_folder(self.home, self.copy)
            if len(self.names) == self.end:
                self.over.set()
                raise Ended

    def finish(self) -> bool:
        """The program has nothing more to do. If its end was planned for a later step, it ends here, after its last one:
        a plan left open would end it somewhere in the next question. Whether the program is over."""
        with self.lock:
            if self.end is not None and not self.over.is_set():
                if self.keep is None or self.keep > len(self.names):
                    copy_folder(self.home, self.copy)
                self.over.set()
            return self.over.is_set()

    def around(self, name, call):
        def counted(*args, **more):
            self.alive()
            made = call(*args, **more)
            if said := name(*args) if callable(name) else name:
                self.did(said)
            return made

        return counted


def copy_folder(home: Path, to: Path, only=None) -> None:
    """What a program would find after it was ended at this moment: complete files, and whole transactions."""
    for path in sorted(home.rglob("*")):
        name = path.relative_to(home)
        if not path.is_file() or path.name.endswith((".lock", "-journal")) or path.name.startswith(".") or only and name.as_posix() not in only:
            continue
        (to / name).parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".sqlite":
            source, copy = sqlite3.connect(path), sqlite3.connect(to / name)
            with contextlib.closing(source), contextlib.closing(copy):
                source.backup(copy)
        else:
            shutil.copyfile(path, to / name)


class Writer(SimulatedBackend):
    """Counts the runs of each question. `steps` belongs to the seller's program that is running now."""

    def __init__(self):
        self.runs, self.steps = {}, None

    def _begins(self, prompt: str) -> None:
        self.steps.alive()
        self.runs[prompt] = self.runs.get(prompt, 0) + 1

    def generate(self, prompt, max_tokens, temperature, seed):
        steps = self.steps
        self._begins(prompt)
        steps.did("the model began")
        steps.did("the model ended")
        return Generation("".join(PIECES), len(prompt), len(PIECES))

    def stream(self, prompt, max_tokens, temperature, seed):
        steps = self.steps
        self._begins(prompt)
        for piece in PIECES:
            steps.did("a piece of the answer")
            yield piece
            time.sleep(0.04)


class Served:
    """The seller's address. `cut` ends all connections as the end of a program does: without an answer."""

    def __init__(self, app, steps: Steps, port: int):
        async def until_the_end(scope, receive, send):
            async def tell(message):
                if steps.over.is_set():
                    await asyncio.sleep(60)
                await send(message)
            try:
                await app(scope, receive, tell)
            except Ended:
                await asyncio.sleep(60)

        self.server = uvicorn.Server(uvicorn.Config(until_the_end, host="127.0.0.1", port=port, log_level="critical", lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.01)

    def cut(self) -> None:
        for connection in list(self.server.server_state.connections):
            with contextlib.suppress(RuntimeError, AttributeError):
                connection.loop.call_soon_threadsafe(connection.transport.abort)
        time.sleep(0.05)
        self.server.should_exit = self.server.force_exit = True
        self.thread.join(10)


class Wire(httpx.HTTPTransport):
    def __init__(self, steps: Steps):
        super().__init__(trust_env=False)
        self.steps = steps

    def handle_request(self, request):
        self.steps.alive()
        answer = super().handle_request(request)
        if request.method == "POST":
            self.steps.did("asked the seller: " + "/".join(p for p in request.url.path.split("/")[2:] if not p.startswith("0x")))
        return answer


class Lab:
    """One test chain and one clock, for one trial after the other. New contracts and new keys for each."""

    def __init__(self, folder: Path):
        self.folder, self.number, self.ahead, self.by_address = folder, 0, 0, {}

    def __enter__(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.anvil, self.rpc = devchain.start_anvil(port), f"http://127.0.0.1:{port}"
        self._real = time.time, Chain._send, fixed_side.write_private
        clock, send, write = self._real
        lab = self

        def send_and_tell(chain, call, *more):
            steps = lab.by_address.get(chain.account and chain.account.address)
            return (steps.around("transaction: " + call.fn_name, send) if steps else send)(chain, call, *more)

        def write_and_tell(path, *more, **named):
            steps = next((s for s in list(lab.by_address.values()) if s.home in Path(path).parents), None)
            return (steps.around("a record", write) if steps else write)(path, *more, **named)

        time.time = lambda: clock() + lab.ahead
        Chain._send, fixed_side.write_private, metered.write_private = send_and_tell, write_and_tell, write_and_tell
        return self

    def __exit__(self, *_):
        time.time, Chain._send, fixed_side.write_private = self._real
        metered.write_private = self._real[2]
        devchain.stop_anvil(self.anvil)

    def advance(self, chain: Chain, seconds: int) -> None:
        """For everybody: the chain, the seller and the buyer."""
        self.ahead += seconds
        chain.w3.provider.make_request("evm_setNextBlockTimestamp", [max(int(time.time()), chain.block_time() + 1)])
        chain.w3.provider.make_request("evm_mine", [])


class Trial:
    def __init__(self, lab: Lab, side: str, kind: str, keep: int | None, end: int | None, told: bool = True, whole: bool = True):
        lab.number += 1
        self.lab, self.side, self.kind, self.keep, self.end, self.told, self.whole = lab, side, kind, keep, end, told, whole
        self.folder = lab.folder / str(lab.number)
        self.homes = {s: self.folder / s for s in SIDES}
        self.keys = {s: load_or_create_key(home) for s, home in self.homes.items()}
        known = devchain.deploy(lab.rpc)
        # Whoever sells and buys by the earlier rule knows no other.
        self.deployment = known if kind == "staged" else replace(known, staged=None, staged_market=None, staged_disputes=None)
        for s in SIDES:
            devchain.faucet(lab.rpc, known, self.keys[s].address, START)
        self.writer, self.steps, self.config = Writer(), {}, ProviderConfig.model_validate(CONFIG)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        lab.by_address = {}
        self.open_seller()
        chain = self.service.chain
        listing = trading.listing_from(self.config, "lab", chain).model_copy(update={"url": f"http://127.0.0.1:{self.port}"})
        trading.publish(chain, listing, 86400)
        self.listing = next(e.ref for e in trading.read_board(chain)[0] if e.listing)
        self.open_buyer()
        for s, steps in self.steps.items():  # what came before the first request does not count
            steps.names.clear()
        mine = self.steps[side]
        mine.keep, mine.end = keep, end
        if keep == 0:
            copy_folder(mine.home, mine.copy)

    # -- the two programs ---------------------------------------------------------------------------
    def _steps(self, side: str) -> Steps:
        made = self.steps[side] = Steps(self.homes[side], self.folder / f"copy-{side}")
        self.lab.by_address[self.keys[side].address] = made
        return made

    def open_seller(self) -> None:
        steps = self.writer.steps = self._steps("seller")
        store = Store(self.homes["seller"] / "orders.sqlite")

        def lasting(sql, *_):
            verb, *rest = sql.split()
            return None if verb in ("SELECT", "CREATE") else "database: " + " ".join([verb, *rest][:6])

        store._run = steps.around(lasting, store._run)
        for name in ("start", "add_quote", "note_payments"):
            setattr(store, name, steps.around(None if name == "start" else f"database: {name}", getattr(store, name)))
        chain = Chain(self.lab.rpc, self.deployment, self.keys["seller"]).market()
        self.service = ProviderService(self.config, chain, self.writer, store)
        self.served = Served(public_app(self.service), steps, self.port)

    def open_buyer(self) -> None:
        steps = self._steps("buyer")
        chain = Chain(self.lab.rpc, self.deployment, self.keys["buyer"]).market()
        self.requests = Requests(chain, self.homes["buyer"], client=httpx.Client(transport=Wire(steps)))
        self.requests._sql = steps.around(lambda sql, *_: None if sql.startswith("SELECT") else "database: " + sql.split()[0], self.requests._sql)

    def close_seller(self) -> None:
        self.steps["seller"].over.set()
        self.served.cut()
        self.service.store.close()

    def close_buyer(self) -> None:
        self.steps["buyer"].over.set()
        self.requests.close()

    def again(self) -> None:
        """The program of this side starts once more, with the folder that was kept."""
        side, old = self.side, self.homes[self.side]
        self.homes[side] = new = self.folder / f"{side}-again"
        new.mkdir()
        copy = self.steps[side].copy
        if self.whole:
            copy_folder(copy, new)
        else:  # the database only: what lies next to it is newer
            copy_folder(old, new)
            (new / "orders.sqlite").unlink()
            copy_folder(copy, new, ["orders.sqlite"])
        shutil.copyfile(old / "test-key", new / "test-key")
        if side == "seller":
            if self.keep is not None and self.whole and self.told:
                recovery.say_restored(new)
            self.open_seller()
        else:
            self.open_buyer()

    # -- one trial ----------------------------------------------------------------------------------
    def ask(self, key: str, prompt: str, wait: float = 40) -> str:
        """What the client hears: the answer, or a code."""
        wish = Wish(prompt, max_spend=1_000_000, listing=self.listing, billing="fixed" if self.kind == "fixed" else "metered")
        watched, stop = self.steps[self.side], time.monotonic() + wait
        try:
            job = self.requests.begin(key, wish)
            while not job.done.wait(0.02):
                if watched.over.is_set():
                    return "the program ended"
                if time.monotonic() > stop:
                    return "no answer in time"
        except Ended:
            return "the program ended"
        except Exception as error:
            return explain(error).code
        if job.trouble:
            return job.trouble.code
        return "answered" if job.text == "".join(PIECES) else "wrong text"

    def tidy(self) -> None:
        """What both programs and the buyer do at the end of an order that went well."""
        for order_id, (kind, contract) in recovery.paid(self.requests.chain, buyer=self.keys["buyer"].address).items():
            if contract.order(order_id).state == "Delivered":
                if kind == "fixed":
                    BuyerService(contract, self.homes["buyer"]).close("confirm", order_id)
                else:
                    self.requests.act(order_id, "confirm")
        self.service.sweep()

    def run(self) -> dict:
        heard, mine = [self.ask("K", "first question")], self.steps[self.side]
        for _ in range(4):  # a busy computer can take longer for the offer than a buyer waits. Nothing was paid, so ask again
            if heard == ["no_offer"] and not mine.over.is_set():
                heard = [self.ask("K", "first question")]
        with contextlib.suppress(Exception):
            if not mine.over.is_set():
                self.tidy()
        reached = mine.finish()
        names = list(mine.names)
        if reached:
            (self.close_seller if self.side == "seller" else self.close_buyer)()
            self.again()
        # The client only knows that it got no answer, so it asks once more with the same key.
        while reached and heard[-1] != "answered" and len(heard) < 5:
            heard.append(self.ask("K", "first question"))
            self.service.sweep()
            if heard[-1] in ("maybe_paid", "too_many_reservations", "expired", "no answer in time"):
                self.lab.advance(self.requests.chain, 61)
        chain, address = self.requests.chain, self.keys["buyer"].address
        looks = {"buyer": reconcile.buyer(self.homes["buyer"], chain, address),
                 "seller": reconcile.seller(self.homes["seller"], self.service.chain, self.keys["seller"].address)}
        held = {"buyer": looks["buyer"]["holds_new_orders"], "seller": self.service.recovery.holds}
        paid = len(recovery.paid(chain, buyer=address))
        refused = self.ask("refused", "must not be asked") if any(held.values()) else None
        if refused and (len(recovery.paid(chain, buyer=address)) != paid or refused == "answered"):
            heard.append("a held order went through")
        if held["seller"]:
            self.service.recovery.settle()
        if held["buyer"]:
            self.close_buyer()
            reconcile.accept_buyer(self.homes["buyer"], chain)
            self.open_buyer()
        first = len(recovery.paid(chain, buyer=address))
        self.lab.advance(chain, 61)  # an unpaid quote of the program that ended is over by now
        self.service.sweep()
        after = self.ask("next", "another question")
        self.lab.advance(chain, 200)  # beyond every deadline
        for _ in range(2):
            self.service.sweep()
            reconcile.settle_buyer(chain, address)
        ended = {s: getattr(reconcile, s)(self.homes[s], chain if s == "buyer" else self.service.chain, self.keys[s].address) for s in SIDES}
        report = self._judge(names, reached, heard, looks, held, refused, first, after, ended)
        self.close_buyer()
        self.close_seller()
        return report

    def _judge(self, names, reached, heard, looks, held, refused, first, after, ended) -> dict:
        chain, runs = self.requests.chain, self.writer.runs
        books = reconcile.books(chain, *(k.address for k in self.keys.values()))
        fees = earned = 0
        for order_id, (_, contract) in recovery.paid(chain, buyer=self.keys["buyer"].address).items():
            if contract.order(order_id).state in ("Settled", "Rejected"):
                back, got = recovery.closed(contract, order_id)
                gross = contract.order(order_id).amount - back
                fees, earned = fees + gross // 100, earned + gross
        wrong = [name for name, bad in (
            ("run twice", runs.get("first question", 0) > 1),
            ("paid twice", first > 1 or books["paid_twice"] or books["ended_twice"]),
            ("run without need", runs.get("must not be asked", 0) > 0),
            ("a held order went through", "a held order went through" in heard),
            ("wrong text", "wrong text" in heard),
            ("the next one did not go through", after != "answered" or runs.get("another question") != 1),
            ("something is still locked", books["held"] != 0 or books["paid"] != books["ended"]),
            ("coins are missing", books["sum"] != 2 * START),
            ("another fee than 1 %", chain.balance(self.deployment.maintenance) != fees),
            ("still unknown at the end", any(e["counts"]["open"] or e["counts"]["unknown"] for s, e in ended.items()
                                             if s != self.side or not reached)),
        ) if bad]
        return {"side": self.side, "kind": self.kind, "copy_of_step": len(names) if self.keep is None else min(self.keep, len(names)),
                "ended_after_step": len(names) if reached else None, "step": names[-1] if reached and names else None,
                "folder": "whole" if self.whole else "database only", "told": self.told,
                "steps": len(names), "heard": heard, "older_noticed": any(v["older_than_the_chain"] for v in looks.values()),
                "held": [s for s in SIDES if held[s]], "refused_while_held": refused, "next": after,
                "runs_of_the_question": runs.get("first question", 0), "payments_for_it": first,
                "paid": books["paid"], "ended": books["ended"], "seller_earned_gross": earned, "fee": fees, "wrong": wrong}


def trial(lab: Lab, *what, **more) -> dict:
    made = Trial(lab, *what, **more)
    try:
        return made.run()
    finally:
        for steps in made.steps.values():
            steps.over.set()
        made.served.cut()
        with contextlib.suppress(Exception):
            made.service.store.close()
        shutil.rmtree(made.folder, ignore_errors=True)


def plan(lengths: dict, seed: int, older: int) -> list[tuple[list, dict]]:
    """Every step once, and for each side and kind `older` pairs of steps, some with a folder from before the order."""
    found = [([side, kind, None, end], {}) for (side, kind), most in lengths.items() for end in range(1, most + 1)]
    rng = random.Random(seed)
    for (side, kind), most in lengths.items():
        for n in range(older):
            keep = 0 if n % 3 == 0 else rng.randint(1, most - 1)
            pair = [side, kind, keep, rng.randint(max(keep + 1, most // 3), most)]
            found += [(pair, {})] if side == "buyer" else [(pair, {}), (pair, {"whole": False})]
    return found


def share(seed: int, number: int, of: int, lengths: dict, older: int, folder: Path) -> list[dict]:
    done = []
    with Lab(folder) as lab:
        for n, (what, more) in enumerate(plan(lengths, seed, older)):
            if n % of == number:
                try:
                    done.append({"trial": n, **trial(lab, *what, **more)})
                except Exception as error:  # the report names it, and the others go on
                    done.append({"trial": n, "side": what[0], "kind": what[1], "copy_of_step": what[3] if what[2] is None else what[2], "ended_after_step": what[3],
                                 **more, "wrong": [f"the trial itself failed: {type(error).__name__}: {str(error)[:200]}"]})
    return done


def lengths_of(lab: Lab) -> dict:
    """How many steps each side takes when nothing goes wrong."""
    return {(side, kind): trial(lab, side, kind, None, None)["steps"] for kind in KINDS for side in SIDES}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--seed", type=int, default=22)
    parser.add_argument("--older", type=int, default=8, help="trials with an older folder, for each side and kind of order")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--share", help=argparse.SUPPRESS)
    said = parser.parse_args()
    if said.share:
        wanted = json.loads(said.share)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            lengths = {tuple(k): v for k, v in wanted["lengths"]}
            print(json.dumps(share(said.seed, wanted["number"], said.workers, lengths, said.older, Path(folder))))
        return 0
    began = time.monotonic()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, Lab(Path(folder)) as lab:
        lengths = lengths_of(lab)
    work = [subprocess.Popen([sys.executable, __file__, "--seed", str(said.seed), "--older", str(said.older), "--workers", str(said.workers),
                              "--share", json.dumps({"number": n, "lengths": list(lengths.items())})], stdout=subprocess.PIPE)
            for n in range(said.workers)]
    trials = sorted((t for w in work for t in json.loads(w.communicate()[0] or "[]")), key=lambda t: t["trial"])
    expected = len(plan(lengths, said.seed, said.older))
    report = summary(trials, lengths, said, expected) | {"seconds": round(time.monotonic() - began), "trials": trials}
    text = json.dumps(report, indent=1, ensure_ascii=False)
    if said.out:
        write_private(said.out, text + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "trials"}, indent=2, ensure_ascii=False))
    for t in trials:
        if t["wrong"]:
            print("WRONG", json.dumps(t, ensure_ascii=False))
    return 0 if len(trials) == expected and not any(t["wrong"] for t in trials) else 1


def summary(trials: list[dict], lengths: dict, said, expected: int) -> dict:
    def row(chosen: list[dict]) -> dict:
        ran = [t for t in chosen if "heard" in t]
        return {"trials": len(chosen), "ended_in_the_middle": sum(t["ended_after_step"] is not None for t in ran),
                "client_got_the_answer": sum("answered" in t["heard"] for t in ran), "held_new_orders": sum(bool(t["held"]) for t in ran),
                "run_twice": sum(t["runs_of_the_question"] > 1 for t in ran), "paid_twice": sum(t["payments_for_it"] > 1 for t in ran),
                "wrong": sum(bool(t["wrong"]) for t in chosen)}

    crashed = [t for t in trials if t["copy_of_step"] == t["ended_after_step"] or t["ended_after_step"] is None]
    groups = {f"crash, {s}, {k}": [t for t in crashed if (t["side"], t["kind"]) == (s, k)] for s in SIDES for k in KINDS}
    groups |= {f"older folder, {s}, {k}": [t for t in trials if t not in crashed and (t["side"], t["kind"]) == (s, k)] for s in SIDES for k in KINDS}
    return {"simulated": True, "seed": said.seed, "expected_trials": expected, "steps": {f"{s}, {k}": n for (s, k), n in lengths.items()},
            "paid_orders": sum(t.get("paid", 0) for t in trials), "ended_orders": sum(t.get("ended", 0) for t in trials),
            "all": row(trials), "groups": {name: row(chosen) for name, chosen in groups.items()}}


if __name__ == "__main__":
    sys.exit(main())
