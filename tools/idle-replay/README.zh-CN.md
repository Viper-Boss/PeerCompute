[English](README.md) · **简体中文**

# 卖家离线闲时策略预演工具（`tools/idle-replay/`）

> **仅本地合成模拟。** 使用假时钟与无副作用服务替身，直接驱动未修改的 `peercompute.idle.IdleGuard`、`IdleConfig` 与 `ProviderConfig` 预演确定性 24 小时虚构时间线。**不读取**真实设备状态、用户配置或密钥；**不签名、不挂单、不联网、不接真实订单**。

## 1. 复用与无副作用设计

- 直接复用基线（`claude/node-loss-limits` @ `9afab84bf4444f79b14e92ebe3e8c55257c762de`）的 `peercompute.idle.IdleGuard`、`idle.allow`、`idle.write_signals`、`idle.read_signals`、`idle.obstacles` 以及 `ProviderConfig.model_validate`。
- 通过确定性假时钟（`wall`、`clock`、`minute`）与临时目录（`tempfile.TemporaryDirectory()`）写入/读取合成信号和授权文件，退出后自动清理。
- 使用 `StubService` + `NoOpListingStore`（将当日变更计数固定为上限，使 `IdleGuard._spend()` 恒返回 `False`）+ `NoOpChain`（任何写入调用直接抛错），确保零链上交易、零签名。
- 仅内置预设（`--preset`）使用可信的 `scenario_name` / `description`。所有自定义 `--scenario` 文件统一匿名化为 `scenario_name: "custom"`、`description: ""`（中文终端显示“自定义场景（已匿名）”），即使伪造内置预设名也不例外。成功输出、校验错误与命令行参数错误均不回显自由文本、本地路径、堆栈或控制字符。
- 严格要求 `idle.enabled` 为 JSON 布尔 `true`（拒绝 `"false"`、`"true"`、`1`、`0`、`false`）。严格拒绝 `idle.signals_file`、未知 `idle` 键、非严格整数/布尔策略字段、非法 UTF-8/JSON、`NaN`/`Infinity`、`1e400`/`-1e400` 等溢出浮点、超过 `100` 位超长整数，并强制输出严格 RFC 8259 JSON（`allow_nan=False`）。

## 2. 严格区分：瞬时条件 vs Guard 模拟开放 vs 真实接单

| 概念 | 在本预演工具中的含义 |
| --- | --- |
| **满足瞬时条件（`instant_eligible`）** | 已模拟授权，且该秒 `idle.obstacles(...) == []`。 |
| **Guard 模拟开放（`guard_open`）** | 真实 `IdleGuard.tick()` 将服务替身置为开放（需满足 `settle_seconds` 稳定期、`pool_free()` 为真且未手动暂停）。**不代表真实成交。** |
| **真实接单 / 链上挂单** | **未模拟。** 无买家、无托管付款、无推理、无收益。 |

## 3. 复现方式

将 `<repo-dir>` 与 `<isolated-tools>` 替换为你的本地目录：

```bash
# 1. 克隆基线并新建分支
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git checkout -b ag/idle-replay 9afab84bf4444f79b14e92ebe3e8c55257c762de

# 2. 在项目局部同步锁定 Python 依赖（无需 Anvil/Node）
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen --python 3.15.3

# 3. 运行单元测试（含事件驱动与逐秒 Tick 完全等价校验）
.venv/bin/python -m unittest discover -s tools/idle-replay -p "test_*.py" -v

# 4. 运行内置虚构预设（简明中文输出或脱敏 JSON）
.venv/bin/python tools/idle-replay/replay.py --list-presets
.venv/bin/python tools/idle-replay/replay.py --preset typical-overnight
.venv/bin/python tools/idle-replay/replay.py --preset typical-overnight --json
.venv/bin/python tools/idle-replay/replay.py --preset consent-missing --json
.venv/bin/python tools/idle-replay/replay.py --preset manual-pause-or-pool --json
```

## 4. 内置预设与实测结果

| 预设 | 总时长 | 满足瞬时条件 | Guard 模拟开放 | Guard 暂停 | 等待稳定期 | 满足但被拦截 | 切换次数（开/关） | 守恒校验 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `typical-overnight` | `86400s` | `25506s`（`07:05:06`） | `25206s`（`07:00:06`） | `61194s`（`16:59:54`） | `300s` | `0s` | `9`（`5 / 4`） | 通过（差额 `0s`） |
| `consent-missing` | `86400s` | `0s` | `0s` | `86400s` | `0s` | `0s` | `0`（`0 / 0`） | 通过（差额 `0s`） |
| `manual-pause-or-pool` | `86400s` | `86400s` | `72000s` | `14400s` | `60s` | `14340s` | `1`（`1 / 0`） | 通过（差额 `0s`） |

`typical-overnight`（`hours = ["22:00-07:00"]`、`min_idle_seconds = 600`、`max_power_w = 200`、`max_temperature_c = 70`、`margin_percent = 10`、`settle_seconds = 60`、`signal_timeout = 5`）覆盖：
- 跨午夜时段（`07:00` 暂停、`22:00` 开始稳定期、`22:01` 重新模拟开放）。
- 功耗/温度阈值抖动与回差（`190W/66°C` 已开时保持开放，峰值关闭后再遇同值仍保持暂停）。
- 信号过期精确边界（`04:00:00` 停止更新 → `04:00:06` 准时关闭）。
- 信号缺失（`04:15`）与恢复（`04:30` → `04:31`）。
- 本机突然变忙（`05:30`：`owner_active` + `other_jobs`）及连续空闲等待（`06:00`–`06:10` + `06:10`–`06:11` 稳定期）。

**单元测试**：`.venv/bin/python -m unittest discover -s tools/idle-replay -p "test_*.py" -v` → **`10 / 10` 通过**（含事件驱动与逐秒 `IdleGuard.tick()` 完全等价校验、预设名防伪造、自定义成功/失败隐私哨兵与控制字符零泄露、严格 `idle.enabled === true` 及 `1e400`/非有限数拒绝）。

## 5. 未覆盖策略与限制

- **链上挂牌生命周期未模拟**：`listing_lifetime`、`withdraw_after`、`min_change_interval`、`max_changes_per_day` 已被无副作用替身屏蔽，不发交易也不计入链上次数。
- **无真实设备监测**：显卡显存、功耗、温度、空闲时长和机主活跃状态全部来自合成数据。
- **无签名、付款与真实流量**：“Guard 模拟开放”仅表示策略允许接单，不代表真实订单或收益。
- **其他策略模块未纳入**：不含多机 `[fleet]` 法定人数、动态定价规则及单笔损失限额校验。
- **既有代码行为说明**：与真实 `peercompute.idle.IdleGuard.tick()` 一致，`pool_free()` 与 `open_for_guard()`（手动暂停）仅在“关→开”转换时检查，因此 `manual-pause-or-pool` 预设将共享硬件忙与手动暂停放在关闭态起始处验证。
