[PeerCompute](../README.md) / User guide　·　[简体中文](guide.zh-CN.md)　·　[Orders and intake](orders.en.md)　·　[Test report](test-report-v0.1.1.en.md)

# Run a local inference trade

For a first run, skip to [installation](#install). Use the manual workflow to inspect quotes and decide when to release payment. All examples use **V0.1.1** with disposable accounts, a local chain and valueless mUSD. Never use a real wallet key.

Several sellers, comparison and the 1% maintenance fee are in the [market guide](market.zh-CN.md) (Chinese). The direct trade on this page is free.

[Components](#architecture) · [One order](#order) · [Install](#install) · [Manual run](#manual) · [Local model](#model) · [Two computers](#network) · [Limits](#limits) · [Tests](#tests)

<a name="architecture"></a>

## 1. Components

```mermaid
flowchart TD
  B["Buyer CLI"] -->|HTTP| P["Provider API · 8700"]
  A["Local admin · 8701"] --> S["Order service"]
  P --> S
  S --> M["Simulator or local model"]
  S --- D[("Order store")]
  B --> C["Anvil · 8545"]
  S --> C
  C --- E["Escrow + mUSD"]
```

These are the manual defaults. The demo picks free ports. The provider binds to `127.0.0.1`. The local model example uses port `8080`.

| Source | Responsibility |
| --- | --- |
| [PeerComputeEscrow.sol](../contracts/src/PeerComputeEscrow.sol) | Holds the price for each order. No admin, fee or upgrade path. |
| [protocol.py](../src/peercompute/protocol.py) | Defines quotes, requests, receipts and EIP-712 signatures. |
| [buyer.py](../src/peercompute/buyer.py) · [verify.py](../src/peercompute/verify.py) | Checks the offer before payment and the receipt before confirmation. |
| [provider.py](../src/peercompute/provider.py) · [store.py](../src/peercompute/store.py) | Checks funding, tracks each order and retains results for retrieval. |
| [backends.py](../src/peercompute/backends.py) | Runs simulated or OpenAI-compatible inference. |

<a name="order"></a>

## 2. One order

The order ID is the EIP-712 digest of the signed quote. It binds the terms, chain and contract. The same quote can only be funded once.

```mermaid
sequenceDiagram
  participant B as Buyer
  participant P as Provider
  participant E as Escrow
  B->>P: Request a quote
  P-->>B: Signed offer with expiry
  B->>B: Check price, terms and signature
  B->>E: fund
  B->>P: Signed request and prompt
  P->>E: Check funding
  P->>P: Run inference once
  P->>E: Post salted output digest
  P-->>B: Answer, usage and receipt
  B->>B: Check receipt against digest
  B->>E: confirm
```

| Current state | Action | Result |
| --- | --- | --- |
| `Funded` | Provider posts digest by the deadline | `Delivered` |
| `Funded` | Provider refunds, or anyone requests a refund after expiry | `Refunded` |
| `Delivered` | Buyer confirms, or anyone calls `claim` after review expires | `Settled` |
| `Delivered` | Buyer rejects during review. Buyer gets the odd base unit if any. | `Rejected` |

A deadline alone does not move funds. Someone has to submit a transaction. The running provider checks open orders every 5 seconds. [What happens after failures, repeated payments and crashes](orders.en.md#trouble).

<a name="install"></a>

## 3. Install

Use Git, Python 3.11+, Node.js 22 and [uv](https://docs.astral.sh/uv/). npm installs the Foundry tools. Run the examples below in Bash. In Windows PowerShell the `uv` and `npm` commands are the same. Set variables with `$SELLER = uv run peercompute provider address` and `$env:NAME = "value"`.

```bash
git clone https://github.com/Viper-Boss/PeerCompute.git
cd PeerCompute
npm ci --prefix contracts
uv sync
uv run python scripts/demo.py config/provider.simulated.toml
```

Check for `Settled`, `escrow: 0` and four passing checks. This demo uses its own temporary deployment. Start a new chain in the next section.

To see both sides as separate programs, including either one being killed during inference, run the [two-node acceptance](orders.en.md#two-nodes):

```bash
uv run python scripts/two_nodes.py
```

<a name="manual"></a>

## 4. Manual run

Open three terminals in the repository root. Keep 1 and 3 running. Use 2 for short commands.

**Terminal 1 · Start Anvil**

```bash
uv run peercompute dev chain
```

Wait for `deployment.json`. Restarting this process creates a fresh chain without the previous orders.

**Terminal 2 · Create and fund test accounts**

```bash
SELLER=$(uv run peercompute provider address)
BUYER=$(uv run peercompute buyer address)
uv run peercompute dev faucet "$SELLER" --amount 0
uv run peercompute dev faucet "$BUYER"
```

Both accounts get test ETH for gas. Only the buyer needs mUSD.

**Terminal 3 · Start the provider**

```bash
uv run peercompute provider run config/provider.simulated.toml
```

**Terminal 2 · Inspect the offer and buy**

```bash
uv run peercompute buyer info http://127.0.0.1:8700
uv run peercompute buyer buy http://127.0.0.1:8700 --seller "$SELLER" --max-spend 250000 --prompt "What does a GPU do?"
```

The cap is in base units. `250000` means 0.25 mUSD. Check the price before funding and save the order ID. Inspect the answer before confirming. Use `--weights SHA256` to require a specific declared digest. A prompt passed with `--prompt` can appear in shell history. `--prompt-file` avoids that history entry but the provider still sees the prompt.

<a name="recover"></a>

### Recover or close an order

Replace `ORDER_ID` with the saved ID. Choose the action that matches the state. Running `buy` again can create a new order.

| Goal | Command |
| --- | --- |
| List all orders | `uv run peercompute buyer orders` |
| See the state, deadlines and next steps of one order | `uv run peercompute buyer status ORDER_ID` |
| Resume the same order | `uv run peercompute buyer fetch ORDER_ID` |
| Read a saved answer offline | `uv run peercompute buyer result ORDER_ID --show` |
| Accept and pay | `uv run peercompute buyer confirm ORDER_ID` |
| Reject during review | `uv run peercompute buyer reject ORDER_ID` |
| Request a refund for overdue delivery | `uv run peercompute buyer refund ORDER_ID` |

> **Declining confirmation leaves the order open.** Use `reject` before review expires to split the payment. After that, the seller can claim the full price.

Check the provider with `uv run peercompute provider status`. Replace `status` with `pause` or `resume` to control intake. Pausing stops new quotes. Paid orders that have not started are refunded without being asked, and an inference already running is finished.

[Recovery, backups, offline lists, pause rules and intake limits in detail](orders.en.md)

<a name="model"></a>

## 5. Local model

The [recorded CPU run](test-report.en.md#receipt) used [Qwen2.5-0.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF). Download the pinned GGUF file and compare the digest with [the provider configuration](../config/provider.qwen.toml).

```bash
mkdir -p models
MODEL=models/qwen2.5-0.5b-instruct-q4_k_m.gguf
curl -fL -o "$MODEL" https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf
uv run peercompute hash-file "$MODEL"
```

Expected SHA-256
`74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db`

If the digest matches, start the model in the same shell. The first build may require CMake and a C++ compiler.

```bash
uv run --no-project --with "llama-cpp-python[server]==0.3.38" python -m llama_cpp.server \
  --model "$MODEL" --model_alias qwen2.5-0.5b-instruct \
  --host 127.0.0.1 --port 8080 --n_ctx 4096
```

In a second terminal, run the demo from the repository root.

```bash
uv run python scripts/demo.py config/provider.qwen.toml
```

For Ollama (untested), set `backend.url` to `http://127.0.0.1:11434/v1`, select the installed `backend.model` and update `[terms]`. Setting `backend.weights_file` checks a local file at startup. It cannot verify which file the model server loaded.

<a name="network"></a>

## 6. Two computers

> **Untested across two networks.** Use an isolated private network with just the two trusted devices. Anyone with access to Anvil can change test balances. Never publish it to the internet. Keep the admin and model ports private.

**Provider.** Start the chain, fund the provider and start the service as in [section 4](#manual). Check [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) first. Use unused ports only.

```bash
tailscale serve status
tailscale serve --bg --https=443 http://127.0.0.1:8700
tailscale serve --bg --tcp=8545 tcp://127.0.0.1:8545
```

**Buyer.** Install the project. Obtain `deployment.json`, the provider hostname and seller address through a trusted channel. Place the file in the project root. Send only the output of `uv run peercompute buyer address` to the provider. The provider funds that address with `uv run peercompute dev faucet BUYER_ADDRESS`. Keep clocks within a minute. Substitute both placeholders before running these commands.

```bash
HOST=provider.example.ts.net
SELLER=SELLER_ADDRESS
export PEERCOMPUTE_RPC="http://$HOST:8545"
uv run peercompute buyer buy "https://$HOST" --seller "$SELLER" --max-spend 250000 --prompt "Hello"
uv run peercompute buyer orders
unset PEERCOMPUTE_RPC
```

**Check and clean up.** Use the [checklist](orders.en.md#checklist). Expect `Settled` and a provider balance increase of `250000` base units in `uv run peercompute provider status`. On the provider, turn off only the two forwards created for this test. A third-party proxy that terminates TLS can read the content.

```bash
tailscale serve --https=443 off
tailscale serve --tcp=8545 off
tailscale serve status
```

<a name="limits"></a>

## 7. Limits

- **Fairness.** A buyer can keep an answer and reject it. A provider can post a digest and withhold the answer. Rejection splits the price without arbitration. The dev deployment caps each order at 10 mUSD.
- **Verification.** The provider reports model identity and usage. V0.1.1 charges per request. Usage does not change the price. The receiving address is the seller’s test address.
- **Privacy.** The provider sees the prompt, retains results until the review is over and [at least an hour](orders.en.md#trouble) by default, and keeps the order database locally. The buyer’s local order files retain prompts and results. Keep `.peercompute/` private.
- **Capacity.** The default concurrency is one. The rate limit is shared. Use manual pause and [intake limits](orders.en.md#capacity) to protect local work. GPU load is not detected automatically.

Read the [security policy](../SECURITY.md) before sharing reports.

<a name="tests"></a>

## 8. Tests

```bash
npm test --prefix contracts
uv run pytest
```

After changing a contract, rebuild and synchronize its ABI before testing.

```bash
npm run build --prefix contracts
uv run python scripts/sync_artifacts.py
```

[Recorded results](test-report-v0.1.1.en.md) · [Back to PeerCompute](../README.md)
