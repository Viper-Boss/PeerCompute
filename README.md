![PeerCompute — a buyer, an escrow contract and an inference provider](docs/images/peercompute.png)

<div align="center">

<a name="english"></a><a name="简体中文"></a>

**English** · [简体中文](README.zh-CN.md) · [User guide](docs/guide.en.md) · [Test report](docs/test-report-v0.1.1.en.md) · [Roadmap](#roadmap) · [Security](SECURITY.md)

</div>

# Peer-to-peer AI inference

Buy one AI inference directly from a provider. The provider keeps control of the machine. Both sides can check the price, the signed receipt and the final balances.

> **V0.1.1 · Local prototype**<br>
> The demo runs on Anvil (chain `31337`) with valueless **mUSD**. It needs no wallet and does not support real USDC. The contract is unaudited. The provider can read your prompt, so use sample data.

## Run your first trade

Start with Git, Node.js 22, Python 3.11+ and [uv](https://docs.astral.sh/uv/). The simulated provider needs no GPU or model download. Every pull request is [tested](docs/test-report-v0.1.1.en.md) on Linux with Python 3.11 and 3.13 and on Windows with Python 3.12.

```bash
git clone https://github.com/Viper-Boss/PeerCompute.git
cd PeerCompute
npm ci --prefix contracts
uv sync
uv run python scripts/demo.py config/provider.simulated.toml
```

Look for **`"state": "Settled"`** and four `true` values under `checks`. The [demo](scripts/demo.py) starts a temporary chain, creates disposable accounts, makes one purchase and shuts down. The default [offer](config/provider.simulated.toml) costs **0.25 mUSD per request**.

| What would you like to try next? | Where to start |
| --- | --- |
| See the quote before approving payment | [Run the buyer and provider in separate terminals](docs/guide.en.md#manual) |
| Replace the simulator with a CPU model | [Serve Qwen locally](docs/guide.en.md#model) |
| Recover an order after a disconnect or restart | [Find it, see its state and fetch the result](docs/orders.en.md#recover) |
| Watch either side being killed during inference | [Run two separate nodes](docs/orders.en.md#two-nodes): `uv run python scripts/two_nodes.py` |
| Pause a provider or limit open orders | [Control intake](docs/orders.en.md#pause) |
| Check the balance changes | [Inspect a recorded trade](docs/test-report.en.md#receipt) |

## How a trade settles

![The buyer verifies a quote and locks 0.25 mUSD. The provider posts a digest and sends the answer directly. Confirmation releases payment.](docs/images/trade.en.svg)

The buyer and provider exchange the prompt and answer directly. Only the delivery digest goes to the contract alongside order and payment data. A receipt lets the buyer check consistency. It cannot prove which model ran or whether the answer was useful.

**Two deadlines matter.** Before delivery, a missed deadline allows a full refund. After the provider posts a digest, the buyer has a review window. In the default configuration those windows last five and ten minutes respectively.

| Outcome for a 0.25 mUSD order | Buyer gets back | Provider receives |
| --- | ---: | ---: |
| Buyer confirms, or someone claims after the review window | 0 | 0.25 |
| Buyer rejects during review | 0.125 | 0.125 |
| Provider refunds before delivery, or delivery expires and someone requests a refund | 0.25 | 0 |

A provider can post a digest and withhold the answer. A buyer can read the answer and still reject it. **No one arbitrates a rejection.** Declining the confirmation prompt leaves the order open. Use [the explicit reject command](docs/guide.en.md#recover) before the deadline to request a split.

## More to run locally

The commands work like the first trade: a temporary test chain, disposable accounts and valueless mUSD, no real model. The detailed pages are in Chinese.

<!-- features -->
| What it shows | Read and run |
| --- | --- |
| **Open marketplace.** Two sellers list themselves, and a buyer compares and buys. The contract keeps 1% of the seller's proceeds for maintenance. Direct trades stay free. | [Market guide](docs/market.zh-CN.md)<br>`uv run python scripts/market_nodes.py` |
| **Simulated USDC.** On the local test chain only, never the real one. A false coin, chain or contract is refused. | [Simulated USDC](docs/usdc.zh-CN.md) |
| **Simulated wallet.** A separate local program holds the buyer's test key and shows the allowance, the most it can cost, the fee and the refunds before every payment. No real wallet is ever connected. | [Simulated wallet](docs/usdc-wallet.zh-CN.md) |
| **Order-by-order settlement check.** Compares what each order should pay with the coins that really moved, in all seven contracts. A payment that fails is kept for its owner and does not hold up the others. Simulated USDC on the local chain only. | [Settlement check](docs/usdc-settlement.zh-CN.md)<br>`uv run python scripts/usdc_settlement.py` |
| **Compare before buying.** An offline page with score, speed, load and evidence of capacity. | [Compare and buy](docs/compare.zh-CN.md) · [score](docs/insights.zh-CN.md) · [load](docs/load-report.zh-CN.md) · [capacity](docs/evidence.zh-CN.md) · [reserved places](docs/reservations.zh-CN.md) · [metering](docs/metering.zh-CN.md)<br>`uv run peercompute market compare --demo --html demo.html` |
| **Optional World ID.** Sellers whose operator was checked come first among the offers that fit. Local simulation only. No real identity was ever checked, and it proves nothing about hardware or models. | [Nodes and World ID](docs/worldid.zh-CN.md) |
| **Prices and idle hours.** Prices that follow finished orders, automatic agreement within both limits, and selling while the computer is idle. Simulated signals only. | [Pricing](docs/pricing-rule1.zh-CN.md) · [idle hours](docs/idle.zh-CN.md) · [price protection](docs/price-guard.zh-CN.md) |
| **One card, several models.** Waiting times foretold and measured, and waiting told apart from missing capacity. Simulated. No device is read. | [Card scheduling](docs/card-scheduling.zh-CN.md) |
| **In the browser.** A trading hall with a market table, estimated totals and up to three sellers side by side, a console for sellers and an account of the maintenance fee. Every figure says where it comes from. In Chinese and on this computer only. | [Trading hall](docs/hall.zh-CN.md)<br>`uv run python scripts/hall_demo.py` |
| **Desks of both sides.** The buyer sees what waits for a decision, the steps of every order, the budget used so far and a button to stop. The seller sees load, idle selling, income and what waits for settlement. | [Desks and order page](docs/hall.zh-CN.md) |
| **Reasons.** Why an offer was chosen or left out, how to change sellers after an order ended, and where a score comes from and how it is corrected. | [Choosing and changing](docs/picking.zh-CN.md) · [scores](docs/review.zh-CN.md) |
| **Scores against self-trading.** How far they withstand it, what that costs honest sellers, and what stays invisible. | [Rating guard](docs/rating-guard.zh-CN.md) |
| **Spot checks and appeals.** Simulated checks with their error rates, which prove no model, and appeals that move no money. | [Spot checks](docs/sampling.zh-CN.md) · [disputes](docs/disputes.zh-CN.md) · [in stages](docs/adaptive.zh-CN.md)<br>`uv run python scripts/dispute_nodes.py` |
| **Rebuilt from the chain.** Orders, disputes, volume and fees from the test chain alone. Gaps are noticed and small samples withheld. Addresses, amounts and use stay public there. | [Rebuild](docs/rebuild.zh-CN.md) |
| **Capacity across machines.** Two simulated network segments that never sell a place twice, also while cut apart. | [Discovery and capacity](docs/discovery.zh-CN.md)<br>`uv run python scripts/segments_demo.py` |
| **Listings passed on** between two simulated segments inside the hall, with source, age and unknowns marked. | [Relayed listings](docs/relay.zh-CN.md) |
| **Trading without a centre.** Buyers, sellers and replaceable relays as separate programs, and what everybody still depends on. | [Without a centre](docs/no-center.zh-CN.md)<br>`uv run python scripts/no_center_nodes.py` |
| **Streaming, paid by use.** Answers read while they are written, paid up to an agreed limit, and one local API for programs. A trial. | [Streaming](docs/streaming.zh-CN.md) · [confirmed in steps, disputes](docs/metered-disputes.zh-CN.md)<br>`uv run python scripts/streaming_nodes.py` |
| **Spending limit for answers paid by use.** They stop before they cost more, whatever the seller does. | [Buyer's budget](docs/budget.zh-CN.md) |
| **Look at one step first.** Pay only for the terms that were shown, and leave when nothing comes. | [Preview and ways out](docs/buyer-shield.zh-CN.md) |
| **The seller is protected too.** Work starts only for a payment that is on the right contract and deep enough. What the buyer confirmed is paid even if the buyer stalls, rejects or disappears, as long as the seller delivers in time. | [Seller protection](docs/seller-shield.zh-CN.md) |
| **What a wrong count can gain.** Twelve orders between separate programs, some of which report too much or admit too little. Two independent judges count again and follow the money. It says nothing about the model. | [Usage fraud exercise](docs/usage-fraud.zh-CN.md)<br>`uv run python scripts/usage_nodes.py --judge` |
| **Loss limit per order.** Before a trade, buyer and seller can each limit what one order may cost them in a dispute. Above it nothing is paid and nothing is run, and the page says what to change. It proves neither the model nor the quality. | [Loss limit](docs/loss-limits.en.md) |
| **Was it paid or not.** When a payment gets no answer, only the first order is looked up: no second order, payment or run. Each order shows its number, what was really taken, the allowance left, the next step and a countdown, in Chinese and English. Two programs with one wallet line up, or stop and say why. Simulated test coins only. | [Was it paid or not](docs/payment-states.en.md)<br>`uv run python scripts/retry_nodes.py` |
| **The buyer's whole bill.** The complete history in pages, with separate sums for the page, the filter and everything. Each order shows what was paid, what came back, the seller's net and the fee, and what is not known never counts as zero. It only reads. Simulated test coins only. | [The whole bill](docs/buyer-bill.en.md)<br>`uv run python scripts/hall_demo.py --history` |
| **Where the money of one order is.** Each order opens into what was locked, what came back, the seller's net, the fee and what is still in the contract, checked to the last unit against the events of the contract and the transfers of the coin. Offline or unknown is "to be verified", never 0. Read only, simulated test coins only. | [Guide](docs/order-money.en.md) |
| **Offline, read only.** Without the test chain the trading hall still starts and shows the last bill it read, with its age. It cannot order, pay or sign, and never connects or tries again by itself. You press a button, and it opens only if chain, contracts, wallet and earlier orders are all still right. Simulated test coins only. | [The hall offline](docs/offline-hall.en.md) |
| **Browser acceptance with one command.** A real browser goes through paying, a lost answer, a start offline, connecting by hand and confirming anew. Then the number of transactions and every amount are compared with the test chain, on a wide and a narrow screen. Simulated wallet and test coins only. | [Browser acceptance](docs/browser-acceptance.en.md)<br>`uv run python scripts/browser_acceptance.py` |
| **Dispute centre.** Buyer and seller see one record of an order: timeline, countdowns, ways out after a timeout, and the most either can lose. Checkable breaches are kept apart from matters of quality, which no program decides. No platform, fee address or reviewer can move money. | [Dispute centre](docs/dispute-centre.zh-CN.md) |
| **The whole trade with one command.** Listing, payment, a breach by either side, a lost connection, refund, dispute, recovery and leaving, with the balances of buyer, seller and maintenance account before and after each step. Stand-in answers, simulated USDC and one computer only. | [Acceptance run](docs/acceptance.zh-CN.md) · [step by step](docs/walkthrough.zh-CN.md)<br>`uv run python scripts/acceptance.py` |
| **After a crash or an older backup.** Both sides compare every order with the chain. What may have run already is given back, not run again. After putting back a whole seller folder, say so with `provider reconcile --restored`. | [Recovery and reconciliation](docs/recovery.zh-CN.md) |
| **Upgrade and go back** with open orders, tried with the real programs of two earlier versions. | [Upgrades](docs/upgrade-lab.zh-CN.md)<br>`uv run python scripts/upgrade_nodes.py` |
| **Open format.** A small separate client, and two markets that never mix. We wrote the client ourselves. No third-party implementation exists yet. | [Interoperability](docs/interop.zh-CN.md)<br>`uv run python scripts/interop_nodes.py` |
| **Separate Node programs** that buy and sell by use, confirm in steps, go on after a crash and never take a weaker rule without a word. Written by us, simulated answers only. | [Trade by use in both directions](docs/interop-by-use.zh-CN.md) |

**A listing is only a claim.** The experimental score uses seller history, and one seller can operate several addresses. **Market prices can be manipulated** by invented accounts that trade among themselves, so set a floor, a cap and a spending limit.

## Roadmap

Providers choose their models, price and capacity. The goal is to route jobs across authorized machines while keeping direct trades available. Each job runs on a suitable node. This does not pool GPU memory across machines.

| Target | What to validate |
| --- | --- |
| **V1 · Direct trades** | Local inference, signed quotes, escrow, one settlement per order and timeout refunds |
| **V2 · Node network** | Discovery, signed capabilities, private connectivity, retries and resource limits |
| **V3 · Routing and usage** | Shared API, failover, metering, reproducible checks and usage-based settlement |
| **V4 · Marketplaces** | Direct and marketplace routes, interoperable offers, transparent fees and independent settlement |

**Work in review** · [Marketplace and fees](https://github.com/Viper-Boss/PeerCompute/pull/4) · [Pricing and idle capacity](https://github.com/Viper-Boss/PeerCompute/pull/8) · [Metered orders and disputes](https://github.com/Viper-Boss/PeerCompute/pull/15) · [Listing relay](https://github.com/Viper-Boss/PeerCompute/pull/16)

Marketplace trades pay 1% out of the seller's proceeds. The direct contract charges no service fee. [Exchange design notes in Chinese](https://github.com/Viper-Boss/PeerCompute/pull/6) cover the proposed protocols and upgrade path.

<details>
<summary>Implementation and research directions</summary>

The [Python clients](src/peercompute/) use HTTP, a simulated or OpenAI-compatible backend, and a [Solidity escrow](contracts/src/PeerComputeEscrow.sol) on Anvil. The guide covers llama.cpp and includes an untested Ollama configuration. Future options include libp2p discovery and relays, x402-style payments and inference verification research such as [FlashProve](https://www.anthropic.com/research/progress-on-flashprove). Each needs evaluation and license review.

</details>

## Contribute

[Discuss the protocol](https://github.com/Viper-Boss/PeerCompute/discussions/2), document a model adapter or [run the tests](docs/guide.en.md#tests). Include your environment, reproduction steps and redacted results in the pull request. Keep keys, private data and unlicensed models out of submissions. [Report security issues privately](SECURITY.md).

[AGPL-3.0](LICENSE) · Third-party models, libraries and infrastructure retain their own licenses. PeerCompute issues no investment token and promises no returns.
