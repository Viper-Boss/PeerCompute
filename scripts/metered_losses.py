"""What either side can lose on an answer paid by use: the earlier rule next to confirmation in steps.

  uv run python scripts/metered_losses.py [--out report.json]

One program, one new local test chain, worthless tokens, invented text and no model. The seller, the contracts, the HTTP
connections and the honest buyer are the real ones of this version. Whoever cheats is written here, and does what a
changed program could do. Prints a JSON report, and exits with 0 only if the money adds up everywhere and nobody loses
more than was agreed. About one minute.
"""

import argparse
import json
import socket
import sys
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

import httpx
import uvicorn
from eth_account import Account

from peercompute import devchain
from peercompute.backends import BackendError, SimulatedBackend
from peercompute.buyer import BuyerError
from peercompute.chain import Chain, ChainError
from peercompute.config import ProviderConfig
from peercompute.metered import MeteredBuyer, StagedBuyer
from peercompute.protocol import charge, exposure, fee_on, units
from peercompute.provider import ProviderService, public_app
from peercompute.store import Store

RULES = {"earlier": MeteredBuyer, "staged": StagedBuyer}
QUESTION, ANSWER, MOST, STEP, PATIENCE, START = "问" * 50, 2000, 4000, 200, 5, 9_000_000
CONFIG = {
    "server": {"requests_per_minute": 100_000},
    "offer": {"price": 250_000, "quote_ttl": 60, "delivery_window": 60, "review_window": 60, "result_ttl": 100, "inference_timeout": 20,
              "max_concurrency": 4},
    "metered": {"input_price": 100_000, "output_price": 400_000, "max_output_chars": MOST, "step_chars": STEP, "confirm_wait": PATIENCE},
    "terms": {"model": "simulated", "revision": "none", "weights_sha256": "none", "quantization": "none", "license": "none",
              "backend": "simulated", "max_prompt_chars": 100, "max_output_tokens": 4000},
}


class Writer(SimulatedBackend):
    """Two thousand characters in pieces of ten. `breaks_at`: fails there, once."""

    calls, breaks_at = 0, None

    def stream(self, prompt, max_tokens, temperature, seed):
        self.calls += 1
        for n in range(ANSWER // 10):
            if self.breaks_at == n * 10:
                raise BackendError("made to fail")
            time.sleep(0.0005)
            yield f"第{n:03d}段虚构的字。"[:10].ljust(10, "。")


class Wire(httpx.HTTPTransport):
    """`cut`: every connection breaks after so many pieces. `lose`: so many confirmations get lost, in turn before and after."""

    def __init__(self, cut=None, lose=0):
        super().__init__()
        self.cut, self.lose, self.lost, self.cuts = cut, lose, 0, 0

    def handle_request(self, request):
        lost = request.url.path.endswith("/confirm") and self.lost < self.lose
        if lost:
            self.lost += 1
            if self.lost % 2:
                raise httpx.ConnectError("lost")
        response = super().handle_request(request)
        if lost:
            response.close()
            raise httpx.ReadError("lost")
        if self.cut and request.url.path.endswith("/read"):
            response.stream = _Broken(response.stream, self)
        return response


class _Broken(httpx.SyncByteStream):
    def __init__(self, inner, wire):
        self.inner, self.wire = inner, wire

    def __iter__(self):
        for number, chunk in enumerate(self.inner, 1):
            yield chunk
            if number == self.wire.cut:
                self.wire.cuts += 1
                raise httpx.ReadError("cut off")

    def close(self):
        self.inner.close()


class World:
    def __init__(self, rpc: str, folder: Path):
        self.rpc, self.folder, self.deployment, self.count = rpc, folder, devchain.deploy(rpc), 0
        self.key, self.backend, self.results = Account.create(), Writer(), []
        devchain.faucet(rpc, self.deployment, self.key.address, 0)
        self.open()

    def open(self) -> None:
        chain = Chain(self.rpc, self.deployment, self.key).market()
        self.service = ProviderService(ProviderConfig.model_validate(CONFIG), chain, self.backend, Store(self.folder / "orders.sqlite"))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(public_app(self.service), host="127.0.0.1", port=port, log_level="critical"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.01)
        self.url = f"http://127.0.0.1:{port}"

    def close(self) -> None:
        self.server.should_exit = self.server.force_exit = True
        self.thread.join(10)
        for kind in self.service.by_use:
            kind.wait(10)
        self.service.store.close()

    def buyer(self, rule: str, **wire):
        self.count += 1
        key = Account.create()
        devchain.faucet(self.rpc, self.deployment, key.address, START)
        chain = Chain(self.rpc, self.deployment, key).market()
        made = RULES[rule](chain.staged() if rule == "staged" else chain.metered(), self.folder / f"buyer-{self.count}",
                           httpx.Client(transport=Wire(**wire)))
        return made

    def buy(self, buyer):
        return buyer.buy(self.url, buyer.quote(self.url, self.key.address, units(QUESTION), MOST, START), QUESTION)

    def streams(self, rule: str):
        return self.service.staged if rule == "staged" else self.service.streams

    def money(self, buyer) -> dict[str, int]:
        chain = self.service.chain
        contracts = [c.deployment.escrow for c in chain.by_use()]
        return {"buyer": chain.balance(buyer.address), "seller": chain.balance(self.key.address),
                "maintenance": chain.balance(self.deployment.maintenance), "contracts": sum(map(chain.balance, contracts))}

    def trial(self, name: str, rule: str, action, *, limits: dict | None = None, **wire) -> dict:
        """`action(buyer, stream)` plays one order to its end and may return more figures.

        A loss is what the outcome differs from the price of what was written and handed out."""
        buyer = self.buyer(rule, **wire)
        before, calls = self.money(buyer), self.backend.calls
        stream = self.buy(buyer)
        said = action(buyer, stream) or {}
        order, quote = buyer.chain.order(stream.order_id), stream.offer.quote
        after = self.money(buyer)
        paid, earned = before["buyer"] - after["buyer"], after["seller"] - before["seller"]
        fee = after["maintenance"] - before["maintenance"]
        written, arrived = said.pop("written", units(stream.text)), said.pop("arrived", units(stream.text))
        fair = 0 if order.state == "Refunded" else charge(quote, units(QUESTION), written) if written else 0
        funded = sum(len(c.escrow.events.Funded.get_logs(argument_filters={"buyer": buyer.address}, from_block=0)) for c in buyer.chain.by_use())
        closed = len(buyer.chain.escrow.events.Closed.get_logs(argument_filters={"orderId": stream.order_id}, from_block=0))
        result = {
            "scenario": name, "rule": rule, "ends": order.state, "written": written, "reported": getattr(order, "output_units", 0),
            "confirmed": getattr(order, "confirmed_output", None), "price_of_what_was_written": fair, "buyer_paid": paid,
            "seller_got": earned, "fee": fee, "buyer_loses": max(0, paid - fair), "seller_loses": max(0, fair - paid),
            "arrived": arrived, "paid_for_what_never_arrived": max(0, paid - (charge(quote, units(QUESTION), arrived) if written else 0)),
            "runs": self.backend.calls - calls, "payments": funded, "endings": closed, **said}
        limit = {k: max(v[k] for v in exposure(quote).values()) for k in ("buyer", "buyer_silent", "seller")} if rule == "staged" else None
        checks = {
            "the money adds up": after["contracts"] == before["contracts"] and paid == earned + fee and sum(after.values()) == sum(before.values()),
            "one payment, one ending, one run at most": (funded, closed) == (1, 1) and result["runs"] <= 1,
            "fee is one percent of the income": fee == fee_on(paid, 100),
            "never above the limit agreed to": paid <= stream.offer.cap}
        if limit:
            most = limit["buyer_silent" if said.get("silent") else "buyer"]
            checks["losses within what was agreed"] = result["buyer_loses"] <= most and result["seller_loses"] <= limit["seller"]
        for side, most in (limits or {}).items():
            checks[f"{side} loses exactly {most}"] = result[side] == most
        result["checks"], result["passed"] = checks, all(checks.values())
        self.results.append(result)
        return result


# -- whoever cheats ----------------------------------------------------------------------------------
def confirms_until(buyer, most: int):
    """Reads everything, and stops confirming at `most` characters."""
    honest = getattr(buyer, "_received", None)

    def received(stream, asked=False):
        if units(stream.text) <= most:
            honest(stream, asked)
    buyer._received = received


def lowest(buyer, stream, count: int) -> dict:
    """Claims to have received this much only, or as little as the contract lets it."""
    refused = False
    try:
        buyer.chain.dispute(stream.order_id, 0 if not count else units(QUESTION), count)
    except ChainError as error:
        refused = "BelowConfirmed" in str(error)
        buyer.chain.close("reject", stream.order_id)
    return {"claimed": count, "lower_claim_refused": refused}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path)
    out = parser.parse_args().out
    began = time.monotonic()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = devchain.start_anvil(port)
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            w = World(f"http://127.0.0.1:{port}", Path(folder))
            try:
                scenarios(w)
            finally:
                w.close()
    finally:
        devchain.stop_anvil(process)
    step = charge_of_step()
    report = {
        "scope": "one computer, one local test chain, worthless tokens, invented text, no model; whoever cheats is simulated",
        "agreed": {"question": units(QUESTION), "answer": ANSWER, "most_output": MOST, "step": STEP, "price_per_1000": [100_000, 400_000],
                   "price_of_a_step": step},
        "trials": w.results, "worst": worst(w.results), "passed": bool(w.results) and all(r["passed"] for r in w.results)}
    text = json.dumps(report, indent=1, ensure_ascii=False)
    print(text)
    if out:
        out.write_text(text + "\n", encoding="utf-8")
    print(f"{time.monotonic() - began:.0f} s", file=sys.stderr)
    return 0 if report["passed"] else 1


def charge_of_step() -> int:
    return 400_000 * STEP // 1000


def worst(results: list[dict]) -> dict:
    return {rule: {side: max(r[side] for r in results if r["rule"] == rule) for side in ("buyer_loses", "seller_loses", "paid_for_what_never_arrived")} for rule in RULES}


def scenarios(w: World) -> None:
    whole, half = charge_whole(ANSWER), charge_whole(ANSWER // 2)
    for rule in RULES:
        new = rule == "staged"

        def honest(buyer, stream):
            buyer.run(stream)
            buyer.chain.close("confirm", stream.order_id)
        w.trial("both honest", rule, honest, limits={"buyer_loses": 0, "seller_loses": 0})

        # 1. The buyer reads everything and says that nothing, or only half, arrived.
        def denies(count, until=ANSWER):
            def act(buyer, stream):
                if new:
                    confirms_until(buyer, until)
                buyer.run(stream)
                return lowest(buyer, stream, count)
            return act
        w.trial("buyer read all, says nothing arrived", rule, denies(0),
                limits={"seller_loses": 0 if new else whole - whole // 2})
        w.trial("buyer read all, says half arrived", rule, denies(ANSWER // 2),
                limits={"seller_loses": 0 if new else whole - half - (whole - half) // 2})
        if new:
            w.trial("buyer never confirms and says nothing arrived", rule, denies(0, 0))
            w.trial("buyer stops confirming in the middle", rule, denies(0, ANSWER // 2))

        # The contract cannot tell this from a buyer who cheats: the answer is of no use, which shows at the end or early.
        def useless(buyer, stream):
            def look(_):
                if units(stream.text) >= 2 * STEP and not told:
                    told.append(buyer.stop(stream))
            told = []
            buyer.run(stream, look)
            buyer.reject(stream) if new else buyer.chain.dispute(stream.order_id, 0, 0)
            return {"stopped_after": 2 * STEP}
        w.trial("useless answer, buyer stops early and rejects", rule, useless)

        # 2. The seller reports more than it wrote.
        def inflated(extra, objects):
            def act(buyer, stream):
                streams, refused = w.streams(rule), []
                honest_ = streams.chain.deliver_use

                def report(order_id, digest, used_in, used_out, *proof):
                    for more in (extra, STEP):
                        with suppress(ChainError):
                            return honest_(order_id, digest, used_in, used_out + more, *proof)
                        refused.append(more)
                    raise ChainError("refused")
                streams.chain.deliver_use = report
                try:
                    buyer.run(stream)
                finally:
                    del streams.chain.deliver_use
                if objects:
                    buyer.dispute(stream)
                else:
                    buyer.chain.close("confirm", stream.order_id)
                return {"tried_to_add": extra, "refused": refused, **({} if objects else {"silent": True})}
            return act
        w.trial("seller reports twice as much, buyer objects", rule, inflated(MOST - ANSWER, True))
        w.trial("seller reports twice as much, buyer does not look", rule, inflated(MOST - ANSWER, False))

        # 3. The buyer's connection is gone for good after a part. It comes back only to decide.
        def gone(buyer, stream):
            buyer._start(stream)
            with suppress(BuyerError, ConnectionError):
                buyer.run(stream, wait=0)
            had = units(stream.text)
            wait_for(lambda: buyer.chain.order(stream.order_id).state == "Delivered")
            written = buyer.chain.order(stream.order_id).output_units
            buyer.chain.close("confirm", stream.order_id)
            return {"written": written, "arrived": had}
        w.trial("connection lost for good, buyer pays the count", rule, gone, cut=3)

        # 4. Connections break all the time, and confirmations get lost.
        def rough(buyer, stream):
            buyer.run(stream)
            assert stream.problems == [] and units(stream.text) == ANSWER, stream.problems
            buyer.chain.close("confirm", stream.order_id)
            wire = buyer._base.http._transport
            assert wire.lost == wire.lose and (wire.cut is None or stream.reconnects >= 2), (wire.lost, stream.reconnects)
            return {"reconnects": stream.reconnects, "lost_confirmations": wire.lost}
        w.trial("connections break again and again", rule, rough, cut=2 if new else 1, limits={"buyer_loses": 0, "seller_loses": 0})
        if new:
            w.trial("every second confirmation or its answer is lost", rule, rough, lose=6, limits={"buyer_loses": 0, "seller_loses": 0})

        # 5. The rest: nothing is paid twice and nothing is given back twice.
        def cancelled(buyer, stream):
            for _ in range(3):
                buyer.stop(stream)
            wait_for(lambda: buyer.chain.order(stream.order_id).state == "Refunded")
            twice(buyer, stream, "refund")
        w.trial("cancelled before the start, three times", rule, cancelled, limits={"buyer_loses": 0})

        def never(buyer, stream):
            w.service.chain.w3.provider.make_request("evm_increaseTime", [100])
            w.service.chain.w3.provider.make_request("evm_mine", [])
            for _ in range(3):
                w.streams(rule).sweep(buyer.chain.block_time())
            twice(buyer, stream, "refund")
        w.trial("paid, never started, time is over", rule, never, limits={"buyer_loses": 0})

        def repeated(buyer, stream):
            for _ in range(3):
                again = buyer.buy(w.url, stream.offer, QUESTION)
                buyer.run(again)
            stream.text = again.text
            buyer.chain.close("confirm", stream.order_id)
            twice(buyer, stream, "confirm")
        w.trial("the same request sent again and again", rule, repeated, limits={"buyer_loses": 0, "seller_loses": 0})

        def breaks(buyer, stream):
            w.backend.breaks_at = ANSWER // 2
            with suppress(BuyerError):
                buyer.run(stream)
            w.backend.breaks_at = None
            wait_for(lambda: buyer.chain.order(stream.order_id).state == "Refunded")
            twice(buyer, stream, "refund")
            return {"written": units(stream.text)}
        w.trial("seller breaks down in the middle", rule, breaks, limits={"buyer_loses": 0})

        def restarted(buyer, stream):
            """The seller's program ends after the answer is written, before it is delivered."""
            streams = w.streams(rule)

            def dead(*_):
                raise ConnectionError
            streams.chain.deliver_use = dead
            reader = threading.Thread(target=lambda: buyer.run(stream), daemon=True)
            reader.start()
            wait_for(lambda: streams._row(stream.order_id)["state"] == "done" and (not new or stream.confirmed == ANSWER))
            w.close()
            w.open()
            stream.url = w.url
            for _ in range(3):
                w.streams(rule).sweep(buyer.chain.block_time())
            reader.join(20)
            buyer.chain.close("confirm", stream.order_id)
            deliveries = len(buyer.chain.escrow.events.Delivered.get_logs(argument_filters={"orderId": stream.order_id}, from_block=0))
            return {"deliveries": deliveries}
        w.trial("seller restarts before the delivery", rule, restarted, limits={"buyer_loses": 0, "seller_loses": 0})


def twice(buyer, stream, action: str) -> None:
    for _ in range(2):
        try:
            buyer.chain.close(action, stream.order_id)
        except ChainError:
            continue
        raise AssertionError("a second time was possible")


def charge_whole(output: int) -> int:
    return (100_000 * units(QUESTION) + 400_000 * output) // 1000


def wait_for(check, seconds: float = 20) -> None:
    stop = time.monotonic() + seconds
    while not check():
        if time.monotonic() > stop:
            raise TimeoutError("waited in vain")
        time.sleep(0.05)


if __name__ == "__main__":
    raise SystemExit(main())
