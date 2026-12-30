**English** · [简体中文](README.zh-CN.md)

# macOS Old-Order Upgrade & Rollback Verification (`709e59c` ↔ `9afab84b`)

> **Local simulation only.** Every run stayed on `127.0.0.1` loopback with an ephemeral Anvil test chain, fictional orders, worthless simulated USDC (`6` decimals, integer base units), throwaway keys, and a stand-in model. No real identities, real wallets, real assets, or paid resources were used.

## 1. Baseline & Environment

| Field | Value |
| --- | --- |
| Repository | `Viper-Boss/PeerCompute` |
| Target branch / commit | `claude/node-loss-limits` @ `9afab84bf4444f79b14e92ebe3e8c55257c762de` |
| Verification branch | `ag/mac-upgrade` (branched from `9afab84bf4444f79b14e92ebe3e8c55257c762de`) |
| Earlier version tested | `709e59c` (`709e59c07e2efee70b3949acca8ecd57daf9e99c`, default in `scripts/upgrade_nodes.py`) |
| OS / Architecture | `macOS 27.3.1 (Build 26C91)` / `arm64` (Apple Silicon) |
| Isolated toolchain (no global install) | `uv 0.14.0 (5fa93ac02 2026-12-17 aarch64-apple-darwin)`, managed `CPython 3.15.3`, host `Python 3.9.6` (checker test cross-run) |
| Node.js / npm | `v26.15.0` / `11.21.3` |
| Local test chain (`contracts/package-lock.json`) | `@foundry-rs/anvil 1.7.1`, `@foundry-rs/forge 1.7.1`, `@openzeppelin/contracts 5.6.1` |
| Result | **PASS** — `scripts/upgrade_nodes.py` exited `0` in `45 s` (`0` bytes stderr), `5 / 5` scenarios, `63 / 63` checks passed, `check_upgrade_report.py` passed (`0` errors) |

## 2. Gap Analysis (No Reinventing Existing Checks)

- **Already covered upstream**:
  - `tests/test_upgrade.py` (22 unit/integration tests covering folder backup, interruption points, foreign-market rejection, restore, rollback refusal with open metered orders, and deployment format compatibility).
  - `scripts/upgrade_nodes.py` (real multi-process drill against archived historical code via `git archive`).
- **Identified gap**: `tests/test_upgrade_nodes.py` only asserts `report["passed"]`. It does not independently re-verify a saved JSON report against required buyer×seller pairs, duplicate-payment guards, exact integer balance conservation, locked contract balances, or cleanup/log flags if `passed` were forged or a check key omitted.
- **Added in `tools/mac-upgrade/`**:
  - [check_upgrade_report.py](check_upgrade_report.py) — zero-dependency stdlib validator checking:
    - All 5 scenario names/order, 63+ strict `True` check keys, exact `payments == inferences` counts, integer-only zero-sum `balance_changes` matching `price` & `1%` floor rules, `contracts == 0`, and `logs_are_clean`.
    - Type checks **before** dictionary/set lookups so unhashable `earlier_version` or scenario `name` values (lists/objects) never crash the checker.
    - Strict per-key `cleanup` validation distinguishing `bool`, `int`, and `float` (`programs_that_had_to_be_killed` / `ports_still_open` must be strict `int` `0`; `temporary_folder_removed` must be strict `bool` `True`; rejects `False`/`0.0`/`1`/`1.0`, missing keys, extra keys, or non-object values).
    - Sanitized read/parse handling (`--json` always emits structured `{"ok": false, "errors": [...], "summary": {}}` and exits `1` on missing/unreadable files, invalid UTF-8, invalid JSON syntax, non-finite constants `NaN`/`Infinity`, or integers exceeding `100` digits — never printing tracebacks, raw private values, or local file paths).
  - [test_check_upgrade_report.py](test_check_upgrade_report.py) — 12 `unittest` cases (API + CLI) covering valid `709e59c` and `af4d387` reports plus synthetic counterexamples: missing pair checks, failed checks with forged `passed: true`, missing scenarios, duplicate payments/re-execution, broken totals, non-zero locked contracts, float/bool deltas, unhashable `earlier_version`/scenario `name`, strict `cleanup` type coercion, private sentinel non-leakage, missing file, invalid UTF-8, malformed JSON, `NaN`, 5,000-digit integer, dirty logs, and version mismatch.

## 3. Reproducible Commands

Replace `<repo-dir>`, `<isolated-tools>`, `<scratch-dir>`, and `<out-dir>` with your own local directories:

```bash
# 1. Clone with enough branch history so `git archive 709e59c` works
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git rev-parse HEAD      # 9afab84bf4444f79b14e92ebe3e8c55257c762de
git rev-parse 709e59c   # 709e59c07e2efee70b3949acca8ecd57daf9e99c
git checkout -b ag/mac-upgrade 9afab84bf4444f79b14e92ebe3e8c55257c762de

# 2. Install locked dependencies locally (reusing isolated uv / caches)
NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm ci --prefix contracts
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen

# 3. Run checker unit tests (stdlib only; works on host Python 3.9+ and venv Python 3.15)
python3 -m unittest discover -s tools/mac-upgrade -p "test_*.py" -v
.venv/bin/python -m unittest discover -s tools/mac-upgrade -p "test_*.py" -v

# 4. Run live upgrade & rollback drill (default earlier version 709e59c)
mkdir -p <scratch-dir>/tmp <out-dir>
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache TMPDIR=<scratch-dir>/tmp \
  <isolated-tools>/uv-venv/bin/uv run --frozen python scripts/upgrade_nodes.py \
  > <out-dir>/upgrade.709e59c.json 2> <out-dir>/upgrade.709e59c.stderr.log

# 5. Independently validate the generated JSON report
.venv/bin/python tools/mac-upgrade/check_upgrade_report.py <out-dir>/upgrade.709e59c.json --expected-old 709e59c --json
```

## 4. Sanitized Live Verification Results (`709e59c`)

### 4.1 Per-Scenario Summary (`price = 250000` µUSDC, `fee_percent = 1`, `BY_USE = 11000` µUSDC)

| # | Scenario | Result | Payments | Inferences | Checks | Duration | Balance Changes (µUSDC) | Zero-Sum |
| ---: | --- | --- | ---: | ---: | ---: | ---: | --- | ---: |
| 1 | `four pairs, fixed price` | PASS | `7` | `7` | `14 / 14` | `3.2 s` | `old-buyer: -1000000`, `new-buyer: -750000`, `old-seller: +247500`, `new-seller: +495000`, `old-direct: +500000`, `new-direct: +500000`, `maintenance: +7500` | `0` |
| 2 | `versions and paying by use` | PASS | `1` | `1` | `13 / 13` | `3.2 s` | `new-buyer: -11000`, `new-seller: +10890`, `maintenance: +110` | `0` |
| 3 | `upgrade with open orders` | PASS | `5` | `5` | `17 / 17` | `14.0 s` | `old-buyer: -875000`, `old-seller: +866250`, `maintenance: +8750` | `0` |
| 4 | `back to the earlier version` | PASS | `2` | `2` | `10 / 10` | `12.1 s` | `new-buyer: -261000`, `old-seller: +258390`, `maintenance: +2610` | `0` |
| 5 | `forward again` | PASS | `0` | `0` | `9 / 9` | `1.9 s` | `{}` (no new payment / no duplicate execution) | `0` |

### 4.2 Verified Behavior Highlights

- **Four buyer×seller pairs (`old`/`new` × `direct`/`market`)**:
  - Direct fixed price: all 4 pairs settled with `0` fee (`old-direct +500000`, `new-direct +500000`).
  - Market fixed price: `old-buyer × old-seller`, `old-buyer × new-seller`, and `new-buyer × new-seller` settled with `1%` fee (`2500` µUSDC each); `new-buyer × old-seller` (`709e59c` lacks pre-payment slot reservation) was explicitly refused before payment (`"this buyer pays no market seller that cannot keep a slot": true`).
- **Open-order migration & interruption recovery**: `old-seller` and `old-buyer` migrated with open orders (`quoted`, `paid`, `running`, `delivered`, `rejected`); upgrade killed after each of the 5 migration steps and resumed cleanly; idempotent second run changed nothing; interrupted `running` order was refunded (not re-executed); `paid`, `quoted`, and `delivered` settled; `rejected` split 50/50; locked balance returned to `0`.
- **Rollback & re-upgrade**: rollback refused while an open metered order existed (no old deployment file written); after settlement, rolled back to real `709e59c` program, confirmed historical orders readable on both buyer and seller, completed a fresh trade on `709e59c`, then re-upgraded automatically on startup with `0` duplicate payments and `0` extra balance changes.
- **Aggregate balance conservation**:
  - Buyer spend: `2,897,000` µUSDC (`old-buyer: -1,875,000`, `new-buyer: -1,022,000`)
  - Seller net: `2,878,030` µUSDC (`old-seller: +1,372,140`, `new-seller: +505,890`, `old-direct: +500,000`, `new-direct: +500,000`)
  - Maintenance fee: `18,970` µUSDC (`7500 + 110 + 8750 + 2610`)
  - Conservation diff: `2,897,000 - (2,878,030 + 18,970) = 0`; total payments = `15`, total inferences = `15`; locked contracts = `0`.
- **Hygiene & post-exit residuals**:
  - `logs_are_clean: true`
  - `cleanup`: `programs_that_had_to_be_killed: 0`, `ports_still_open: 0`, `temporary_folder_removed: true`
  - `ps` filtered to the isolated repo directory: empty (no residual processes); isolated `TMPDIR` retained only `uv`'s own single lock file (`uv-*.lock`); repo working tree clean.

### 4.3 Evidence Separation: Live Run vs Historical Samples vs Synthetic Counterexamples

- **Live macOS execution (this task)**: `scripts/upgrade_nodes.py` default `709e59c` vs `9afab84b` (executed live on `macOS 27.3.1 arm64`, exit `0`, `45 s`, re-validated by hardened `check_upgrade_report.py`: `ok: true`, `errors: []`, `payments=15`, `buyer_spend=2897000`, `seller_net=2878030`, `maintenance=18970`, `diff=0`).
- **Upstream historical samples (read-only checker validation only; NOT live-executed here)**:
  - `docs/results/upgrade.709e59c.json`: PASS (`payments=15`, `buyer_spend=2897000`, `seller_net=2878030`, `maintenance=18970`, `diff=0`)
  - `docs/results/upgrade.af4d387.json`: PASS (`payments=17`, `buyer_spend=3397000`, `seller_net=3373030`, `maintenance=23970`, `diff=0`)
- **Synthetic counterexamples & API/CLI unit tests**: `tools/mac-upgrade/test_check_upgrade_report.py` — **`12 / 12` passed** on both host `Python 3.9.6` (`0.166 s`) and venv `CPython 3.15.3` (`0.157 s`).

## 5. Limitations & Unexecuted Items

- **Live run covered default earlier revision `709e59c` only.** `--old af4d387` was **not** live-executed in this task (only its checked-in reference JSON `docs/results/upgrade.af4d387.json` was validated by the checker).
- **`pytest tests/test_upgrade.py` and `pytest tests/test_upgrade_nodes.py` were not executed** in this single-item verification.
- **Prototype boundaries**: single-machine `127.0.0.1` loopback only, local Anvil chain, simulated USDC, stand-in inference model, unaudited contracts, no real identities or network adversarial testing.
- **Checker boundary**: `check_upgrade_report.py` validates the JSON report structure and invariants emitted by `scripts/upgrade_nodes.py`; it does not replace on-chain inspection or live execution.
