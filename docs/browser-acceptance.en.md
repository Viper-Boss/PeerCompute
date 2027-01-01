[PeerCompute](../README.md) / Browser acceptance with one command　·　[简体中文](browser-acceptance.zh-CN.md)

# Browser acceptance with one command

> **Local test chain, simulated wallet, invented data and test coins only. No real model was run.** No account, key or paid service is needed.

This command clicks through the trading hall in a real browser from beginning to end, as a buyer would. Then it reads the test chain directly and compares the number of transactions, every amount and the balance. It does so once on a wide screen of 1280 pixels and once on a narrow one of 390.

Related: [was it paid or not](payment-states.en.md) · [the trading hall offline, read only](offline-hall.en.md) · [the buyer's whole bill](buyer-bill.en.md). In Chinese: [the simulated wallet](usdc-wallet.zh-CN.md)

## 1. Run it

```bash
uv run python scripts/browser_acceptance.py
```

It needs Node.js, Playwright and its Chromium. The program looks for them itself. If one is missing, it says which and how to install it. **It installs nothing and never calls that "passed".**

| Option | What it does |
|---|---|
| `--width 1280 --width 390` | Only these widths. Both by default |
| `--more` | Adds six suites covering payment, retry, a shared wallet, offline use, wallet decisions and two windows using one quote |
| `--pictures FOLDER` | Saves pictures in this new or empty folder, with order numbers and addresses covered |
| `--json` | Prints the report as JSON |
| `--timeout SECONDS` | The longest it may run |

| Exit code | Meaning |
|---|---|
| 0 | Everything asked for ran, and all of it agreed |
| 1 | Something is wrong. A timeout and an incomplete clean-up count as well |
| 2 | Could not be checked: Node.js, Playwright or the browser is missing, an option is wrong, or you stopped it |

## 2. What each step looks at

One buyer and one page go through six steps in order. After each step the number of transactions sent and the bill on the page are checked.

| Step | What is done | What has to be seen |
|---|---|---|
| 1. Pay with the simulated wallet | Order by use, look at what the wallet asks, agree, read the answer, accept | Paid once |
| 2. The answer to a payment is lost | Press "look up this order" several times, then send the same question to another seller | First "payment unknown" with the order number. Looking up sends no transaction, the second order is refused, and in the end the one payment is found |
| 3. Start offline | Cut the test chain, kill the hall and start it again | Read only. The kept bill shows its time, and the amounts are as before. Requests past the page, straight to the program, are refused, too |
| 4. Connect by hand | Check while it is still cut, then again once it is mended | The first check fails. Once it is mended, nothing happens until somebody presses the button. Nothing goes on by itself after it passed |
| 5. The old intention counts no more | Cut the chain while the wallet asks, mend it and check. Then agree past the page, with the number of the old question. Once by use and once at a fixed price | The old question does not come up after the check, and the late agreement is refused. Both orders have stopped: no transaction, no payment, no allowance left |
| 6. Confirm anew | Order again, with a double click on every button that can take one | The wallet asks anew, and it is paid once |

For the orders that stopped in step 5, the page says that they were begun before the connection was lost, have stopped, and can be ordered again.

Step 6 uses another seller. The first one keeps the place of the stopped order for a while and does not give the same buyer a second one meanwhile.

After three orders the buyer should have sent 9 transactions: an allowance, a payment and a settlement for each. Three of them are payments.

## 3. How it is compared

- **Number of transactions**: the simulated line between the hall and the test chain counts each one.
- **Amounts**: the program that runs all this reads events and balances straight from the test chain, not through the hall, and compares them with the bill on the page order by order: locked, returned, the seller's net, and maintenance of 1% in the market and 0 direct.
- **Requests to the outside**: every request of the page is noted, and only the hall's own local address is allowed. In this browser no other name can be resolved, and no proxy is used. Before it starts, it asks for the reserved name `example.invalid` on purpose, to make sure that the check notices this and that the request gets nowhere.
- **Connections of the other programs**: on Linux it looks at the network connections of the programs it started about four times a second, and fails if one leads elsewhere. On other systems it does not look, and the report says so.

## 4. What is cleaned up

After a normal end, a failure, a timeout or Ctrl+C it ends the demo, the browser and their child programs, makes sure that the ports are closed, and removes its own temporary folder `peercompute-acceptance-…`. It knows its programs by process number and start time, not by name or port, so it does not touch anybody else's. Pictures stay.

**If it is killed hard itself** (`kill -9`), nobody cleans up: the demo and its programs go on running until you end them, and the browser until its test is over. After a power cut only the folder is left. The next run tells you which folder was left behind, but does not touch it. End that demo first: on Linux or macOS run `kill -INT NUMBER` for the `hall_demo.py` that has this folder in its command line. It then ends all its programs. After that, delete the folder.

## 5. What is tested where

This command checks that the whole way fits together. The details of single cases are in the existing tests, all in the folder `tests/`:

| Case | Test |
|---|---|
| All six steps in a row, compared with the test chain, requests to the outside | `flow_browser.cjs` (this command) |
| The card of an unknown payment, a refused new order, an expired quote, an allowance that is left | `payment_browser.cjs` · `--more` |
| Lost answers, a cut line, a killed program, a late block, two windows | `retry_browser.cjs` · `--more` |
| Losses and restarts with the wallet, two programs with one wallet | `shared_browser.cjs` · `--more` (only the cases with one program) |
| A long bill while the line is cut or the hall starts offline, no kept bill or a damaged one | `offline_browser.cjs` · `--more` |
| The wallet: refusing, another account, another chain, a pause by the issuer, collecting a refund | `wallet_browser.cjs` · `--more` |
| Two windows with different questions confirm one quote. The first reply is lost, both windows submit together, or the page reloads with or without a payment on record | `windows_browser.cjs` · `--more` |
| Pages, filters and keyboard of the whole bill | `bill_browser.cjs` |
| Market, payment by use, budget, a look at the first part, loss limit, dispute | `market`, `streams`, `budget`, `preview`, `limits`, `case` |
| Desks, buttons whose answer is lost, listings passed on, a shared card, rating, sampling | `workspaces`, `unsure`, `relay`, `card`, `rating`, `checks` |
| Strange text, the look of both pages | `pages_browser.cjs` |

Another chain, another wallet or a paid order that is gone when connecting again are checked without a browser by `scripts/offline_nodes.py` and `tests/test_offline.py`.

## 6. What it does not show

- It ran on one computer with one simulated chain. It says nothing about a real network, a real wallet or real USDC.
- Only Chromium is used. Other browsers, real phones and screen readers were not tested.
- A very short connection can fall between two looks and be missed.
- Stand-in programs write the answers. A pass proves neither which model a seller used nor its quality.
