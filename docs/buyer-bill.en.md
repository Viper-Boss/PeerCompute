[PeerCompute](../README.md) / The buyer's whole bill　·　[简体中文](buyer-bill.zh-CN.md)

# The buyer's whole bill

> **Local test chain, invented data and simulated USDC only. No real model was run.** The bill only reads: it pays nothing, authorises nothing, asks no seller and changes no order.

"我的订单" (my orders) lists the newest 100 orders with a fixed price, and "流式按量" (by use) the newest 50. **"账单 Bill" lists the whole history**: none left out, none twice.

Related: [was it paid or not](payment-states.en.md). In Chinese: [recovery and reconciliation](recovery.zh-CN.md) · [trading hall](hall.zh-CN.md)

![The bill on a wide screen: three columns with the sums of everything, of the filter and of this page, and the orders below](images/bill-wide.png)

## 1. Three sums, each about its own orders

| Column | Which orders it is about |
|---|---|
| **Everything** 全部历史 | All orders of this wallet, with their number and the block up to which they were read |
| **This filter** 当前筛选 | All orders that fit the filter, not only those in sight |
| **This page** 本页 | Only the page in sight, with the first and the last place |

Never add the columns: the page is a part of the filter, and the filter a part of everything.

Each column has five lines:

| Line | Meaning | Part of "You paid"? |
|---|---|---|
| **You paid** 你付出 | Settled orders, without what came back | This is the line |
| **Open** 未结 | Locked in the contract, not decided yet | No |
| **Unknown** 未知 | Not certain whether or how much was paid. "At most" if there is an upper bound | No. It is neither zero nor paid |
| **Not paid** 没有付款 | Certainly nothing was taken | It is 0 |
| **Record missing or damaged** 本机记录有缺 | The record is gone, damaged or contradicts another one | These orders are already in the lines above. Do not add them again |

"Where the settled money went" shows this account:

```text
locked − came back − kept by the contract for you = you paid = sellers' net + maintenance
```

Maintenance in the market is 1% of what you paid for each order, taken from the seller's part, with any fraction of a smallest unit dropped. For direct orders it is 0.

## 2. Each order

Each one has its time, model, order number, way, kind of price, state and five amounts. "复制 Copy" gives the whole order number.

- Every amount is written twice: large in simulated USDC, and small as a whole number of the smallest unit, which is 0.000001.
- Of an open order only "Locked" is certain. The others say "未结 open".
- An amount that is not known says "未知 unknown" and never 0. A line below says why.
- If the record on this computer is gone or damaged but the test chain knows the order, the amounts come from the chain, and the trouble with the record is named.

![On a narrow screen every order is a card](images/bill-narrow.png)

## 3. The bill stays the same while you turn its pages

When you open it, the program reads the whole history at one block and keeps that bill. All pages and filters use it, so that nothing is left out or shown twice when a new order arrives meanwhile.

- To see newer orders, press "重新载入 Load again".
- The program keeps only the last few bills. When yours is gone, the page says so and asks you to load it again. It never replaces it silently.
- If the test chain does not answer, the page shows no partial figures. What was read before stays, with the reason above it and a button to try again.
- If the test chain cannot be reached at the start, the bill is the last one that was read, with its age, see [the trading hall offline](offline-hall.en.md).

## 4. Try it

`--history` first puts a long invented past onto the local test chain, with every kind of end and with missing and damaged records:

```bash
uv run python scripts/hall_demo.py --history
```

Open "账单 Bill". The payment of some of these orders is unknown, so this hall refuses new orders, as it should.

The check in a real browser needs Playwright:

```bash
uv run python scripts/hall_demo.py --history --line --json urls.json
node tests/bill_browser.cjs urls.json
```

At 1280 pixels and at 390 and 320 it turns every page and compares every amount with the answer of the program, down to the smallest unit. Then it tries the filters, the keyboard, loading again, a bill that is gone and a silent test chain. At the end it checks that no transaction was sent.

## 5. What this shows and what it does not

- The amounts come from the test chain this computer is connected to. The bill does not prove which model a seller used, and promises nothing about the quality.
- It is only about the current wallet address. Orders of another address in the same folder are counted in a note, but not listed and in no sum.
- Fees of the chain (test ETH) are not in it.
- A quote that never got a record of a payment is not an order and not in it.
- If a record was deleted and the test chain does not know the order either, the program cannot know that it existed.
