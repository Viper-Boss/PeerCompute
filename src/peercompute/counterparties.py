"""Which customers of a seller are not independent of it, as far as the chain shows that.

Only what the seller did itself counts, so nobody can hang such a link on somebody else: it bought from this customer
the other way round, or it sent the customer test coins outside of any order. Both can be perfectly honest. The only
consequence is that such a customer counts only as far as it lowers the score (insights.estimate): it can not help, and
a seller can not get rid of its rejections with a small gift. Nobody is called a cheat for it.

A link can be wrong in what it suggests. Then a reviewer whom the reader trusts signs that the two are independent, the
orders count again, and the statement stays on file next to the link. What is not on the chain is not seen: an address
that got its money from a third one looks like any new customer. The seller learns of a link from its score page.
"""

from collections import defaultdict

from eth_utils import keccak

from .chain import ChainError
from .metering import CLOCKS_DIFFER, Evidence, SignedIndependence
from .protocol import Independence, ProtocolError, require_signer, sign

BOUGHT, SENT = "bought from this customer", "sent this customer coins"
VERDICTS = ("independent", "not independent", "reviewers disagree")


def pair(seller: str, other: str) -> str:
    """Names two addresses without spelling out the customer. Whoever has the chain can still find out."""
    return "0x" + keccak(bytes.fromhex(seller[2:]) + bytes.fromhex(other[2:])).hex()


class Links:
    """At one block. `trades`: finished orders by seller, as comparison.History has them."""

    def __init__(self, chain, block: int, now: int, trades, files=(), reviewers=()):
        self.chain, self.block, self.now, self.trades = chain, block, now, trades
        self._found, self._elsewhere = {}, None
        self.all = defaultdict(list)
        self.said = defaultdict(dict)  # pair -> reviewer -> the latest statement
        for record in dict.fromkeys(r for file in files for r in file.independence):
            said = record.independence
            if said.reviewer not in reviewers or said.issuedAt > now + CLOCKS_DIFFER or pair(said.seller, said.reviewer) == said.pair \
                    or said.reviewer == said.seller:
                continue
            try:
                require_signer(said, chain.deployment.market, record.signature, said.reviewer)
            except ProtocolError:
                continue
            self.all[said.pair].append(said)
            before = self.said[said.pair].get(said.reviewer)
            # At the same time the one that claims less wins, whatever the order of the files.
            if before is None or (said.issuedAt, -said.independent) > (before.issuedAt, -before.independent):
                self.said[said.pair][said.reviewer] = said

    def _sold_elsewhere(self) -> set[tuple[str, str]]:
        """(seller, buyer) of orders outside the market and by the earlier rule for paying by use."""
        if self._elsewhere is None:
            self._elsewhere = set()
            deployment, seen = self.chain.deployment, {c.deployment.escrow for c in self.chain.markets()} | {self.chain.deployment.staged_market}
            for contract in [self.chain.direct(), *self.chain.by_use()] if deployment.token else []:
                if contract.deployment.escrow in seen:
                    continue
                events = contract.escrow.events
                paid = {bytes(e["args"]["orderId"]): e["args"] for e in events.Funded.get_logs(from_block=0, to_block=self.block)}
                for e in events.Closed.get_logs(from_block=0, to_block=self.block):
                    if e["args"]["toSeller"] and (order := paid.get(bytes(e["args"]["orderId"]))):
                        self._elsewhere.add((order["seller"], order["buyer"]))
        return self._elsewhere

    def of(self, seller: str) -> dict[str, tuple[str, ...]]:
        """The linked customers and why, whatever reviewers say."""
        if seller not in self._found:
            buyers = {t.buyer for t in self.trades.get(seller, ())} - {seller}
            sent = {e["args"]["to"] for e in self.chain.token.events.Transfer.get_logs(
                argument_filters={"from": seller}, from_block=0, to_block=self.block)} if buyers else set()
            elsewhere = self._sold_elsewhere() if buyers else set()
            reasons = {b: tuple(name for name, there in (
                (BOUGHT, (b, seller) in elsewhere or any(t.buyer == seller and t.state != "Refunded" for t in self.trades.get(b, ()))),
                (SENT, b in sent)) if there) for b in buyers}
            self._found[seller] = {b: why for b, why in reasons.items() if why}
        return self._found[seller]

    def record(self, seller: str, other: str) -> list[Independence]:
        """Everything that trusted reviewers ever said about the two, also what they replaced."""
        return self.all[pair(seller, other)]

    def verdict(self, seller: str, other: str) -> str | None:
        said = {s.independent for s in self.said.get(pair(seller, other), {}).values()}
        return None if not said else VERDICTS[2] if len(said) > 1 else VERDICTS[0 if said.pop() else 1]

    def counted(self, seller: str) -> set[str]:
        """Those whose orders raise no score."""
        return {b for b in self.of(seller) if self.verdict(seller, b) != VERDICTS[0]}


def state(chain, account, seller: str, other: str, independent: bool, before: Evidence | None = None) -> Evidence:
    """As a reviewer: a new file with everything in `before` and one more statement. Nothing is removed."""
    if account.address in (seller, other) or seller == other:
        raise ChainError("a reviewer is neither of the two")
    said = Independence(reviewer=account.address, seller=seller, pair=pair(seller, other), independent=int(independent),
                        issuedAt=chain.block_time())
    made = SignedIndependence(independence=said, signature=sign(said, chain.deployment.market, account))
    old = before or Evidence(hours=())
    return Evidence(version=3, hours=old.hours, corrections=old.corrections, objections=old.objections,
                    independence=(*old.independence, made))
