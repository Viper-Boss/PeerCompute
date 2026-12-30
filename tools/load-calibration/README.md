**English** · [简体中文](README.zh-CN.md)

# Offline Buyer Completion-Time Calibration (`tools/load-calibration/`)

> **Local synthetic simulation only.** Drives the unmodified `peercompute.load_report.LoadReport` with a deterministic integer-millisecond fake clock and fictional workloads following [docs/load-report.zh-CN.md](../../docs/load-report.zh-CN.md). Reads **no** real hardware, identities, wallets, or user configs; makes **no** network calls or transactions; does **not** alter product code or scoring.

## 1. Strict Boundaries & Definitions

- **Not a real queue, not a guarantee**: PeerCompute rejects requests above slot capacity (`queued=0`, `estimated_wait_s=null`).
- **Three strictly separated categories**:
  1. `available_finish`: completion time when admitted immediately (`admission=available`, `retry_after_s=null`).
  2. `busy_first_retry`: time until the earliest running slot releases (`admission=busy`).
  3. `busy_finish_after_retry`: total time from snapshot to completion assuming a retry succeeds the instant that slot frees (not guaranteed; another buyer may take the slot).
- **Strict temporal split & `-O` safety**: Every scenario completes training inside window 0 (`[0, 60s)`), freezes the published bucket at `t = 60s`, and runs all predict-then-observe validation probes inside window 1 (`[60s, 120s)`). All slot state transitions and invariants execute unconditionally without Python `assert`, so `python` and `python -O` produce byte-identical JSON and invariant failures exit non-zero with sanitized errors.
- **Aggregate-only & unknown handling**: Outputs contain no per-request records, buyer/order IDs, profile strings, or local paths. Unknown/suppressed forecasts (`insufficient`, `descriptive`, overdue active job, or active reservation) are counted in `unknown_count` and never treated as zero error; when valid denominator is `0`, errors and ratios are emitted as `null`.

## 2. Error Formulas

- `typical_abs_error_s = abs(actual_s - predicted_typical_s)` computed only over valid (non-`null`) predictions.
- `typical_abs_error_p95_s`: nearest-rank 95th percentile (`ceil(0.95 * n) - 1`) of valid typical absolute errors.
- `exceeded_slow_ratio = count(actual_s > predicted_slow_s) / count(predicted_slow_s is not None)`; `null` when denominator is `0`.

## 3. Reproducible Commands

Replace `<repo-dir>` and `<isolated-tools>` with your own local directories:

```bash
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git checkout -b ag/load-calibration 9afab84bf4444f79b14e92ebe3e8c55257c762de

UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen --python 3.15.3

# Run unit and CLI tests
.venv/bin/python -m unittest discover -s tools/load-calibration -p "test_*.py" -v

# Run full offline calibration (Chinese summary or strict RFC 8259 JSON)
.venv/bin/python tools/load-calibration/calibrate.py --list-scenarios
.venv/bin/python tools/load-calibration/calibrate.py
.venv/bin/python tools/load-calibration/calibrate.py --json
.venv/bin/python tools/load-calibration/calibrate.py --scenario degrading --json
```

## 4. Verified Metrics (`slots=2`, `window=60s`, `min_samples=20`, `reference_tokens=100`, `timeout=12s`, `deadline=18s`)

| Scenario | Train / Val Span | Category | Valid / Total | Unknown | Median Abs Error | P95 Abs Error | Exceeded Slow (Count / Denom) |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| `stable` | `24` / `[60.0, 96.0s)` | `available_finish` | `6/6` | `0` | `0.0s` | `0.0s` | `0.00% (0/6)` |
| `stable` | `24` / `[60.0, 96.0s)` | `busy_first_retry` | `6/6` | `0` | `0.45s` | `0.8s` | `0.00% (0/6)` |
| `stable` | `24` / `[60.0, 96.0s)` | `busy_finish_after_retry` | `6/6` | `0` | `0.45s` | `0.8s` | `0.00% (0/6)` |
| `degrading` | `24` / `[60.0, 109.6s)` | `available_finish` | `5/5` | `0` | `1.4s` | `2.4s` | `60.00% (3/5)` |
| `degrading` | `24` / `[60.0, 109.6s)` | `busy_first_retry` | `4/5` | `1` | `0.8s` | `1.6s` | `75.00% (3/4)` |
| `degrading` | `24` / `[60.0, 109.6s)` | `busy_finish_after_retry` | `4/5` | `1` | `2.0s` | `3.4s` | `75.00% (3/4)` |
| `jitter` | `24` / `[60.0, 108.2s)` | `available_finish` | `6/6` | `0` | `1.15s` | `1.7s` | `16.67% (1/6)` |
| `jitter` | `24` / `[60.0, 108.2s)` | `busy_first_retry` | `6/6` | `0` | `0.85s` | `1.6s` | `16.67% (1/6)` |
| `jitter` | `24` / `[60.0, 108.2s)` | `busy_finish_after_retry` | `6/6` | `0` | `1.3s` | `4.2s` | `16.67% (1/6)` |
| `insufficient_samples` | `16` / `[60.0, 84.0s)` | `available_finish` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `insufficient_samples` | `16` / `[60.0, 84.0s)` | `busy_first_retry` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `insufficient_samples` | `16` / `[60.0, 84.0s)` | `busy_finish_after_retry` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `reserved_unknown` | `24` / `[60.0, 84.0s)` | `available_finish` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `reserved_unknown` | `24` / `[60.0, 84.0s)` | `busy_first_retry` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `reserved_unknown` | `24` / `[60.0, 84.0s)` | `busy_finish_after_retry` | `0/4` | `4` | `null` | `null` | `null (0/0)` |

Note on `stable` busy error: `0.45s` median / `0.8s` P95 reflects `LoadReport`'s integer-second ceiling rounding (`ceil(...)`) on fractional remaining durations (`1.5s`, `1.2s`, `0.8s`, `0.6s`, `0.4s`), while `exceeded_slow_ratio` stays `0.00%`. In `degrading`, the 5th busy probe intentionally has an active job older than its expected duration (`2.2s >= 2.0s`), confirming `LoadReport` suppresses the forecast as `descriptive`/unknown rather than advertising `retry_after_s = 0`. In `reserved_unknown`, all `busy` probes still report the non-null `free_within_s` upper bound while leaving all estimates `null`.

**Unit & CLI tests**: `.venv/bin/python -m unittest discover -s tools/load-calibration -p "test_*.py" -v` and `.venv/bin/python -O -m unittest discover -s tools/load-calibration -p "test_*.py" -v` → **`6 / 6` passed** (including AST zero-`assert` check, byte-identical normal vs `-O` JSON across all 5 scenarios, and sanitized non-zero failure on invariant violation under `-O`).

## 5. Limitations

- Synthetic fixed-profile workloads (`100` reference output tokens, `2` slots) do not capture real GPU dynamic batching, KV-cache hits, prompt-length variance, shared-host contention, or post-timeout backend work.
- Does not model multi-provider shared pools (`queue` / `card-scheduling.zh-CN.md`), network jitter, or competing buyers claiming a newly freed slot.
- Calibrated on macOS `arm64` / Python `3.15.3` with fake integer-millisecond clock; real wall-clock and network environments will exhibit additional variance.
