# PeerCompute

**Open-source peer-to-peer AI inference and compute service protocol.**

**开放的点对点 AI 推理服务与算力交易协议。**

[English](#english) · [简体中文](#简体中文) · [License](LICENSE)

> **Project status / 项目状态:** V0.1.1 prototype — one complete buyer–provider trade, directly or through a first decentralized market, on a **local test chain with worthless tokens**. Everything else below is a plan, not a released feature.
> V0.1.1 原型：已能在**本地测试链**上用无价值的测试币跑通一笔完整交易，可直接成交，也可通过初版去中心化市场成交。下文其余内容是设计目标和路线图，尚未上线真实资产交易。

## Try it / 快速试用

Tested automatically on Linux (Python 3.11 and 3.13) and Windows (Python 3.12), with Node.js 22 and [uv](https://docs.astral.sh/uv/). No GPU or model is needed for the simulated trade.
已在 Linux（Python 3.11 / 3.13）和 Windows（Python 3.12）上自动测试，使用 Node.js 22。模拟交易不需要显卡和模型。

```bash
git clone https://github.com/Viper-Boss/PeerCompute.git
```

```bash
cd PeerCompute
```

```bash
npm ci --prefix contracts
```

```bash
uv sync
```

```bash
uv run python scripts/demo.py config/provider.simulated.toml
```

Two separate nodes on one computer, including killing either side during inference (loopback only, no real model) / 同一台电脑上的两个独立节点，含推理中强制结束任一方（仅本机回环，无真实模型）:

```bash
uv run python scripts/two_nodes.py
```

The decentralized market: two sellers list themselves, a buyer compares and buys, and 1% of the seller's proceeds goes to a maintenance address (one computer, no real model) / 去中心化市场：两个卖家自主挂牌，买家比价购买，从卖家收入中扣 1% 维护费（单机，无真实模型）:

```bash
uv run python scripts/market_nodes.py
```

How to use it, and where the fee goes / 用法与费用去向: **[市场指南（中文）](docs/market.zh-CN.md)**. Direct trades remain free of any fee / 直接交易仍不收费。

Optional: sellers can register nodes and have their operator checked through World ID, which puts them first among the offers that fit. **Only a local simulation so far; no real identity was ever checked**, and it proves nothing about hardware or models / 可选：卖家可登记节点并通过 World ID 认证，在合格报价中优先显示。**目前仅为本地模拟，从未验证过真实身份**，也不能证明硬件或模型: **[节点与认证（中文）](docs/worldid.zh-CN.md)**

Compare nodes on an offline page before buying / 购买前用离线网页比较节点: **[比较节点并购买（中文）](docs/compare.zh-CN.md)**. Details / 细节: [评分与性能](docs/insights.zh-CN.md) · [预留名额与计时](docs/reservations.zh-CN.md) · [负载](docs/load-report.zh-CN.md) · [独立计量](docs/metering.zh-CN.md) · [产能证据](docs/evidence.zh-CN.md)

Prices that follow finished orders, automatic agreement on a price, and selling while the computer is idle (**simulated signals only**) / 浮动定价、自动议价与闲时出售（**仅模拟信号**）: **[定价与议价（中文）](docs/pricing-rule1.zh-CN.md)** · **[动态价格保护（中文）](docs/price-guard.zh-CN.md)** · **[闲时出售（中文）](docs/idle.zh-CN.md)**

```bash
uv run peercompute market compare --demo --html demo.html
```

Do all of it in a browser instead: a trading hall for buyers, a console for sellers and an account of the maintenance fee, all in Chinese and on this computer only / 也可以全程在浏览器里操作，包括买家交易大厅、卖家控制台和维护费看板（中文界面，仅限本机）: **[交易大厅（中文）](docs/hall.zh-CN.md)**

Why an offer was chosen or left out, how to go to another seller once an order has ended (never by itself), and why a listing has its score, with corrections / 为什么选中或排除某个卖家、原单结束后如何换卖家（不会自动切换）、评分的解释与更正: **[选购与换卖家（中文）](docs/picking.zh-CN.md)** · **[评分解释与复核（中文）](docs/review.zh-CN.md)**

How far a score withstands people who trade with themselves, what that costs honest sellers, and what it cannot see / 防刷分：误判、漏判与拦不住的情况: **[防刷分（中文）](docs/rating-guard.zh-CN.md)**

```bash
uv run python scripts/hall_demo.py
```

Simulated spot checks of model behaviour, with their error rates (they prove no model), and an exercise of appeals that moves no money / 模拟抽检及其误报漏报（不能证明模型）、不涉及资金的申诉演练: **[模型与质量抽检（中文）](docs/sampling.zh-CN.md)** · **[分阶段抽检（中文）](docs/adaptive.zh-CN.md)** · **[争议与申诉（中文）](docs/disputes.zh-CN.md)**

```bash
uv run python scripts/dispute_nodes.py
```

One graphics card for several models, waiting foretold and measured, and waiting told apart from missing capacity. **Simulated only; no device is read** / 一张显卡卖多个模型，给出排队预测与实测，并区分排队和产能不符。**仅为模拟，不读取真实显卡**: **[单卡多模型调度（中文）](docs/card-scheduling.zh-CN.md)**

Capacity shared by several machines in two simulated network segments, never sold twice / 两个模拟网段里的跨机容量，断网时不超卖: **[分布式发现与跨机容量（中文）](docs/discovery.zh-CN.md)**

```bash
uv run python scripts/segments_demo.py
```

Orders, disputes, corrections, volume and fees rebuilt from the test chain alone: gaps, repeats and replaced blocks are noticed, and small samples are withheld. **Addresses, amounts and use on the chain stay public** / 只凭测试链重建订单、争议、更正、成交量和维护费，能发现漏读、重复和区块替换，样本太小不公布。**链上的地址、金额和用量仍然公开**: **[重建账目与每周汇总（中文）](docs/rebuild.zh-CN.md)**

Listings passed on between two simulated segments inside the trading hall, with source, age and unknowns marked / 大厅里的挂牌转发模拟，标明来源、时间和未知项: **[大厅里的挂牌转发（中文）](docs/relay.zh-CN.md)**

Moving orders to a new version and back, tried with the real programs of two earlier versions / 带着在途订单升级和回退，用两个真实旧版程序实测: **[升级、回退与兼容矩阵（中文）](docs/upgrade-lab.zh-CN.md)**

```bash
uv run python scripts/upgrade_nodes.py
```

The public format, a small separate client, and two markets that never mix. **No foreign implementation exists yet; the client is our own** / 公开格式、独立最小客户端与两个互不混用的市场。**目前没有第三方实现，客户端由本项目自写**: **[市场互通与开放格式（中文）](docs/interop.zh-CN.md)**

```bash
uv run python scripts/interop_nodes.py
```

Separate Node programs that buy and sell by use, confirm in steps, go on after a crash and never take a weaker rule without a word. **Written by us, simulated answers only** / 独立 Node 程序双向按量买卖、分段确认、重启后续做、不静默降级。**由本项目自写，只有模拟回答**: **[双向按量成交（中文）](docs/interop-by-use.zh-CN.md)**

Trial: answers read while they are written, paid by use up to an agreed limit, and one local API for programs / 试验功能：流式响应、按量计费（有最高支出）和本机统一 API: **[流式与按量计费（中文）](docs/streaming.zh-CN.md)** · **[分段确认、争议与更正（中文）](docs/metered-disputes.zh-CN.md)**

Trading without a centre: buyers, sellers and replaceable relays as separate programs, and what everybody still depends on / 买卖双方与可替换的转发程序各自独立运行，以及仍需信任什么: **[没有中心也能成交（中文）](docs/no-center.zh-CN.md)**

```bash
uv run python scripts/no_center_nodes.py
```

A budget for answers paid by use: they stop before they cost more, whatever the seller does / 按量订单的预算保护，到额就停: **[买方预算保护（中文）](docs/budget.zh-CN.md)**

Look at one step before going on, pay only for the terms that were shown, and leave when nothing comes / 先看一段再决定、只按看到的条件付款、出问题时怎么退出: **[先看一段与退出方法（中文）](docs/buyer-shield.zh-CN.md)**

The coin is a simulated USDC on the local test chain only, never the real one; how a false coin, chain or contract is refused / 只用本机测试链上的模拟 USDC，不是真实 USDC；怎样拒绝假币、错链和错合约: **[模拟 USDC（中文）](docs/usdc.zh-CN.md)**

```bash
uv run python scripts/streaming_nodes.py
```

Real models, two computers and all commands / 真实模型、两台电脑及全部命令: **[使用指南（中文）](docs/guide.zh-CN.md)** · [测试报告](docs/test-report-v0.1.1.zh-CN.md)

### Known limits / 已知局限

- **Not trustless.** If the buyer rejects a delivery, the price is split in half; if the buyer stays silent, the seller is paid. A dishonest buyer can keep the answer and pay half; a dishonest seller can deliver rubbish and keep half. Nobody arbitrates.
  **并非无信任。** 买家拒收则双方各得一半，买家不操作则付款给卖家。不诚实的买家可以拿到结果只付一半，不诚实的卖家可以交垃圾结果拿走一半，没有仲裁。
- **No proof of the model.** Checks cover signatures, ids and digests only.
  **不能证明运行了指定模型。** 只校验签名、订单标识和摘要。
- **The provider can read your prompt.** Do not send personal or confidential data.
  **卖家能看到提示词。** 不要发送个人或机密数据。
- **A listing is only a claim.** The experimental score uses seller history. A seller may operate multiple addresses.
  **挂牌信息由卖家声明。** 实验评分只依据卖家历史，同一卖家仍能使用多个地址。
- **Market prices can be manipulated** by many invented accounts that trade among themselves. Set a floor, a cap and a spending limit.
  **市价可能被操纵。** 大量虚假账户互相交易仍能推动价格，请设好底价、封顶和预算。
- Not audited. The contracts and the program refuse any chain other than the local test chain (id 31337).
  未经审计。合约和程序只接受本地测试链（ID 31337）。

## English

### Vision

AI compute should be accessible, interoperable, and controlled by the people who own the hardware. PeerCompute aims to connect idle GPUs, personal workstations, and authorized servers through an open protocol, so that anyone can offer an inference service while retaining control of their own machines.

Rather than renting unrestricted access to hardware, providers expose a model API. Buyers purchase defined inference tasks, with transparent prices, usage records, and settlement rules. The same protocol should support direct peer-to-peer transactions and, eventually, multiple compatible marketplaces.

### Principles

- **Your hardware, your choice.** Providers choose models, prices, capacity, and when to accept requests. Local workloads take priority.
- **Open by design.** Protocols, reference implementations, and verification methods should be inspectable and interoperable.
- **Pay for work, not promises.** Clear quotes, measurable services, receipts, and explicit failure/refund rules.
- **Privacy and security first.** Keep prompts and generated content off-chain; protect credentials and isolate inference workers from the host system.
- **Progress through verification.** Build and validate one complete transaction before expanding to a network or marketplace.

### Conceptual architecture

```mermaid
flowchart TD
    A[Buyers / Applications] --> B[Centralized marketplace]
    A --> C[Decentralized marketplace]
    A -. Direct P2P .-> D[Open compute service protocol]
    B --> D
    C --> D
    D --> E[Home GPUs]
    D --> F[Personal workstations]
    D --> G[Authorized servers]
    H[Settlement adapters] --- D
```

The shared protocol is intended to cover discovery, signed quotes, model identifiers, routing, usage metering, verification, and settlement. Marketplaces may charge a transparent service fee where appropriate. They will be optional layers, not a prerequisite for direct transactions. Aggregation means routing tasks to suitable nodes, not automatically combining the VRAM of unrelated GPUs.

### Initial prototype (V1.0 target)

1. A provider exposes a permitted local model through an API, with a declared model version, price, capacity, and receiving address.
2. A buyer requests and verifies a signed, expiring quote, then explicitly approves the transaction.
3. A local test-chain contract locks simulated payment tokens against a unique order.
4. The provider checks the order and executes the inference, returning the result, usage, and a signed receipt.
5. The buyer acknowledges delivery; the contract settles once. Failure or timeout follows predefined refund rules.

The first prototype will use test assets only. Model identifiers and signed receipts are useful for auditability, but are not cryptographic proof that the promised model ran. Fair exchange, dispute resolution, and stronger inference verification remain future work.

### Development roadmap

| Milestone | Scope | Acceptance target |
| --- | --- | --- |
| V1.0 | Direct buyer–provider transaction | Local model inference, quote, test-chain escrow, settlement and timeout refund |
| V2.0 | Distributed node network | Discovery, secure cross-network connectivity, signed capabilities, retry and resource controls |
| V3.0 | Aggregated inference service | Common API, task routing, failover, metering, reproducible verification and usage-based settlement |
| V4.0 | Two interoperable marketplaces | Centralized and decentralized marketplaces sharing the protocol; transparent fees, independent settlement paths and compliance review |

### Proposed technology

- Inference adapters: Ollama and llama.cpp / OpenAI-compatible APIs; no new inference engine initially.
- Reference implementation: lightweight provider and buyer clients, HTTP API and simple UI/CLI.
- Settlement research: Solidity, local EVM test chain (Anvil), and an x402-compatible payment adapter in a later phase.
- Networking research: libp2p for discovery and NAT traversal, with relay fallback where needed.
- Verification research: independently reproducible checks and emerging provable inference approaches such as [FlashProve](https://www.anthropic.com/research/progress-on-flashprove).

These are candidate technologies, subject to testing and license review.

### Security, responsible use, and contributions

Only hardware authorized by its owner may participate. No remote arbitrary command execution, unrestricted file access, or direct exposure of local model-management endpoints. Limit workload size and resource use; validate signatures, replay protection, spending caps, and refund paths. Independent security review and applicable payment, tax, privacy, and other regulatory requirements must be addressed before any production settlement. PeerCompute does not issue an investment token or promise returns.

Contributions are welcome: protocol proposals, documentation, model adapters, reproducible benchmarks, tests, and improvements to security and usability. Please open an issue or pull request, describe the change and include reproducible evidence where relevant. Do not submit secrets, private data, or unlicensed models.

## 简体中文

### 项目愿景

AI 算力应当开放、互通，并由实际拥有硬件的人自主控制。PeerCompute 希望通过开放协议连接闲置的家用显卡、个人工作站和获得授权的服务器，让普通用户既能为自己提供本地 AI 服务，也能将闲置的推理能力提供给其他人。

我们交易的是明确的 AI 推理服务，而不是将整台电脑的控制权交给别人。算力提供方发布模型 API，买方购买具体推理任务，价格、实际用量与结算规则公开可核对。最终，同一套协议既支持点对点直接成交，也支持接入不同的算力交易市场。

### 核心原则

- **自己的硬件，自己做主。** 自主选择模型、报价、可用算力和接单时段，优先保障本地用户的需求。
- **开放与互通。** 协议、参考实现和验证方式应当可审查、可互操作。
- **真实服务，透明结算。** 报价明确、用量可计量、交易有凭证，失败和退款有清晰规则。
- **隐私与安全优先。** 提示词和生成内容不上链，保护密钥，隔离推理任务与主机系统。
- **循序渐进。** 先验证一笔完整交易，再扩展到网络和市场。

### 总体架构

上图展示了目标架构：家庭显卡、个人工作站和服务器接入共享的开放算力协议，由协议提供节点发现、签名报价、模型标识、任务路由、用量计量、验证及结算适配能力。

中心化与去中心化市场将作为可选的上层应用，共享底层协议，按公开规则收取技术服务费。用户仍然可以直接点对点交易。算力聚合意味着将任务路由到合适的节点，而非自动叠加不同显卡的显存。

### 初始原型（V1.0 目标）

1. 供应方运行获准部署的本地模型，发布可调用的 API，声明模型版本、报价、容量与收款地址。
2. 买方获取并核验带签名、有有效期的报价，明确确认交易。
3. 本地测试链智能合约按唯一订单锁定模拟支付代币。
4. 供应方核实订单后执行推理，返回结果、用量及签名收据。
5. 买方确认收货后合约仅结算一次；失败或超时按预定规则退款。

第一版仅使用测试资产。模型标识和签名收据方便审计，但不能证明对方实际运行了指定模型。公平交换、争议处理与更强的推理证明是后续研究课题。

### 版本路线图

| 版本 | 开发目标 | 验收标准 |
| --- | --- | --- |
| V1.0 | 点对点单笔交易 | 本地模型推理、签名报价、测试链托管、结算及超时退款 |
| V2.0 | 分布式节点网络 | 节点发现、安全跨网络互联、签名能力登记、重试及资源控制 |
| V3.0 | 统一算力服务聚合 | 统一 API、任务路由、故障切换、计量、可复现验证及按量结算 |
| V4.0 | 双市场互通 | 中心化与去中心化市场共享协议，服务费透明，结算路径独立并接受合规审查 |

### 拟采用的技术

- 推理适配：Ollama、llama.cpp / OpenAI 兼容 API，第一阶段不重写推理引擎。
- 参考实现：轻量买卖双方客户端、HTTP API、简单图形界面或命令行。
- 结算研究：Solidity、本地 EVM 测试链（Anvil），后续评估 x402 支付适配。
- 网络研究：libp2p 节点发现及 NAT 穿透，必要时通过中继。
- 验证研究：可独立复现的校验方式及 [FlashProve](https://www.anthropic.com/research/progress-on-flashprove) 等推理证明技术。

上述为候选方案，需完成测试与许可证审查后再确定使用范围。

### 安全、负责任使用与贡献

仅允许设备所有者授权的硬件参与。禁止远程执行任意命令、无限制文件访问以及直接暴露本地模型管理接口。限制任务规模、资源消耗与支出，验证签名、防重放及退款路径。正式结算前须完成独立安全审查，并遵守适用的支付、税务、隐私和其他监管要求。本项目不发行投资型代币，也不承诺收益。

欢迎社区贡献协议设计、文档、模型适配器、可复现的性能基准、测试以及安全和易用性改进。可通过 Issue 或 Pull Request 参与，并提供相应说明和可复现证据。请勿提交私钥、个人隐私数据或未经授权的模型。

## License / 开源许可证

[GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE).

Third-party models, libraries, and infrastructure retain their own licenses. / 第三方模型、库和基础设施遵循各自的许可证。
