**English** · [简体中文](README.zh-CN.md)

# Seller Parallel Delivery Acceptance (`tools/seller-delivery-check/`)

> **Local synthetic acceptance only.** Runs the unmodified `ProviderService`, `Streams`, and `Chain` classes against an ephemeral loopback Anvil test chain (`127.0.0.1`), fictional wallets, and simulated USDC. Never alters transaction logic, never forges errors, never uses auto-retries or sweeper masking, and never touches real chains, assets, identities, or user configs.

## 1. Purpose & Baseline

- **Baseline**: `claude/retry-unknown` (#40) @ `657fe6776006ea20e150409dd581157692b6cf68` (where `Chain._numbering` is shared across contracts of the same account).
- **Context**: Two CI runs based on #39 (`9afab84b`) reported `tests/test_node_loss_limits.py::test_trade_says_that_it_does_not_know` failing with `chain_unavailable` (`nonce too low`) when fixed and by-use orders delivered concurrently from the same seller wallet.
- This standalone acceptance harness verifies that concurrent fixed + by-use deliveries sharing one seller wallet:
  1. Execute inference exactly once per order (`fixed_runs == 1`, `stream_runs == 1`).
  2. Create zero extra payments (`funded_events == 2` per round).
  3. Deliver and settle cleanly with zero `delivery_not_committed` or `delivery_pending` warnings.
  4. Conserve buyer spend, seller net income, per-order fee (`floor(gross * 100 / 10_000)` on `market`, `0` on `direct`), and escrow balance `0`.
  5. Exit non-zero (`1`) immediately if any refusal, warning, extra inference/payment, or accounting mismatch occurs.

## 2. Modes

| CLI `--mode` | Internal Name | Synchronization |
| --- | --- | --- |
| `serial` | `serial_control` | `serial_control` | Fixed order completes first, then metered order runs sequentially (`backend_sync.required = false`). |
| `natural` | `natural_parallel` | `natural_parallel` | Ordinary parallel: `threading.Barrier(2)` only at the HTTP business entry point (`POST /v0/inference` and `POST /v0/metered/start`); no backend barrier (`backend_sync.required = false`). |
| `stress` | `synthetic_barrier_stress` | `synthetic_stress` | Synthetic stress: entry-point `Barrier(2)` plus explicit per-round backend completion `Barrier(2)` (`_SyncEvidence`), requiring BOTH workers to arrive and pass with distinct party indices `{0, 1}` and zero `BrokenBarrierError`/timeout (`backend_sync.required = true`). Any broken, timed-out, incomplete, or unknown sync fails the round and exits `1` even if both orders settle and conserve balances. |

## 3. Reproducible Commands

Replace `<repo-dir>` and `<isolated-tools>` with your own local directories:

```bash
git clone --branch claude/retry-unknown --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git checkout -b ag/seller-delivery-check 657fe6776006ea20e150409dd581157692b6cf68

NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm ci --prefix contracts
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen --python 3.15.3

# Bounded original pytest check (run 3 times)
for i in 1 2 3; do
  PATH="$PWD/contracts/node_modules/.bin:$PATH" .venv/bin/pytest \
    tests/test_node_loss_limits.py -k test_trade_says_that_it_does_not_know -v
done

# Independent seller parallel delivery acceptance (Chinese or sanitized strict JSON)
PATH="$PWD/contracts/node_modules/.bin:$PATH" .venv/bin/python tools/seller-delivery-check/check_delivery.py --mode all --way both --rounds 2
PATH="$PWD/contracts/node_modules/.bin:$PATH" .venv/bin/python tools/seller-delivery-check/check_delivery.py --mode all --way both --rounds 2 --json

# Harness unit & integration tests
PATH="$PWD/contracts/node_modules/.bin:$PATH" .venv/bin/python -m unittest discover -s tools/seller-delivery-check -p "test_*.py" -v
```

## 4. Verified Results on `657fe677` (macOS `arm64`, CPython `3.15.3`)

- **Original pytest** (`test_trade_says_that_it_does_not_know`, 3 consecutive runs): **`3 / 3` passed** (`7.44s`, `7.42s`, `7.43s`).
- **Acceptance harness** (`--mode all --way both --rounds 2 --json`, exit `0`):
  - Fixed price `250_001` (market fee `2_500`, net `247_501`) + metered `(5*100_003 + 7*400_033)//1000 = 2_900` (market fee `29`, net `2_871`) → `252_901` per round (`505_802` across 2 rounds).

| Mode | Way | Passed / Rounds | Backend Sync Verified | 1 Run / Order | No Extra Pay | Warnings (`not_committed`, `pending`) | Buyer Spend | Seller Net | Fee (Expected) | Escrow Left | Conservation |
| --- | --- | ---: | --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| `serial_control` | `market` | `2/2` | `n/a` (`required=false`) | `True` | `True` | `(0, 0)` | `505802` | `500744` | `5058 (5058)` | `0` | `True` |
| `natural_parallel` | `market` | `2/2` | `n/a` (`required=false`) | `True` | `True` | `(0, 0)` | `505802` | `500744` | `5058 (5058)` | `0` | `True` |
| `synthetic_barrier_stress` | `market` | `2/2` | **`2/2` (`synchronized`)** | `True` | `True` | `(0, 0)` | `505802` | `500744` | `5058 (5058)` | `0` | `True` |
| `serial_control` | `direct` | `2/2` | `n/a` (`required=false`) | `True` | `True` | `(0, 0)` | `505802` | `505802` | `0 (0)` | `0` | `True` |
| `natural_parallel` | `direct` | `2/2` | `n/a` (`required=false`) | `True` | `True` | `(0, 0)` | `505802` | `505802` | `0 (0)` | `0` | `True` |
| `synthetic_barrier_stress` | `direct` | `2/2` | **`2/2` (`synchronized`)** | `True` | `True` | `(0, 0)` | `505802` | `505802` | `0 (0)` | `0` | `True` |

- **Harness tests**: **`7 / 7` passed** under both normal Python (`9.231s`) and `python -O` (`9.393s`), including AST zero-`assert` check, `serial_control` exact conservation, sanitization/exit-code contract, mocked failure non-zero exit, all sync failure states failing even when orders settle, an active sync-abort counterexample (exits `1`, zero hang, `backend_sync_broken`, sanitized JSON), and sanitized CLI argument errors. No residual `anvil` or `check_delivery` processes.

## 5. Privacy & Limitations

- Emits sanitized aggregate counts only: zero addresses, signatures, order IDs, transaction hashes, per-order raw records, keys, raw logs, or local paths.
- Tested only on macOS `arm64` + Python `3.15.3` + local Anvil automining; does not cover Windows Python `3.12` CI scheduling, public RPC latency/mempool behavior, or staged (`confirm` in steps) / `node_market` variants.
- Does not replace the wallet/nonce product fix or full CI suite on #40 / #42 / #44.
