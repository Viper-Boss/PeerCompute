![PeerCompute · 买家、托管合约与算力提供方](docs/images/peercompute.png)

<div align="center">

[English](README.md) · **简体中文** · [使用指南](docs/guide.zh-CN.md) · [测试报告](docs/test-report-v0.1.1.zh-CN.md) · [路线图](#路线图) · [安全说明](SECURITY.md#中文)

</div>

# 点对点 AI 推理交易

买家可以直接向卖家购买一次 AI 推理。卖家保留设备控制权，双方都能核对报价、签名收据和最终余额。

> **V0.1.1 · 本地原型**<br>
> 演示只使用 Anvil 本地链（链 ID `31337`）和无实际价值的 **mUSD 测试币**，无需钱包，尚未接入真实 USDC。合约未经审计。卖家能看到提示词，请只用虚构示例。

## 跑通第一笔交易

准备 Git、Node.js 22、Python 3.11 及以上版本和 [uv](https://docs.astral.sh/uv/)。模拟交易无需显卡，也不用下载模型。每个 PR 都会在 Linux（Python 3.11、3.13）和 Windows（Python 3.12）上[自动测试](docs/test-report-v0.1.1.zh-CN.md)。

```bash
git clone https://github.com/Viper-Boss/PeerCompute.git
cd PeerCompute
npm ci --prefix contracts
uv sync
uv run python scripts/demo.py config/provider.simulated.toml
```

看到 **`"state": "Settled"`**，并且 `checks` 下的四项都是 `true`，就说明交易通过了演示检查。[演示脚本](scripts/demo.py)会创建临时测试链和一次性账户，完成一笔交易后自动关闭服务。[默认报价](config/provider.simulated.toml)为**每次 0.25 mUSD**。

| 接下来想做什么 | 从这里开始 |
| --- | --- |
| 付款前自己核对报价 | [分终端运行买家和卖家](docs/guide.zh-CN.md#manual) |
| 换成 CPU 上运行的真实模型 | [在本机运行 Qwen](docs/guide.zh-CN.md#model) |
| 断线或重启后找回原订单 | [查订单、看状态、取回结果](docs/orders.zh-CN.md#recover) |
| 看推理中强制结束任一方会怎样 | [运行两个独立节点](docs/orders.zh-CN.md#two-nodes)：`uv run python scripts/two_nodes.py` |
| 暂停接单或限制未结订单 | [控制接单](docs/orders.zh-CN.md#pause) |
| 逐项核对余额变化 | [查看一笔实测订单](docs/test-report.zh-CN.md#receipt) |

## 一笔订单如何结算

![买家核价后锁入 0.25 mUSD，卖家提交摘要并直接返回答案，买家确认后合约放款。](docs/images/trade.zh-CN.svg)

买卖双方直接传递提示词和答案。链上记录订单、资金流和交付摘要，不写入提示词或答案正文。收据能帮助买家核对内容是否一致，但无法证明卖家运行了哪个模型，也不能判断回答质量。

**注意两个期限。** 锁款后，卖家默认有 5 分钟提交交付摘要。提交后，买家默认有 10 分钟验收。以本次签名报价为准。

| 以 0.25 mUSD 的订单为例 | 买家收回 | 卖家收到 |
| --- | ---: | ---: |
| 买家确认，或验收超时后有人发起结算 | 0 | 0.25 |
| 买家在验收期内拒收 | 0.125 | 0.125 |
| 卖家交付前退款，或交付超时后有人发起退款 | 0.25 | 0 |

卖家可能只提交摘要却不给答案，买家也可能读完答案再拒收。**当前没有仲裁机制。** 在确认提示里选“否”只会让订单保持待处理。要按拒收规则分账，须在期限内[主动执行拒收命令](docs/guide.zh-CN.md#recover)。

## 本地还能试什么

命令的用法与第一笔交易相同：临时测试链、一次性账户、无价值的 mUSD，不运行真实模型。

<!-- features -->
| 功能 | 说明与命令 |
| --- | --- |
| **去中心化市场。** 两个卖家自主挂牌，买家比价购买，合约从卖家收入中扣 1% 维护费。直接交易不收费。 | [市场指南](docs/market.zh-CN.md)<br>`uv run python scripts/market_nodes.py` |
| **模拟 USDC。** 只用于本机测试链，不是真实 USDC。拒绝假币、错链和错合约。 | [模拟 USDC](docs/usdc.zh-CN.md) |
| **模拟钱包。** 独立的本机程序保管买家的测试密钥，每次付款前先列出授权额度、最高支出、维护费和退款。从不连接真实钱包。 | [模拟钱包](docs/usdc-wallet.zh-CN.md) |
| **托管逐单对账。** 在 7 种合约里逐单核对应付金额与实际转账。转账失败的款项替收款人留着，不耽误其他人。仅限本机链和模拟 USDC。 | [托管逐单对账](docs/usdc-settlement.zh-CN.md)<br>`uv run python scripts/usdc_settlement.py` |
| **购买前先比较。** 离线网页列出评分、速度、负载和产能证据。 | [比较节点并购买](docs/compare.zh-CN.md) · [评分与性能](docs/insights.zh-CN.md) · [负载](docs/load-report.zh-CN.md) · [产能证据](docs/evidence.zh-CN.md) · [预留名额与计时](docs/reservations.zh-CN.md) · [独立计量](docs/metering.zh-CN.md)<br>`uv run peercompute market compare --demo --html demo.html` |
| **自愿 World ID 认证。** 在合格报价中，认证过的卖家优先显示。目前仅为本地模拟，从未验证过真实身份，也不能证明硬件或模型。 | [节点与认证](docs/worldid.zh-CN.md) |
| **浮动定价与闲时出售。** 价格跟随成交，自动议价受双方限价约束，电脑空闲时才出售。仅模拟信号。 | [定价与议价](docs/pricing-rule1.zh-CN.md) · [闲时出售](docs/idle.zh-CN.md) · [动态价格保护](docs/price-guard.zh-CN.md) |
| **单卡多模型。** 给出排队预测与实测，区分排队和产能不符。仅为模拟，不读取真实显卡。 | [单卡多模型调度](docs/card-scheduling.zh-CN.md) |
| **在浏览器里操作。** 交易大厅有行情表和预估总价，可并排比较 2 到 3 家，另有卖家控制台和维护费看板。每个数字都标明来源。仅限本机。 | [交易大厅](docs/hall.zh-CN.md)<br>`uv run python scripts/hall_demo.py` |
| **买卖双方工作台。** 买家看到等自己决定的订单、每单进度、预算用量和停止按钮。卖家看到负载、闲时出售、收益和待结算。 | [工作台与订单详情](docs/hall.zh-CN.md) |
| **给出理由。** 为什么选中或排除某个卖家，原单结束后如何换卖家，评分的来源与更正。 | [选购与换卖家](docs/picking.zh-CN.md) · [评分解释与复核](docs/review.zh-CN.md) |
| **防刷分。** 能防到什么程度，会误伤多少诚实卖家，哪些情况拦不住。 | [防刷分](docs/rating-guard.zh-CN.md) |
| **抽检与申诉。** 模拟抽检及其误报漏报，不能证明模型。申诉演练不涉及资金。 | [模型与质量抽检](docs/sampling.zh-CN.md) · [争议与申诉](docs/disputes.zh-CN.md) · [分阶段抽检](docs/adaptive.zh-CN.md)<br>`uv run python scripts/dispute_nodes.py` |
| **从链上重建。** 只凭测试链重建订单、争议、成交量和维护费，能发现漏读，样本太小不公布。链上的地址、金额和用量仍然公开。 | [重建与汇总](docs/rebuild.zh-CN.md) |
| **跨机容量。** 两个模拟网段共享容量，断网时也不超卖。 | [分布式发现与跨机容量](docs/discovery.zh-CN.md)<br>`uv run python scripts/segments_demo.py` |
| **挂牌转发。** 在大厅里模拟两个网段互相转发，标明来源、时间和未知项。 | [大厅里的挂牌转发](docs/relay.zh-CN.md) |
| **没有中心也能成交。** 买卖双方与可替换的转发程序各自独立运行，并说明仍需信任什么。 | [没有中心也能成交](docs/no-center.zh-CN.md)<br>`uv run python scripts/no_center_nodes.py` |
| **流式响应与按量计费。** 边写边读，按量付费且有最高支出，并提供本机统一 API。试验功能。 | [流式与按量计费](docs/streaming.zh-CN.md) · [分段确认、争议与更正](docs/metered-disputes.zh-CN.md)<br>`uv run python scripts/streaming_nodes.py` |
| **买方预算保护。** 按量订单到额就停，不受卖家影响。 | [买方预算保护](docs/budget.zh-CN.md) |
| **先看一段再决定。** 只按看到的条件付款，出问题时有办法退出。 | [先看一段与退出方法](docs/buyer-shield.zh-CN.md) |
| **卖家防骗。** 付款在正确的合约上并且足够深才开工。买家确认过的部分，即使买家拖延、拒收或失联也照付，前提是卖家按时交付。 | [卖家防骗](docs/seller-shield.zh-CN.md) |
| **虚报用量能占多少便宜。** 12 单由独立进程成交，其中有人多报或少认。两个独立程序重新计数并核对收支。不证明用的是哪个模型。 | [虚报用量演练](docs/usage-fraud.zh-CN.md)<br>`uv run python scripts/usage_nodes.py --judge` |
| **每单损失限额。** 交易前，买卖双方可以各自限制一单在争议中最多亏多少。超过就不付款、不推理，页面写明怎样调整。不证明模型，也不保证质量。 | [每单损失限额](docs/loss-limits.zh-CN.md) |
| **付款到底成没成。** 付款没有回应时，只查原来那一单，不重复下单、扣款或推理。每单用中英双语写明订单号、实扣、授权余额、下一步和倒计时。两个程序共用一个钱包时排队，排不上就停下并说明原因。只有模拟测试币。 | [付款到底成没成](docs/payment-states.zh-CN.md)<br>`uv run python scripts/retry_nodes.py` |
| **买家完整账单。** 全部历史分页列出，本页、筛选和全部各有合计。每单写明付出、退回、卖家净得和维护费，未知的不当作 0。只读，只有模拟测试币。 | [买家完整账单](docs/buyer-bill.zh-CN.md)<br>`uv run python scripts/hall_demo.py --history` |
| **一单一单对账。** 每一单可以展开看锁款、已退、卖家净收、维护费和剩余托管，按最小单位逐项核对合约事件和币的转账。离线或未知写“待核实”，不写 0，也不引导重复付款。只读，只有模拟测试币。 | [说明](docs/order-money.zh-CN.md) |
| **离线只读。** 连不上测试链时，交易大厅照样启动，显示最后一次读到的账单并写明多久以前。不能下单、付款或签名，也不会自动重连或重试。由你点按钮，链、合约、钱包和原有订单全部核对无误才恢复。只有模拟测试币。 | [离线只读的交易大厅](docs/offline-hall.zh-CN.md) |
| **一条命令的浏览器验收。** 在真实浏览器里走完付款、丢失回应、离线启动、手动重连和重新确认，再对照测试链核对交易次数和每笔金额。宽屏窄屏各一遍。只有模拟钱包和测试币。 | [浏览器验收](docs/browser-acceptance.zh-CN.md)<br>`uv run python scripts/browser_acceptance.py` |
| **争议中心。** 买卖双方看同一份记录：时间线、倒计时、超时后的退路和双方最坏损失。可核实的违约与质量分歧分开，质量不由程序判定。平台、维护费地址和复核方都不能动款项。 | [争议中心](docs/dispute-centre.zh-CN.md) |
| **一条命令走完整个交易。** 挂牌、付款、双方违约、断线、退款、争议、恢复和退出，逐步列出买家、卖家和维护费账户的前后余额。回答来自替身程序，只用模拟 USDC，只在一台电脑上。 | [联合验收](docs/acceptance.zh-CN.md) · [从零走一遍](docs/walkthrough.zh-CN.md)<br>`uv run python scripts/acceptance.py` |
| **故障恢复与对账。** 双方逐单与链上核对，可能已经推理过的订单退款，不再重做。放回整个卖家文件夹后，请先运行 `provider reconcile --restored`。 | [故障恢复与对账](docs/recovery.zh-CN.md) |
| **升级与回退。** 带着在途订单，用两个真实旧版程序实测。 | [升级、回退与兼容矩阵](docs/upgrade-lab.zh-CN.md)<br>`uv run python scripts/upgrade_nodes.py` |
| **开放格式。** 独立的最小客户端，以及互不混用的两个市场。客户端由本项目自写，目前没有第三方实现。 | [市场互通与开放格式](docs/interop.zh-CN.md)<br>`uv run python scripts/interop_nodes.py` |
| **独立 Node 程序。** 双向按量买卖、分段确认、重启后续做、不静默降级。由本项目自写，只有模拟回答。 | [双向按量成交](docs/interop-by-use.zh-CN.md) |

**挂牌信息由卖家声明。** 实验评分只依据卖家历史，同一卖家仍能使用多个地址。**市价可能被操纵**，大量虚假账户互相交易就能推动价格，请设好底价、封顶和预算。

## 路线图

卖家自主选择模型、价格和可用容量。项目计划把订单分配给合适的授权设备，并始终保留点对点直连。任务路由不会自动叠加多台机器的显存。

| 阶段 | 要验证的能力 |
| --- | --- |
| **V1 · 点对点交易** | 本地推理、签名报价、托管、每单只结算一次、超时退款 |
| **V2 · 节点网络** | 节点发现、能力签名、私网互联、重试与资源上限 |
| **V3 · 路由与计量** | 统一接口、故障切换、用量计量、可复现验证与按量结算 |
| **V4 · 市场互通** | 直连与市场两种路径、跨市场报价、透明收费和独立结算 |

**评审中的功能** · [市场与收费](https://github.com/Viper-Boss/PeerCompute/pull/4) · [动态定价与闲时出售](https://github.com/Viper-Boss/PeerCompute/pull/8) · [分段计费与争议](https://github.com/Viper-Boss/PeerCompute/pull/15) · [挂牌转发](https://github.com/Viper-Boss/PeerCompute/pull/16)

市场成交从卖家收入中扣 1% 维护费。直连合约不收服务费。[交易所图解与开发计划](https://github.com/Viper-Boss/PeerCompute/pull/6)包含协议设计和升级路径。

<details>
<summary>现有技术与研究方向</summary>

[Python 客户端](src/peercompute/)通过 HTTP 通信，支持模拟后端和 OpenAI 兼容接口。[Solidity 托管合约](contracts/src/PeerComputeEscrow.sol)运行在 Anvil 上。指南提供 llama.cpp 的实测步骤和未经实测的 Ollama 配置。后续会评估 libp2p 节点发现与中继、x402 支付适配及 [FlashProve](https://www.anthropic.com/research/progress-on-flashprove) 等推理验证方案，并核对相关许可证。

</details>

## 参与项目

欢迎[讨论协议](https://github.com/Viper-Boss/PeerCompute/discussions/2)、补充模型适配说明或[运行测试](docs/guide.zh-CN.md#tests)。提交 PR 时请写明环境、复现步骤和脱敏结果。请勿提交密钥、私人数据或未经授权的模型。[安全问题请私下报告](SECURITY.md#中文)。

[AGPL-3.0 许可证](LICENSE) · 第三方模型、库和基础设施沿用各自的许可证。项目不发行投资型代币，也不承诺收益。
