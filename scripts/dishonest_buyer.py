"""A buyer's program that lies about how much arrived, to try out that it saves no more than was agreed.

  python scripts/dishonest_buyer.py --orders fewer:9 --signed signed.jsonl market api --max-spend 100000 --budget 400000

SIMULATED and only for `usage_nodes.py`. It is the normal program with one thing changed, chosen for each order by its
place in the list; the last one holds for all that follow:

  fewer:N      counts N characters fewer than arrived, when it confirms and when it objects
  unconfirmed  confirms only while the seller would stop otherwise, and so never the last segment
  other-text   confirms the right number with the digest of another text
  honest       nothing is changed

--signed keeps a private copy of every confirmation it signs and of what the seller said to it, one JSON object a line.

No command of the normal program buys by use without the market, or by the earlier rule from a seller who also offers the
later one. The command `own` does that here with the normal buyer, and decides at once:
`own [--market] [--rule staged|metered] --rpc URL SELLERS_URL SELLER QUESTION_FILE MOST confirm|dispute|reject`.
"""

import argparse
import json
import sys
from pathlib import Path

import httpx

from peercompute import cli, metered
from peercompute.buyer import BuyerService, ProviderRefused
from peercompute.chain import Chain, Deployment
from peercompute.local import load_or_create_key
from peercompute.procs import interrupt_on_termination
from peercompute.protocol import salted_digest, units

FIRST = "DISHONEST BUYER, SIMULATED: the normal program with one count or digest changed"
HOME = Path(".peercompute/buyer")


class Ways:
    """Which lie an order gets: by its place among the orders that this program has seen."""

    def __init__(self, listed: str):
        self.left, self.given = listed.split(","), {}

    def of(self, order: str) -> tuple[str, int]:
        if order not in self.given:
            self.given[order] = self.left.pop(0) if len(self.left) > 1 else self.left[0]
        name, _, number = self.given[order].partition(":")
        return name, int(number or 0)


def lie(ways: Ways) -> None:
    counted, received, progress = metered.Stream.counted, metered.StagedBuyer._received, metered.Progress

    def fewer(stream):
        name, less = ways.of(stream.order_id)
        asked, answer = counted.fget(stream)
        return asked, max(0, answer - less) if name == "fewer" else answer

    def reluctant(self, stream, asked=False):
        if ways.of(stream.order_id)[0] == "unconfirmed" and not (asked and units(stream.text) >= stream.confirmed + stream.offer.quote.step):
            return
        received(self, stream, asked)

    def confirmation(**said):
        name, less = ways.of(said["orderId"])
        if name == "fewer":
            have = max(0, said["outputUnits"] - less)
            stream = reading[said["orderId"]]
            said |= {"outputUnits": have, "textDigest": salted_digest(stream.sent.prompt_salt, stream.text[:have])}
        if name == "other-text":
            said |= {"textDigest": salted_digest("0x" + 64 * "0", "another text")}
        return progress(**said)

    def confirm(self, stream, asked_for, have):
        if ways.of(stream.order_id)[0] == "fewer":
            if signed_at.get(stream.order_id) == have:
                return  # said already; the seller would take the same number twice for the last word of this buyer
            reading[stream.order_id], signed_at[stream.order_id] = stream, have
        honest_confirm(self, stream, asked_for, have)

    reading, signed_at, honest_confirm = {}, {}, metered.StagedBuyer._confirm
    metered.Stream.counted, metered.Progress = property(fewer), confirmation
    metered.StagedBuyer._received, metered.StagedBuyer._confirm = reluctant, confirm


def keep_what_is_signed(path: Path) -> None:
    call = BuyerService._call

    def recorded(self, method, url, body=None, timeout=30):
        if not url.endswith("/v0/staged/confirm"):
            return call(self, method, url, body, timeout)
        answer = "no answer"
        try:
            said = call(self, method, url, body, timeout)
            answer = "over" if said.get("over") else "taken"  # over: it came after the end of the order, and changes nothing
            return said
        except ProviderRefused as error:
            answer = error.code
            raise
        finally:
            with open(path, "a", encoding="utf-8") as file:
                file.write(json.dumps({"signed": body, "seller": answer}) + "\n")

    BuyerService._call = recorded


# -- the normal buyer, without the market or by the earlier rule --------------------------------------------
def buyer_of(options):
    chain = Chain(options.rpc, Deployment.load(Path("deployment.json")), load_or_create_key(HOME))
    chain = chain.market() if options.market else chain.direct()
    kind, contract = ((metered.StagedBuyer, chain.staged()) if options.rule == "staged" else (metered.MeteredBuyer, chain.metered()))
    return kind(contract, HOME, httpx.Client(timeout=30, follow_redirects=False, trust_env=False))


def own_command(words: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="dishonest_buyer.py")
    parser.add_argument("--market", action="store_true")
    parser.add_argument("--rule", choices=("staged", "metered"), default="staged")
    parser.add_argument("--rpc", required=True)
    for name in ("url", "seller", "question"):
        parser.add_argument(name)
    parser.add_argument("most", type=int)
    parser.add_argument("action", choices=("confirm", "dispute", "reject"))
    options = parser.parse_args(words)
    buyer, question = buyer_of(options), Path(options.question).read_text(encoding="utf-8")
    offer = buyer.quote(options.url, options.seller, units(question), options.most, buyer.chain.balance(buyer.address))
    stream = buyer.run(buyer.buy(options.url, offer, question), wait=60)
    print(json.dumps(buyer.view(stream)))  # as it stood before the decision
    if options.action == "confirm":
        buyer.chain.close("confirm", stream.order_id)
    else:
        getattr(buyer, options.action)(stream)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--orders", default="honest", help="the lies, for one order after the other")
    parser.add_argument("--signed", type=Path, help="keep every signed confirmation in this file")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="a command of the normal program, or `own`")
    options = parser.parse_args()
    if not options.command:
        parser.error("a command is missing")
    print(f"{FIRST}: {options.orders}" if options.orders != "honest" else "honest buyer: nothing is changed", file=sys.stderr, flush=True)
    if options.orders != "honest":
        lie(Ways(options.orders))
    if options.signed:
        keep_what_is_signed(options.signed)
    if options.command[0] == "own":
        return own_command(options.command[1:])
    sys.argv = ["peercompute", *options.command]
    cli.main()


if __name__ == "__main__":
    interrupt_on_termination()
    main()
