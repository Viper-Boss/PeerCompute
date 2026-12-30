**English** · [简体中文](README.zh-CN.md)

# macOS Compatibility Acceptance Report (`9afab84b`)

> **Local simulation only.** Every step ran on `127.0.0.1` loopback with an ephemeral Anvil test chain, worthless simulated USDC (`6` decimals, integer base units), throwaway keys, fictional orders, and a stand-in model. No real wallets, real assets, public networks, or paid resources were used.

## 1. Baseline & Scope

| Field | Value |
| --- | --- |
| Repository | `Viper-Boss/PeerCompute` |
| Tested branch / commit | `claude/node-loss-limits` @ `9afab84bf4444f79b14e92ebe3e8c55257c762de` |
| Verification branch | `ag/mac-acceptance` (branched from `9afab84bf4444f79b14e92ebe3e8c55257c762de`) |
| Script executed | `scripts/acceptance.py --out <out-dir>` (without `--pictures`) |
| Result | **PASS** — exit code `0`, `16 / 16` scenarios passed, `12` orders reconciled, runtime `57 s` |
| Source changes | None (only `docs/mac-acceptance/` added; zero trading/contract/config edits) |

## 2. Exact Environment & Locked Versions

| Component | Version / Detail |
| --- | --- |
| OS | `macOS 27.3.1 (Build 26C91)` |
| Architecture | `arm64` (Apple Silicon) |
| Host Python (used only to bootstrap isolated `uv`) | `Python 3.9.6` (with `venv` & `pip 21.2.4`) |
| Isolated `uv` (installed in local venv, no global install) | `uv 0.14.0 (5fa93ac02 2026-12-17 aarch64-apple-darwin)` |
| Managed Python (inside isolated `UV_PYTHON_INSTALL_DIR`) | `CPython 3.15.3` (`macos-aarch64`) |
| Node.js / npm | `v26.15.0` / `11.21.3` |
| Local test chain (`contracts/package-lock.json`) | `@foundry-rs/anvil 1.7.1` (`4072e48705af9d93e3c0f6e29e93b5e9a40caed8`), `@foundry-rs/forge 1.7.1`, `@openzeppelin/contracts 5.6.1` |
| Python lockfile | `uv.lock` (synced via `uv sync --frozen`, `60` packages installed into project-local `.venv/`) |

Host environment did not have global `uv`, `Python 3.11+`, or `anvil`/`forge`. All tools and caches were kept strictly local to the isolated workspace and scratch directories; no global installs or system setting changes were performed.

## 3. Reproducible Commands

Replace `<repo-dir>`, `<isolated-tools>`, and `<out-dir>` with your own local directories:

```bash
# 1. Clone the exact commit in a fresh isolated directory
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git rev-parse HEAD   # expect 9afab84bf4444f79b14e92ebe3e8c55257c762de
git checkout -b ag/mac-acceptance 9afab84bf4444f79b14e92ebe3e8c55257c762de

# 2. Bootstrap isolated uv (no global install)
mkdir -p <isolated-tools>/tmp <isolated-tools>/uv-python <isolated-tools>/uv-cache <isolated-tools>/npm-cache
python3 -m venv <isolated-tools>/uv-venv
<isolated-tools>/uv-venv/bin/pip install --no-cache-dir uv

# 3. Install locked contract & Python dependencies locally
NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm ci --prefix contracts
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen

# 4. Run full loopback acceptance drill (no --pictures / no Playwright needed)
mkdir -p <out-dir>
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache TMPDIR=<isolated-tools>/tmp \
  <isolated-tools>/uv-venv/bin/uv run --frozen python scripts/acceptance.py --out <out-dir>
```

## 4. Sanitized Results

### 4.1 Summary & Built-in Checks

| Check | Result |
| --- | --- |
| Process exit code | `0` |
| `passed` / `error` | `true` / `null` |
| Scenarios | `16` (`16` passed, `0` failed) |
| Orders | `12` (`7` Settled, `2` Rejected, `3` Refunded, `4` no-order scenarios) |
| `books.same_for_everybody` / `books.add_up` | `true` / `true` |
| `books.orders` / `books.orders_compared` | `12` / `12` |
| `books.fees_booked` / `books.fees_match_the_balance` | `9190` µUSDC / `true` |
| `books.nothing_left_locked` / `books.nothing_kept` | `true` / `true` |
| `books.every_order_as_the_coins_moved` / `books.own_records_agree` | `true` / `true` |
| `logs_are_clean` / `listings_are_clean` | `true` / `true` |
| `cleanup.programs_that_had_to_be_killed` | `0` |
| `cleanup.ports_still_open` | `0` |
| `cleanup.temporary_folder_removed` | `true` |

### 4.2 Per-Scenario Conservation & Fee Check (simulated USDC, integer base units in parentheses)

`buyer_delta + seller_delta + fee_delta = 0` holds in all `16` scenarios.

| # | Kind | Scenario | Order State | Buyer Delta | Seller Delta | Fee Delta | Sum | Fee Rule Check |
| ---: | --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| 1 | `listing` | Two sellers list; buyer checks quote & fee | No order | `0` | `0` | `0` | `0` | No order |
| 2 | `normal` | Fixed-price trade, buyer accepts | `Settled` | `-0.250001` (`-250001`) | `+0.247501` (`+247501`) | `+0.002500` (`+2500`) | `0` | `floor(250001 × 100 / 10000) = 2500` |
| 3 | `normal` | Metered trade, counts agree | `Settled` | `-0.011000` (`-11000`) | `+0.010890` (`+10890`) | `+0.000110` (`+110`) | `0` | `floor(11000 × 100 / 10000) = 110` |
| 4 | `normal` | Direct trade, zero fee | `Settled` | `-0.250001` (`-250001`) | `+0.250001` (`+250001`) | `0` | `0` | Direct `= 0` |
| 5 | `seller` | Listed low, quoted high; refused before payment | No order | `0` | `0` | `0` | `0` | No order |
| 6 | `seller` | Paid, never delivered; buyer refunds after deadline | `Refunded` | `0` | `0` | `0` | `0` | Refund `= 0` |
| 7 | `buyer` | Silent buyer; seller claims after review window | `Settled` | `-0.250001` (`-250001`) | `+0.247501` (`+247501`) | `+0.002500` (`+2500`) | `0` | `floor(250001 × 100 / 10000) = 2500` |
| 8 | `buyer` | Metered order rejected after reading; confirmed paid | `Rejected` | `-0.011000` (`-11000`) | `+0.010890` (`+10890`) | `+0.000110` (`+110`) | `0` | `floor(11000 × 100 / 10000) = 110` |
| 9 | `buyer` | Fixed-price order rejected; 50/50 split | `Rejected` | `-0.125000` (`-125000`) | `+0.123750` (`+123750`) | `+0.001250` (`+1250`) | `0` | `floor(125000 × 100 / 10000) = 1250` |
| 10 | `dispute` | Appeal, note & correction (no coins move) | No order | `0` | `0` | `0` | `0` | No order |
| 11 | `cut` | Buyer cut off mid-stream, reconnects & pays | `Settled` | `-0.011000` (`-11000`) | `+0.010890` (`+10890`) | `+0.000110` (`+110`) | `0` | `floor(11000 × 100 / 10000) = 110` |
| 12 | `cut` | Seller cut off mid-order, restarts & refunds | `Refunded` | `0` | `0` | `0` | `0` | Refund `= 0` |
| 13 | `refund` | Seller cannot fulfill, refunds immediately | `Refunded` | `0` | `0` | `0` | `0` | Refund `= 0` |
| 14 | `kept` | Seller account frozen; funds held until unfrozen | `Settled` | `-0.011000` (`-11000`) | `+0.010890` (`+10890`) | `+0.000110` (`+110`) | `0` | `floor(11000 × 100 / 10000) = 110` |
| 15 | `recovery` | Upgrade with open order & restore damaged DB | `Settled` | `-0.250001` (`-250001`) | `+0.247501` (`+247501`) | `+0.002500` (`+2500`) | `0` | `floor(250001 × 100 / 10000) = 2500` |
| 16 | `leaving` | Both sellers delist cleanly with no open orders | No order | `0` | `0` | `0` | `0` | No order |

Fee sum cross-check: `3 × 2500 + 4 × 110 + 1 × 1250 + 0 (direct) = 7500 + 440 + 1250 = 9190` µUSDC (`0.009190` simulated USDC).

### 4.3 End-to-End Balance Conservation

| Role | Start | End | Delta |
| --- | ---: | ---: | ---: |
| Seller A (`alice`) | `0.000000` | `0.538562` | `+0.538562` (`+538562`) |
| Seller B (`bob`) | `0.000000` | `0.371251` | `+0.371251` (`+371251`) |
| Direct seller (`direct`) | `0.000000` | `0.250001` | `+0.250001` (`+250001`) |
| Buyer 1 (`buyer`) | `5.000000` | `3.830996` | `-1.169004` (`-1169004`) |
| Maintenance fee account | `0.000000` | `0.009190` | `+0.009190` (`+9190`) |
| Buyer 2 (`dora`) | `5.000000` | `5.000000` | `0` |
| Reviewer | `0.000000` | `0.000000` | `0` |
| Locked in contracts | `0.000000` | `0.000000` | `0` |
| **Total supply** | **`10.000000`** | **`10.000000`** | **`0`** |

Net flow identity: `buyer_spend (1,169,004) = seller_net (1,159,814) + maintenance_fee (9,190)`, difference `= 0`.

### 4.4 Post-Exit Residual Check

- **Processes from this run**: None remaining (`ps` filtered to the isolated repo directory returned empty; built-in `cleanup.programs_that_had_to_be_killed = 0`, `cleanup.ports_still_open = 0`).
- **Temporary workspace**: `cleanup.temporary_folder_removed = true`. Inside the isolated `TMPDIR`, only `uv`'s own single lock file remained (`uv-*.lock`); zero PeerCompute data/key/SQLite folders remained.
- **Git working tree**: Clean after execution; no untracked files produced inside the repo.

## 5. Limitations & Unexecuted Items

- **Unexecuted: `--pictures` / browser screenshots** — intentionally skipped because `scripts/acceptance.py --pictures` requires globally installed Playwright and Chromium, and global installations were forbidden.
- **Not tested in this task**: `pytest tests/test_acceptance.py tests/test_walkthrough.py`, `scripts/upgrade_nodes.py` cross-version upgrade lab, and Foundry contract unit tests.
- **Protocol / prototype limitations** (same as upstream `scripts/acceptance.py`):
  - No real LLM inference (stand-in backend only).
  - No quality verification (only signatures, IDs, lengths, and digests are checked).
  - Single-host `127.0.0.1` loopback only (no WAN/NAT/latency/attack traffic).
  - Local Anvil chain with simulated USDC only (no real USDC, wallets, public testnets, or mainnet).
  - Unaudited contracts; honest metering assumed during this drill (dishonest metering is covered by separate tests).
  - No real identity verification (World ID is simulated).
- **Host setup note**: `uv` was bootstrapped inside an isolated scratch venv (`uv 0.14.0`) which resolved and downloaded managed `CPython 3.15.3` automatically from `uv.lock`; behavior on other Python minor versions (`3.11`–`3.14`) was not separately exercised here.
