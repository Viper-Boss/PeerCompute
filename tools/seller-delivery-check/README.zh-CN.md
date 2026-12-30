[English](README.md) · **简体中文**

# 卖家并行交付验收工具（`tools/seller-delivery-check/`）

> **仅本地合成验收。** 在临时回环 Anvil 测试链（`127.0.0.1`）、虚构钱包与模拟 USDC 上直接驱动未修改的 `ProviderService`、`Streams` 与 `Chain`；不修改任何交易逻辑，不伪造错误，不使用自动重试或 sweeper 补偿掩盖失败，不触碰真实链、资产、身份或用户配置。

## 1. 目的与基线

- **基线**：`claude/retry-unknown`（#40）@ `657fe6776006ea20e150409dd581157692b6cf68`（该版本在同账户跨合约间共享 `Chain._numbering` 锁）。
- **背景**：#42、#44 基于 #39（`9afab84b`）的两次 CI 均出现 `tests/test_node_loss_limits.py::test_trade_says_that_it_does_not_know` 在 fixed 与 by-use 并发交付时卖家报 `chain_unavailable`（`nonce too low`）。
- 本独立工具核验同一卖家钱包并发交付固定价与按量订单时：
  1. 每笔订单仅推理一次（`fixed_runs == 1`、`stream_runs == 1`）。
  2. 无额外付款（每轮 `funded_events == 2`）。
  3. 完整交付并结算，且无 `delivery_not_committed` / `delivery_pending` 告警。
  4. 买家净支出、卖家净收入、逐单手续费（市场 `floor(gross * 100 / 10_000)`，直连 `0`）与托管余额 `0` 精确守恒。
  5. 任何拒绝、告警、额外推理/付款或账目不平均判失败并返回非零退出码（`1`）。

## 2. 验收模式

| CLI `--mode` | 内部名称 | 同步方式 |
| --- | --- | --- |
| `serial` | `serial_control` | `serial_control` | 先完成固定价订单，再执行按量订单（`backend_sync.required = false`）。 |
| `natural` | `natural_parallel` | `natural_parallel` | 普通并行：仅在 HTTP 业务入口（`POST /v0/inference` 与 `POST /v0/metered/start`）使用 `threading.Barrier(2)`，无后端屏障（`backend_sync.required = false`）。 |
| `stress` | `synthetic_barrier_stress` | `synthetic_stress` | 合成压力：除入口 `Barrier(2)` 外，通过 `_SyncEvidence` 逐轮显式记录双方实际到达并成功通过后端屏障（不同参与者编号 `{0, 1}` 且无破损/超时，`backend_sync.required = true`）。破损、超时、未到齐或状态未知即使订单已到账也必判失败并整体退出 `1`。 |

## 3. 复现方式

将 `<repo-dir>` 与 `<isolated-tools>` 替换为你的本地目录：

```bash
git clone --branch claude/retry-unknown --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git checkout -b ag/seller-delivery-check 657fe6776006ea20e150409dd581157692b6cf68

NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm ci --prefix contracts
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen --python 3.15.3

# 有界复跑原 CI 用例（3 次）
for i in 1 2 3; do
  PATH="$PWD/contracts/node_modules/.bin:$PATH" .venv/bin/pytest \
    tests/test_node_loss_limits.py -k test_trade_says_that_it_does_not_know -v
done

# 运行独立卖家并行交付验收（中文摘要或脱敏严格 JSON）
PATH="$PWD/contracts/node_modules/.bin:$PATH" .venv/bin/python tools/seller-delivery-check/check_delivery.py --mode all --way both --rounds 2
PATH="$PWD/contracts/node_modules/.bin:$PATH" .venv/bin/python tools/seller-delivery-check/check_delivery.py --mode all --way both --rounds 2 --json

# 运行验收工具自身测试
PATH="$PWD/contracts/node_modules/.bin:$PATH" .venv/bin/python -m unittest discover -s tools/seller-delivery-check -p "test_*.py" -v
```

## 4. `657fe677` 实测汇总（macOS `arm64`、CPython `3.15.3`）

- **原用例复跑**（`test_trade_says_that_it_does_not_know` 连续 3 次）：**`3 / 3` 通过**（`7.44s`、`7.42s`、`7.43s`）。
- **独立验收工具**（`--mode all --way both --rounds 2 --json`，退出码 `0`）：
  - 固定价 `250_001`（市场手续费 `2_500`、净得 `247_501`）+ 按量 `(5*100_003 + 7*400_033)//1000 = 2_900`（市场手续费 `29`、净得 `2_871`）→ 每轮合计 `252_901`，两轮 `505_802`。

| 模式 | 通道 | 通过/轮数 | 后端同步核验 | 仅推理一次 | 无额外付款 | 告警（`not_committed`, `pending`） | 买家净支出 | 卖家净收入 | 手续费（预期） | 托管余额 | 守恒 |
| --- | --- | ---: | --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| `serial_control` | `market` | `2/2` | 不适用（`required=false`） | `True` | `True` | `(0, 0)` | `505802` | `500744` | `5058 (5058)` | `0` | `True` |
| `natural_parallel` | `market` | `2/2` | 不适用（`required=false`） | `True` | `True` | `(0, 0)` | `505802` | `500744` | `5058 (5058)` | `0` | `True` |
| `synthetic_barrier_stress` | `market` | `2/2` | **`2/2`（`synchronized`）** | `True` | `True` | `(0, 0)` | `505802` | `500744` | `5058 (5058)` | `0` | `True` |
| `serial_control` | `direct` | `2/2` | 不适用（`required=false`） | `True` | `True` | `(0, 0)` | `505802` | `505802` | `0 (0)` | `0` | `True` |
| `natural_parallel` | `direct` | `2/2` | 不适用（`required=false`） | `True` | `True` | `(0, 0)` | `505802` | `505802` | `0 (0)` | `0` | `True` |
| `synthetic_barrier_stress` | `direct` | `2/2` | **`2/2`（`synchronized`）** | `True` | `True` | `(0, 0)` | `505802` | `505802` | `0 (0)` | `0` | `True` |

- **工具自身测试**：普通 Python（`9.231s`）与 `python -O`（`9.393s`）均 **`7 / 7` 通过**，覆盖零 `assert` AST 检查、串行守恒、脱敏与退出码契约、模拟失败必非零退出、全部同步异常状态即使已结算也判失败、主动中断后端同步快速反例（退出 `1`、无挂起、`backend_sync_broken`、脱敏 JSON）、以及非法参数脱敏拒绝；无残留 `anvil` 或 `check_delivery` 进程。

## 5. 脱敏与限制

- 仅输出脱敏聚合汇总：不含地址、签名、订单号、交易哈希、逐单原始记录、密钥、原始日志或本地路径。
- 仅在 macOS `arm64` + Python `3.15.3` + 本地 Anvil 自动出块下实测；未覆盖 Windows Python `3.12` CI 调度、真实网络 RPC / 交易池延迟、或 `staged`（分步确认）/ `node_market` 组合。
- 不替代 #40 / #42 / #44 上的完整 CI 或钱包产品修复评审。
