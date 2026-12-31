[PeerCompute](../README.md) / Where the money of one order is　·　[简体中文](order-money.zh-CN.md)

# Where the money of one order is

> **Local test chain, invented data and simulated USDC only. No real model was run.** The statement only reads: it pays, authorises and signs nothing, and asks no seller.

Every order has a button "对账 Reconcile", in "我的订单" (my orders), "流式按量" (by use) and "账单 Bill". It shows how much of this order was locked, what came back, what the seller received, the maintenance fee, and what is still in the contract.

Related: [the buyer's whole bill](buyer-bill.en.md) · [was it paid or not](payment-states.en.md) · [the trading hall offline](offline-hall.en.md)

![The statement of one order on a wide screen: the verdict, the amounts, the equation and the checks](images/money-wide.png)

## 1. What the amounts mean

| Line | Meaning |
|---|---|
| **Allowed before the payment** 预授权 | The last allowance before the payment. It only permits the contract to take this much. It is **no payment and no part of the equation below** |
| **Allowance left now** 现在的授权余额 | What this contract may still take from the whole wallet, not only for this order. No payment either |
| **Locked** 锁款 | What went into the contract with the payment |
| **Returned to you** 已退给你 | What has returned to your wallet |
| **Seller's net** 卖家净收 | What the seller has received, after the fee |
| **Maintenance** 维护费 | In the market, 1% of **what was really sold**, rounded down to a whole smallest unit. Nothing on what came back. For direct orders it is 0 |
| **Still in escrow** 剩余托管 | What the contract still holds of this order |

```text
locked − returned − seller's net − maintenance = still in escrow
```

All amounts are whole numbers of the smallest unit, 0.000001 simulated USDC. Example: a market order over 0.250001 is rejected, and 125000 units of it count as sold:

```text
250001 − 125001 − 123750 − 1250 = 0
```

After the end of an order, usually nothing is left in the contract. If the issuer of the coin froze an account, that share cannot be paid. It stays in the contract until it is collected, and the page says whose it is.

## 2. What is compared

The events of the contract say how the order **should** be divided. The transfer events of the simulated coin say where the money **really** went. The program compares the two at one single block:

| Check | It passed if |
|---|---|
| The allowance covers it | The allowance before the payment was not smaller than what was locked |
| The payment arrived | The coin has a transfer of the same amount into the contract |
| The division follows the rules | Accepted, rejected and refunded orders are divided as written, and the fee is rounded down |
| Every share went somewhere | Each share has its transfer, or is really kept in the contract |
| The equation adds up | Locked is the sum of all shares, no more and no less |
| The contract stores the same | State and amount stored in the contract agree with its events |
| The bill says the same | The page "账单 Bill" has the same amounts for this order |

Amounts are shown only if all of them passed. "链上事件 Events" lists the block and the transaction of each step, so that you can look them up yourself.

## 3. The verdicts

| The page says | Meaning | What to do |
|---|---|---|
| **Checked** 已核对 | The order is over and everything agrees | Nothing |
| **Open** 未结 | All of it is in the contract and not divided yet. The other lines say "open", not 0 | Wait, accept, reject or refund as usual |
| **Not paid** 没有付款 | It is certain that nothing was taken: there is no event of a payment, and the contract stores no such order. An allowance that is left is named | Order again if you want |
| **To be verified** 待核实 | Offline, no answer from the test chain, or an unknown payment. **No amount does not mean 0** | Look up this order first. Do not order again |
| **Does not agree** 对不上，待核实 | The two sources contradict each other. Only the events and the failed checks are shown, no amounts | Do not order again. Run `buyer reconcile` |

If a seller does not deliver in time, the money does not come back by itself. Until you press "全额退款" (full refund), the statement says "open".

## 4. Lost connection, offline, old orders

- **The connection is lost meanwhile:** an open statement is marked "to be verified" at once. After "Connect and check" it is read anew. Nothing is paid.
- **Started offline:** open it from "账单 Bill". The amounts are those of the last bill that was read, with its block, and all of them are marked "to be verified". Of an order that is over, what is still in escrow is marked "to be verified", because the kept bill does not say whether every share arrived.
- **Old orders, lost or damaged records:** as long as the test chain knows the order, its amounts are those of the chain, and the page names what is wrong with the record.
- **Blocks are replaced while they are read:** the program reads again. Only a contradiction that stays is called one.

![The statement of one order on a narrow screen](images/money-narrow.png)

## 5. Try it

```bash
uv run python scripts/hall_demo.py --history
```

Open "账单 Bill" and press "对账 Reconcile" on any order. This invented history has orders with every end, and some records that are missing or damaged.

The check in a real browser needs Playwright:

```bash
uv run python scripts/hall_demo.py --history --line --json urls.json
node tests/statement_browser.cjs urls.json
```

At widths of 1280 and 390 pixels it opens the statements one by one and compares each amount on the page with its own sums from the transfer events. Then it cuts the line, starts offline and connects again by hand. In the end it checks that no transaction was sent.

## 6. What this shows, and what it does not

- It shows what happened on the test chain this computer is connected to. It proves nothing about the model the seller used or its quality.
- A node that lies consistently is not noticed. Only a contradiction between the contract and the coin is.
- The balance of the contract is compared only with what is left of **this** order. If coins vanish from a contract with several open orders, one order alone may not show it: `buyer reconcile` compares the whole contract.
- The allowance shown is the last one before the payment. It may have covered several orders with the same contract.
- Transaction fees (test ETH) are not part of the statement.
