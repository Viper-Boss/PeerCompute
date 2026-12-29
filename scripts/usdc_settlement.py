"""Every way an order can end, in every contract, with the SIMULATED USDC on a test chain of this computer.

It starts a chain of its own, uses throw-away keys and made-up orders, and compares after each step who got what with
the written rules and with the events of the coin. Among them: the issuer blocks somebody or pauses the coin just when an
order ends, and everything is sent twice. Nothing here is real USDC.

    uv run python scripts/usdc_settlement.py [--json result.json]
"""

import argparse
import json
import secrets
import socket
from pathlib import Path

from eth_account import Account
from eth_utils import keccak

from peercompute import devchain, settlement, wallet
from peercompute.chain import UNREACHABLE, Chain, ChainError
from peercompute.protocol import NOWHERE, UNIT, MeteredQuote, Progress, Quote, SignedProgress, StagedQuote, charge, digest, fee_on, sign
from peercompute.usdc import show

START, TERMS = 100_000_000, "0x" + "11" * 32
USED, WROTE, COUNTED, SEEN = 97, 401, 300, 350  # of an answer paid by use: reported by the seller, counted and confirmed by the buyer


class Failed(Exception):
    pass


def require(right: bool, what: str) -> None:
    if not right:
        raise Failed(what)


class Run:
    def __init__(self, rpc: str):
        self.rpc, self.deployment = rpc, devchain.deploy(rpc)
        self.buyer, self.seller, self.stranger = Account.create(), Account.create(), Account.create()
        for key, coins in ((self.buyer, START), (self.seller, 0), (self.stranger, 0)):
            devchain.faucet(rpc, self.deployment, key.address, coins)
        self.chains = {who: Chain(rpc, self.deployment, getattr(self, who)) for who in ("buyer", "seller", "stranger")}
        self.maintenance = self.deployment.maintenance
        self.coin = self.chains["buyer"].token
        self.issuer = self.coin.functions.issuer().call()
        self.rows = []
        node = self.at("seller", "node_market")
        node.configure("card", "pool", 1, b"{}")
        self.node = node.node_id("card")

    # -- the world ----------------------------------------------------------------------------------
    def at(self, who: str, field: str) -> Chain:
        chain = self.chains[who]
        address = getattr(self.deployment, field)
        return chain.metered_by(address) if field.startswith(("metered", "staged")) else chain.settling(address)

    def issuer_does(self, what: str, *args) -> None:
        w3 = self.chains["buyer"].w3
        w3.eth.wait_for_transaction_receipt(self.coin.functions[what](*args).transact({"from": self.issuer}))

    def later(self, seconds: int) -> None:
        for method, args in (("evm_increaseTime", [seconds]), ("evm_mine", [])):
            self.chains["buyer"].w3.provider.make_request(method, args)

    def has(self) -> dict:
        return {name: self.chains["buyer"].balance(address) for name, address in (
            ("buyer", self.buyer.address), ("seller", self.seller.address), ("maintenance", self.maintenance))}

    # -- one order ----------------------------------------------------------------------------------
    def offer(self, field: str, **changes):
        chain = self.at("buyer", field)
        kind, now = wallet.CONTRACTS[field][1], chain.block_time()
        said = {"buyer": self.buyer.address, "seller": self.seller.address, "token": self.deployment.token, "termsHash": TERMS,
                "expiresAt": now + 600, "deliveryWindow": 600, "reviewWindow": 600, "nonce": "0x" + secrets.token_hex(32)}
        by_use = {"unit": UNIT, "inputPrice": 1000, "outputPrice": 2469, "maxInput": 97, "maxOutput": 462}
        said |= {Quote: {"amount": 1_234_567}, MeteredQuote: by_use, StagedQuote: by_use | {"step": 100, "patience": 30, "node": NOWHERE}}[kind]
        if field == "node_market":  # the terms name the node and its configuration, see protocol.Offer
            text = keccak(text="BoundTerms(bytes32 terms,bytes32 node,uint64 version)")
            said["termsHash"] = "0x" + keccak(text + bytes.fromhex(TERMS[2:] + self.node[2:]) + (1).to_bytes(32, "big")).hex()
        quote = kind(**said | changes)
        return quote, digest(quote, chain.deployment.escrow), sign(quote, chain.deployment.escrow, self.seller)

    def paying(self, field: str, quote, signature: str):
        call, values = self.at("buyer", field).escrow.functions, tuple(quote.model_dump().values())
        return call.fundBound(values, signature, TERMS, self.node, 1) if field == "node_market" else call.fund(values, signature)

    def twice(self, chain: Chain, call, what: str) -> None:
        """Send it, then the very same signed bytes, then the same call anew. The coins may move only once."""
        chain.require_same_chain()
        raw = chain.account.sign_transaction(chain.unsigned(call)).raw_transaction
        receipt = chain.w3.eth.wait_for_transaction_receipt(chain.w3.eth.send_raw_transaction(raw))
        require(receipt["status"] == 1, f"{what} failed")
        after = self.has()
        for again in (lambda: chain.w3.eth.send_raw_transaction(raw), lambda: chain._send(call)):
            try:
                again()
            except (ChainError, ValueError, *UNREACHABLE):
                pass
            else:
                raise Failed(f"{what} was accepted twice")
        require(self.has() == after, f"{what} twice moved coins twice")

    def order(self, field: str, way: str, trouble: str = "", **changes) -> None:
        """One order from the payment to its end. `trouble`: who is blocked, or "pause", just when it ends."""
        quote, number, signature = self.offer(field, **changes)
        by_use, staged = not isinstance(quote, Quote), isinstance(quote, StagedQuote)
        locked = charge(quote, quote.maxInput, quote.maxOutput) if by_use else quote.amount
        buyer, seller, stranger = (self.at(who, field) for who in ("buyer", "seller", "stranger"))
        before = self.has()
        buyer.approve(locked)
        self.twice(buyer, self.paying(field, quote, signature), "the payment")
        require(self.has()["buyer"] == before["buyer"] - locked and buyer.allowance() == 0, "the payment is not exact")
        earned = 0
        if way in ("settled", "silent buyer", "disputed"):
            if by_use:
                whole = charge(quote, USED, WROTE)
                said = Progress(orderId=number, inputUnits=USED, outputUnits=SEEN, textDigest=TERMS)
                more = (SignedProgress(progress=said, signature=sign(said, buyer.deployment.escrow, self.buyer)),) if staged else ()
                seller.deliver_use(number, TERMS, USED, WROTE, *more)
                agreed = charge(quote, USED, SEEN if staged else COUNTED)
            else:
                whole, agreed = quote.amount, 0
                seller.deliver(number, TERMS)
            earned = agreed + (whole - agreed) // 2 if way == "disputed" else whole
        there = buyer.escrow.functions
        sender, call = {
            "settled": (buyer, there.confirm(number)), "silent buyer": (stranger, there.claim(number)),
            "disputed": (buyer, there.dispute(number, USED, COUNTED) if by_use and not staged else there.reject(number)),
            "late seller": (stranger, there.refund(number)), "given back": (seller, there.refund(number)),
        }[way]
        if way in ("silent buyer", "late seller"):
            try:
                sender._send(call)
            except ChainError as error:
                require("TooEarly" in str(error), "refused for another reason")
            else:
                raise Failed("a deadline did not count")
            self.later(601)
        blocked = {"buyer": self.buyer.address, "seller": self.seller.address, "maintenance": self.maintenance}.get(trouble)
        if blocked:
            self.issuer_does("blacklist", blocked)
        elif trouble:
            self.issuer_does("pause")
        self.twice(sender, call, "the end")
        fee = fee_on(earned, buyer.fee_bps)
        due = {"buyer": locked - earned, "seller": earned - fee, "maintenance": fee}
        start = before | {"buyer": before["buyer"] - locked}
        failed = {who for who, amount in due.items() if amount and trouble in (who, "pause")}
        now = self.has()
        require(all(now[who] - start[who] == (0 if who in failed else due[who]) for who in due), f"wrong shares: {way} {trouble}")
        books = settlement.check(self.chains["buyer"])
        require(books["agrees"], f"while something is kept: {books['problems']}")
        address = {"buyer": self.buyer.address, "seller": self.seller.address, "maintenance": self.maintenance}
        require({who for who in due if buyer.owed(address[who])} == failed, "kept for somebody else")
        if failed:
            who = sorted(failed)[0]
            try:  # not to be had as long as the coin refuses it, and never by somebody else
                stranger.collect(address[who])
            except ChainError:
                pass
            else:
                raise Failed("collected in spite of the block")
        if blocked:
            self.issuer_does("unBlacklist", blocked)
        elif trouble:
            self.issuer_does("unpause")
        for who in failed:
            self.twice(stranger, stranger.collecting(address[who]), "the collection")
        now = self.has()
        require({who: now[who] - start[who] for who in due} == due, "not everybody has his share in the end")
        books = settlement.check(self.chains["buyer"])
        require(books["agrees"] and all(p["balance"] == p["open"] == "0" for p in books["contracts"]), f"{books['problems']}")
        self.rows.append({"contract": settlement.WAYS[field], "end": way, "trouble": trouble or None, "locked": show(locked), "earned": show(earned),
                          "back_to_buyer": show(due["buyer"]), "seller_net": show(due["seller"]), "maintenance_fee": show(fee),
                          "kept_and_collected_later": sorted(failed)})


def play(rpc: str, say=lambda text: None, fields=tuple(settlement.WAYS)) -> dict:
    run = Run(rpc)
    start = run.has()
    for field in fields:
        fee = field.endswith("market")
        for way in ("settled", "disputed", "silent buyer", "late seller", "given back"):
            run.order(field, way)
        run.order(field, "settled", "seller")
        run.order(field, "late seller", "buyer")
        run.order(field, "disputed", "pause")
        if fee:
            run.order(field, "settled", "maintenance")
        if field in ("escrow", "market", "node_market"):  # the edges of rounding: no fee below 100 base units
            for amount in (1, 99, 100, 101, 199, 10_000_000):
                run.order(field, "settled", amount=amount)
                run.order(field, "disputed", amount=amount)
        say(f"{settlement.WAYS[field]}: {sum(r['contract'] == settlement.WAYS[field] for r in run.rows)} orders, all as the rules say")
    end, books = run.has(), settlement.check(run.chains["buyer"])
    require(sum(end.values()) == sum(start.values()), "coins appeared or vanished")
    fees = sum(int(o["maintenance_fee"]) for o in books["orders"])
    require(end["maintenance"] - start["maintenance"] == fees, "the fees are not what the maintenance address got")
    return {"simulated": True, "coin": books["coin"]["label"], "orders": len(run.rows), "agrees": books["agrees"],
            "balances": {who: {"before": show(start[who]), "after": show(end[who])} for who in start},
            "fees": {"total": show(fees), "from_direct_orders": show(sum(
                int(o["maintenance_fee"]) for o in books["orders"] if "direct" in o["contract"]))},
            "contracts": books["contracts"], "cases": run.rows}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", type=Path, help="write the result into this file")
    options = parser.parse_args()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = devchain.start_anvil(port)
    try:
        result = play(f"http://127.0.0.1:{port}", lambda text: print(text, flush=True))
    finally:
        devchain.stop_anvil(process)
    print(f"{result['orders']} simulated orders. Fees {result['fees']['total']}, of them from direct orders {result['fees']['from_direct_orders']}.")
    print("Every balance agrees with the events. This was SIMULATED USDC on a test chain of this computer.")
    if options.json:
        for part in result["contracts"]:
            part.pop("address")  # new with every run
        options.json.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
