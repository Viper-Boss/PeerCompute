"""Acceptance run of moving prices and agreements: one seller follows the market, one has an anchor of its own.

  uv run python scripts/pricing_nodes.py

Like `market_nodes.py`: separate programs on this computer, a new test chain, worthless tokens, no real model. The
other traders whose orders make the market price are made up, and the clock of the test chain is put forward.
"""

import json
import shutil

from demo import free_port
from eth_account import Account
from reservation_nodes import ReservationRun, main
from two_nodes import ANSWER, CONFIG, PROMPT, START

from peercompute import devchain
from peercompute.chain import Chain, Deployment
from peercompute.config import ProviderConfig
from peercompute.pricing import HOUR
from peercompute.procs import interrupt_on_termination, kill_tree
from peercompute.protocol import Quote, digest, new_salt, sign

SELLERS, BUYERS = ("follower", "anchored"), ("buyer", "rival")
MARKET, ANCHOR, FLOOR, CAP = 200_000, 240_000, 150_000, 300_000
RULES = {
    "follower": f'mode = "market"\nup_bps = 2000\ndown_bps = 1000\nfloor = {FLOOR}\ncap = {CAP}\n',
    "anchored": f'mode = "anchor"\nanchor = {ANCHOR}\nup_bps = 500\ndown_bps = 500\nfloor = {FLOOR}\ncap = {CAP}\n'
                "negotiate_bps = 1000\n",
}


class PricingRun(ReservationRun):
    names = ("operator", *SELLERS, *BUYERS)
    scenarios = 5
    buyers = BUYERS
    readers = ("buyer", "follower")
    price = "moving"

    def set_up(self) -> None:
        operator = self.nodes["operator"]
        chain = self.start("operator", "dev", "chain", "--port", self.chain_port)
        self.wait_for(chain, (operator / "deployment.json").exists, "test chain")
        deployment = Deployment.load(operator / "deployment.json")
        roles = {**dict.fromkeys(SELLERS, "provider"), **dict.fromkeys(BUYERS, "buyer")}
        for name in roles:
            shutil.copy(operator / "deployment.json", self.nodes[name])
        self.rpc = self.env["PEERCOMPUTE_RPC"]
        self.plain = Chain(self.rpc, deployment)
        self.market = self.plain.market()
        self.parties = dict(zip(roles, self.together(*(
            lambda name=name, role=role: self.cli(name, role, "address").stdout.strip()
            for name, role in roles.items())), strict=True))
        for name in self.parties:
            devchain.faucet(self.rpc, deployment, self.parties[name], START if name in BUYERS else 0)
        self.accounts = {**self.parties, "maintenance": deployment.maintenance, "market contract": deployment.market}
        for name in BUYERS:
            (self.nodes[name] / "prompt.txt").write_text(PROMPT, encoding="utf-8")
        self.ports, self.programs = {n: (free_port(), free_port()) for n in SELLERS}, {}
        for name in SELLERS:
            public, admin = self.ports[name]
            text = CONFIG.format(public=public, admin=admin, price=0, model=self.model.url)
            text = text.replace("price = 0\n", "quote_ttl = 600\n") + "[pricing]\n" + RULES[name]
            (self.nodes[name] / "provider.toml").write_text(text, encoding="utf-8")
            self.start_program(name)
        for name in SELLERS:
            self.wait_ready(name)
        self.next_hour()
        self.together(*(lambda name=name: self.cli(name, "market", "publish", "provider.toml", "chat", "--lifetime", 2 * 86400)
                        for name in SELLERS))

    def next_hour(self) -> None:
        now = self.plain.block_time()
        self.plain.w3.provider.make_request("evm_increaseTime", [(now // HOUR + 1) * HOUR + 1 - now])
        self.plain.w3.provider.make_request("evm_mine", [])

    def others_trade(self, amount: int) -> None:
        """Three sellers and five buyers, made up for this, each pair once."""
        def trader(money: int):
            account = Account.create()
            devchain.faucet(self.rpc, self.plain.deployment, account.address, money)
            return Chain(self.rpc, self.plain.deployment, account).market()

        config = ProviderConfig.load(self.nodes["follower"] / "provider.toml")
        sellers, buyers = [trader(0) for _ in range(3)], [trader(START) for _ in range(5)]
        for b in buyers:
            b.approve(3 * amount)
            for s in sellers:
                quote = Quote(buyer=b.account.address, seller=s.account.address, token=self.plain.deployment.token,
                              amount=amount, termsHash=config.terms.hash(), expiresAt=b.now() + 600,
                              deliveryWindow=config.offer.delivery_window, reviewWindow=config.offer.review_window,
                              nonce=new_salt())
                order, escrow = digest(quote, b.deployment.escrow), b.deployment.escrow
                b.fund(quote, sign(quote, escrow, s.account))
                s.deliver(order, "0x" + "11" * 32)
                b.close("confirm", order)
                self.fees_of_others += amount // 100

    def json(self, node: str, *parts) -> dict:
        return json.loads(self.cli(node, *parts).stdout)

    def purchase(self, seller: str, limit: int, *options) -> list:
        return ["market", "buy", self.ref(seller), "--revision", 1, "--max-spend", limit, "--prompt-file", "prompt.txt",
                "--max-tokens", 32, "--yes", *options]

    @staticmethod
    def paid(buyer: str, seller: str, amount: int) -> dict:
        fee = amount // 100
        return {buyer: -amount, seller: amount - fee, "maintenance": fee}

    # -- scenarios ----------------------------------------------------------------------------------
    def no_market(self, check):
        listed = self.json("buyer", "market", "list")
        prices = {e["listing"]: e["price"] for e in listed["listings"]}
        check("the anchor has a price, the follower none",
              prices.get(self.ref("anchored")) == ANCHOR and prices.get(self.ref("follower")) is None)
        done = self.cli("buyer", *self.purchase("follower", CAP), code=1)
        check("refused before any payment", "no price" in done.stderr or "no_price" in done.stderr)
        return {}, {}, 0

    def follows(self, check):
        check("not before the hour is over",
              self.json("rival", "market", "preview", self.ref("follower"))["price"] is None)
        self.next_hour()
        seen = self.together(*(lambda b=b: self.json(b, "market", "preview", self.ref("follower")) for b in BUYERS))
        check("both buyers and the seller compute the same", all(
            s["same"] and s["computed_here"]["base"] == MARKET and s["price"] == seen[0]["price"] for s in seen))
        price = seen[0]["price"]  # a little below: the listed capacity of the other seller was hardly used
        check("within the band", MARKET * 9 // 10 <= price <= MARKET)
        self.cli("buyer", *self.purchase("follower", price - 1), code=1)
        check("bought at that price", ANSWER in self.cli("buyer", *self.purchase("follower", price)).stdout)
        return self.paid("buyer", "follower", price), {"buyer": 3}, 1

    def agreed(self, check):
        self.talks = self.json("rival", "market", "negotiate", self.ref("anchored"), "--revision", 1, "--max-spend",
                               ANCHOR, "--start", 210_000)
        check("agreed below the list price", self.talks["agreed"] and ANCHOR * 9 // 10 <= self.talks["price"] < ANCHOR)
        check("nothing was paid", self.talks["paid"] is False)
        low = json.loads(self.cli("buyer", "market", "negotiate", self.ref("anchored"), "--revision", 1, "--max-spend",
                                  200_000, code=4).stdout)
        check("no agreement above the buyer's limit", not low["agreed"] and max(
            s["you"] for s in low["steps"]) <= 200_000)
        return {}, {}, 0

    def locked(self, check):
        kill_tree(self.programs["anchored"])
        self.start_program("anchored")
        self.wait_ready("anchored")
        price, order = self.talks["price"], self.talks["order"]
        self.cli("rival", *self.purchase("anchored", price - 1, "--locked", order), code=1)
        done = self.cli("rival", *self.purchase("anchored", price, "--locked", order))
        check("answered for the agreed price", ANSWER in done.stdout)
        return self.paid("rival", "anchored", price), {"rival": 3}, 1

    def expired(self, check):
        talks = self.json("buyer", "market", "negotiate", self.ref("anchored"), "--revision", 1, "--max-spend", ANCHOR)
        check("agreed", talks["agreed"])
        self.next_hour()
        self.plain.w3.provider.make_request("evm_increaseTime", [605])
        self.plain.w3.provider.make_request("evm_mine", [])
        done = self.cli("buyer", *self.purchase("anchored", ANCHOR, "--locked", talks["order"]), code=1)
        check("an old agreement is not paid", "expired" in done.stderr)
        return {}, {}, 0

    def run_all(self) -> None:
        self.set_up()
        self.trial("no orders of others: no market price", self.no_market)
        self.others_trade(MARKET)
        self.trial("price follows finished orders of others", self.follows)
        self.trial("automatic agreement pays nothing", self.agreed)
        self.trial("agreed price after a restart of the seller", self.locked)
        self.trial("expired agreement", self.expired)


if __name__ == "__main__":
    interrupt_on_termination()
    raise SystemExit(main(PricingRun, __doc__))
