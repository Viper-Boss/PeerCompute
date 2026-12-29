[PeerCompute](../README.md) / [User guide](guide.en.md) / Orders and intake　·　[简体中文](orders.zh-CN.md)　·　[Test report](test-report-v0.1.1.en.md)

# Recover orders and control intake

For **V0.1.1**, on the local test chain with valueless mUSD only. First start the chain, a buyer and a provider as in the [user guide](guide.en.md#manual).

[When something goes wrong](#trouble) · [Find an order again](#recover) · [Restore a backup](#restore) · [Pause and resume](#pause) · [Limit intake](#capacity) · [Two-node run](#two-nodes) · [Two-computer checklist](#checklist)

<a name="trouble"></a>

## 1. When something goes wrong

| Situation | What happens |
|---|---|
| Inference fails, or the model server reports more output than the buyer allowed | No digest is posted. The full price is refunded at once, and a failed refund is tried again |
| Inference finished but the chain cannot be reached | The result is kept and posting is retried about every 5 seconds. After the delivery deadline the order is refunded |
| The same quote is paid again | With the same request the original order goes on. A different request is refused. Neither charges twice nor changes the record. An approval completed before an interruption is used, not repeated |
| A second provider starts in the same folder | The second program exits. The running provider and its orders are not affected |
| The buyer's checks fail | The state, the review deadline and the choices are shown. Nothing is decided for the buyer |

Results are kept until the later of two moments: the end of the review, and `result_ttl` after the digest was posted (as configured when the quote was made, one hour by default). Results of open orders are never deleted, nor is anything deleted while the chain cannot be reached.

<a name="recover"></a>

## 2. Find an order again after a disconnect or restart

An order is written to the buyer's folder (`--home`) before it is paid. After a crash, a restart or a lost connection **you do not need to buy again**.

1. List your orders and find the ID:

```bash
uv run peercompute buyer orders
```

This only reads. It creates no folder, key or lock, and works without a key. A healthy order has just `order`, `state` and `amount`. One with a problem also has `problem`, and does not affect the others:

- `"verified": true`: the state on the chain can be trusted, but the local record cannot be used
- `"verified": false`: the order could not be checked, for example because this is another test chain. `state` is empty and `amount` is the quoted price, or empty if the record cannot be used. The exit code is 1, as with `buyer status`. This does not mean paid, delivered or refunded

If the chain cannot be reached or there is no deployment file, use this command. It reads local files only:

```bash
uv run peercompute buyer orders --offline
```

2. See the state of one order and what can be done now:

```bash
uv run peercompute buyer status ORDER_ID
```

3. Follow a command from `next_steps`, for example to fetch the result, which never pays or runs anything twice:

```bash
uv run peercompute buyer fetch ORDER_ID
```

`buyer fetch` first asks for an existing result with a signed request that does not contain your question. The question is sent, to start the inference, only if the seller clearly says that it has not started and the chain shows the order as paid and within its delivery time. After a timeout, a rate limit or a failed read of the chain it asks for the result again and does not send the question.

An answer is checked before it is shown. If a check fails, only the reason, the review deadline and the choices appear, with exit code 3, and nothing is confirmed or rejected for you. You can `fetch` again later. A correct answer received earlier is never overwritten.

`buyer status` reads only the local record and the test chain. It contacts neither the provider nor the model, sends no transaction and creates no file. An excerpt:

```json
{
  "verified": true,
  "state": "Delivered",
  "amount": 250000,
  "deadlines": {"review": {"passed": false, "seconds_left": 540}},
  "next_steps": [
    {"command": "buyer fetch 0x…", "effect": "ask the seller for the result; never pays or runs it again"},
    {"command": "buyer confirm 0x…", "effect": "all 250000 to the seller"},
    {"command": "buyer reject 0x…", "effect": "125000 to you, 125000 to the seller"}
  ]
}
```

| State | Up to and including the deadline | After the deadline |
|---|---|---|
| `Funded` | Fetch the result. No refund on your own yet | Full refund |
| `Delivered` | Fetch, confirm or reject. A rejection splits the price, the odd unit goes to the buyer | No rejection any more. Fetching and confirming still work. The seller can collect at any time |
| `Settled` | The seller has the money. The result can be fetched while the seller keeps it | The same |
| `Rejected` / `Refunded` | Over. The money was split or given back in full | The same |

- Deadlines follow the block time of the test chain, not the clock of your computer. **What counts is the time of the block a transaction is in**, so one sent just before the deadline may be too late
- `"verified": false` means that nothing could be checked. The exit code is 1 and `meaning` gives the reason: no connection, another contract address, or a restarted test chain. It does not mean paid, delivered or refunded
- `record_status` describes the local record: `ok`, `missing`, or `unusable` (damaged, or about another order). In the last two cases the state on the chain is still shown, but the result cannot be fetched. As long as the key exists you can still confirm, reject or refund as listed in `next_steps`

**Look at an answer saved on this computer.** Fetched answers are stored in the buyer's folder. They stay readable after the seller erased the result, and while the seller and the chain are offline:

```bash
uv run peercompute buyer result ORDER_ID
```

```bash
uv run peercompute buyer result ORDER_ID --show
```

- This reads one local file. It uses no network, sends no transaction and writes nothing. For another folder add `--home FOLDER`
- Without `--show` only the checks are printed. With it the answer is in `output`, with control characters as JSON escapes
- `result_received`: whether an answer is stored here. `locally_consistent`: whether the seller signed it and it fits this order, request and model configuration. `checks_when_received`: the outcome of all checks at the time, including the digest on the chain: `passed`, `failed`, or `not recorded` for records of older versions. `viewable`: whether it can be shown now, which needs a consistent answer whose checks did not fail
- These fields are independent of each other and mean the same under `local_result` in `buyer status`. An answer that did not match the digest on the chain, for example, still has `locally_consistent: true`, but `checks_when_received` is `failed` and `viewable` is `false`
- `chain_verified` is always `false`, because this command does not ask the chain. It says nothing about settlement and does not prove which model ran. Use `buyer status` for the state on the chain
- Exit codes: `0` an answer that passed its checks; `1` no usable record or no answer; `3` an answer that failed a check, which is not shown even with `--show`
- If the seller erased the result and no copy is stored here, the answer cannot be recovered

**List orders offline.** `buyer orders --offline` sorts by order ID. It uses no network, writes nothing and needs neither key nor deployment file. For another folder add `--home FOLDER`, also to the commands that follow.

```json
{
  "offline": true,
  "folder_found": true,
  "orders": [
    {"order": "0x…", "record_status": "ok", "result_received": true, "viewable": true,
     "command": "buyer result 0x… --show"}
  ],
  "other_files": 0
}
```

- It shows no answer, prompt or address, and **does not tell** whether an order was paid, delivered or settled
- `command` looks at the local answer. It is empty if there is none or the record cannot be used. If an answer exists but cannot be shown, the command comes without `--show`, to see the reason
- Damaged or misplaced records are marked `unusable` with the reason in `problem`. Other orders are not affected
- `other_files` counts files that are not named `ORDER_ID.json`, such as a renamed copy. Give them their original name to list them
- A missing folder gives exit code 1. An existing folder without orders gives an empty list and exit code 0

<a name="restore"></a>

## 3. Restore a backup

After restoring, or after a crash, compare every order with the chain: `uv run peercompute buyer reconcile` or `uv run peercompute provider reconcile`. [Recovery and reconciliation](recovery.zh-CN.md) (Chinese) has the details.

Put `test-key` and the `ORDER_ID.json` files of the `orders` folder back into the buyer's folder together.

- Each file only works under its original name. The program computes the order ID from the signed quote. If it does not match the name, the record is refused, the seller is not contacted and nothing is rewritten. Delete the misplaced file and use the backup of that very order
- With records but no key, `orders`, `status` and `result` work. `fetch`, `confirm`, `reject` and `refund` exit at once without contacting anybody or creating a folder or key. Check that `--home` is the original folder and that `test-key` was restored. A new key cannot act for old orders
- With the key but no record, you can still confirm, reject and refund, but not fetch the result
- Records contain prompts and answers, so keep backups safe as well

<a name="pause"></a>

## 4. Pause and resume

A paused provider makes no quotes. Paid orders that have not started are refunded without being asked: a sweep every 5 seconds does it, normally within about 5 seconds, and keeps trying while the chain cannot be reached. That includes orders quoted before the pause and paid during it. An inference already running is finished.

The database decides which came first, the pause or the start. What has not started when `pause` returns will not start any more; what has started runs to its end once. `pause` does not wait for a running model.

The pause is stored and survives a restart.

Resuming draws one line, at **block height C**, for all orders:

| Paid | Result |
|---|---|
| In a block ≤ C, not started | Full refund |
| In a block > C | A normal order |

- What arrives while `accepting` is still `false` is always refunded. What is paid after `resume` returned is always valid
- In between is a short moment in which `accepting` is already `true` but nothing is quoted or started, and requests get `busy`. For paid orders the buyer's program tries again within its waiting time (`--wait`, 300 seconds by default). A request for a quote is not repeated: `buyer buy` exits with an error before anything was paid, so run it again. For payments in this moment only the block height counts, so payments in one block are always treated alike
- The orders to refund, C and the end of the pause are written to the database in one step. A crash before it leaves the provider paused, and after it the refunds go on at the next start. Without a connection to the chain `resume` reports an error and the pause stays
- `resumed_after_block` in `provider status` is the last C, to compare with the block of a payment
- Unpaid earlier quotes stay valid and can be paid after resuming

<a name="capacity"></a>

## 5. Limit intake

Set these in `[offer]` of the provider's configuration and restart the provider. Older configurations keep working with the defaults:

```toml
[offer]
max_open_orders = 1000    # open orders, 1 to 100000
max_concurrency = 1       # inferences this provider waits for at a time, 1 to 64
inference_timeout = 120   # seconds for one inference
```

- **Open orders** are unpaid quotes, paid orders, running inferences, and orders waiting for the buyer or for a refund. At the limit a new request for a quote gets `busy` before any payment and leaves nothing behind
- Quotes already given are not affected. They can still be paid, run, fetched, refunded and collected
- A place becomes free at the next sweep, every 5 seconds, when
  - **nobody paid**: the block time is past the last moment to pay (`quote_ttl` seconds after the quote, 2 minutes in the examples) and the chain confirms that no payment exists. Paying in the last second still works
  - **it was paid but never requested**: the block time is past the delivery deadline on the chain (`delivery_window` seconds after payment), and the provider refunds in full. A failed refund is repeated and keeps its place meanwhile
  - it was settled, rejected or refunded
- Each order follows its own quote and its record on the chain. Restarting, lowering the limit or changing `quote_ttl` or `delivery_window` only affects new quotes
- A running inference is not interrupted by the sweep, a refund or a pause
- Without a connection to the chain no order is deleted or released. If only one order cannot be read, the others are handled as usual. If only the payment events cannot be read, due orders are still looked up one by one
- An order known to be paid, also one waiting for collection or refund, is **not** treated as finished if the current chain does not know it. Its record, answer and place are kept, and the log says `kept`. Once the original chain is back, refund or collection goes on. An order ends only when the chain confirms it or the provider's own transaction succeeded
- Orders of a test chain that was started anew never come back. Give the provider a new folder, or they keep their places forever
- With a very small limit a few unpaid quotes can fill all places until they expire
- Lowering the limit drops no existing order. New quotes are given once the number is below it
- Quotes are still made while all **inference slots** are busy. A paid order then gets `busy`, and the buyer's program tries again within `--wait`

**`max_concurrency` is not the real concurrency of the model server.** It counts the slots of the provider's program. After a timeout the order is refunded and the slot is free at once, but a model server that did not notice the closed connection may still work on the old request. Even with `max_concurrency = 1` it can then handle two at a time, so limit the server as well:

- llama.cpp `llama-server`: `--parallel 1` ([documentation](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md))
- Ollama: environment variable `OLLAMA_NUM_PARALLEL=1` ([documentation](https://docs.ollama.com/faq))

Further requests queue inside the model server, and that time counts towards `inference_timeout`. Both settings come from the official documentation and were not tested here.

`provider status` shows the current use:

| Field | Meaning |
|---|---|
| `quotes.open` | Whether quotes are being made |
| `quotes.reason` | Why not: `paused`, `resuming`, `checking` (comparing with the chain) or `full`. `explanation` says it in words |
| `capacity.open_orders` | Limit, used and free places for open orders |
| `capacity.inference` | Limit, used and free slots of the provider's program and the timeout, without old requests the model server may still work on |

Only the local admin interface shows this. The public one gives no capacity figures.

The key folder (`--home`) must be new or empty. The program makes it accessible to you alone and does not change a folder that holds other files.

The test chain makes a block for each transaction at once and an empty one every second when idle, so refunds and collections that are due need no other transaction. They follow the block time, which can be a second or two ahead of the computer's clock.

Restarting `dev chain` gives a completely new chain without the old orders.

<a name="two-nodes"></a>

## 6. Two nodes, killed and recovered

One command, about a minute, longer on Windows:

```bash
uv run python scripts/two_nodes.py
```

In a temporary folder it starts a test chain, a provider, a separate buyer program and a stand-in model that counts its calls. Buyer and provider have their own folders, keys, records and copies of `deployment.json`. They talk only over loopback HTTP and the test chain, on ports chosen at run time. Six scenarios: a normal trade, a wrong seller address, a quote above the limit, the buyer killed during inference, the provider killed during inference, and a new order after the restart.

The result is JSON: for each scenario the state, the change of all three balances, and how often it was paid, run and closed, then the clean-up. Only `"passed": true` with exit code 0 counts as passed. A failed check, a timeout (`--timeout`, 300 seconds by default) or an incomplete clean-up gives another exit code. The report has fixed names, numbers and true or false only, never the text of an exception or the output of a program, so it contains no key, admin token, prompt or answer. After a failure look at the scenario, category, step and exit code in `error`.

**This is still one computer over loopback, and no real model runs.** A trade between two computers on different networks has not been tested.

<a name="checklist"></a>

## 7. Checklist for two computers (not done yet)

How to connect them: [section 6 of the user guide](guide.en.md#network).

| Step | Where |
|---|---|
| Start the chain, provider and model, and set up the forwards | Provider |
| Open the provider's address with `buyer info` | Buyer, on another network |
| Complete and confirm one purchase, compare both balances | Both |
| Disconnect the buyer after payment, then use `buyer fetch` | Buyer |
| Take the buyer offline after payment, pause the provider, see the refund | Both |
| Stop the provider after payment, use `buyer refund` after the deadline | Both |

Rejection, too much output, repeated payment and crash recovery have automatic tests on one computer and need no repetition. A pass would show connectivity and the course of a trade only. It would prove neither the model nor that real assets are safe.

[Back to the user guide](guide.en.md)
