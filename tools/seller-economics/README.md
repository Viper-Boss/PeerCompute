**English** · [简体中文](README.zh-CN.md)

# PeerCompute Seller Economics Simulator

Standalone, offline-openable, bilingual (English / 简体中文), dark-theme responsive calculator for exploring simulated PeerCompute seller economics. It uses **only fictional local data** and exact integer (`BigInt`) arithmetic — no network calls, no wallet, no real assets, no dependencies, and no yield guarantees.

## Open Offline

Double-click [index.html](index.html) or open it directly in a browser via `file://`:

```bash
open tools/seller-economics/index.html
```

Optional query parameters for direct scenario links:
- `?lang=en` or `?lang=zh`
- `?preset=balanced|zero_load|micro_order|high_power_loss|direct_free`

Example: `index.html?lang=zh&preset=high_power_loss`

## What It Shows

- **Simulated gross revenue** in mock USDC and exact `µUSDC` integer units.
- **Marketplace 1% maintenance fee per independently settled order** (`floor(gross × 100 / 10000)`) vs **Direct 0% fee** side-by-side comparison.
- **Busy and idle power consumption** (`kWh` and electricity cost per component + total).
- **Net profit / loss** (period total + daily average + status badge) and exact **break-even price per request**.
- **Proportional visual breakdown** and live localized validation warnings/errors.

## Units, Assumptions, Rounding & Estimation Boundaries

| Category | Rule |
| --- | --- |
| **Units** | `1 mock USDC = 1,000,000 µUSDC` (6 decimals, matching ERC-20 USDC and PeerCompute `config/provider.simulated.toml`). Power in watts (`W`), energy internally in exact `cWh` (`10^-5 kWh`) displayed as `kWh`, time to `0.01 h`. |
| **Assumptions** | **Each simulated request equals one independently settled order** (multiple orders are never merged before fee truncation). Assumes `1 USD = 1 mock USDC` for electricity conversion; uniform price per request; 100% confirmed settlement (no rejections or timeouts); constant wall-socket wattage during busy and idle hours. |
| **Per-order 1% fee rounding** | Exact `BigInt` integer math matching PeerCompute #39 (`9afab84b`) contracts (`PeerComputeMarket`, `PeerComputeMetered`, `PeerComputeStaged`): marketplace fee = `floor(gross × 100 / 10000)` µUSDC per independently settled order, then summed across orders. Orders below `100 µUSDC` (`0.000100 USDC`) truncate to `0 µUSDC` fee per order. Direct route charges `0` µUSDC. |
| **Electricity rounding** | Busy and idle electricity costs each round **up (`ceil`)** to `1 µUSDC` so totals never understate cost. |
| **Break-even price** | Undefined (`—`) when total requests = `0`. Otherwise the exact smallest integer `µUSDC` price where `netProfit >= 0` under contract floor truncation (or `0%` direct fee). |
| **Not modeled (boundaries)** | Excludes hardware depreciation, cooling/HVAC overhead, network/relay bandwidth, blockchain gas/bridge fees, taxes, FX slippage, downtime penalties, buyer rejections (50/50 split), refunds, dynamic pricing, and real market demand. |

## Fictional Presets

| Preset | Purpose |
| --- | --- |
| `balanced` | Marketplace (1% floor), `0.250000` mock USDC/req, `120` req/day, `30` days — profitable baseline (`break-even: 0.003447 USDC`). |
| `zero_load` | `0` req/day with `24.00 h/day` idle standby at `40 W` — demonstrates pure idle electricity loss and undefined break-even. |
| `micro_order` | `0.000050` mock USDC/req (`50 µUSDC`) — demonstrates per-order `floor(gross × 100 / 10000)` truncating to `0 µUSDC` fee per order (`0.00%` effective fee) and warning banner. |
| `high_power_loss` | High wattage (`650 W` busy / `90 W` idle) and `$0.32/kWh` at low price — net loss case (`break-even: 0.031353 USDC`). |
| `direct_free` | Direct route (`0%` fee) profitable example for side-by-side comparison. |

## Run Unit Tests

Requires Node.js (zero external packages; uses built-in `node:test` and `node:assert/strict`):

```bash
node --test tools/seller-economics/economics.test.js
```

Test coverage includes zero load (loss & neutral), exact contract floor fees for `0, 1, 50, 99, 100, 101, 199, 200 µUSDC`, multi-order non-merged truncation, invalid input rejection, loss & exact break-even boundary invariants (single- and multi-request), marketplace vs direct algebraic identities, large `BigInt` precision beyond `Number.MAX_SAFE_INTEGER`, negative formatting, and all built-in fictional presets.

## Files

- `economics.js` — pure `BigInt` calculation and formatting engine (UMD, works in `file://` browsers and Node.js).
- `economics.test.js` — Node.js built-in unit tests.
- `index.html`, `styles.css`, `app.js` — offline dark-theme bilingual responsive UI.
- `README.md`, `README.zh-CN.md` — bilingual documentation.
