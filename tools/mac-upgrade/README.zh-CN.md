[English](README.md) · **简体中文**

# macOS 旧订单升级与回退验收报告（`709e59c` ↔ `9afab84b`）

> **仅本机模拟。** 全部流程仅在 `127.0.0.1` 回环地址上运行，使用临时 Anvil 测试链、虚构订单、无价值模拟 USDC（`6` 位小数，整数最小单位）、一次性密钥和替身模型。未使用真实身份、真实钱包、真实资产或任何付费资源。

## 1. 基线与环境

| 项目 | 值 |
| --- | --- |
| 仓库 | `Viper-Boss/PeerCompute` |
| 目标分支 / 提交 | `claude/node-loss-limits` @ `9afab84bf4444f79b14e92ebe3e8c55257c762de` |
| 验证分支 | `ag/mac-upgrade`（自 `9afab84bf4444f79b14e92ebe3e8c55257c762de` 创建） |
| 实跑旧版 | `709e59c`（`709e59c07e2efee70b3949acca8ecd57daf9e99c`，`scripts/upgrade_nodes.py` 默认值） |
| 系统 / 架构 | `macOS 27.3.1 (Build 26C91)` / `arm64`（Apple Silicon） |
| 隔离工具链（无全局安装） | `uv 0.14.0 (5fa93ac02 2026-12-17 aarch64-apple-darwin)`、托管 `CPython 3.15.3`、宿主机 `Python 3.9.6`（交叉跑检查器测试） |
| Node.js / npm | `v26.15.0` / `11.21.3` |
| 本地测试链（`contracts/package-lock.json`） | `@foundry-rs/anvil 1.7.1`、`@foundry-rs/forge 1.7.1`、`@openzeppelin/contracts 5.6.1` |
| 结论 | **全部通过** —— `scripts/upgrade_nodes.py` 退出码 `0`，耗时 `45 s`（stderr `0` 字节），`5 / 5` 场景、`63 / 63` 检查项全通过，`check_upgrade_report.py` 校验 `0` 错误 |

## 2. 现有检查缺口（不重复造轮子）

- **上游已有覆盖**：
  - `tests/test_upgrade.py`（22 个单测/集成测试，覆盖备份、各步骤中断恢复、跨市场拒绝、损坏恢复、未结按量单拒绝回退及部署文件格式兼容）。
  - `scripts/upgrade_nodes.py`（通过 `git archive` 取出历史真实旧程序进行多进程实跑）。
- **缺口**：`tests/test_upgrade_nodes.py` 仅断言 `report["passed"]`，不会独立复核 JSON 报告中的四种买卖组合、重复付款/重复结算防线、精确整数守恒、合约锁仓清零以及日志/清理状态（若某项缺失或顶层 `passed` 被伪造，单看布尔值无法发现）。
- **`tools/mac-upgrade/` 新增**：
  - [check_upgrade_report.py](check_upgrade_report.py) — 零依赖纯标准库检查器：
    - 独立校验 5 个场景名与顺序、63+ 必需严格 `True` 检查项、精确 `payments == inferences`、纯整数零和 `balance_changes`（对齐 `price` 与 1% 向下取整规则）、`contracts == 0` 与 `logs_are_clean`。
    - 在字典/集合查询**前**先验证类型，确保 `earlier_version` 或场景 `name` 为数组/对象时不会崩溃。
    - `cleanup` 逐键严格区分布尔、整数与浮点（`programs_that_had_to_be_killed` / `ports_still_open` 必须为严格 `int` `0`，`temporary_folder_removed` 必须为严格 `bool` `True`；拒绝 `False`/`0.0`/`1`/`1.0`、缺键、多键或非对象）。
    - 脱敏读取与解析：遇到文件不存在/不可读、非法 UTF-8、无效 JSON、非有限常量（`NaN`/`Infinity`）或超过 `100` 位超长整数时，`--json` 输出结构化 `{"ok": false, "errors": [...], "summary": {}}` 并返回退出码 `1`，不输出堆栈、原始私有值或本地路径。
  - [test_check_upgrade_report.py](test_check_upgrade_report.py) — 12 个 `unittest` 用例（覆盖 API 与 CLI），验证两版正常报告仍通过，以及以下合成反例均返回退出码 `1`：漏组合、伪造 `passed: true` 但子项为 `false`、缺场景、重复付款/中断重跑、错误总额、非零锁仓、浮点/布尔差额、不可哈希 `earlier_version`/场景 `name`、`cleanup` 类型混淆、私有哨兵值防泄露、文件缺失、非法 UTF-8、无效 JSON、`NaN`、5,000 位超长整数、脏日志及版本不匹配。

## 3. 可复现命令

将 `<repo-dir>`、`<isolated-tools>`、`<scratch-dir>` 与 `<out-dir>` 替换为你的本地目录：

```bash
# 1. 带完整分支历史克隆，确保 git archive 709e59c 可用
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git rev-parse HEAD      # 9afab84bf4444f79b14e92ebe3e8c55257c762de
git rev-parse 709e59c   # 709e59c07e2efee70b3949acca8ecd57daf9e99c
git checkout -b ag/mac-upgrade 9afab84bf4444f79b14e92ebe3e8c55257c762de

# 2. 在项目局部安装锁定依赖（复用已有隔离 uv 与缓存）
NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm ci --prefix contracts
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen

# 3. 运行检查器单元测试（纯标准库，宿主机 Python 3.9+ 与 venv Python 3.15 均可）
python3 -m unittest discover -s tools/mac-upgrade -p "test_*.py" -v
.venv/bin/python -m unittest discover -s tools/mac-upgrade -p "test_*.py" -v

# 4. 实跑升级与回退演练（默认旧版 709e59c）
mkdir -p <scratch-dir>/tmp <out-dir>
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache TMPDIR=<scratch-dir>/tmp \
  <isolated-tools>/uv-venv/bin/uv run --frozen python scripts/upgrade_nodes.py \
  > <out-dir>/upgrade.709e59c.json 2> <out-dir>/upgrade.709e59c.stderr.log

# 5. 使用独立检查器复核实跑 JSON 报告
.venv/bin/python tools/mac-upgrade/check_upgrade_report.py <out-dir>/upgrade.709e59c.json --expected-old 709e59c --json
```

## 4. 脱敏实测结果（`709e59c`）

### 4.1 分场景汇总（`price = 250000` µUSDC，`fee_percent = 1`，`BY_USE = 11000` µUSDC）

| # | 场景 | 结果 | 付款 | 推理 | 检查项 | 耗时 | 余额变化（µUSDC） | 零和校验 |
| ---: | --- | --- | ---: | ---: | ---: | ---: | --- | ---: |
| 1 | `four pairs, fixed price` | 通过 | `7` | `7` | `14 / 14` | `3.2 s` | `old-buyer: -1000000`, `new-buyer: -750000`, `old-seller: +247500`, `new-seller: +495000`, `old-direct: +500000`, `new-direct: +500000`, `maintenance: +7500` | `0` |
| 2 | `versions and paying by use` | 通过 | `1` | `1` | `13 / 13` | `3.2 s` | `new-buyer: -11000`, `new-seller: +10890`, `maintenance: +110` | `0` |
| 3 | `upgrade with open orders` | 通过 | `5` | `5` | `17 / 17` | `14.0 s` | `old-buyer: -875000`, `old-seller: +866250`, `maintenance: +8750` | `0` |
| 4 | `back to the earlier version` | 通过 | `2` | `2` | `10 / 10` | `12.1 s` | `new-buyer: -261000`, `old-seller: +258390`, `maintenance: +2610` | `0` |
| 5 | `forward again` | 通过 | `0` | `0` | `9 / 9` | `1.9 s` | `{}`（无重复付款 / 无重复执行） | `0` |

### 4.2 关键行为证据

- **四种买卖组合（`old`/`new` × `direct`/`market`）**：
  - 直连固定价：4 种组合全部成交，维护费均为 `0`（`old-direct +500000`、`new-direct +500000`）。
  - 市场固定价：`old-buyer × old-seller`、`old-buyer × new-seller`、`new-buyer × new-seller` 全部成交，每单 1% 维护费 `2500` µUSDC；`new-buyer × old-seller`（`709e59c` 不支持付款前预留名额）按协议在付款前明确拒绝（`"this buyer pays no market seller that cannot keep a slot": true`）。
- **带未完成订单迁移与中断恢复**：`old-seller` 与 `old-buyer` 携带 `quoted`、`paid`、`running`、`delivered`、`rejected` 订单迁移；5 个迁移步骤后逐一强制终止并续跑通过；二次运行幂等无变化；被中断的 `running` 订单全额退款不重跑；`paid`/`quoted`/`delivered` 正常结算、`rejected` 五五分账；锁仓归零。
- **回退与再升级**：存在未结按量单时拒绝回退且不写出旧格式部署文件；结清后成功退回真实 `709e59c` 程序，买卖双方旧版均可读取升级期间订单，并用旧版完成新成交；再次启动新版自动接管完成迁移，每单仅付款一次（`forward again` 为 `0` 付款、`0` 推理、`{}` 余额变动）。
- **全程资金守恒**：
  - 买家净支出：`2,897,000` µUSDC（`old-buyer: -1,875,000`、`new-buyer: -1,022,000`）
  - 卖家净收入：`2,878,030` µUSDC（`old-seller: +1,372,140`、`new-seller: +505,890`、`old-direct: +500,000`、`new-direct: +500,000`）
  - 维护费：`18,970` µUSDC（`7500 + 110 + 8750 + 2610`）
  - 守恒差额：`2,897,000 - (2,878,030 + 18,970) = 0`；总付款 `15`、总推理 `15`；合约锁仓 `0`。
- **日志卫生与退出残留**：
  - `logs_are_clean: true`
  - `cleanup`：`programs_that_had_to_be_killed: 0`、`ports_still_open: 0`、`temporary_folder_removed: true`
  - 按本次独立工作目录过滤 `ps` 为空（无残留进程）；隔离 `TMPDIR` 仅留存 `uv` 自身的单一锁文件（`uv-*.lock`）；仓库工作树干净。

### 4.3 证据区分：本次实跑 vs 历史样本 vs 合成反例

- **本次 macOS 实跑**：`scripts/upgrade_nodes.py` 默认旧版 `709e59c` 对 `9afab84b`（在 `macOS 27.3.1 arm64` 实跑，退出码 `0`，耗时 `45 s`，经加固后 `check_upgrade_report.py` 复核：`ok: true`、`errors: []`、`payments=15`、`buyer_spend=2897000`、`seller_net=2878030`、`maintenance=18970`、`diff=0`）。
- **上游历史样本（仅只读校验，本次未实跑）**：
  - `docs/results/upgrade.709e59c.json`：通过（`payments=15`、`buyer_spend=2897000`、`seller_net=2878030`、`maintenance=18970`、`diff=0`）
  - `docs/results/upgrade.af4d387.json`：通过（`payments=17`、`buyer_spend=3397000`、`seller_net=3373030`、`maintenance=23970`、`diff=0`）
- **合成反例与 API/CLI 单元测试**：`tools/mac-upgrade/test_check_upgrade_report.py` 在宿主机 `Python 3.9.6`（`0.166 s`）与 venv `CPython 3.15.3`（`0.157 s`）均为 **`12 / 12` 通过**。

## 5. 局限与未执行项

- **本次仅实跑默认旧版 `709e59c`**：未在本机实跑 `--old af4d387`（仅用检查器只读校验了仓库内已有的 `docs/results/upgrade.af4d387.json`）。
- **未执行 `pytest tests/test_upgrade.py` 与 `pytest tests/test_upgrade_nodes.py`**：本任务仅聚焦实跑默认升级演练及补充结果检查器。
- **原型边界**：仅单机 `127.0.0.1` 回环地址、临时 Anvil 链、模拟 USDC、替身模型、未经独立审计合约，无真实身份或真实网络对抗测试。
- **检查器边界**：`check_upgrade_report.py` 仅校验 `scripts/upgrade_nodes.py` 输出的 JSON 报告结构与不变量，不替代链上状态核查与真实多进程演练。
