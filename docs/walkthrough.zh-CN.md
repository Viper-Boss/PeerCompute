# 从零走一遍：挂牌、成交、争议、恢复、升级

> **只在一台电脑上，用模拟 USDC（仅本机测试链）和虚构数据。** 默认的“模型”是模拟回答。不要填写真实密钥、钱包或隐私内容。

想先看结果，不想逐条输入命令，直接看[一键演练](acceptance.zh-CN.md)。喜欢用浏览器，看[交易大厅](hall.zh-CN.md)。

## 1. 准备

需要 [Node.js 22](https://nodejs.org/) 和 [uv](https://docs.astral.sh/uv/)。不需要显卡、模型或钱包。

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

下面开三个终端，都停在这个文件夹。

## 2. 全过程

```mermaid
flowchart TD
    A[卖家挂牌] --> B[买家比价，查看报价和费用]
    B --> C{挂牌、签名报价和上限一致吗}
    C -->|否| Z[不付款]
    C -->|是| D[买家付款，钱锁进合约]
    D --> E{卖家在期限内交付吗}
    E -->|没有，或做不到| R[全额退款]
    E -->|交付| F{买家怎么决定}
    F -->|验收| S[卖家得 99%，维护费 1%]
    F -->|一直不表态| S
    F -->|拒收| H[固定价单：双方各担一半<br/>按量单：已确认的照付，<br/>未确认的最后一段各半]
    H --> I[可以申诉、说明、复核、更正<br/>只留记录，不移动钱]
```

直连的订单没有维护费，其余相同。

## 3. 挂牌和成交

**终端 1**，测试链。让它一直开着：

```bash
uv run peercompute dev chain
```

**终端 2**，先看双方的测试地址：

```bash
uv run peercompute provider address
```

```bash
uv run peercompute buyer address
```

给两个地址领测试币：

```bash
uv run peercompute dev faucet 卖家地址
```

```bash
uv run peercompute dev faucet 买家地址
```

然后启动卖家，让它一直开着：

```bash
uv run peercompute provider run config/provider.simulated.toml --market
```

**终端 3**，挂牌：

```bash
uv run peercompute market publish config/provider.simulated.toml chat
```

以下由买家操作。查看谁在卖：

```bash
uv run peercompute market list
```

看清总价、卖家实得和维护费。这一步不付款：

```bash
uv run peercompute market quote 卖家地址/chat
```

把问题写进 `question.txt`，然后购买。`250000` 是 0.25 模拟 USDC，也是这次的最高支出：

```bash
uv run peercompute market buy 卖家地址/chat --revision 1 --max-spend 250000 --prompt-file question.txt
```

程序会问两次：是否付款，收到后是否验收。都输入 `y`，这一单就结算了。

查看自己的订单，以及从测试链重新算出的账：

```bash
uv run peercompute buyer orders
```

```bash
uv run peercompute market ledger
```

把每一单和币的实际转账逐单核对。有一处不符，退出码就是 1：

```bash
uv run peercompute market settlement
```

命令行用 `y` 确认付款。[大厅](hall.zh-CN.md)里则由[模拟钱包](usdc-wallet.zh-CN.md)逐笔询问，可以拒签。

## 4. 争议

再买一次，第二个问题输入 `n`。这时钱还在合约里。用 `buyer orders` 找到状态为 `Delivered` 的订单号，然后拒收：

```bash
uv run peercompute buyer reject 订单号
```

拒收后退回 0.125，卖家得 0.12375，维护费 0.00125。**拒收不能证明卖家有错。**

卖家不同意，可以申诉。理由写进 `reason.txt`，只留在自己电脑上：

```bash
uv run peercompute dispute appeal 订单号 --text-file reason.txt
```

任何人都能查看公开记录：

```bash
uv run peercompute dispute show 订单号
```

买家发现自己弄错了，可以更正。说明写进 `reply.txt`：

```bash
uv run peercompute dispute withdraw-rejection 订单号 --text-file reply.txt
```

申诉、复核和更正都不移动钱。大厅里的[争议中心](dispute-centre.zh-CN.md)还能看时间线和倒计时，导出、核对证据文件。更多规则见[争议与申诉](disputes.zh-CN.md)和[按量单的争议](metered-disputes.zh-CN.md)。

## 5. 出了问题怎么办

先看这张单能做什么。它会列出期限和下一步命令：

```bash
uv run peercompute buyer status 订单号
```

不确定付过没有时，和测试链逐单核对。只读，不付款：

```bash
uv run peercompute buyer reconcile
```

如果订单结束时币被暂停或账户被冻结，款项会留在合约里，恢复后领取。没有待领款时，这条命令什么也不做：

```bash
uv run peercompute market collect
```

| 情况 | 怎么办 | 钱 |
|---|---|---|
| 买家程序或电脑关了 | 重新打开，用 `buyer fetch 订单号` 取回答，**不要重新买** | 不会重复付款 |
| 卖家收了钱不交付 | 交付期限（默认 5 分钟）过后用 `buyer refund 订单号`，不需要卖家同意 | 全额退回 |
| 卖家推理时断线 | 卖家重启后自动退款，不会重跑 | 全额退回 |
| 买家收到后不表态 | 验收期（默认 10 分钟）过后，卖家程序自动收款 | 按验收结算 |
| 按量单读到一半断线 | 用同一个请求再问一次，接着读，见[流式与按量计费](streaming.zh-CN.md) | 只付一次 |
| 放回了旧备份 | 先对账，见[故障恢复与对账](recovery.zh-CN.md) | 对不上时停止新单，不当作没付款 |
| 转发程序或大厅关了 | 不影响订单，命令行照常可用，见[没有中心也能成交](no-center.zh-CN.md) | 不变 |
| 测试链停了 | 只能查看本机记录：`buyer orders --offline` | 暂时动不了 |

所有退款都要另付少量测试手续费（Gas），它不退。

## 6. 升级和退回旧版

```mermaid
flowchart TD
    A[停止程序] --> B[upgrade check：看有几张单没结束]
    B --> C[upgrade run：备份、演练、迁移、对账]
    C -->|对不上| D[停止，备份还在]
    C -->|对上了| E[启动新版]
    E --> F{要退回旧版吗}
    F -->|不用| G[旧单全部结束后删除备份]
    F -->|要| H[upgrade rollback：写出旧格式的合约地址]
    H -->|有旧版不认识的未结单| I[拒绝，先用新版处理完] --> H
    H -->|没有| J[启动旧版，成交记录都保留]
    E -.数据库损坏.-> K[upgrade restore：从备份恢复]
```

先在终端 2 按 Ctrl+C 停止卖家。查看还有几张单没结束，不改动任何东西：

```bash
uv run peercompute upgrade check .peercompute/provider
```

换成新版程序后执行。中途断了，再执行一次就会接着做。如果测试链是旧版建的，要先[补上新合约](upgrade-lab.zh-CN.md#3-操作)：

```bash
uv run peercompute upgrade run .peercompute/provider
```

要退回旧版。`--format` 填旧版的格式号，见[兼容矩阵](upgrade-lab.zh-CN.md)：

```bash
uv run peercompute upgrade rollback .peercompute/provider deployment-old.json --format 5
```

之后用旧版程序和 `deployment-old.json` 启动，并删掉配置里旧版不认识的段落。退回旧版不会恢复旧数据库，所以升级后的成交不会丢。买家的文件夹是 `.peercompute/buyer`，命令相同。

双方不必同时升级。对方版本太旧、做不到你要的计费方式时，会在付款前明确拒绝，见[兼容矩阵](upgrade-lab.zh-CN.md#1-兼容矩阵)。

### 旧单怎么结束

合约没有管理员，不能修改或暂停。**旧单一直按下单时的合约和规则结算，升级、退回或停用程序都不改变它。**

| 订单状态 | 谁可以结束它 | 结果 |
|---|---|---|
| 只有报价，没付款 | 不用处理，会自己过期 | 没有花钱 |
| 已付款，未交付 | 卖家随时可以退款；交付期限过后任何人都可以 | 买家拿回全款 |
| 已交付，未决定 | 买家验收或拒收；验收期过后任何人都可以替卖家收款 | 按规则结算 |
| 已结算、已拒收、已退款 | 已经结束 | 不会再变 |

## 7. 退出市场

重新启动卖家后撤牌。撤牌后别人买不到，已付款的单仍要做完：

```bash
uv run peercompute market withdraw chat
```

停止卖家，确认 `unfinished` 是 0：

```bash
uv run peercompute upgrade check .peercompute/provider
```

最后在终端 1 按 Ctrl+C 关掉测试链，再删除 `.peercompute` 文件夹，以及 `deployment.json`、`deployment-old.json`、`question.txt`、`reason.txt` 和 `reply.txt`。**`.peercompute` 里有测试密钥和订单记录，删掉就找不回来了**，未结束的单也无法再操作。

## 8. 这份指南没有证明什么

没有真实模型，没有评判回答质量，没有跨网络实测，没有真实 USDC。完整清单见[联合验收](acceptance.zh-CN.md#7-没有证明的事)。
