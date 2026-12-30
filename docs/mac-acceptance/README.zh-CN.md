[English](README.md) · **简体中文**

# macOS 兼容性验收报告（`9afab84b`）

> **仅本机模拟。** 依赖与浏览器安装阶段需要一次联网下载；**全部交易、合约与浏览器验收执行均严格限定在 `127.0.0.1` 回环地址**，使用临时 Anvil 测试链、无价值模拟 USDC（`6` 位小数，整数最小单位）、一次性密钥、虚构订单和替身模型。未使用真实钱包、用户日常浏览器、真实身份、真实资产、公共网络或任何付费资源。

## 1. 基线与范围

| 项目 | 值 |
| --- | --- |
| 仓库 | `Viper-Boss/PeerCompute` |
| 验收分支 / 提交 | `claude/node-loss-limits` @ `9afab84bf4444f79b14e92ebe3e8c55257c762de` |
| 验证分支 | `ag/mac-acceptance`（自 `9afab84bf4444f79b14e92ebe3e8c55257c762de` 创建） |
| 已执行命令 | `scripts/acceptance.py --out <out-dir>`（`57 s`，退出码 `0`）及 `scripts/acceptance.py --pictures --out <pw-out-dir>`（`61 s`，退出码 `0`） |
| 结论 | **全部通过** —— `16 / 16` 场景通过，`12` 笔订单逐单核对无误，`10 / 10` 张宽窄屏截图已生成并完成目视复查 |
| 源码改动 | 无（仅更新 `docs/mac-acceptance/`；未修改任何交易、合约、浏览器脚本或配置；未提交截图或原始日志） |

## 2. 精确环境与固定版本

| 组件 | 版本 / 说明 |
| --- | --- |
| 操作系统 / 架构 | `macOS 27.3.1 (Build 26C91)` / `arm64`（Apple Silicon） |
| 宿主机 Python（仅引导隔离版 `uv`） | `Python 3.9.6`（自带 `venv` 与 `pip 21.2.4`） |
| 隔离版 `uv`（局部 venv 安装，无全局安装） | `uv==0.14.0`（`5fa93ac02 2026-12-17 aarch64-apple-darwin`） |
| 托管 Python（`UV_PYTHON_INSTALL_DIR`） | `CPython 3.15.3`（`macos-aarch64`） |
| Node.js / npm | `v26.15.0` / `11.21.3` |
| 本地测试链（`contracts/package-lock.json`） | `@foundry-rs/anvil 1.7.1`（`4072e48705af9d93e3c0f6e29e93b5e9a40caed8`）、`@foundry-rs/forge 1.7.1`、`@openzeppelin/contracts 5.6.1` |
| Python 锁文件 | `uv.lock`（通过 `uv sync --frozen --python 3.15.3` 安装 `60` 个锁定包至项目局部 `.venv/`） |
| 隔离版 Playwright（无全局安装） | `playwright@1.66.1`（经 `NODE_PATH` 解析） |
| 隔离版 Chromium（`PLAYWRIGHT_BROWSERS_PATH`） | `Chrome for Testing 161.0.8219.4`（`chromium-1260` / `chromium_headless_shell-1260`） |

**Playwright 解析方式（无需全局安装）：** `tests/acceptance_browser.cjs` 优先执行 `require("playwright")`，仅在该路径找不到时才回退到 `npm root -g`。因此通过局部隔离目录配合 `NODE_PATH` 与 `PLAYWRIGHT_BROWSERS_PATH` 即可运行 `--check` 与 `--pictures`，无需全局安装，也不会触碰用户日常浏览器配置。

## 3. 可复现命令

将 `<repo-dir>`、`<isolated-tools>`、`<pw-dir>` 与 `<out-dir>` 替换为你的本地目录。

### 阶段 A — 依赖安装（仅此阶段需联网；无全局安装）

```bash
# 1. 在全新独立目录克隆目标提交并创建验证分支
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git rev-parse HEAD   # 预期为 9afab84bf4444f79b14e92ebe3e8c55257c762de
git checkout -b ag/mac-acceptance 9afab84bf4444f79b14e92ebe3e8c55257c762de

# 2. 在隔离目录引导固定版 uv
mkdir -p <isolated-tools>/tmp <isolated-tools>/uv-python <isolated-tools>/uv-cache <isolated-tools>/npm-cache
python3 -m venv <isolated-tools>/uv-venv
<isolated-tools>/uv-venv/bin/pip install --no-cache-dir uv==0.14.0

# 3. 按锁文件在项目局部安装合约测试链与 Python 依赖
NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm ci --prefix contracts
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen --python 3.15.3

# 4. 在隔离目录安装固定版 Playwright 及配套 Chromium（用于 --pictures，非全局）
mkdir -p <pw-dir>/browsers <pw-dir>/tmp <out-dir>
NPM_CONFIG_CACHE=<isolated-tools>/npm-cache npm install --prefix <pw-dir> --no-save playwright@1.66.1
PLAYWRIGHT_BROWSERS_PATH=<pw-dir>/browsers <pw-dir>/node_modules/.bin/playwright install chromium
```

### 阶段 B — 验收执行（仅 `127.0.0.1` 回环地址）

```bash
# 5. Playwright 截图预检
NODE_PATH=<pw-dir>/node_modules PLAYWRIGHT_BROWSERS_PATH=<pw-dir>/browsers \
  node tests/acceptance_browser.cjs --check

# 6. 运行联合验收并生成宽（1280）/窄（390）脱敏截图
UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache TMPDIR=<pw-dir>/tmp \
  NODE_PATH=<pw-dir>/node_modules PLAYWRIGHT_BROWSERS_PATH=<pw-dir>/browsers \
  <isolated-tools>/uv-venv/bin/uv run --frozen --python 3.15.3 \
  python scripts/acceptance.py --pictures --out <out-dir>
```

（若不需截图，可跳过第 4–5 步与 `NODE_PATH`/`PLAYWRIGHT_BROWSERS_PATH`，直接不带 `--pictures` 运行。）

## 4. 脱敏结果

### 4.1 总览与内置核对项（两次运行结果一致）

| 核对项 | 结果（`--pictures` 运行） |
| --- | --- |
| `tests/acceptance_browser.cjs --check` | 通过（退出码 `0`） |
| `scripts/acceptance.py --pictures` 退出码 / 耗时 | `0` / `61 s`（不带 `--pictures` 基线运行：`0` / `57 s`） |
| `passed` / `error` | `true` / `null` |
| 场景数 | `16`（通过 `16`，失败 `0`） |
| 订单数 | `12`（`Settled` 7、`Rejected` 2、`Refunded` 3、无新订单场景 4） |
| `books.same_for_everybody` / `books.add_up` | `true` / `true` |
| `books.orders` / `books.orders_compared` | `12` / `12` |
| `books.fees_booked` / `books.fees_match_the_balance` | `9190` µUSDC / `true` |
| `books.nothing_left_locked` / `books.nothing_kept` | `true` / `true` |
| `books.every_order_as_the_coins_moved` / `books.own_records_agree` | `true` / `true` |
| `logs_are_clean` / `listings_are_clean` | `true` / `true` |
| `cleanup.programs_that_had_to_be_killed` | `0` |
| `cleanup.ports_still_open` | `0` |
| `cleanup.temporary_folder_removed` | `true` |

### 4.2 分场景守恒与维护费核对（模拟 USDC，括号内为整数最小单位）

全部 `16` 个场景均满足 `买家差额 + 卖家差额 + 维护费差额 = 0`。

| # | 类型 | 场景 | 订单状态 | 买家差额 | 卖家差额 | 维护费差额 | 合计 | 费率规则核对 |
| ---: | --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| 1 | `listing` | 两家挂牌，买家查看报价和费用 | 无新订单 | `0` | `0` | `0` | `0` | 无新订单 |
| 2 | `normal` | 固定价成交，买家验收 | `Settled` | `-0.250001`（`-250001`） | `+0.247501`（`+247501`） | `+0.002500`（`+2500`） | `0` | `floor(250001 × 100 / 10000) = 2500` |
| 3 | `normal` | 按量成交，双方计数一致 | `Settled` | `-0.011000`（`-11000`） | `+0.010890`（`+10890`） | `+0.000110`（`+110`） | `0` | `floor(11000 × 100 / 10000) = 110` |
| 4 | `normal` | 直连成交，不收维护费 | `Settled` | `-0.250001`（`-250001`） | `+0.250001`（`+250001`） | `0` | `0` | 直连 `= 0` |
| 5 | `seller` | 挂低价、要高价，付款前拒绝 | 无新订单 | `0` | `0` | `0` | `0` | 无新订单 |
| 6 | `seller` | 收款后不交付，到期后买家自退全款 | `Refunded` | `0` | `0` | `0` | `0` | 退款 `= 0` |
| 7 | `buyer` | 收到后不表态，验收期满卖家自动收款 | `Settled` | `-0.250001`（`-250001`） | `+0.247501`（`+247501`） | `+0.002500`（`+2500`） | `0` | `floor(250001 × 100 / 10000) = 2500` |
| 8 | `buyer` | 按量单读完再拒收，已确认的照付 | `Rejected` | `-0.011000`（`-11000`） | `+0.010890`（`+10890`） | `+0.000110`（`+110`） | `0` | `floor(11000 × 100 / 10000) = 110` |
| 9 | `buyer` | 固定价单拒收，双方各担一半 | `Rejected` | `-0.125000`（`-125000`） | `+0.123750`（`+123750`） | `+0.001250`（`+1250`） | `0` | `floor(125000 × 100 / 10000) = 1250` |
| 10 | `dispute` | 卖家申诉，买家说明并更正（不动款） | 无新订单 | `0` | `0` | `0` | `0` | 无新订单 |
| 11 | `cut` | 买家中途断线，重连后续读并付款 | `Settled` | `-0.011000`（`-11000`） | `+0.010890`（`+10890`） | `+0.000110`（`+110`） | `0` | `floor(11000 × 100 / 10000) = 110` |
| 12 | `cut` | 卖家中途断线，重启后自动退款 | `Refunded` | `0` | `0` | `0` | `0` | 退款 `= 0` |
| 13 | `refund` | 卖家无法按约定交付，马上全额退款 | `Refunded` | `0` | `0` | `0` | `0` | 退款 `= 0` |
| 14 | `kept` | 卖家账户被冻结，解冻后领回 | `Settled` | `-0.011000`（`-11000`） | `+0.010890`（`+10890`） | `+0.000110`（`+110`） | `0` | `floor(11000 × 100 / 10000) = 110` |
| 15 | `recovery` | 带未结订单升级，数据库损坏后恢复 | `Settled` | `-0.250001`（`-250001`） | `+0.247501`（`+247501`） | `+0.002500`（`+2500`） | `0` | `floor(250001 × 100 / 10000) = 2500` |
| 16 | `leaving` | 两个卖家撤牌退出，无未结订单 | 无新订单 | `0` | `0` | `0` | `0` | 无新订单 |

维护费交叉核对：`3 × 2500 + 4 × 110 + 1 × 1250 + 0（直连）= 7500 + 440 + 1250 = 9190` µUSDC（`0.009190` 模拟 USDC）。

### 4.3 全程资金守恒

| 角色 | 开始 | 结束 | 差额 |
| --- | ---: | ---: | ---: |
| 卖家甲（`alice`） | `0.000000` | `0.538562` | `+0.538562`（`+538562`） |
| 卖家乙（`bob`） | `0.000000` | `0.371251` | `+0.371251`（`+371251`） |
| 直连卖家（`direct`） | `0.000000` | `0.250001` | `+0.250001`（`+250001`） |
| 买家一（`buyer`） | `5.000000` | `3.830996` | `-1.169004`（`-1169004`） |
| 维护费账户 | `0.000000` | `0.009190` | `+0.009190`（`+9190`） |
| 买家二（`dora`） | `5.000000` | `5.000000` | `0` |
| 复核人 | `0.000000` | `0.000000` | `0` |
| 合约锁仓 | `0.000000` | `0.000000` | `0` |
| **合计** | **`10.000000`** | **`10.000000`** | **`0`** |

净流量恒等式：`买家净支出 (1,169,004) = 卖家净收入 (1,159,814) + 维护费 (9,190)`，差额 `= 0`。

### 4.4 宽（1280px）/ 窄（390px）截图审查（仅本地留存，未提交入库）

`tests/acceptance_browser.cjs` 强制校验 `scrollWidth <= innerWidth`、拦截并中止后续请求、将 `0x...` 十六进制串涂抹为 `0x……`、禁止任何私密文本/提示词/回答/说明出现、禁止页面报错以及禁止任何非 `http://127.0.0.1:` 请求（`assert.deepEqual(seen, [])`）。已对全部 `10` 张 PNG 进行本地目视审查：

| 页面 | 宽屏（`1280px`） | 窄屏（`390px`） | 脱敏与显示说明 |
| --- | --- | --- | --- |
| `market` | 通过（`352 KB`） | 通过（`296 KB`） | 买家与卖家地址均涂抹为 `0x……`；卡片、筛选栏与余额显示清晰无裁切。 |
| `orders` | 通过（`278 KB`） | 通过（`264 KB`） | 卖家与订单号均涂抹为 `0x……`；已付出 `1.169004` 与报告一致，时间线清晰。 |
| `dispute` | 通过（`328 KB`） | 通过（`315 KB`） | 全部摘要涂抹为 `0x……`；五五分账（`0.125` / `0.12375` / `0.00125`）清晰，无正文泄露。 |
| `fees` | 通过（`347 KB`） | 通过（`305 KB`） | 重建摘要与订单号均涂抹为 `0x……`；`0.00919` 账目相符，逐单均显示匹配。 |
| `seller` | 通过（`280 KB`） | 通过（`263 KB`，轻度显示备注） | 卖家地址涂抹为 `0x……`；余额 `0.538562` 与报告一致。**`390px` 轻度视觉备注：** 顶部 7 项导航栏最右侧标签「拒收与申诉」末字在右缘被轻度裁切（页面整体 `scrollWidth <= innerWidth` 仍通过）。按要求未改源码，仅如实记录。 |

所有截图及原始报告输出均仅保留在本地隔离目录，**未提交**至 git 仓库。

### 4.5 退出残留检查

- **本任务残留进程**：无（按本次独立工作目录与 Playwright 隔离目录过滤 `ps` 为空；内置检查 `cleanup.programs_that_had_to_be_killed = 0`、`cleanup.ports_still_open = 0`）。
- **临时工作目录**：`cleanup.temporary_folder_removed = true`。隔离 `TMPDIR` 中仅留存 `uv` 自身的单一锁文件（`uv-*.lock`），无任何 PeerCompute 数据、密钥或 SQLite 残留。
- **仓库工作树**：除 `docs/mac-acceptance/` 下更新的两份报告外完全干净。

## 5. 限制与未执行项

- **本任务未覆盖**：`pytest tests/test_acceptance.py tests/test_walkthrough.py`、`scripts/upgrade_nodes.py` 跨版本升级演练以及 Foundry 合约单元测试。
- **窄屏轻度显示问题**：`390px` `seller-narrow.png` 顶部导航最右标签「拒收与申诉」右缘轻度裁切（未触发 `scrollWidth <= innerWidth` 断言失败）。
- **Python 版本范围**：本次以 `uv.lock` 对应的托管 `CPython 3.15.3` 实测；其他次版本（`3.11`–`3.14`）未在本机单独复测。
- **协议 / 原型边界**（与上游 `scripts/acceptance.py` 一致）：
  - 未运行真实模型，回答来自替身程序。
  - 未评判回答质量，仅核对签名、单号、字数和摘要。
  - 执行期仅单机 `127.0.0.1` 回环地址，未验证跨网络、NAT、真实延迟或攻击流量。
  - 仅本机 Anvil 测试链模拟 USDC，未接入真实 USDC、真实钱包、公共测试网或主网。
  - 合约未经独立安全审计；本演练假设各方如实计数（虚报用量由其他测试覆盖）。
  - 未验证真实身份（World ID 仅为模拟）。
