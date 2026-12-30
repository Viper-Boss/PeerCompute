[PeerCompute](../README.md) / Loss limit per order　·　[简体中文](loss-limits.zh-CN.md)

# Loss limit per order

> **Local simulated chain, invented data and simulated USDC only. No real model runs.** The limit is about money. It does not prove which model the seller used, and it does not promise a good answer.

When both sides disagree about the use, or the buyer rejects, one of them may lose. Buyer and seller can each set one number: **the most that one order may cost me**. Above it there is no trade: nothing is paid, nothing is run, and the seller gets the slot back.

No limit is set by default. Then everything works as before.

Related pages, in Chinese: [usage fraud exercise](usage-fraud.zh-CN.md) · [ways out for the buyer](buyer-shield.zh-CN.md) · [seller protection](seller-shield.zh-CN.md) · [buyer's budget](budget.zh-CN.md) · [trading hall](hall.zh-CN.md)

![Above the limit the page does not pay, and says what to change](images/limits-refused-wide.png)

The pages of the programs are in Chinese. This picture says: "Above your loss limit, cannot pay", followed by the ways to change the order.

## 1. What is limited and what is not

| Limited | Not limited |
|---|---|
| What the buyer pays too much because the seller reports too much | A useless answer that the buyer confirmed or accepted: it is paid |
| What the seller gets too little because the buyer rejects or admits less | Whether it was the agreed model, and how good the answer is |
| Each order, in the worst case, before the payment | The sum of several orders. Each one is counted alone |
| | Gas, and the time the money is locked |
| | What a seller loses by its own crash, delay or refund |
| | An issuer that stops the coin or freezes an account |

This is not the same as the budget ("stop at"). The budget limits how much is spent. The loss limit is about how much of that may be for nothing.

## 2. The most that can be lost

All numbers are in units of 0.000001 simulated USDC, called base units here. What does not divide evenly is rounded against the side that is looking.

### Fixed price

| What happens | Buyer loses at most | Seller loses at most |
|---|---|---|
| The buyer rejects in time | Half of the price, rounded down | Half of the price, rounded up |
| The buyer does not reject in time | The whole price | 0 |

Example: the price is 250000. With a rejection in time the buyer loses 125000 at most. Without a word it loses 250000 at most. The seller gets 125000 too little at most.

Example: the price is 7. After a rejection the buyer gets 4 back and loses 3. The seller gets 3 and loses 4.

### By use, confirmed in steps

The buyer confirms each step when it arrives. Only the last step can be disputed. Before the first confirmation the price of the question is at stake, too.

- Before the first confirmation: `W = (characters of the question × input price + characters of a step × output price) ÷ 1000`, rounded down.
- After a confirmation: `W = characters of a step × output price ÷ 1000`, rounded up.
- If the longest answer is shorter than a step, its length counts instead of the step.
- W is never more than what is locked.

| What happens | Buyer loses at most | Seller loses at most |
|---|---|---|
| The buyer objects or rejects in time | Half of W, rounded down | Half of W, rounded up |
| The buyer does not object in time | W | 0 |

Example: 1000 characters cost 100000 as input and 400000 as output. The question has 10 characters, the answer 500 at most, a step 200. 201000 is locked.

| When | W | Buyer, objects in time | Buyer, does not | Seller |
|---|---:|---:|---:|---:|
| Before the first confirmation | 81000 | 40500 | 81000 | 40500 |
| After a confirmation | 80000 | 40000 | 80000 | 40000 |

The limit is compared with the largest of these numbers.

### By use, earlier rule

Nothing is confirmed on the way, so the whole order can be disputed.

| What happens | Buyer loses at most | Seller loses at most |
|---|---|---|
| The buyer objects or rejects in time | Half of what is locked, rounded down | Half of what is locked, rounded up |
| The buyer does not object in time | All that is locked | 0 |

Example: the same order, 201000 locked. The buyer loses 100500 or 201000 at most. The seller gets 100500 too little at most.

The seller's loss is counted before the maintenance fee. That fee is 1% of a market order and 0 for a direct one. After the fee the loss is never larger than the number here.

## 3. How a buyer sets it

**Page**: open the trading hall, press "设置" (set) next to "每单损失限额" (loss limit per order), enter an amount and save.

![Setting the limit](images/limits-form-narrow.png)

**The tick "算上我没按时异议的情况"** (count what I lose if I do not object in time) is on by default. If the buyer does nothing during the review window, for example because it is offline or forgets, the seller's word counts. Without the tick you promise to act in time, and the limit is compared only with the loss after an objection.

**Command**, in base units:

```bash
uv run peercompute buyer limit                      # show it
uv run peercompute buyer limit --most 50000         # lose 0.05 per order at most
uv run peercompute buyer limit --most 50000 --if-i-object   # count only the loss after an objection
uv run peercompute buyer limit --none               # remove it
```

**File**: `loss-limit.json` in the buyer's folder, next to `orders/`. Only you can read it.

```json
{"version": 1, "most": "50000", "silent": true}
```

If the file is damaged or its version is not known, **every new order is refused**. That is never taken for "no limit". Set the limit again or remove it.

A program that has only the key of the local API can neither change the limit nor go around it.

## 4. How a seller sets it

**Page**: open "每单损失限额" (loss limit per order) in the seller's console. It shows for each kind of sale what the largest order could cost, and whether it fits. It warns if nothing can be sold any more with this limit.

![The limit in the seller's console](images/limits-seller-wide.png)

**File**: in `provider.toml`. Restart the program after a change.

```toml
[limits]
max_loss = 50000   # base units. Without this section there is no limit
```

`0` means only orders without any loss. None of the three rules has such orders, so nothing is sold.

The limit is not published. A buyer who is refused learns only that the order is above the seller's limit.

If the price follows the market, the worst loss with a fixed price is computed for the cap. After a change of the limit on the page, [selling while idle](idle.zh-CN.md) needs your consent again.

## 5. Where it is checked

```mermaid
flowchart TD
    A[The buyer asks for a quote] --> S1{Seller's limit}
    S1 -- above --> X1[No quote is signed]
    S1 -- fits --> Q[Final quote, signed by the seller]
    Q --> B1{Buyer's limit}
    B1 -- above or unknown --> X2[No allowance, no payment<br/>the seller gets the slot back]
    B1 -- fits --> S2{Seller's limit again<br/>before a slot is kept}
    S2 -- above --> X3[No slot]
    S2 -- fits --> B2{Buyer's limit again<br/>just before the payment}
    B2 -- above or unknown --> X2
    B2 -- fits --> P[Payment]
    P --> R[Inference, delivery, settlement<br/>the limit is not looked at any more]
```

The check is inside the program, not on the page. The page, the commands, the local API and code that uses the classes directly all pass the same check. It looks at the final quote with the seller's signature, not at what a page showed.

## 6. What to do when an order is refused

| Code | Meaning | What to do |
|---|---|---|
| `over_loss_limit` | Above your own limit | See the next table |
| `loss_limit_unreadable` | The file cannot be read, or the loss of this quote cannot be computed | Set the limit again or remove it. If the loss cannot be computed, choose another seller |
| `seller_loss_limit` | Above the seller's limit | By use: a shorter question or answer. Fixed price: another seller |

Nothing is paid and nothing is run. If the refusal comes after the allowance, the test-coin allowance may remain, and the message says so. An allowance is not a payment.

If an order with a fixed price is refused just before the payment, the seller gets the slot back and that quote cannot be used again. Ask for a new one.

The local API answers the first one with HTTP 402 and the other two with 409.

The page names only what helps by itself, with the number. For the order by use of section 2 with a limit of 50000 that counts silence:

| Way | Number on the page |
|---|---|
| Shorter answer | 122 characters at most |
| A seller with shorter steps | 122 characters a step at most |
| A cheaper seller | 245004 per 1000 characters of the answer at most |
| Count only the loss after an objection | The loss is 40500 then and fits |
| Raise the limit | To 81000 |

A shorter question does not help here, so it is not named.

## 7. Results of the exercise

<!-- drill:en -->
In `scripts/limit_nodes.py` buyers, sellers and the hall each have a folder, a key and a process of their own. They meet only over local HTTP and on the test chain. The drill works out the losses again from the rules of the contract, without the code of the program.

The last run took 55.6 seconds: all 20 parts passed, 22 orders were finished and 25 were refused as expected.

- A loss **equal** to the limit: the order goes through. **One base unit more**: refused. Tried with the fixed price and both rules by use, and for buyer and seller.
- A higher price in a new quote, a lost connection, a killed program, a restart, a damaged file: the limit still holds.
- After each refusal: no payment, no inference, no slot still taken. Only the one that lowered the limit after the allowance left an allowance of 250001, which the next order used.
- Orders that were paid before a limit was lowered are finished as usual.
- Each of the 22 orders adds up: locked = back + net + fee. The fee is 1% in the market and 0 for a direct order. Nothing was left in the contracts.

Some of the orders, in base units:

| Order | Locked | Back to the buyer | Seller, net | Fee | Who lost how much / limit |
|---|---:|---:|---:|---:|---|
| Fixed price, market, buyer rejects | 250001 | 125001 | 123750 | 1250 |  |
| By use, market, buyer rejects | 65105 | 26002 | 38712 | 391 |  |
| By use, direct, buyer rejects | 65105 | 26002 | 39103 | 0 |  |
| By use, direct, seller reports a step too much, buyer objects | 65105 | 18002 | 47103 | 0 | Buyer 8000 / 8550 |
| By use, direct, seller reports a step too much, buyer pays it | 65105 | 10001 | 55104 | 0 | Buyer 16001 / 17101 |
| By use, market, buyer denies what arrived | 65105 | 56555 | 8465 | 85 | Seller 8551 / 8551 |

The last three are lies as in the [usage fraud exercise](usage-fraud.zh-CN.md). Whoever lied still gained something, but not more than the limit.

All of it ran on one computer, with a fixed text instead of a model. Other networks were not tried.
<!-- /drill:en -->

## 8. Limits of this protection

- **Whoever lies still gains something**, but not more than this number. The contract cannot see the text and does not know who is right.
- If you count only the loss after an objection and then do not object, you can lose about twice the limit.
- The limit is per order. The same person can come back with the next one.
- A lower limit leaves fewer sellers. With a fixed price the whole price may be lost, so a low limit may leave nothing to buy.
- **The buyer's limit is no rule of the contract.** It binds every PeerCompute program that orders from that folder: the pages, the commands, the local API and direct use of the Python classes. But whoever holds the buyer's key can sign a payment with another program. The two separate Node examples in `interop/` do not read the file.
- **The seller's limit can be found out roughly.** The program never sends the number. But a buyer who asks for quotes of different sizes sees which ones are refused.
- **A refused order can use up a quote.** A seller allows each buyer three reservations or quotes by use without a payment in ten minutes. That rule is not new. An order that your own limit refuses only after the seller was asked counts, so you may have to wait for up to ten minutes. The page refuses earlier, from the announced price, and then usually no quote is used up.
- **The message that gives the slot back can get lost.** Then the slot stays taken until it runs out. For an order by use that is 30 seconds after the last moment to pay.
- A program that can change files on your computer can change the limit, too.
- A refusal after the allowance can leave a test-coin allowance, without any payment.
- Tried on a local test chain only. The contract is unaudited.

## 9. Earlier orders and versions

- Paid orders are not touched. If a limit is set or lowered later, they are still delivered, accepted, disputed and refunded.
- Records of earlier orders need no conversion. The page computes the possible loss of an order by use from its quote.
- Without the file, or without `[limits]`, everything works as before.
- Earlier versions of the program do not know the limit. After going back, a buyer's limit has no effect. A seller has to delete `[limits]` first, or the earlier program does not start.
- The other side may use an earlier version. Each side checks only its own limit.

## 10. Run it again

```bash
uv run pytest tests/test_exposure.py tests/test_loss_limits.py tests/test_loss_limits_ui.py
uv run python scripts/limit_nodes.py          # the exercise with separate programs, about a minute
uv run python scripts/limit_nodes.py --json   # the whole report
```

The check in a browser needs Playwright. First start the demo:

```bash
uv run python scripts/hall_demo.py --json urls.json
```

Then, in another terminal:

```bash
node tests/limits_browser.cjs urls.json
```
