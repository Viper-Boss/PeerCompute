**English** · [简体中文](README.zh-CN.md)

# Offline Seller Idle-Policy Replay (`tools/idle-replay/`)

> **Local synthetic simulation only.** Replays deterministic fictional 24-hour timelines against the unmodified `peercompute.idle.IdleGuard`, `IdleConfig`, and `ProviderConfig` using fake clocks and zero-side-effect stubs. Reads **no** real hardware telemetry, user configs, or keys; performs **no** signing, listing publication, network calls, or real orders.

## 1. What It Reuses & How It Stays Side-Effect-Free

- Directly imports and drives `peercompute.idle.IdleGuard`, `idle.allow`, `idle.write_signals`, `idle.read_signals`, `idle.obstacles`, and `ProviderConfig.model_validate` from the baseline (`claude/node-loss-limits` @ `9afab84bf4444f79b14e92ebe3e8c55257c762de`).
- Uses deterministic fake clocks (`wall`, `clock`, `minute`) and an ephemeral `tempfile.TemporaryDirectory()` for synthetic signal and consent files.
- Uses a `StubService` + `NoOpListingStore` (whose daily change counter is always saturated so `IdleGuard._spend()` always returns `False`) + `NoOpChain` (raises on any write attempt), guaranteeing zero chain writes or signatures.
- Only built-in presets (`--preset`) emit trusted `scenario_name` / `description` metadata. Custom `--scenario` files are always anonymized to `scenario_name: "custom"` / `description: ""` (and `"自定义场景（已匿名）"` in Chinese terminal output), even if `name` matches a built-in preset name. Success, validation errors, and argument-parsing errors never echo user free text, local paths, tracebacks, or control characters.
- Strictly requires `idle.enabled` to be JSON boolean `true` (rejects `"false"`, `"true"`, `1`, `0`, `false`). Rejects any user-supplied `idle.signals_file`, unknown `idle` keys, non-strict numeric/boolean policy fields, invalid UTF-8/JSON, `NaN`/`Infinity`, overflowing floats such as `1e400`/`-1e400`, integers over `100` digits, and emits strict RFC 8259 JSON (`allow_nan=False`).

## 2. Eligible Conditions vs Guard Open vs Real Orders

| Concept | Meaning in this replay |
| --- | --- |
| **Instant eligible (`instant_eligible`)** | Owner consent is present AND `idle.obstacles(...) == []` at that second. |
| **Guard open (`guard_open`)** | Real `IdleGuard.tick()` opened the stub service (requires steady wait `settle_seconds`, `pool_free()`, and `open_for_guard()` not manually paused). **Does NOT mean real orders are arriving.** |
| **Real order taking** | **Not simulated.** No buyers, no escrow, no inference, no revenue. |

## 3. Reproducible Commands

Replace `<repo-dir>` and `<isolated-tools>` with your own local directories:

```bash
# 1. Clone baseline and create branch
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git checkout -b ag/idle-replay 9afab84bf4444f79b14e92ebe3e8c55257c762de

# 2. Sync locked Python dependencies locally (no Anvil/Node needed)
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen --python 3.15.3

# 3. Run unit tests (includes exact 1-second tick equivalence check)
.venv/bin/python -m unittest discover -s tools/idle-replay -p "test_*.py" -v

# 4. Run built-in presets (Chinese summary or sanitized JSON)
.venv/bin/python tools/idle-replay/replay.py --list-presets
.venv/bin/python tools/idle-replay/replay.py --preset typical-overnight
.venv/bin/python tools/idle-replay/replay.py --preset typical-overnight --json
.venv/bin/python tools/idle-replay/replay.py --preset consent-missing --json
.venv/bin/python tools/idle-replay/replay.py --preset manual-pause-or-pool --json
```

## 4. Built-in Fictional Presets & Verified Results

| Preset | Total | Eligible | Guard Open | Guard Paused | Steady Wait | Blocked After Eligible | Transitions (Open / Close) | Conservation |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `typical-overnight` | `86400s` | `25506s` (`07:05:06`) | `25206s` (`07:00:06`) | `61194s` (`16:59:54`) | `300s` | `0s` | `9` (`5 / 4`) | PASS (`diff 0s`) |
| `consent-missing` | `86400s` | `0s` | `0s` | `86400s` | `0s` | `0s` | `0` (`0 / 0`) | PASS (`diff 0s`) |
| `manual-pause-or-pool` | `86400s` | `86400s` | `72000s` | `14400s` | `60s` | `14340s` | `1` (`1 / 0`) | PASS (`diff 0s`) |

`typical-overnight` (`hours = ["22:00-07:00"]`, `min_idle_seconds = 600`, `max_power_w = 200`, `max_temperature_c = 70`, `margin_percent = 10`, `settle_seconds = 60`, `signal_timeout = 5`) exercises:
- Cross-midnight close (`07:00`) and evening settle/re-open (`22:00` → `22:01`).
- Power/temperature hysteresis jitter (`190W/66°C` stays open when already open, stays closed after spike until cooled).
- Stale signal grace & exact expiry (`04:00:00` stale → expires at `04:00:06`).
- Missing signal (`04:15`) and clean recovery (`04:30` → `04:31`).
- Sudden local busy (`05:30`: `owner_active` + `other_jobs`) followed by continuous idle ramp (`06:00`–`06:10`) + settle (`06:10`–`06:11`).

**Unit tests**: `.venv/bin/python -m unittest discover -s tools/idle-replay -p "test_*.py" -v` → **`10 / 10` passed** (including exact bit-for-bit equivalence between event-driven stepping and a naive 1-second-per-tick loop calling `IdleGuard.tick()`, preset-name spoofing protection, custom success/failure privacy-sentinel and control-character sanitization, strict `idle.enabled === true`, and `1e400`/non-finite rejection).

## 5. Uncovered Policies & Limitations

- **On-chain listing lifecycle**: `listing_lifetime`, `withdraw_after`, `min_change_interval`, and `max_changes_per_day` are stubbed out; no listing transactions are sent or counted.
- **No real device telemetry**: GPU VRAM, power, temperature, idle duration, and active-user flags are purely synthetic.
- **No signing, payments, or buyer traffic**: `guard_open` indicates policy permission only, not real orders or income.
- **Other policy modules omitted**: Multi-machine `[fleet]` quorum, dynamic pricing rules, and per-order loss limits are not modeled.
- **Transition-time check note**: Matching real `peercompute.idle.IdleGuard.tick()`, `pool_free()` and `open_for_guard()` (manual pause) are evaluated on closed→open transitions (not mid-session when already open); `manual-pause-or-pool` models those windows starting while closed.
