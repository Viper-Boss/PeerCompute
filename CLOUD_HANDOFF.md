# PeerCompute 云端开发与验收计划

**2027-01-01 · 第一阶段目标是交付一个可在干净环境复现的模拟交易版本。** 买家能看懂报价、预算和退出代价，卖家能确认收款和交付义务。双方遇到断线、超时和争议，都能用同一笔订单对账。

> **从这里开始**　云端选 `Viper-Boss/PeerCompute` 的 **`codex/cloud-handoff-plan`** 分支。它以 [#127](https://github.com/Viper-Boss/PeerCompute/pull/127) 为底，携带交易代码和本文，尚不含 [#126](https://github.com/Viper-Boss/PeerCompute/pull/126) 的测试修复。无需连接作者的电脑、浏览器、NAS 或其他助理。若只看见旧版 README，请先核对分支。

[首次执行](#start) · [分支关系](#branches) · [云端环境](#setup) · [本轮任务](#tasks) · [长期路线](#roadmap) · [交付模板](#handoff)

<a id="start"></a>
## 1. 给云端 Codex 的第一条任务

复制下面这段即可开始。后续任务沿用上一轮已推送的工作分支或它的后继分支。

> 读取仓库根目录 CLOUD_HANDOFF.md，先核对当前提交、未提交改动和已有 PR，按 A0、A1 完成两份修复的联合验证。从当前交接分支创建独立工作分支，保留历史，不修改原分支。跑定向回归，提交最小变更，向交接分支发一个 PR，附真实命令、结果、失败原因或待查项及下一个任务编号。若无发布权限，留下可审阅的提交和 PR 草稿。只有 Linux 时不要宣称 Windows 已过。可以并行处理不依赖 Windows 的 B1、C1，分别交付。只用本机回环模拟、虚构数据、一次性模拟钱包和测试币，不接入真实网络资产、身份或付费服务。不合并、不部署、不强推、不推 main。

**每轮开始**先看已有交付和最新提交。先复现再修改，已通过的场景只补缺失的证据。同一文件只有一个写入者。把等待远端检查的任务标成“待 CI”，允许另一个独立任务继续。任务结束时推送本轮明确审阅过的文件，下一轮凭分支、提交和 PR 就能恢复。

<a id="branches"></a>
## 2. 为什么必须从这个分支开始

以下为交接时的 GitHub 快照。每行的结果只对应当时的提交。仓库有多层依赖和并行 PR，编号相邻不保证继承关系。

| 位置 | 提交 | 直接基线 | 本轮看到的结果 |
|---|---|---|---|
| [main](https://github.com/Viper-Boss/PeerCompute/commit/d1fac69c214705de9ebfaf680a4433df4cde9fef) | `d1fac69c` | 已合并 #17 | 保留中英文首页、语言导航和三张图 |
| [#123](https://github.com/Viper-Boss/PeerCompute/pull/123) | `93cd6468` | #122 | 10/10 通过，付款待核实保护 |
| [#124](https://github.com/Viper-Boss/PeerCompute/pull/124) | `4beebece` | #123 | 7 过 3 败，双窗口、余额、原单、模拟链 |
| [#125](https://github.com/Viper-Boss/PeerCompute/pull/125) | `76980424` | #124 | 5 过 5 败，闲时、争议、收益与断线 |
| [#126](https://github.com/Viper-Boss/PeerCompute/pull/126/files) | `938e5312` | #124 | 10/10 通过，仅修复两份测试 |
| [#127](https://github.com/Viper-Boss/PeerCompute/pull/127/files) | `e53da4fe` | #125 | [6 过、3 败、1 超时取消](https://github.com/Viper-Boss/PeerCompute/actions/runs/53075150288)，高文件描述符修复 |

```mermaid
flowchart LR
    S["#123"] --> A["#124 付款"]
    A --> B["#125 交易与闲时"]
    A --> C["#126 测试修正"]
    B --> D["#127 连接处理"]
    D --> H["交接分支"]
    H --> I["A0 联合验证分支"]
    C -. "只引入这次修正" .-> I
    I --> W["A1 Windows"]
    I --> U["B 买家页面"]
    I --> L["C 结算与对账"]
    W --> G["D 联合验收"]
    U --> G
    L --> G
```

**证据边界**　#127 的三组失败日志均出现 `test_accept_again.py` 的两个故障参数。Windows 第 3 组超时另查。此前在临时 Linux 副本叠加 #126 的执行者报告定向 11/11 通过，还做过单笔代结、退款和重启演练。临时驱动不在仓库，云端须把关键用例变成可重复测试。没有联合版本的全平台通过记录，也没有真实资金或公网验收。

<a id="setup"></a>
## 3. 启动与环境检查

推荐 Linux、Node.js 22、uv 0.11.32、Python 3.13。完整矩阵见 [CI](.github/workflows/ci.yml)。在云端环境准备阶段装锁定依赖、准备 Solidity 编译器和浏览器，执行阶段只访问回环测试服务。不要复制工作站环境、个人配置、密钥、原始日志或历史订单。

```bash
git status --short --branch
git rev-parse HEAD
git rev-parse --is-shallow-repository
git log -5 --oneline
node --version
uv --version
export UV_PYTHON=3.13
npm ci --prefix contracts
uv sync --locked
npm run build --prefix contracts
npm test --prefix contracts
uv run --locked python scripts/sync_artifacts.py --check
```

- 确认存在 [交易页面](src/peercompute/web/stream.js)、[验收程序](scripts/acceptance.py) 和 [浏览器测试](scripts/browser_acceptance.py)。升级演练还需要 `709e59c` 和 `af4d387` 两个旧提交，分别用 `git cat-file -t 709e59c` 和 `git cat-file -t af4d387` 检查。缺历史则在准备阶段取完整历史，先做不依赖旧版的任务。
- 浏览器需要 Node 版 Playwright 及配套 Chromium，环境已有时通过 `NODE_PATH` 指向其 node_modules。缺浏览器就记录阻塞，先跑 Node 与接口测试。不要把退出码 2、跳过、收集到 0 项或被取消记为成功。
- 只使用本地 Anvil、链 ID 31337、测试币和测试程序创建的一次性钱包。环境缺依赖时列出缺少的程序、版本与失败步骤，保留可重跑命令，不切换到公网 RPC。

<a id="tasks"></a>
## 4. 第一轮到候选版本的执行队列

### A0 · 把两份修复放到同一次检查里

1. 在交接分支的干净副本上建立工作分支，如 `codex/cloud-ci-combined`。云端已创建独立任务分支时直接沿用。检查最新 PR，已有同等修复就验证并引用，避免重复提交。
2. 历史完整时用 `git merge-base --is-ancestor e53da4fe HEAD` 核对基线。能访问 origin 时按下列方式取 #126。逐步检查，编号或文件不符先比对新差异。

```bash
git fetch --no-tags origin refs/pull/126/head
git rev-parse FETCH_HEAD
git diff --stat FETCH_HEAD^ FETCH_HEAD
# 仅当哈希匹配、两份测试尚未修复、工作区干净时执行
git cherry-pick -x 938e53127e9add39ed647489555698861971fba8
git diff --check HEAD^ HEAD
```

3. 仅有分支快照且无法取对象时，先核对这两份文件。可按下述行为补等价测试修复，PR 标明独立实现并在可访问上游时对照。不要为了通过测试改付款逻辑。
   - [test_accept_again.py](tests/test_accept_again.py) 在 `reconcile.write_private` 写入目标 `accepted-orders.json` 的调用期间注入打开失败和磁盘满，跟踪相应文件描述符，退出时清除标记。随机临时文件名不影响注入。验证两种错误确实触发且恢复后不会重复处理。
   - [test_recovery.py](tests/test_recovery.py) 等收到门限 20 个字符再用专用异常中断，保留有限超时和已签进度断言。去掉固定等待两秒和吞掉全部异常的做法。

```bash
uv run --locked pytest -ra --durations=15 tests/test_accept_again.py tests/test_recovery.py tests/test_line_disconnect.py
```

4. 在 Linux 单独复测超过 1024 个描述符的情形。记录进程软上限，确保测试服务实际使用的描述符超过 1024，在 `finally` 关闭占位文件。补常规、慢请求、断线、连接回收和不支持该选择器时的回退覆盖。不要为复现永久修改系统限制。

**通过条件**　新 PR 对交接分支只显示预期差异，故障注入能证明自己被触发，慢启动不会制造假失败，断线测试无遗留端口或进程。把 Linux 和 Windows 的结果分列。

### A1 · 查清 Windows 3/6 超时

对照 [#125 同组成功记录](https://github.com/Viper-Boss/PeerCompute/actions/runs/53068897822/job/164331499454) 与 [#127 超时记录](https://github.com/Viper-Boss/PeerCompute/actions/runs/53075150288/job/164351621663)。前者耗时约 50 分钟，后者触及 60 分钟上限。此前该分组不含 #126 所改文件，当前测试文件按排序取模，新增文件后必须重新计算。

```bash
# 在相同 Windows 2025、Python 3.12、Git Bash 环境，对两个提交分别执行
export UV_PYTHON=3.12
uv run --locked pytest -vv --durations=0 tests/test_retry_nodes.py
ls tests/test_*.py | awk 'NR % 6 == 3'
uv run --locked pytest -vv -ra --durations=30 $(ls tests/test_*.py | awk 'NR % 6 == 3')
```

- 先看每例开始、结束、超时、子进程退出时间。区分单例卡死、清理等待、运行器波动与分组失衡。`test_retry_nodes.py` 只是排查入口。若只能用 Linux，保留诊断命令和等待 Windows 的状态。
- 若确认是分组过重，按历史耗时重分并证明测试清单无重复、无遗漏。若是单例卡住，用可控时钟或明确就绪事件，保留失败信号。不要删断言或只加长超时。目标为问题组连续两次通过，再核对同一提交的全部 10 组。

### B1 · 已结算的订单不再显示过期付款操作

**复现**　买家打开已交付的按量单，切到后台。卖家或第三方在到期后触发结算，买家回到原页面。此前接口已显示结算，静态审查发现旧按钮可能留在页面。尚缺浏览器复现。

1. 在 [stream.js](src/peercompute/web/stream.js) 查 `decide`、`loadStreamList`、`listTurns` 和 `loadState`。恢复可见时，仅对需要核对的订单发一次只读请求，合并重复刷新，遵守离线状态。终态清掉付款和拒收操作，更新账单及余额。
2. 处理 `409 not_now` 与已完成提示。刷新失败时保留“状态待核实”和“查询原单”，不自动重放 POST。旧响应或旧错误迟到不得覆盖新状态。没有证据时不猜是谁触发了结算。
3. 用 [现有页面测试](tests/test_streams_overlap.cjs) 模拟隐藏、恢复、先发后到和错误回包。验证隐藏时零请求、恢复只查一次、终态切换不重复请求、没有额外签名。另测两个窗口始终可见及确认框已打开时的最终复核，避免依赖切换事件。

```bash
uv run --locked pytest -ra tests/test_streams_overlap.py tests/test_balance_overlap.py tests/test_quote_back.py tests/test_payment_states.py
```

### B2 · 双窗口、丢回包和跨页账单

用两个窗口共享同一模拟钱包。第二个窗口先开确认框，第一个窗口支付后丢回包，第二个窗口按回车。记录钱包弹窗、付款请求、链上交易、实际扣款和订单号。对照“请求从未送达”和“已锁款但本机没收到结果”。报价过期、列表为空或本机文件缺失都不能单独作为重新付款许可。

**验收**　同一意图最多一次有效锁款，刷新、重开和查询原单不再弹签名。两笔不同订单各 250000，其中一笔同时见于两处记录，合计 500000。覆盖直连与市场混合账单、余额跨页刷新、断链只读、恢复联网。数据不全显示未知并说明如何核实。参考 [付款状态](docs/payment-states.zh-CN.md) 和 [买家账单](docs/buyer-bill.zh-CN.md)。

### C1 · 直连按量到期结算，补缺失的自动回归

从 [卖家自动结算](tests/test_reliability.py)、[三类合约敞口](tests/test_exposure.py)、[分段订单](tests/test_staged.py) 与 [合约支付](contracts/test/Payouts.t.sol) 找可复用夹具。直连固定价已有覆盖，首个新增场景应为**直连按量卖家后台自动代结**。买家大厅使用市场合约，直连用命令行、账单和逐单记录核对。

1. 本地卖家交付，买家读完未确认。到期前拒绝提前领取。到期后由正常后台轮询触发，测试主体不代调 `sweep()`。断言卖家取得全部应付成交额，维护费为 0，余款回买家，重复轮询不再转账。
2. 再做卖家离线、第三方代触发和卖家重启。第三方不能改收款人，重启后订单同步且没有第二笔结算。单列模拟网络费，避免混进测试币账单。
3. 以相同输入跑市场单对照。市场按协议收 1%，直连免平台费。分别验证零成交、部分交付、最小单位取整和全退款。保留原有订单使用的费率版本。

### C2 · 金额、并发与争议

以下是此前单次模拟结果，单位为测试币最小单位。用作回归样例，实际测试还要从订单条款独立计算预期值。

| 场景 | 锁款 | 成交 | 卖家净得 | 维护费 | 退买家 |
|---|---:|---:|---:|---:|---:|
| 市场，部分交付后主动确认 | 40500 | 16500 | 16335 | 165 | 24000 |
| 市场，到期代结 | 42200 | 11000 | 10890 | 110 | 31200 |
| 同第二行条款的直连对照，待测 | 42200 | 11000 | 11000 | 0 | 31200 |

- 正常结清时，锁款等于卖家净得、维护费与买家退款之和，托管余款为零。如有转账失败，区分实付与待领，只计一次，恢复后仅原收款人受益。每例核对余额差、事件、转账次数、争议数和本地账单，不能仅比较最终余额。
- 分别控制确认先到、代结先到、同一时间、连续点击和中途重启。已代结后再确认不得二次扣款，再拒收不能新增争议。买家及时拒收时按原协议处理，已确认部分受保护。让“已确认量”和“卖家申报量”不同，避免两个分支金额碰巧一样。
- 对争议材料重试、错误订单混入、重复导出、迟到更正、暂停转账及恢复补领分别验收。保留原始裁决和更正的关联，按最终有效结果计分。详见 [逐单对账](docs/usdc-settlement.zh-CN.md)、[按量争议](docs/metered-disputes.zh-CN.md)。

### D · 联合验收与发布候选

把通过评审的 A、B、C 变更放到一条独立候选分支上，记录确切提交与依赖。检查旧 PR 哪些已被覆盖、哪些有独立变更、哪些待定。使用提交祖先关系、补丁对比和测试证据，避免按编号批量合并。不要改动 #6。保留 #17 的 [项目图](docs/images/peercompute.png)、[中文流程图](docs/images/trade.zh-CN.svg)、[英文流程图](docs/images/trade.en.svg) 以及双语导航。

```bash
uv run --locked python scripts/acceptance.py
uv run --locked python scripts/browser_acceptance.py --more --width 390 --width 1280
uv run --locked pytest -ra tests/test_no_center.py tests/test_rebuild.py tests/test_upgrade.py tests/test_upgrade_nodes.py
uv run --locked python scripts/demo.py config/provider.simulated.toml
uv run --locked python scripts/demo.py config/provider.simulated.toml
git diff --check
git status --short
```

**候选版本通过条件**　完整 CI、合约制品一致性、两次演示、宽窄屏浏览器验收和旧版本退出都成功。独立买家、卖家及中继进程中断一个中继后仍可按约核验、结算、查单。记录真实执行范围。单机多进程与跨物理设备分列，未做双机测试就标记待验。核对截图、日志与公开字段的隐私，再给出候选版本报告。参见 [联合验收](docs/acceptance.zh-CN.md)、[浏览器验收](docs/browser-acceptance.zh-CN.md)、[升级与回退](docs/upgrade-lab.zh-CN.md)。

<a id="roadmap"></a>
## 5. 下一阶段产品路线

下表按优先级推进，已有模拟实现先查缺口。允许 E1 和 E2 在不同目录并行。规则或字段变化先写版本、兼容策略和可复算样例，旧订单按签约时的规则退出。

| 编号与入口 | 要完成的工作 | 可以验收的结果 |
|---|---|---|
| E1 [节点评分](docs/rating-guard.zh-CN.md) 与 [可选认证](docs/worldid.zh-CN.md) | 先复算现有 v2，展示成交率、独立买家数、有效争议率、时延、吞吐、质量样本和置信范围。可选模拟认证有效者在可交易候选中优先，过期或撤销立即失效 | 同一数据重算一致，新节点不因样本少被判欺诈。关联刷单不能抬分，申诉更正可恢复。未认证仍可交易，认证不绕过预算和风险提示 |
| E2 [共享显卡](docs/card-scheduling.zh-CN.md) 与 [闲时出售](docs/idle.zh-CN.md) | 按硬件池合并模型占用，区分自报能力、实测能力与已预留负载。展示首字延迟、生成速率、排队时间、预计完工和采样时间 | 一张卡同时多模型不会重复售卖。主人恢复使用时停止新单，按约处理存量。实测不足显示未知，超卖显示排队，异常量展示来源并支持复核 |
| E3 [动态定价](docs/price-guard.zh-CN.md) | 核对固定价、锚定上下浮动、市价保护、样本不足回退、签约锁价。将按量动态价作为单独协议提案，明确计量单位、有效期和舍入 | 两个独立客户端对相同成交样本算出相同报价。极端样本不突破底价、封顶和买家预算，旧按量单不被改价 |
| E4 [公开重建](docs/rebuild.zh-CN.md) 与 [去中心化演练](docs/no-center.zh-CN.md) | 以指定区块重建成交量、维护费、争议和更正；模拟中继离线、重复日志、链回退、两份索引重建 | 两份独立结果一致，可由订单引用追查。公开记录不含提示词、回答、原始证据或身份资料。解释公开地址和时间的关联风险 |
| E5 [交易大厅](docs/hall.zh-CN.md) 与 [订单](docs/orders.zh-CN.md) | 买家首屏看总成本、风险和候选比较，卖家看闲时开关、负载、待收和净收入。补离线、空状态、失败、键盘操作、双语和可读对比度 | 390 与 1280 宽度都可完成查价、下单、查原单、退出和申诉。金额不截断，关键状态不用颜色单独表示，前后端单位一致 |

**容量核验建议**　按相同模型、精度、批量、计量单位和时间窗比较。按各独立硬件池的可用秒数乘以经复核的吞吐上界后求和，作为该窗口的参考上限。用已结算且去重的交付量对比，处理跨窗口订单、共享池、并行和硬件变更。字符和 token 分开统计。排队单独展示，持续超限先标异常，只有证据充分且可申诉时才按版本化规则降分。用正常高并发、单卡虚报、缺测、扩容和错误纠正验证误报。

**真实交易另行决策**　当前交付只覆盖模拟 USDC。进入真实资产阶段前，单列独立合约与钱包审查、权限边界、隐私与合规评估、异常处置、资金限额、对账及回退演练。此计划不授权真实转账、部署、启用真人认证或使用任何付费资源。

<a id="handoff"></a>
## 6. 每个 PR 的交接模板

```text
任务编号与用户可见结果
基线分支与 SHA / 工作分支与 SHA / 依赖 PR
复现步骤与修复前后的差异
测试环境 / 命令 / 通过、失败、跳过数量 / CI 链接
资金与隐私核对 / 旧订单兼容 / 回退方法
未验项目、阻塞原因与解除条件
下一项编号、可并行项、应继续使用的分支
```

任务被中断时，先把可独立验证的部分提交到工作分支。未完成部分标为草稿，写清最后成功步骤及下一条命令。不要上传个人信息、环境配置、钱包文件、浏览器会话和未经检查的截图。只有经过复核的合并方案才进入人工决策。
