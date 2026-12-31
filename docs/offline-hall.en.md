[PeerCompute](../README.md) / The trading hall offline, read only　·　[简体中文](offline-hall.zh-CN.md)

# The trading hall offline, read only

> **Local test chain, invented data and simulated USDC only. No real model was run.** Offline you can only look: no order, payment, signature or change.

The buyer's trading hall also starts when the test chain cannot be reached, and shows the last bill that was read. Once the chain is back, you press a button, and only if everything passes the check can you trade again.

Related: [the buyer's whole bill](buyer-bill.en.md) · [was it paid or not](payment-states.en.md). In Chinese: [recovery and reconciliation](recovery.zh-CN.md)

![The page offline on a wide screen: read only, the age of the kept bill and the button to connect above, the kept bill below](images/offline-wide.png)

## 1. Three situations

| The page says | When | What you can see |
|---|---|---|
| **Offline, read only** 离线只读 | The test chain could not be reached at the start | Only the kept bill. The other pages do not open |
| **Connection lost, read only** 连接已断开，现在只读 | The chain went away while the hall was running | All pages. What cannot be read is called unknown |
| **Connected again, every check passed** 已重新连接，核对通过 | You pressed the button and all four checks passed | Everything, as before |

In the first two the program never connects by itself and never tries anything again by itself. Buttons that pay, accept or reject are refused, the page says why, and nothing was sent. The page refuses, and so does the program behind it.

## 2. The kept bill

While it is connected, the program keeps a copy on this computer each time it has read the bill. That copy is what you see offline:

- Above it stand **when it was kept, how long ago that was, and up to which block it goes**. After 10 minutes it is marked "已过期 Out of date". If it was kept later than this computer's clock says it is now, its age is called unclear, not guessed.
- The sums are marked as those of a kept bill. An open order says "open then", since it may have changed.
- Orders that may have been paid since then are unknown and have no amount, **never 0**. The balance is unknown, too.
- Each kept bill belongs to one wallet, one chain and one set of contracts. Others are only counted, not shown and in no sum. Damaged ones are not used.
- Without a kept bill the page says so, with the number of orders on record here and without any sums. No kept bill does not mean no orders.
- It holds what the bill shows: order numbers, sellers' addresses, model names, times and amounts. **No question, no answer and no key.**

## 3. Connect and check

"重新连接并核对 Connect and check" checks four things one after the other. If one is wrong, it stops there and the hall stays read only:

| What is checked | If it does not pass |
|---|---|
| The same test chain | It still does not answer, or another chain is behind this address |
| The right contracts | They are not the ones from before |
| The same test wallet | The folder has another wallet, or the simulated wallet was switched to another account |
| Orders and payments agree | A paid order is gone or ended differently. Or the history was just changing: press again a little later |

The check only reads. It pays and signs nothing. When it has passed, the page says how many orders there are, how many are open and how many have an unknown payment. Without a kept bill there is nothing to compare them with, and the page says that, too.

**What was begun before the connection was lost does not go on afterwards.** A step that was not finished has stopped. It signed nothing and paid nothing. What the simulated wallet was still asking is void and does not come up again, and an agreement that was not used yet no longer counts. An answer by use that was being confirmed in steps stops as well. Look at the order or the bill first, and do it again if you still want it. A new order that stopped keeps its place at the seller until the reservation ends, 60 seconds by default. Until then the same seller may say that there are too many reservations. Wait a moment and try again.

**An unknown payment stays unknown.** Look up each of these orders by its number, and do not order again before that is clear, see [was it paid or not](payment-states.en.md).

After a start without the chain the page loads itself again once. If the connection was lost while the hall was running, the page in front of you is read again. A question you had begun to write is still there and is not sent by itself.

![The offline page on a narrow screen](images/offline-narrow.png)

## 4. Try it

Run the hall once and open "账单 Bill", stop the test chain, and start the hall again: it is offline and read only. The very first start needs the test chain, because no wallet is created offline.

The automatic check needs Playwright. At 1280 pixels and at 390 and 320 it cuts the connection, kills the program, starts it offline, deletes the kept bill, checks first without and then with success, and compares every amount with the one from before. At the end it makes sure that no transaction was sent:

```bash
uv run python scripts/hall_demo.py --history --line --json urls.json
node tests/offline_browser.cjs urls.json
```

## 5. What this shows and what it does not

- A kept bill says what was read at that moment, not how things are now.
- It has a checksum that finds damage. That does not protect against somebody who changes files in your folder on purpose.
- Two test chains that were started in the same second have the same first block. The check of the chain cannot tell them apart then, only the comparison of the orders can.
- The deadlines of paid orders go on on the test chain while you are offline. Read only does not stop them.
- A check that passed means that the records agree with what was read before. It does not prove which model a seller used, and promises nothing about the quality.
