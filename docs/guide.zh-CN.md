[PeerCompute](../README.zh-CN.md) / 使用指南　·　[English](guide.en.md)　·　[订单恢复与接单控制](orders.zh-CN.md)　·　[测试报告](test-report-v0.1.1.zh-CN.md)

# 在本地完成一笔推理交易

第一次使用可直接跳到[安装](#install)。想在付款前检查报价、收到结果后自己决定是否放款，请按第 4 节分步运行。以下示例均使用 **V0.1.1**、本地链、临时账户和无价值的 mUSD。请勿使用真实钱包密钥。

多个卖家挂牌、买家比价和 1% 维护费见[市场指南](market.zh-CN.md)。本页的直接交易不收费。

[架构](#architecture) · [订单流程](#order) · [安装](#install) · [分步运行](#manual) · [真实模型](#model) · [双机测试](#network) · [局限](#limits) · [测试](#tests)

<a name="architecture"></a>

## 1. 架构

```mermaid
flowchart TD
  B["买家命令行"] -->|HTTP| P["卖家接口 · 8700"]
  A["本机管理 · 8701"] --> S["订单服务"]
  P --> S
  S --> M["模拟后端或本地模型"]
  S --- D[("订单记录")]
  B --> C["Anvil · 8545"]
  S --> C
  C --- E["托管合约 + mUSD"]
```

图中端口是手动运行时的默认值，演示脚本会另选空闲端口。卖家服务绑定 `127.0.0.1`。第 5 节的模型服务使用 `8080`。

| 源码 | 职责 |
| --- | --- |
| [PeerComputeEscrow.sol](../contracts/src/PeerComputeEscrow.sol) | 按订单托管款项，无管理员、不收费、不可升级。 |
| [protocol.py](../src/peercompute/protocol.py) | 定义报价、请求、收据和 EIP-712 签名。 |
| [buyer.py](../src/peercompute/buyer.py) · [verify.py](../src/peercompute/verify.py) | 付款前核对报价，确认前校验收据。 |
| [provider.py](../src/peercompute/provider.py) · [store.py](../src/peercompute/store.py) | 核实锁款、记录订单并暂存结果以便取回。 |
| [backends.py](../src/peercompute/backends.py) | 运行模拟推理或调用 OpenAI 兼容接口。 |

<a name="order"></a>

## 2. 订单流程

订单号是签名报价的 EIP-712 摘要，绑定交易条款、链和合约。同一报价只能锁款一次。

```mermaid
sequenceDiagram
  participant B as 买家
  participant P as 卖家
  participant E as 托管合约
  B->>P: 询价
  P-->>B: 返回带有效期的签名报价
  B->>B: 核对价格、条款和签名
  B->>E: fund
  B->>P: 发送签名请求和提示词
  P->>E: 核实锁款
  P->>P: 执行一次推理
  P->>E: 提交加盐的输出摘要
  P-->>B: 返回答案、用量和收据
  B->>B: 核对收据和摘要
  B->>E: confirm
```

| 当前状态 | 触发条件 | 结果 |
| --- | --- | --- |
| `Funded` | 卖家按时提交摘要 | `Delivered` |
| `Funded` | 卖家主动退款，或交付超时后任何人发起退款 | `Refunded` |
| `Delivered` | 买家确认，或验收超时后任何人调用 `claim` | `Settled` |
| `Delivered` | 买家在验收期内拒收，双方平分，余下的最小单位归买家。 | `Rejected` |

到期后仍需有人发送交易才能转账。卖家程序运行时每 5 秒检查一次未结订单。[推理失败、重复付款、崩溃等情况怎么处理](orders.zh-CN.md#trouble)。

<a name="install"></a>

## 3. 安装

准备 Git、Python 3.11 及以上版本、Node.js 22 和 [uv](https://docs.astral.sh/uv/)。npm 会安装 Foundry 工具。下面以 Bash 为例。在 Windows PowerShell 里，`uv` 和 `npm` 命令相同，变量改用 `$SELLER = uv run peercompute provider address` 和 `$env:名称 = "值"` 设置。

```bash
git clone https://github.com/Viper-Boss/PeerCompute.git
cd PeerCompute
npm ci --prefix contracts
uv sync
uv run python scripts/demo.py config/provider.simulated.toml
```

检查状态是否为 `Settled`、托管余额是否为零，以及 `checks` 中四项是否全部通过。演示会清理临时环境，下一节需另起一条测试链。

想看买卖双方作为独立程序运行，以及推理中强制结束任一方会怎样，运行[双节点验收](orders.zh-CN.md#two-nodes)：

```bash
uv run python scripts/two_nodes.py
```

<a name="manual"></a>

## 4. 分步运行

在项目根目录打开三个终端。终端 1 和 3 保持运行，其他操作都在终端 2 执行。

**终端 1 · 启动测试链**

```bash
uv run peercompute dev chain
```

等到生成 `deployment.json` 再继续。重启这个进程会创建一条新链，原订单不会保留在新链上。

**终端 2 · 创建并充值测试账户**

```bash
SELLER=$(uv run peercompute provider address)
BUYER=$(uv run peercompute buyer address)
uv run peercompute dev faucet "$SELLER" --amount 0
uv run peercompute dev faucet "$BUYER"
```

两个账户都会收到用于支付 Gas 的测试 ETH。只有买家需要 mUSD。

**终端 3 · 启动卖家**

```bash
uv run peercompute provider run config/provider.simulated.toml
```

**终端 2 · 查看报价并下单**

```bash
uv run peercompute buyer info http://127.0.0.1:8700
uv run peercompute buyer buy http://127.0.0.1:8700 --seller "$SELLER" --max-spend 250000 --prompt "What does a GPU do?"
```

支出上限以最小单位计，`250000` 代表 0.25 mUSD。锁款前核对报价，保存订单号，读完结果再确认。可用 `--weights SHA256` 限定卖家声明的权重摘要。`--prompt` 后的内容可能留在命令历史中。使用 `--prompt-file` 可以避免这一点，但卖家仍能看到提示词。

<a name="recover"></a>

### 断线取回与结算

将 `ORDER_ID` 替换为保存的订单号，根据订单状态选择操作。再次运行 `buy` 可能产生新订单。

| 目的 | 命令 |
| --- | --- |
| 列出全部订单 | `uv run peercompute buyer orders` |
| 查看一个订单的状态、期限和下一步 | `uv run peercompute buyer status ORDER_ID` |
| 取回原订单的结果 | `uv run peercompute buyer fetch ORDER_ID` |
| 离线查看已保存的回答 | `uv run peercompute buyer result ORDER_ID --show` |
| 确认付款 | `uv run peercompute buyer confirm ORDER_ID` |
| 验收期内拒收 | `uv run peercompute buyer reject ORDER_ID` |
| 交付超时后请求退款 | `uv run peercompute buyer refund ORDER_ID` |

> **选择暂不确认，订单仍然有效。** 若想按拒收规则分账，须在验收期结束前执行 `reject`。超时后卖家可以收取全款。

用 `uv run peercompute provider status` 查看卖家状态。将 `status` 换成 `pause` 或 `resume` 可暂停或恢复接单。暂停后不再报价。已付款但未开始的订单会主动退款，进行中的推理会继续完成。

[找回订单、备份还原、离线列表、暂停规则和接单上限的完整说明](orders.zh-CN.md)

<a name="model"></a>

## 5. 真实模型

[CPU 实测记录](test-report.zh-CN.md#receipt)使用了 [Qwen2.5-0.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF)。下载指定版本的 GGUF 文件，并和[卖家配置](../config/provider.qwen.toml)核对摘要。

```bash
mkdir -p models
MODEL=models/qwen2.5-0.5b-instruct-q4_k_m.gguf
curl -fL -o "$MODEL" https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf
uv run peercompute hash-file "$MODEL"
```

预期 SHA-256
`74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db`

摘要一致后，在同一终端启动模型。首次构建可能需要 CMake 和 C++ 编译器。

```bash
uv run --no-project --with "llama-cpp-python[server]==0.3.38" python -m llama_cpp.server \
  --model "$MODEL" --model_alias qwen2.5-0.5b-instruct \
  --host 127.0.0.1 --port 8080 --n_ctx 4096
```

在项目根目录另开终端运行演示。

```bash
uv run python scripts/demo.py config/provider.qwen.toml
```

如使用 Ollama（未实测），将 `backend.url` 改为 `http://127.0.0.1:11434/v1`，把 `backend.model` 改为已安装的模型名，并同步修改 `[terms]`。设置 `backend.weights_file` 后启动时会校验本地文件，仍无法证明模型服务实际加载了该文件。

<a name="network"></a>

## 6. 双机测试

> **尚未完成跨网双机实测。** 仅在两台可信设备组成的隔离私网中尝试。任何能访问 Anvil 的人都能修改测试余额。严禁向公网开放测试链，管理端口和模型端口也不要转发。

**卖家端。** 按[第 4 节](#manual)启动测试链、为卖家充值并启动服务。先检查 [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) 现有配置，确认转发端口未被占用再继续。

```bash
tailscale serve status
tailscale serve --bg --https=443 http://127.0.0.1:8700
tailscale serve --bg --tcp=8545 tcp://127.0.0.1:8545
```

**买家端。** 安装项目，通过可信渠道获取 `deployment.json`、卖家主机名和卖家地址。把文件放到项目根目录。只将 `uv run peercompute buyer address` 输出的地址发给卖家，由卖家执行 `uv run peercompute dev faucet BUYER_ADDRESS` 充值。两台电脑时钟偏差控制在一分钟内。替换下方主机名和卖家地址后运行。

```bash
HOST=provider.example.ts.net
SELLER=SELLER_ADDRESS
export PEERCOMPUTE_RPC="http://$HOST:8545"
uv run peercompute buyer buy "https://$HOST" --seller "$SELLER" --max-spend 250000 --prompt "Hello"
uv run peercompute buyer orders
unset PEERCOMPUTE_RPC
```

**验收与清理。** 按[双机测试清单](orders.zh-CN.md#checklist)逐项进行。买家订单应为 `Settled`，卖家运行 `uv run peercompute provider status` 核对余额增加 `250000` 个最小单位。在卖家端只关闭本次新增的两条转发。若换用在第三方解密的代理，该服务商也可能读取正文。

```bash
tailscale serve --https=443 off
tailscale serve --tcp=8545 off
tailscale serve status
```

<a name="limits"></a>

## 7. 局限

- **交易公平性。** 买家可以读完再拒收，卖家也可以只交摘要。拒收按比例分账，无人仲裁。开发环境每单上限为 10 mUSD。
- **验证范围。** 模型和用量由卖家报告。V0.1.1 按次计费，用量不影响价格。卖家的测试地址就是收款地址。
- **隐私。** 卖家能读取提示词，结果保留到验收结束，[默认至少一小时](orders.zh-CN.md#trouble)，订单数据库保存在本机。买家的订单文件会保留提示词和结果，请勿分享 `.peercompute/`。
- **容量。** 默认并发为 1，所有访客共享频率限制。机主可手动暂停接单，也可[限制未结订单](orders.zh-CN.md#capacity)，目前不会自动检测显卡占用。

提交报告前请阅读[安全说明](../SECURITY.md#中文)。

<a name="tests"></a>

## 8. 测试

```bash
npm test --prefix contracts
uv run pytest
```

如果修改了合约，请先构建并同步 ABI，再运行测试。

```bash
npm run build --prefix contracts
uv run python scripts/sync_artifacts.py
```

[查看测试记录](test-report-v0.1.1.zh-CN.md) · [返回项目首页](../README.zh-CN.md)
