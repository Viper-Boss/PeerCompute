# PeerCompute 协议使用指南

[路线图](exchange.zh-CN.md) · [定价提案](pricing.zh-CN.md) · [升级与回退](upgrades.zh-CN.md)

本页只描述 [PR #5 的固定版本](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/README.md)，不包含尚未实现的动态报价、容量预留或自动闲时挂牌。默认分支如只需直连，请读[原型使用指南](guide.zh-CN.md)。仅使用本地 Anvil 测试链、临时测试地址和无价值测试币，不导入真实钱包，不输入私密数据。

## 先看效果

准备 Git、Node.js 22、Python 3.11–3.13 和 uv。在一个新目录旁运行，避免切换工作中的代码。

```bash
git clone https://github.com/Viper-Boss/PeerCompute.git peercompute-lab
cd peercompute-lab
git switch --detach 709e59c07e2efee70b3949acca8ecd57daf9e99c
npm ci --prefix contracts
uv sync
uv run peercompute market compare --demo --html demo.html
```

打开新生成的 `demo.html` 查看模拟节点。文件已存在时换一个名字。下面三个命令各自建立临时环境，分别演示直连、市场分账、节点绑定与模拟认证。等上一条结束再运行下一条。

```bash
uv run python scripts/demo.py config/provider.simulated.toml
uv run python scripts/market_nodes.py
uv run python scripts/certified_nodes.py
```

市场验收应覆盖正常成交、买家沉默、拒收、退款、暂停、过期或变更、进程中断恢复与免收费直连。核对 `passed`、退出码、余额、推理次数和清理结果。单机多进程通过仍需独立验证跨机交易。

## 手动跑一笔市场订单

在上述目录打开三个终端。将大写占位符 `SELLER`、`BUYER`、`REV`、`ORDER` 换成实际地址、修订号和订单号。所有金额使用整数最小单位。

**终端 A** 启动临时测试链，保持运行。它会写入本次的 `deployment.json`。不要混用不同测试链的地址和记录。

```bash
uv run peercompute dev chain
```

**终端 B** 创建测试地址并为双方领取测试币，卖家也需要测试网络手续费。

```bash
uv run peercompute provider address
uv run peercompute buyer address
uv run peercompute dev faucet SELLER
uv run peercompute dev faucet BUYER
```

**终端 C** 启动模拟卖家，保持运行。

```bash
uv run peercompute provider run config/provider.simulated.toml --market
```

**回到终端 B** 发布 `chat` 服务并查询。`market quote` 仅预览费用，签名报价在购买流程中取得。`--probe` 访问本地卖家以获取最新状态，报告本身离线，探测结果 15 秒后过期。

```bash
uv run peercompute market publish config/provider.simulated.toml chat
uv run peercompute market list --model simulated --max-price 250000
uv run peercompute market compare --probe --html offers.html
uv run peercompute market quote SELLER/chat
```

在当前目录创建 UTF-8 文件 `prompt.txt`，只写一条无敏感信息的测试问题。核对挂牌修订号后下单。样例单价 250,000，即 0.25 个测试 mUSD。

```bash
uv run peercompute market buy SELLER/chat --revision REV --max-spend 250000 --prompt-file prompt.txt
```

1. 第一次确认允许锁款。核对买家支出、卖家净额、维护地址、模型及交付期限。挂牌或配置变化就停止，重新查看。授权成功后中止，代币授权可能仍然有效。
2. 第二次确认表示验收通过。**选否只会暂不确认。** 若要拒收，须在验收期限内单独执行 `uv run peercompute buyer reject ORDER`。拒收规则见下表。
3. 记录订单号，检查账目。正常验收时卖家净得 247,500，维护地址收到 2,500，买家不再加付。`books_agree` 应为 `true`。

```bash
uv run peercompute buyer orders
uv run peercompute buyer status ORDER
uv run peercompute market ledger --order ORDER
uv run peercompute buyer history SELLER --market
uv run peercompute market ledger
```

卖家使用 `uv run peercompute provider pause` 停止接新单，使用 `uv run peercompute market withdraw chat` 下架。已签报价可能仍然有效，应保留旧单处理能力。直连与市场并行时分别使用自己的目录和端口。需要模拟认证与节点编号查询时，按[节点登记与验证方配置](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/docs/worldid.zh-CN.md)单独设置。未提供信任名单时无认证优先。

## 客户端与卖家如何通信

协议标识 `peercompute/0.1`，签名域名称 `PeerCompute`、版本 `0.1`，绑定链 ID 和结算合约。市场功能版本与消息版本独立。接口默认位于 `http://127.0.0.1:8700`。本地管理端口 8701 不对买家开放。实现者以[消息定义](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/protocol.py)、[买家逻辑](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/buyer.py)和[卖家接口](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/provider.py)为准。

| 顺序 | 调用与主要字段 | 调用方应核对 |
| --- | --- | --- |
| 1 | `GET /v0/info` | 协议、链、服务状态、可选负载。可报价不保证可立即推理 |
| 2 | `POST /v0/quotes/{buyer}` → `Offer` | 卖家签名、代币、合约、金额、`termsHash`、有效期、交付和验收窗口、`nonce`。节点单另有 `binding.node` 和 `binding.version` |
| 3 | 链上 `fund` 或 `fundBound` | 确认预算和条款，再核验挂牌。订单号由报价的 EIP-712 摘要确定。节点单走绑定合约 |
| 4 | `POST /v0/result`，发送 `SignedFetch` | 含订单号、签发时间和签名，不附问题正文。先查现成结果 |
| 5 | 明确未启动且链上仍允许执行时，`POST /v0/inference`，发送 `SignedInference` | 签名请求绑定订单、提示词摘要、最大输出、温度和种子。正文与盐传给卖家，后者核对已锁款再执行 |
| 6 | `Delivery` 返回内容、盐、`Receipt` 和签名 | 核对订单、请求、条款和链上输出摘要。用量为卖家自报。校验失败不显示结果，不自动验收 |

```mermaid
stateDiagram-v2
    [*] --> Funded: 锁款成功
    Funded --> Delivered: 按时提交输出摘要
    Funded --> Refunded: 主动退款或交付超时后触发
    Delivered --> Settled: 确认或验收期满后收款
    Delivered --> Rejected: 验收期内明确拒收
    Refunded --> [*]
    Rejected --> [*]
    Settled --> [*]
```

## 断线或发生争议

默认报价有效 120 秒，交付窗口 300 秒，提交输出摘要后验收窗口 600 秒。以订单实际条款和链上时间为准。到期允许发起交易，并不保证有人立即执行。

| 查到的状态 | 下一步 |
| --- | --- |
| 不确定付款是否完成 | `uv run peercompute buyer orders --offline` 找本地记录，恢复连接后查状态，暂不换卖家或重复付款 |
| `Funded`，仍可交付 | `uv run peercompute buyer fetch ORDER` 从原订单恢复。响应不明先查询结果，避免盲目重传提示词 |
| `Funded`，已超过 `deliverBy` | `uv run peercompute buyer refund ORDER` 发起全额退款。卖家未交付时也可主动退 |
| `Delivered` | 取回并核对结果。接受用 `uv run peercompute buyer confirm ORDER`。拒收最迟在 `reviewBy` 提交。逾期后可触发 `claim` 正常结清 |
| `Settled`、`Refunded`、`Rejected` | 已终结，不再付款。用 `market ledger` 核对。用 `buyer history` 查拒收和退款对应区块与日志位置 |

锁款额为 `P`，退给买家的金额为 `R`。正常成交 `R=0`，全额退款 `R=P`，拒收 `R=P−floor(P/2)`。市场维护费 `F=floor((P−R)×100/10000)`，直连 `F=0`。卖家净得 `P−R−F`。正常成交、到期收款和拒收均按实际应得额计算。拒收只执行原型的分账规则，未裁定谁有过错。

对照[托管状态机](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/contracts/src/PeerComputeEscrow.sol)、[市场分账](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/contracts/src/PeerComputeMarket.sol)和[节点绑定合约](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/contracts/src/PeerComputeNodeMarket.sol)。链上地址和金额公开，结果摘要只核对一致性。卖家自称运行的硬件、模型和质量仍需独立证据。
