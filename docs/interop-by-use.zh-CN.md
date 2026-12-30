# 独立 Node 客户端：双向按量成交

[市场互通与开放格式](interop.zh-CN.md) · [分段确认与争议](metered-disputes.zh-CN.md) · [升级与兼容矩阵](upgrade-lab.zh-CN.md)

本文说明独立的 Node 程序怎样按量买、按量卖，断线和重启后怎样继续，以及怎样避免悄悄换成更差的规则。

> **这不是第三方实现。** 三个 Node 程序由本项目作者按公开格式另写，不使用 `src/peercompute` 的代码。全部在本机测试链上用测试币运行。Node 卖家只输出配置里写好的**模拟文字**，不运行模型。

## 1. 四种组合

| 买家 | 卖家 | 状态 |
| --- | --- | --- |
| Python | Python | 原有功能 |
| Node | Python | 新增分段确认（以前只会旧规则和固定价） |
| Python | Node | 新增 |
| Node | Node | 新增 |

直连免费，市场收 1%，两种方式都测过。

| 文件 | 内容 |
| --- | --- |
| [`interop/client.mjs`](../interop/client.mjs) | 公开格式、签名、链上调用，以及原来的一次性买家 |
| [`interop/buyer.mjs`](../interop/buyer.mjs) | 能续读、能重启的买家 |
| [`interop/seller.mjs`](../interop/seller.mjs) | 按量卖家，只监听 `127.0.0.1` |

只需 Node 22，不装任何包。

## 2. 一单的过程

```mermaid
sequenceDiagram
    participant 买家
    participant 卖家
    participant 合约
    买家->>卖家: 读条款，核对双方都会的版本
    买家->>卖家: 签名询价
    卖家-->>买家: 签名报价，留一个名额
    Note over 买家: 先写入记录文件
    买家->>合约: 锁定最高金额
    买家->>卖家: 签名的问题
    loop 每一段
        卖家-->>买家: 新的文字
        买家->>卖家: 签名确认：到目前共收到多少字
    end
    卖家->>合约: 交付：总字数和最后一次确认
    卖家-->>买家: 签名收据
    买家->>合约: 验收、争议或拒收
```

卖家最多比已确认的内容多写一段。确认的是**累计字数**，所以丢一次、重复一次或晚到都不影响结果。确认只表示“收到了这些字”，不表示回答正确。

## 3. 不会静默降级

买家只接受自己写明的规则。默认只有分段确认一种。

| 卖家提供 | 买家没有另外说明 | 买家写明接受 |
| --- | --- | --- |
| 分段确认 | 成交 | 成交 |
| 只有旧的按量规则 | 拒绝，不询价、不付款 | 按旧规则成交 |
| 只有固定价 | 拒绝，不询价、不付款 | 按固定价成交 |
| 版本没有交集，或说明自相矛盾 | 拒绝 | **仍然拒绝**，不改用别的规则 |

写明的方式：

| 程序 | 接受旧的按量规则 | 接受固定价 |
| --- | --- | --- |
| Node 买家 | `"rules": ["staged", "metered"]` | 在 `rules` 里加 `"fixed"`，并写 `maxTokens` |
| Python 本机 API | `"earlier_rule": true` | `"billing": "fixed"`，或写 `max_tokens` |

**本机 API 的行为因此有变。** 以前卖家只有旧规则或固定价时，API 会直接使用。现在没有写明就返回 409（`other_rule` 或 `fixed_only`），不付款。已经下的单不受影响，用原来的键仍能取回。

**限制每单损失。** 两边都可以不设。只在本机检查，不告诉对方，也不改变上面的规则。写法、报错和例子见[每单损失限额](loss-limits.zh-CN.md#7-node-示例)。

| 程序 | 写法，金额是最小单位，要带引号 | 超过时 |
| --- | --- | --- |
| Node 买家 | `"lossLimit": {"most": "8200", "silent": true}` | 不付款，归还名额 |
| Node 卖家 | `"max_loss": "4100"` | 不签报价 |

## 4. 出问题时

| 情况 | 结果 |
| --- | --- |
| 断线、读到一半 | 从最后一个字继续读 |
| 同一请求重发 | 还是原来那一单，不会再付款，也不会再运行 |
| 付款成功但没收到回应 | 下次运行从链上查明，不再付款 |
| 买家程序被强行结束 | 用同一个记录文件重新运行，接着做 |
| 卖家写到一半被强行结束 | 重启后全额退款，不重新运行 |
| 卖家交付后没收到回应就被结束 | 重启后从链上查明，不重复交付 |
| 买家不再确认 | 等待到约定时间后停止，按已写内容交付 |
| 卖家报的字数更多 | 不会自动验收；买家可以争议 |
| 卖家逾期未交付 | 买家可全额取回 |
| 设了损失限额，又不知道上次付款是否成功 | 只查询，不再付款。报价到期且链上没有付款，才能重新下单 |
| 买家一直不表态 | 验收期结束后，卖家按所报字数收款 |
| 卖家不再出售 | 把 `rules` 改为 `[]` 重启，仍会完成旧单 |

计数不同只说明两边数得不一样，**不说明谁在欺诈**。

以前用 `client.mjs trade` 下的固定价单和旧按量单，可以把当时保存的证据文件交给 `buyer.mjs` 继续处理。

## 5. 复现

Node 买家对 Python 卖家，再反过来，各成交一次分段按量单，并核对余额：

```bash
uv run python scripts/interop_nodes.py
```

全部故障和版本组合：

```bash
uv run python -m pytest tests/test_interop_by_use.py
```

[一次完整结果](results/interop.json)。版本测试会从 git 取出真实的旧版 `ca8bd23` 来运行，需要完整的提交历史。

### 自己运行 Node 卖家

先按[使用指南](guide.zh-CN.md)启动测试链，得到 `deployment.json`。把下面内容存为 `seller.json`：

```json
{"rpc": "http://127.0.0.1:8545", "key": "node-seller-key", "deployment": "deployment.json", "home": "node-orders",
 "way": "direct", "port": 8020, "rules": ["staged"], "input_price": 100000, "output_price": 400000,
 "step": 20, "patience": 30, "max_input": 2000, "max_output": 2000, "delivery_window": 600, "review_window": 600,
 "quote_ttl": 120, "slots": 1, "pieces": ["这是", "一段", "模拟回答。"], "piece_ms": 100}
```

查看它的地址。第一次运行会生成一次性测试密钥：

```bash
node interop/seller.mjs address < seller.json
```

给这个地址领取测试链的手续费，把 `0x…` 换成上一步的地址：

```bash
uv run peercompute dev faucet 0x… --amount 0
```

开始出售：

```bash
node interop/seller.mjs serve seller.json
```

在市场出售时，把 `way` 改为 `market`，再加上 `"listing": "名字"`，它会自己挂到公告板。

### 自己运行 Node 买家

把下面内容存为 `order.json`，`seller` 填卖家的地址：

```json
{"rpc": "http://127.0.0.1:8545", "key": "node-buyer-key", "deployment": "deployment.json", "record": "order-1.json",
 "way": "direct", "url": "http://127.0.0.1:8020", "seller": "0x…", "prompt": "你好", "maxOutput": 500,
 "maxSpend": 1000000, "end": "confirm"}
```

第一次使用前，先加上 `"address": true` 运行一次，得到买家地址，再领取测试币：

```bash
uv run peercompute dev faucet 0x… --amount 5000000
```

下单。同一个 `record` 再运行一次，就是继续同一单：

```bash
node interop/buyer.mjs buy < order.json
```

`end` 可以是 `confirm`、`dispute`、`reject` 或 `none`。以后再决定时，把 `action` 加进同一个文件，可用 `view`、`fetch`、`stop`、`confirm`、`dispute`、`reject`、`refund`：

```bash
node interop/buyer.mjs act < order.json
```

## 6. 限制

- 作者相同，因此**不能说明格式已被别人独立实现或审查**。
- Node 卖家不运行模型，也不卖固定价。它只用于检验格式和流程。
- Node 买家不支持多机合并名额的卖家、浮动定价、议价和争议登记。遇到多机卖家会拒绝。
- 买家的记录文件里有问题和回答的原文，请自行保管或删除。卖家只保存回答，不保存问题。
- 卖家的订单文件不会自动清理。
- 限流按整个程序计算，不分买家。
- 自写的密码学代码不防计时攻击，**只能配合测试密钥使用**。
- 旧规则没有分段确认，拒收时仍有一半金额有争议风险。接受前请想清楚。
