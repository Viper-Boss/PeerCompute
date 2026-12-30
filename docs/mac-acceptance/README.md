**English** · [简体中文](README.zh-CN.md)

# macOS Compatibility Acceptance Report (`9afab84b`)

> **Local simulation only.** Dependency and browser installation require network access once; **all trade, contract, and browser acceptance execution ran strictly on `127.0.0.1` loopback** with an ephemeral Anvil test chain, worthless simulated USDC (`6` decimals, integer base units), throwaway keys, fictional orders, and a stand-in model. No real wallets, user browsers, real identities, real assets, public networks, or paid resources were used.

## 1. Baseline & Scope

| Field | Value |
| --- | --- |
| Repository | `Viper-Boss/PeerCompute` |
| Tested branch / commit | `claude/node-loss-limits` @ `9afab84bf4444f79b14e92ebe3e8c55257c762de` |
| Verification branch | `ag/mac-acceptance` (branched from `9afab84bf4444f79b14e92ebe3e8c55257c762de`) |
| Runs executed | `scripts/acceptance.py --out <out-dir>` (`57 s`, exit `0`) and `scripts/acceptance.py --pictures --out <pw-out-dir>` (`61 s`, exit `0`) |
| Result | **PASS** — `16 / 16` scenarios passed, `12` orders reconciled, `10 / 10` wide/narrow screenshots generated and visually audited |
| Source changes | None (only `docs/mac-acceptance/` updated; zero trading/contract/browser-script/config edits; zero screenshots or raw logs committed) |

## 2. Exact Environment & Pinned Versions

| Component | Version / Detail |
| --- | --- |
| OS / Architecture | `macOS 27.3.1 (Build 26C91)` / `arm64` (Apple Silicon) |
| Host Python (bootstrap only) | `Python 3.9.6` (with `venv` & `pip 21.2.4`) |
| Isolated `uv` (local venv, no global install) | `uv==0.14.0` (`5fa93ac02 2026-12-17 aarch64-apple-darwin`) |
| Managed Python (`UV_PYTHON_INSTALL_DIR`) | `CPython 3.15.3` (`macos-aarch64`) |
| Node.js / npm | `v26.15.0` / `11.21.3` |
| Local test chain (`contracts/package-lock.json`) | `@foundry-rs/anvil 1.7.1` (`4072e48705af9d93e3c0f6e29e93b5e9a40caed8`), `@foundry-rs/forge 1.7.1`, `@openzeppelin/contracts 5.6.1` |
| Python lockfile | `uv.lock` (synced via `uv sync --frozen --python 3.15.3`, `60` packages in project-local `.venv/`) |
| Isolated Playwright (no global install) | `playwright@1.66.1` via `NODE_PATH` |
| Isolated Chromium (`PLAYWRIGHT_BROWSERS_PATH`) | `Chrome for Testing 161.0.8219.4` (`chromium-1260` / `chromium_headless_shell-1260`) |

**How Playwright is resolved (no global install needed):** `tests/acceptance_browser.cjs` calls `require("playwright")` first and only falls back to `npm root -g` if that lookup fails. Setting `NODE_PATH` and `PLAYWRIGHT_BROWSERS_PATH` to a local isolated directory runs `--check` and `--pictures` with zero global installs and without touching any user browser profile.

## 3. Reproducible Commands

Replace `<repo-dir>`, `<isolated-tools>`, `<pw-dir>`, and `<out-dir>` with your own local directories.

### Phase A — Install (requires network once; no global installs)

```bash
# 1. Clone the exact commit in a fresh isolated directory
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git rev-parse HEAD   # expect 9afab84bf4444f79b14e92ebe3e8c55257c762de
git checkout -b ag/mac-acceptance 9afab84bf4444f79b14e92ebe3e8c55257c762de

# 2. Bootstrap pinned isolated uv
mkdir -p <isolated-tools>/tmp <isolated-tools>/uv-python <isolated-tools>/uv-cache <isolated-tools>/npm-cache
python3 -m venv <isolated-tools>/uv-venv
<isolated-tools>/uv-venv/bin/pip install --no-cache-dir uv==0.14.0

# 3. Install locked contract & Python dependencies locally
NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm ci --prefix contracts
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen --python 3.15.3

# 4. Install pinned Playwright & Chromium into an isolated directory (optional, for --pictures)
mkdir -p <pw-dir>/browsers <pw-dir>/tmp <out-dir>
NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm install --prefix <pw-dir> --no-save playwright@1.66.1
PLAYWRIGHT_BROWSERS_PATH=<pw-dir>/browsers <pw-dir>/node_modules/.bin/playwright install chromium
```

### Phase B — Verify (loopback `127.0.0.1` only)

```bash
# 5. Pre-flight Playwright check
NODE_PATH=<pw-dir>/node_modules PLAYWRIGHT_BROWSERS_PATH=<pw-dir>/browsers \
  node tests/acceptance_browser.cjs --check

# 6. Full acceptance drill with wide (1280) & narrow (390) redacted screenshots
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache TMPDIR=<pw-dir>/tmp \
  NODE_PATH=<pw-dir>/node_modules PLAYWRIGHT_BROWSERS_PATH=<pw-dir>/browsers \
  <isolated-tools>/uv-venv/bin/uv run --frozen --python 3.15.3 \
  python scripts/acceptance.py --pictures --out <out-dir>
```

(Without `--pictures`, steps 4–5 and `NODE_PATH`/`PLAYWRIGHT_BROWSERS_PATH` can be omitted.)

## 4. Sanitized Results

### 4.1 Summary & Built-in Checks (both runs matched identically)

| Check | Result (`--pictures` run) |
| --- | --- |
| `tests/acceptance_browser.cjs --check` | PASS (exit code `0`) |
| `scripts/acceptance.py --pictures` exit code / runtime | `0` / `61 s` (headless baseline without `--pictures`: `0` / `57 s`) |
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

### 4.4 Wide (1280px) & Narrow (390px) Screenshot Audit (kept local, NOT committed)

`tests/acceptance_browser.cjs` enforced `scrollWidth <= innerWidth`, aborted post-load requests, blotted `0x...` hex strings to `0x……`, rejected any leaked private string/prompt/answer/note, rejected any page error, and rejected any non-`http://127.0.0.1:` request (`assert.deepEqual(seen, [])`). All `10` PNGs were visually inspected locally:

| View | Wide (`1280px`) | Narrow (`390px`) | Redaction & Layout Notes |
| --- | --- | --- | --- |
| `market` | PASS (`352 KB`) | PASS (`296 KB`) | All wallet/seller addresses blotted as `0x……`; cards, filters, and balance readable with no clipping. |
| `orders` | PASS (`278 KB`) | PASS (`264 KB`) | Seller and order IDs blotted as `0x……`; spent total `1.169004` matches report; timeline clear. |
| `dispute` | PASS (`328 KB`) | PASS (`315 KB`) | All digests blotted as `0x……`; split (`0.125` / `0.12375` / `0.00125`) and timeline visible; no private notes shown. |
| `fees` | PASS (`347 KB`) | PASS (`305 KB`) | Rebuild digest & order IDs blotted as `0x……`; `0.00919` reconciled, all rows marked matching. |
| `seller` | PASS (`280 KB`) | PASS (`263 KB`, minor UI note) | Seller address blotted as `0x……`; balance `0.538562` matches report. **Minor visual observation on `390px`:** the 7-item top nav strip partially clips the rightmost character of the last tab label (`拒收与申诉`) even though document `scrollWidth <= innerWidth`. Recorded as-is without modifying source code. |

Screenshots and raw report outputs remain strictly in the local isolated directory and are **not** committed to git.

### 4.5 Post-Exit Residual Check

- **Processes from this run**: None remaining (`ps` filtered to the isolated repo and Playwright directories returned empty; `cleanup.programs_that_had_to_be_killed = 0`, `cleanup.ports_still_open = 0`).
- **Temporary workspace**: `cleanup.temporary_folder_removed = true`. Inside the isolated `TMPDIR`, only `uv`'s single lock file remained (`uv-*.lock`); zero PeerCompute data, key, or SQLite folders remained.
- **Git working tree**: Clean aside from the two documentation files updated under `docs/mac-acceptance/`.

## 5. Limitations & Unexecuted Items

- **Not tested in this task**: `pytest tests/test_acceptance.py tests/test_walkthrough.py`, `scripts/upgrade_nodes.py` cross-version upgrade lab, and Foundry contract unit tests.
- **Minor narrow-screen UI note**: On `390px` `seller-narrow.png`, the rightmost character of the `拒收与申诉` tab label is visually clipped at the right edge of the seller console nav row (does not fail `scrollWidth <= innerWidth`).
- **Python version note**: Verified with managed `CPython 3.15.3` from `uv.lock`; other Python minor versions (`3.11`–`3.14`) were not separately exercised here.
- **Protocol / prototype limitations** (same as upstream `scripts/acceptance.py`):
  - No real LLM inference (stand-in backend only).
  - No quality verification (only signatures, IDs, lengths, and digests are checked).
  - Single-host `127.0.0.1` loopback only during execution (no WAN/NAT/latency/attack traffic).
  - Local Anvil chain with simulated USDC only (no real USDC, wallets, public testnets, or mainnet).
  - Unaudited contracts; honest metering assumed during this drill (dishonest metering is covered by separate tests).
  - No real identity verification (World ID is simulated).
