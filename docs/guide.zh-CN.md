# PeerCompute V0.1 使用指南

仅限本地测试链，测试币没有任何价值。程序没有导入私钥的功能，**不要把真实钱包的私钥放进本项目**。

## 1. 架构

```mermaid
flowchart LR
  subgraph B[买家电脑]
    BC[买家命令行] --- BK[(测试密钥与订单记录)]
  end
  subgraph P[卖家电脑，全部只监听 127.0.0.1]
    PUB[对外接口 :8700] --> SVC[订单服务] --> M[模型服务 :8080]
    ADM[管理接口 :8701] --> SVC
    SVC --- DB[(订单数据库)]
  end
  C[(测试链 Anvil<br/>托管合约 + 测试币)]
  BC -- HTTPS --> PUB
  BC --> C
  SVC --> C
```

| 文件 | 作用 |
|---|---|
| `contracts/src/PeerComputeEscrow.sol` | 单笔订单托管合约，无管理员、不收费、不可升级 |
| `src/peercompute/protocol.py` | 报价、请求、收据的格式与 EIP-712 签名 |
| `src/peercompute/provider.py` | 卖家：报价、核实付款、只推理一次、提交摘要 |
| `src/peercompute/buyer.py` | 买家：付款前校验报价，确认前校验结果 |
| `src/peercompute/verify.py` | 可替换的验证接口，目前只有一致性校验 |
| `src/peercompute/backends.py` | 模拟后端与 OpenAI 兼容后端 |

## 2. 一笔交易

```mermaid
sequenceDiagram
  participant B as 买家
  participant S as 卖家
  participant C as 托管合约
  B->>S: 请求报价（附买家地址）
  S-->>B: 签名报价
  B->>B: 校验签名、合约、币种、模型、支出上限
  B->>C: fund：锁入测试币
  B->>S: 签名请求（订单号 + 加盐提示词摘要）+ 提示词
  S->>C: 核实订单状态与金额
  S->>S: 推理（每单最多一次）
  S->>C: deliver：提交加盐的输出摘要
  S-->>B: 结果、用量、签名收据
  B->>B: 核对收据与链上摘要
  B->>C: confirm：付款给卖家
```

```mermaid
stateDiagram-v2
  [*] --> Funded: 买家付款
  Funded --> Delivered: 卖家在期限内提交摘要
  Funded --> Refunded: 超过交付期限（任何人可触发），或卖家主动退款
  Delivered --> Settled: 买家确认，或验收期结束仍无操作
  Delivered --> Rejected: 买家在验收期内拒收，双方各半
```

订单号就是报价的 EIP-712 摘要，因此它绑定了报价的全部内容、链和合约，同一报价只能付款一次。

## 3. 安装

需要 Node.js、[uv](https://docs.astral.sh/uv/) 和 Python 3.11 以上。Foundry 随 `npm ci` 安装，不用单独装。

```bash
npm ci --prefix contracts && uv sync
```

一键演示（自动启动测试链、卖家和买家，结束后清理）：

```bash
uv run python scripts/demo.py config/provider.simulated.toml
```

## 4. 分步运行（同一台电脑）

以下命令都在项目根目录运行，长期运行的命令各占一个终端。

终端 1，启动测试链并部署合约，地址写入 `deployment.json`：

```bash
uv run peercompute dev chain
```

终端 2，生成双方的测试地址：

```bash
uv run peercompute provider address
```

```bash
uv run peercompute buyer address
```

给两个地址发测试币（卖家也需要测试 ETH 付手续费）：

```bash
uv run peercompute dev faucet 卖家地址
```

```bash
uv run peercompute dev faucet 买家地址
```

终端 3，启动卖家：

```bash
uv run peercompute provider run config/provider.simulated.toml
```

终端 2，购买。金额单位是 mUSD 的最小单位，`250000` 即 0.25 mUSD。付款前和确认收货前都会询问：

```bash
uv run peercompute buyer buy http://127.0.0.1:8700 --max-spend 250000 --prompt "你好"
```

命令行里的提示词会留在 shell 历史中，私密内容请用 `--prompt-file`。

| 其他操作 | 命令 |
|---|---|
| 断线后取回结果（不会重复付款或推理） | `peercompute buyer fetch 订单号` |
| 确认 / 拒收 / 超时退款 | `peercompute buyer confirm`、`reject`、`refund` 加订单号 |
| 查看订单 | `peercompute buyer orders` |
| 只接受指定卖家或权重 | `buyer buy` 加 `--seller 地址`、`--weights SHA256` |
| 暂停 / 恢复 / 查看卖家 | `peercompute provider pause`、`resume`、`status` |

暂停后不再报价；已付款但未开始的订单会退款，正在推理的会完成。

重启 `dev chain` 会得到一条全新的链，旧订单随之消失。

## 5. 真实模型

示例使用 [Qwen2.5-0.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF)（Apache-2.0，可商用，491 MB，CPU 可运行）：

```bash
mkdir -p models && curl -L -o models/qwen2.5-0.5b-instruct-q4_k_m.gguf https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf
```

核对哈希，应为 `74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db`：

```bash
uv run peercompute hash-file models/qwen2.5-0.5b-instruct-q4_k_m.gguf
```

启动模型服务（首次会编译 llama.cpp，需要 C++ 编译器和 CMake）：

```bash
uv run --no-project --with "llama-cpp-python[server]==0.3.38" python -m llama_cpp.server --model models/qwen2.5-0.5b-instruct-q4_k_m.gguf --model_alias qwen2.5-0.5b-instruct --host 127.0.0.1 --port 8080 --n_ctx 4096
```

然后运行演示，或在第 4 节里改用这个配置：

```bash
uv run python scripts/demo.py config/provider.qwen.toml
```

使用 Ollama 时，把 `backend.url` 改为 `http://127.0.0.1:11434/v1`，`backend.model` 改为 Ollama 中的模型名，并如实修改 `[terms]`。Ollama 尚未实测。

`[terms]` 是卖家签名的声明，不是证明。设置 `backend.weights_file` 后，启动时会核对该文件的哈希，但程序无法确认模型服务真的加载了它。

## 6. 两台电脑、不同网络（尚未测试）

推荐用 [Tailscale](https://tailscale.com/) 组建只有双方设备的私网。**Anvil 自带修改余额、冒充账户的功能，绝不能暴露到公网**；即使在私网里，能连上它的人也能随意改测试余额。

卖家电脑：按第 4 节启动测试链和卖家，然后只转发这两个端口（不要转发 8701 和 8080）：

```bash
tailscale serve --bg --https=443 http://127.0.0.1:8700
```

```bash
tailscale serve --bg --tcp=8545 tcp://127.0.0.1:8545
```

把 `deployment.json` 和卖家地址通过可信渠道发给买家。买家安装项目，把 `deployment.json` 放在根目录，用 `buyer address` 生成地址发给卖家，由卖家执行 `dev faucet`。然后：

```bash
export PEERCOMPUTE_RPC=http://卖家机器名.你的网络.ts.net:8545
```

```bash
uv run peercompute buyer buy https://卖家机器名.你的网络.ts.net --max-spend 250000 --seller 卖家地址 --prompt "你好"
```

验收：双方执行 `buyer orders` 与 `provider status`，订单应为 `Settled`，卖家余额增加 250000。两台电脑的时钟误差应小于一分钟。结束后关闭转发：

```bash
tailscale serve reset
```

如果改用会在第三方服务器解密的 HTTPS 隧道，该服务商也能看到提示词和结果。

## 7. 安全设计与已知局限

已做：
- 所有服务只监听 127.0.0.1；管理接口使用独立端口和令牌
- 对外只有 4 个接口，没有执行命令、访问文件或转发网址的功能；模型地址只能是本机
- 限制请求大小、频率、并发和推理时间
- 付款前校验报价，不采信卖家自报的合约地址；请求和取结果都要买家签名
- 日志不含提示词、结果和密钥；卖家不存储提示词，结果默认一小时后删除

局限：
- **拒收规则可被双方利用**：买家可以拿到结果后只付一半，卖家可以交垃圾结果拿一半。因此合约限制单笔不超过 10 mUSD
- **卖家提交摘要后可以不给结果**，买家只能拒收拿回一半
- **不能证明模型**；用量由卖家的模型服务报告，V0.1 按次收费，用量不影响金额
- 卖家能看到提示词；买家本地的订单文件含提示词和结果，权限仅限本人，不会自动删除
- 频率限制由所有访客共用，恶意访客可以占满额度
- "优先保障本机用户"目前只靠并发上限（默认 1）和手动暂停，不会自动检测显卡占用
- 收款地址就是卖家的测试地址，不能另设
- 未经第三方安全审计

## 8. 测试

```bash
npm test --prefix contracts
```

```bash
uv run pytest
```

修改合约后，重新构建并同步 ABI：

```bash
npm run build --prefix contracts && python3 scripts/sync_artifacts.py
```
