[PeerCompute](../README.md) / Was it paid or not　·　[简体中文](payment-states.zh-CN.md)

# Was it paid or not

> **Local test chain, invented data and simulated USDC only. No real model was run.**

You press the button to pay and no answer comes. It may have been paid, or not. If you press again, do you pay twice?

No. **While the result is unknown, the program only looks up the first order.** It places no new order, pays nothing more and changes no allowance. The page says whether it was paid only once that is certain.

Every order has a card in Chinese and English: order number, what was really taken, the allowance left, the next step and a countdown.

Related: [loss limit per order](loss-limits.en.md). In Chinese: [trading hall](hall.zh-CN.md) · [streaming and paying by use](streaming.zh-CN.md) · [recovery and reconciliation](recovery.zh-CN.md) · [buyer's budget](budget.zh-CN.md)

![With an unknown payment the card names the order, says "unknown" for the amount taken, and leads to the first order](images/payment-unknown-wide.png)

## 1. Five states

Paying takes two steps. First you **authorise**: the contract may take up to an amount. Then you **pay**: the contract locks the coins. Either step can go without an answer.

| State | Meaning | Did this order take coins? | What to do |
|---|---|---|---|
| **Not authorised** 未授权 | No allowance and no payment yet | No | Wait a moment, or order again |
| **Authorised, not paid** 已授权未付款 | Certainly not paid, but the allowance is still there | No | You may order again, see [section 3](#3-an-allowance-is-not-a-payment) |
| **Payment unknown** 付款未知 | A transaction was sent and no answer came | **Not known yet** | Look up this order. Do not order again |
| **Confirmed** 已确认 | The payment is in a block | Locked | Wait for the answer, then accept or reject |
| **Refused** 已拒绝 | A limit, the seller, the wallet or the contract said no | No | Change what the reason names, then order again |

The page says "nothing was paid" only when that is certain. While it is unknown, it says neither "failed" nor 0.

```mermaid
flowchart TB
    A[Press the button to pay] --> B{Authorise}
    B -- refused --> R[Refused]
    B -- no answer --> U[Payment unknown]
    B -- done --> C{Pay}
    C -- in a block --> K[Confirmed]
    C -- refused or stopped --> N[Authorised, not paid]
    C -- no answer --> U
    U -- look up this order --> Q{Is it on the test chain?}
    Q -- yes --> K
    Q -- no, and the quote is over --> N
    Q -- not certain yet --> U
```

## 2. While the result is unknown

1. Press **查询原单 Look up this order** or **去核实** (check it). The program only reads the test chain and sends no transaction.
2. If it is still not certain, look again a little later. A quote has an end. After it the contract no longer takes this payment, so the result is certain. The card shows the time left.
3. Once it is certain, you can order again.

None of these makes a second order meanwhile:

| What you do | What the program does |
|---|---|
| Press the same button again | Only looks up the first order |
| Reload the page or use another window | Still shows the first order and its state |
| Restart the buyer's program | Reads the state again from its own records and the test chain |
| Place a new order | Refuses, and gives the number of the first order with a button to look it up |

![A new order is refused and the page leads to the first one](images/payment-original-narrow.png)

## 3. An allowance is not a payment

An allowance is an upper limit: when you order, the contract may take up to this much. **It takes nothing by itself.**

An order can stop after the allowance, for example because the seller just went offline or you lowered your loss limit. Nothing was paid, but the allowance stays with the contract. The top of the page keeps listing such allowances, also after a reload or a restart.

![The note above the list with allowances that were not used](images/payment-allowance-wide.png)

- The next order with the same contract uses it or sets a new amount.
- If the next order costs less, it may use only a part. What is left stays in the list.
- Market and direct trades use different contracts. So do fixed prices, fixed prices bound to machines, orders by use and orders confirmed in steps. An allowance for one is no use to another.
- The card has no button to pay or to change an allowance. It only shows.

## 4. What the card says

![The same card on a narrow screen](images/payment-unknown-narrow.png)

| Item | Explanation |
|---|---|
| 订单号 Order | Shortened. "Copy" gives the whole number |
| 实扣 Really taken | What this order took from you and did not give back, read from the test chain. The whole locked amount while it is open, the final cost after the end |
| 授权余额 Allowance left | What the contract of this order may still take now. "Unknown" if it cannot be read |
| 这一单最多 At most | The highest amount that was to be locked |
| 下一步 Next step | Wait, look up this order, order again, read the answer, accept or reject, or take the refund |
| 到期 Ends | When the quote, the delivery or the review ends: a countdown, and the local time of your computer |

"Really taken", added up over all orders, is what is missing in your simulated wallet.

## 5. For programs

The local interface of the buyer's hall gives each order a `payment`. It can be read only on this computer and with the key:

| Field | Value |
|---|---|
| `state` | `not_authorised`, `authorised_unpaid`, `unknown`, `confirmed`, `refused` |
| `about` | With unknown, the step without an answer: `authorisation` or `payment` |
| `allowance`, `charged`, `asked` | Amounts, as whole numbers of the smallest unit in a string. **`null` means not known, not 0** |
| `final` | `true`: `charged` does not change any more |
| `next` | `wait`, `look`, `order_again`, `read`, `decide`, `refund`, `none` |
| `until` | What ends next, by the clock of the test chain |

While a payment is unknown, a new order gets 409 `maybe_paid`, and `order` is the number of the first order. Treat amounts as integers, never as floating point.

## 6. Try it yourself

`--line` puts a line that can be cut between the buyer's program and the test chain, for the local simulation only:

```bash
uv run python scripts/hall_demo.py --line --json urls.json
node tests/payment_browser.cjs urls.json   # needs Playwright
```

The second command goes through all of it in a real browser, 1280 pixels wide and narrow at 390 and 320: a payment gets lost, the order is looked up, the page is reloaded, a new order is refused, the quote ends, and another order is paid. At the end it checks the number of transactions and the balance against the test chain.

## 7. What this shows and what it does not

- The state comes from the records on this computer and the test chain it is connected to. Without the chain it says "unknown".
- "Confirmed" only says that the payment is in a block. It does not prove which model was used, and promises nothing about the quality.
- It prevents double orders from this one buyer's folder. Orders from another folder or another program are not known here.
- The card is only on your own page. It makes no question or answer public.
