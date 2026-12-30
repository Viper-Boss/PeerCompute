"""A seller's program that lies about how much it wrote, to try out that it gains no more than was agreed.

  python scripts/dishonest_seller.py --orders more:7,step provider run provider.toml --market

SIMULATED and only for `usage_nodes.py`. It is the normal program with one number changed, chosen for each order by its
place in the list; the last one holds for all that follow:

  more:N    signs and reports N characters more than it wrote
  step      as many more as one step: the most that the contract accepts if the buyer confirmed all
  beyond    one more than that
  limit     signs and reports the most that was agreed for the whole answer
  hidden:N  signs what it wrote, and reports N more to the chain
  honest    nothing is changed
"""

import argparse
import sys
from pathlib import Path

from peercompute import chain, cli, streaming
from peercompute.config import ProviderConfig
from peercompute.procs import interrupt_on_termination

FIRST = "DISHONEST SELLER, SIMULATED: the normal program with one count changed"


class Ways:
    """Which lie an order gets: by its place among the orders that this program has seen."""

    def __init__(self, listed: str):
        self.left, self.given = listed.split(","), {}

    def of(self, order: str) -> tuple[str, int]:
        if order not in self.given:
            self.given[order] = self.left.pop(0) if len(self.left) > 1 else self.left[0]
        name, _, number = self.given[order].partition(":")
        return name, int(number or 0)


def lie(ways: Ways, step: int, most: int) -> None:
    honest_receipt, honest_report = streaming.UsageReceipt, {}

    def receipt(**said):
        name, more = ways.of(said["orderId"])
        wrote = said["outputUnits"]
        claimed = {"more": wrote + more, "step": wrote + step, "beyond": wrote + step + 1, "limit": most}.get(name, wrote)
        return honest_receipt(**{**said, "outputUnits": claimed})

    def report_for(kind):
        honest_report[kind] = kind.deliver_use

        def report(self, order_id, digest, input_units, output_units, *proof):
            name, more = ways.of(order_id)
            return honest_report[kind](self, order_id, digest, input_units, output_units + (more if name == "hidden" else 0), *proof)
        kind.deliver_use = report

    streaming.UsageReceipt = receipt
    for kind in (chain.MeteredChain, chain.StagedChain):
        report_for(kind)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--orders", required=True, help="the lies, for one order after the other")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="provider run FILE, as for the normal program")
    options = parser.parse_args()
    if options.command[:2] != ["provider", "run"] or len(options.command) < 3:
        parser.error("this program only runs a seller: provider run FILE")
    rules = ProviderConfig.load(Path(options.command[2])).metered
    print(f"{FIRST}: {options.orders}", flush=True)
    lie(Ways(options.orders), rules.step_chars, rules.max_output_chars)
    sys.argv = ["peercompute", *options.command]
    cli.main()


if __name__ == "__main__":
    interrupt_on_termination()
    main()
