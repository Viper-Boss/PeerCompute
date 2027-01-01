[PeerCompute](../README.md) / Was it paid or not　·　[简体中文](payment-states.zh-CN.md)

# Was it paid or not

> **Local test chain, invented data and simulated USDC only. No real model was run.**

You press the button to pay and no answer comes. It may have been paid, or not. If you press again, do you pay twice?

No. **While the result is unknown, the program only looks up the first order.** It places no new order, pays nothing more and changes no allowance. The page says whether it was paid only once that is certain.

Every order has a card in Chinese and English: order number, what was really taken, the allowance left, the next step and a countdown.

### One fixed-price quote in two windows

If both windows confirm, the hall submits only the first accepted request to the seller. The other window reports that it sent no second payment or question. Check the original order and select **View result** to reveal its question and answer.

| What you see | What to do |
|---|---|
| No reply after payment | Select **去核实** to check. After a reload, use **查看原单** to find the original order. Neither action signs or pays again. |
| An expired quote or a missing order | Return to the original hall. Neither condition proves the order was unpaid. A missing payment record leaves affected totals **unknown**. |
| Another tab of the hall is open | The hall checks pending payments for a limited time. Return to **我的订单** for the latest status. |

The current browser tab can remember up to four pending fixed-price order numbers across reloads. This feature stores no questions, answers, amounts or wallet details. If the reminder is gone after closing the tab, look up the original order in **我的订单**.

Related: [loss limit per order](loss-limits.en.md). In Chinese: [trading hall](hall.zh-CN.md) · [streaming and paying by use](streaming.zh-CN.md) · [recovery and reconciliation](recovery.zh-CN.md) · [buyer's budget](budget.zh-CN.md)

![With an unknown payment the card names the order, says "unknown" for the amount taken, and leads to the first order](images/payment-unknown-wide.png)

## 1. Five states

Paying takes two steps. First you **authorise**: the contract may take up to an amount. Then you **pay**: the contract locks the coins. Either step can go without an answer.

| State | Meaning | Did this order take coins? | What to do |
|---|---|---|---|
| **Not authorised** 未授权 | No allowance and no payment yet | No | Wait a moment, or order again |
| **Authorised, not paid** 已授权未付款 | Certainly not paid, but the allowance is still there | No | You may order again, see [section 3](#3-an-allowance-is-not-a-payment) |
| **Payment unknown** 付款未知 | The payment was sent and no answer came | **Not known yet**, shown as "unknown" | Look up this order. Do not order again |
| **Payment unknown**, only the authorisation got no answer | The authorisation was sent and no answer came. The payment was not sent yet | No. The card shows 0 and says "This order was not paid yet" | The same |
| **Confirmed** 已确认 | The payment is in a block | Locked | Wait for the answer, then accept or reject |
| **Refused** 已拒绝 | A limit, the seller, the wallet or the contract said no | No | Change what the reason names, then order again |

The page says "nothing was paid" only when that is certain. While the payment itself is unknown, it says neither "failed" nor 0.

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

**The same question is not paid twice either.** While an earlier order for it is locked and not delivered, the page refuses to pay for the same question again and leads to that order, also between fixed prices and paying by use. Only the page does this: a program that uses the local interface may ask again on purpose, with another `Idempotency-Key`. But while any payment is unknown, a program's new order is refused as well.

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

"Really taken", added up over the orders in the lists, is what is missing in your simulated wallet. The lists show only the newest orders: 100 with a fixed price and 50 by use. Earlier ones are not in that sum: the whole history and its sums are in [the bill](buyer-bill.en.md). To check every order against the chain, see [recovery and reconciliation](recovery.zh-CN.md) (in Chinese).

## 5. Two programs, one wallet

Two programs can use one simulated wallet at once, for example two trading halls, or the hall and the command line. Every transaction needs a number, and both may read the same one.

**On one computer, for one user, the programs line up.** Only one at a time takes a number or changes an allowance, and the other one waits. Two different orders are both completed. Different wallets never wait for each other.

If the wait is too long, or the other program does not line up, the order stops and says why:

| What the page says | What happened | Was this order paid? | What to do |
|---|---|---|---|
| Took the same transaction number first 先用掉了同一个交易序号 | The other program came first, and the test chain did not take this transaction | No | Let the other one finish, then order again yourself |
| In place of this one 取代了这一单的交易 | Another transaction with this number is in a block. This one can never take effect | No | The same |
| Another program was using this wallet 另一个程序正在用这个钱包 | The wait was too long, or the other one had just changed the allowance | No | The same |
| **Payment unknown** 付款未知, to be checked | It is not certain yet which of these it is | **Not known yet** | Look up this order. Do not order again |
| The quote did not pass the check of the price 报价没有通过价格核对 | Really the price, and not the wallet | No | Get a new quote |

![Another program took the number first. The card says that the price was not the reason, that nothing was paid, and that you may order again yourself](images/shared-refused-wide.png)

In the first three cases the program does **not** pay again with another number, does not replace the other transaction with a higher fee, and does not change the allowance of the other program. Ordering again is for you to press, and makes an order with a new number. If it stopped after the allowance, that may still be there, see [section 3](#3-an-allowance-is-not-a-payment).

You can also close and open the hall and its wallet while a payment waits for its block. Nothing is paid twice. The first order is still there as "payment unknown". When the block comes it is confirmed, and you can read the answer:

![After a restart the same order is still unknown, and the next step is to look it up](images/shared-waiting-narrow.png)

**Use one folder for both programs.** Then each of them sees the orders of the other. There are three limits:

- In one folder only one program can order by use, from its first such order until it is closed. The other one says so. Fixed prices work in both.
- A seller keeps only one unpaid place by use for a wallet. For two orders by use at the same moment choose two sellers, or wait a little.
- Two folders with a copy of the test key line up as well. But once the other folder has paid, this one stops new orders: it cannot tell an order from elsewhere from a lost record of its own. Look at them with the commands below, and go on if they are right. The next payment over there stops it again:

```bash
uv run peercompute buyer reconcile
# after reading it, close the programs that use this folder
uv run peercompute buyer reconcile --accept
```

**These cannot line up**, and the test chain decides which of two transactions with one number counts: another computer, another user of this computer, earlier versions, the [Node example programs](interop.zh-CN.md) (page in Chinese), and any program that cannot write to the folder with the locks. For the order that did not make it, this program still says only "nothing was paid" or "to be checked", and pays nothing again by itself.

The locks are in `~/.peercompute/wallets`. The environment variable `PEERCOMPUTE_WALLETS` puts them elsewhere, which must be the same for both programs. The files are empty and their names are digests. They contain no address, question or amount.

## 6. For programs

The local interface of the buyer's hall gives each order a `payment`. It can be read only on this computer and with the key:

| Field | Value |
|---|---|
| `state` | `not_authorised`, `authorised_unpaid`, `unknown`, `confirmed`, `refused` |
| `about` | With unknown, the step without an answer: `authorisation` or `payment` |
| `allowance`, `charged`, `asked` | Amounts, as whole numbers of the smallest unit in a string. **`null` means not known, not 0** |
| `final` | `true`: `charged` does not change any more |
| `next` | `wait`, `look`, `order_again`, `read`, `decide`, `refund`, `none` |
| `until` | What ends next, by the clock of the test chain |

While a payment is unknown, a new order gets 409 `maybe_paid`, and `order` is the number of the first order. When two programs got in each other's way, it is 409 `number_taken`, `displaced` or `wallet_busy`: this action certainly had no effect. Treat amounts as integers, never as floating point.

## 7. Try it yourself

**A rehearsal between separate programs.** The test chain, the seller and the buyer run on their own, for about a minute and a half. With `--json` it prints a report:

```bash
uv run python scripts/retry_nodes.py
```

It loses answers, cuts the line, holds back blocks, kills a program and starts it again, presses twice at once, and lowers the limit after the allowance. Then it counts on the test chain: the buyer's transactions, the payments, the allowance left and both balances. It also counts the runs of the model and the places the seller still keeps. It does not rely on the page. It covers market and direct trades, both rules for paying by use, fixed prices, and orders left by an earlier version.

| The line is cut at the payment and mended | Buyer's transactions | Payments | Runs | Fee |
|---|---:|---:|---:|---:|
| Market, by use, 39103 paid | 3 | 1 | 1 | 391 |
| Direct, by use, 39103 paid | 3 | 1 | 1 | 0 |
| Market, fixed price, 250001 paid | 3 | 1 | 1 | 2500 |

Amounts are in the smallest unit of the simulated USDC; 1000000 is 1. The three transactions are the allowance, the payment and the settlement.

**Clicks in a real browser.** This needs Playwright.

`--line` puts a line that can be cut between the buyer's program and the test chain, for the local simulation only:

```bash
uv run python scripts/hall_demo.py --line --json urls.json
node tests/payment_browser.cjs urls.json
node tests/retry_browser.cjs urls.json
```

- `payment_browser.cjs`: fixed price, 1280 pixels wide and narrow at 390 and 320. A payment gets lost, "查询原单" is pressed, the page is reloaded, a new order is refused, the quote ends, and another order is paid.
- `retry_browser.cjs`: by use. While an answer is lost, the line is cut, the program is killed or a block is late, it presses "核对并开始" (check and start) and "去核实" (check it) again and again. It also tries a double click, a reload and two windows.

`--wallet` adds the simulated wallet, `--second` opens another hall for the same wallet, and `--apart` keeps the two from lining up:

```bash
uv run python scripts/hall_demo.py --line --wallet --json urls.json
node tests/shared_browser.cjs urls.json
```

- `shared_browser.cjs`: the hall and its wallet are killed while a payment waits for its block, and started again. Then the first order is looked up and its answer read. In another case the payment is in a block but its answer is lost, and the chain is still out of reach after the start. Once the line is mended, "Look up this order" finds the payment. With `--second same` two halls order at the same moment, and both orders are completed. With `--apart` as well, they get the same number: one order is paid and the other one says why it was not. With `--second copy` a folder stops new orders after the other one has paid.

All three check the number of transactions and the balance against the test chain. Start the demonstration anew for each run, with a new `urls.json`.

## 8. What this shows and what it does not

- The state comes from the records on this computer and the test chain it is connected to. Without the chain it says "unknown".
- "Confirmed" only says that the payment is in a block. It does not prove which model was used, and promises nothing about the quality.
- Not paying twice for the same question holds within one buyer's folder. The same question from another folder is not recognised here, see [section 5](#5-two-programs-one-wallet).
- The card is only on your own page. It makes no question or answer public.
