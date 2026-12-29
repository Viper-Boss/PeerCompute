# PeerCompute V0.1.1 使用指南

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
| `src/peercompute/store.py` | 卖家订单记录，决定结果保留多久 |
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

订单异常时的处理：

| 情况 | 结果 |
|---|---|
| 推理失败，或模型服务报告的输出超过买家上限 | 不提交摘要，立即全额退款；退款失败会自动重试 |
| 推理完成但暂时无法上链 | 保留结果，约每 5 秒重试；超过交付期限则退款 |
| 对同一报价再次付款 | 参数相同则接着原订单继续，参数不同则拒绝；都不会再次扣款或改动原记录。中断前已完成的授权会直接沿用，不重复授权 |
| 同一目录重复启动卖家 | 第二个程序直接退出，不影响正在运行的卖家和订单 |
| 买家校验结果不通过 | 显示订单状态、验收截止时间和可选操作，不替买家决定 |

结果保留到以下两者中较晚的时间：验收截止时间；上链后满 `result_ttl`（以报价时的配置为准，默认一小时）。未结束的订单不会删除结果；连不上链时也不删除。

订单号就是报价的 EIP-712 摘要，因此它绑定了报价的全部内容、链和合约，同一报价只能付款一次。

## 3. 安装

在 Windows PowerShell 里，命令相同，但 `&&` 需要 PowerShell 7；旧版请分成两行运行。

需要 Node.js、[uv](https://docs.astral.sh/uv/) 和 Python 3.11 以上。Foundry 随 `npm ci` 安装，不用单独装。

```bash
npm ci --prefix contracts && uv sync
```

一键演示（自动启动测试链、卖家和买家，结束后清理）：

```bash
uv run python scripts/demo.py config/provider.simulated.toml
```

双节点与中断恢复验收（一条命令，约 1 分钟，Windows 上更久）：

```bash
uv run python scripts/two_nodes.py
```

它在临时目录里启动测试链、卖家、独立的买家命令行程序和一个可计数的模拟模型。买家和卖家各用自己的目录、密钥、订单记录和 `deployment.json` 副本，只通过本机回环 HTTP 和测试链往来，端口全部动态分配。依次检查六个场景：正常买卖、卖家地址不符、报价超过上限、推理中强制结束买家、推理中强制结束卖家、卖家重启后的新订单。

结果以 JSON 输出，逐场景列出状态、三方余额变化、付款次数、推理次数和结单次数，最后是清理结果。`"passed": true` 且退出码为 0 才算通过；任何检查失败、超时（`--timeout`，默认 300 秒）或清理不干净，退出码都不是 0。报告只有固定的类别、场景和步骤名称，以及数值和真/假值，不会出现异常原文或子程序的输出，因此不含密钥、管理令牌、提示词和输出正文。失败时看 `error` 里的场景、类别、步骤和退出码。

**这仍是单机回环验收，也没有运行真实模型。** 两台电脑在不同网络之间的交易尚未测试，步骤见后文。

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
| 查看全部订单 | `peercompute buyer orders` |
| 离线列出本机的订单记录 | `peercompute buyer orders --offline` |
| 查看一个订单的金额、状态、截止时间和下一步 | `peercompute buyer status 订单号` |
| 离线查看本机已保存的回答 | `peercompute buyer result 订单号 --show` |
| 只接受指定卖家或权重 | `buyer buy` 加 `--seller 地址`、`--weights SHA256` |
| 恢复备份或崩溃后，和链上逐单核对 | `peercompute buyer reconcile`、`provider reconcile`，见[故障恢复与对账](recovery.zh-CN.md) |
| 暂停 / 恢复 / 查看卖家 | `peercompute provider pause`、`resume`、`status` |

### 断线或重启后找回订单

付款前，订单已经写入买家目录（`--home`）。程序中断、电脑重启或网络断开后，**不需要重新购买**：

1. 列出自己的订单，找到订单号：

```bash
uv run peercompute buyer orders
```

它只读取，不新建目录、密钥或锁，没有密钥也能用。正常的订单只有 `order`、`state`、`amount` 三项；有问题的订单另有 `problem` 说明原因，不影响其他订单：

- `"verified": true`：链上状态可信，但本机记录不能使用
- `"verified": false`：无法核实，例如连到了另一条测试链。此时 `state` 为空，`amount` 是报价金额，记录不能使用时为空。退出码为 1，与 `buyer status` 一致。这不代表已付款、已交付或已退款

连不上测试链，或没有部署文件时，改用下面的命令。它只读取本机文件：

```bash
uv run peercompute buyer orders --offline
```

2. 查看这个订单现在的状态和能做的事：

```bash
uv run peercompute buyer status 订单号
```

3. 按 `next_steps` 里的命令操作，例如取回结果（不会重复付款或推理）：

```bash
uv run peercompute buyer fetch 订单号
```

`buyer status` 只读取本机记录和测试链，不联系卖家或模型，不发交易，也不新建任何文件。输出示例（节选）：

```json
{
  "verified": true,
  "state": "Delivered",
  "amount": 250000,
  "deadlines": {"review": {"passed": false, "seconds_left": 540}},
  "next_steps": [
    {"command": "buyer fetch 0x…", "effect": "ask the seller for the result; never pays or runs it again"},
    {"command": "buyer confirm 0x…", "effect": "all 250000 to the seller"},
    {"command": "buyer reject 0x…", "effect": "125000 to you, 125000 to the seller"}
  ]
}
```

| 状态 | 截止时间前（含截止那一秒） | 截止时间后 |
|---|---|---|
| `Funded` 已付款 | 可以取结果；还不能自己退款 | 可以全额退款 |
| `Delivered` 已交付 | 可以取结果、确认、拒收（各得一半，奇数多出的 1 归买家） | 不能再拒收；仍可取结果和确认；卖家随时可以收款 |
| `Settled` 已结算 | 款项已归卖家；卖家保留期内仍可取结果 | 同左 |
| `Rejected` / `Refunded` | 已结束，款项已分配或全额退回 | 同左 |

- 截止时间按测试链的区块时间判断，不看电脑时钟。**交易以它所在区块的时间为准**，临近截止才发出的交易可能来不及
- `"verified": false` 表示无法核实，此时退出码为 1，`meaning` 说明原因：连不上测试链、换了合约地址，或测试链重启过。这不代表已付款、已交付或已退款
- `record_status` 是本机记录的情况：`ok` 可用，`missing` 没有记录，`unusable` 不能使用（损坏，或内容属于另一个订单）。后两种情况仍会显示链上状态，但不能取回结果；只要密钥还在，仍可按 `next_steps` 确认、拒收或退款

**查看本机已保存的回答**：取回成功的回答会保存在买家目录。卖家清除结果后，或者卖家和测试链都离线时，仍可查看：

```sh
uv run peercompute buyer result 订单号
```

```sh
uv run peercompute buyer result 订单号 --show
```

- 只读取本机的一个文件，不联网，不发交易，不新建或改写任何文件。放在别的目录时加 `--home 目录`
- 不加 `--show` 只显示检查结果，不显示回答。加了之后回答在 `output` 里，控制字符以 JSON 转义显示
- `result_received`：本机是否存有回答。`locally_consistent`：回答是否由卖家签名，并与这个订单、请求和模型配置一致。`checks_when_received`：当初收到时，包括链上摘要在内的检查结论，`passed` 通过，`failed` 没通过，`not recorded` 表示旧版记录没有保存这一项。`viewable`：现在能否显示，要求内容一致，且收到时没有检查失败
- 这三项互相独立，在 `buyer status` 的 `local_result` 里含义相同。例如收到时与链上摘要不符的回答，`locally_consistent` 仍是 `true`，但 `checks_when_received` 是 `failed`，`viewable` 是 `false`
- `chain_verified` 固定为 `false`：这个命令不查询链，不能说明订单已结算，也不能证明实际使用的模型。链上状态请用 `buyer status` 查询
- 退出码：`0` 有回答且检查通过；`1` 没有可用的记录或回答；`3` 有回答但检查不通过，此时即使加 `--show` 也不会显示内容
- 如果卖家已清除结果，本机也没有保存，回答就找不回来了

**离线列出订单**：`buyer orders --offline` 按订单号排序，不联网，不新建或改写任何文件，也不需要密钥和部署文件。放在别的目录时加 `--home 目录`，后续命令也要加同样的 `--home`。

```json
{
  "offline": true,
  "folder_found": true,
  "orders": [
    {"order": "0x…", "record_status": "ok", "result_received": true, "viewable": true,
     "command": "buyer result 0x… --show"}
  ],
  "other_files": 0
}
```

- 不显示回答、提示词和连接地址，也**不能说明**订单是否付款、交付或结算
- `command` 是本机查看命令；没有收到回答或记录不能使用时为空。有回答但不能显示时，命令不带 `--show`，用来查看原因
- 损坏或放错的记录标为 `unusable`，`problem` 说明原因，不影响其他订单
- `other_files` 是文件名不是 `订单号.json` 的文件数量，例如复制时改了名的备份。改回原来的文件名才会列出
- 目录不存在时退出码为 1；目录存在但没有订单时列表为空，退出码为 0

**从备份还原**：把 `test-key` 和 `orders` 目录下的 `订单号.json` 一起放回买家目录。

- 每个文件只能用原来的文件名。程序会按签名报价重新计算订单号，内容和文件名不符时拒绝使用，不会联系卖家，也不会改写任何记录。请删掉放错的文件，换成这个订单自己的备份
- 只有订单记录、没有密钥时，可以用 `orders`、`status`、`result` 查询，不能操作。`fetch`、`confirm`、`reject`、`refund` 会直接退出，不联系卖家和测试链，也不会新建目录或密钥。请检查 `--home` 是不是原来的买家目录，以及 `test-key` 是否已还原。新密钥无法操作原来的订单
- 反过来，密钥还在、订单记录丢失时，仍可确认、拒收和退款，但不能取回结果
- 记录里有提示词和回答，备份也要妥善保管

暂停后不再报价。已付款但未开始的订单会主动退款，不需要买家再次请求：清扫每 5 秒一次，正常情况下约 5 秒内完成，连不上链时会持续重试。暂停前签发、暂停期间才付款的订单同样会退。正在推理的会完成。

暂停和开工由数据库排出先后：`pause` 返回时还没开工的订单，之后不会再开工；已经开工的会完成一次。`pause` 不会等待正在运行的模型。

暂停状态会保存，重启后仍是暂停。

恢复接单以**一个区块高度 C** 为界，所有订单用同一个标准：

| 付款时间 | 结果 |
|---|---|
| 所在区块 ≤ C，且未开工 | 全额退款 |
| 所在区块 > C | 正常订单 |

- 仍显示暂停（`accepting: false`）时到账的付款，一定退款；`resume` 返回之后的付款，一定有效
- 两者之间有一个很短的"切换中"阶段：`accepting` 已经是 `true`，但暂时不报价、不开工，请求会收到 `busy`。已付款的订单，买家程序会在等待时间内（`--wait`，默认 300 秒）自动重试；询价不会自动重试，`buyer buy` 会报错退出，此时还没有付款，重新运行即可。这时到账的付款只看区块高度，与检查顺序无关，同一区块内的付款处理结果一定相同
- 退款名单、C 和解除暂停一次性写入数据库。写入前出错或崩溃，仍是暂停；写入后崩溃，重启会继续退款。连不上链时 `resume` 报错并保持暂停，稍后重试即可
- `provider status` 的 `resumed_after_block` 就是最近一次的 C，可以与付款交易所在区块核对
- 没人付过款的旧报价仍然有效，恢复后可以正常付款使用

`buyer fetch` 先用签名请求索取已有结果，不会附带你的问题。只有卖家明确表示还没开始，并且测试链显示订单仍已付款、未到交付期限时，才会发送问题来启动推理。超时、限流或测试链读取失败时，会先再次索取结果，不会直接重发问题。

收到的回答先校验，通过后才显示。没有通过时只显示原因、验收期限和可选操作，退出码为 3，不会自动确认或拒收。之后仍可再次 `fetch`；以前收到的正确回答不会被覆盖。

### 控制接单量

在卖家配置的 `[offer]` 中设置，修改后重启卖家生效。旧配置不用改，没有写的项使用默认值：

```toml
[offer]
max_open_orders = 1000    # 未结订单上限，1 到 100000
max_concurrency = 1       # 卖家程序同时等待的推理数量，1 到 64
inference_timeout = 120   # 单次推理的超时（秒）
```

- **未结订单**包括未付款的报价、已付款、推理中、等待买家确认和等待退款的订单。达到上限后，新的询价在付款前就会收到 `busy`，不会留下报价
- 已经发出的报价不受影响：满额时照样可以付款、推理、取回结果、退款和收款
- 名额在这些时候空出，都由每 5 秒一次的清扫处理，会晚几秒：
  - **没人付款**：区块时间超过报价的付款截止时间（发出后 `quote_ttl` 秒，示例配置为 2 分钟），并且链上确认没有付款。截止那一秒仍可付款
  - **已付款，但买家一直没有请求推理**：区块时间超过链上的交付截止时间（付款后 `delivery_window` 秒），卖家自动全额退款。退款失败会一直重试，期间仍占名额
  - 结算、拒收或退款之后
- 每份订单按自己的报价和链上记录计算期限。重启、调低上限或修改 `quote_ttl`、`delivery_window` 只影响新报价
- 已经开始的推理不会被清扫、退款或暂停打断
- 连不上测试链时，不删除也不释放任何订单，恢复后再处理。只有某一单读取失败时，其他订单照常处理；只有付款记录读不到时，到期的订单仍会逐单查询并处理
- 已知付过款的订单（包括已交付待收款、等待退款的），如果当前的测试链查不到，**不会**当作已退款或已结束：记录、回答和名额都保留，日志显示 `kept`。重新连上原来的测试链后，会自动继续退款或收款。只有链上确认已退款、已结算或已拒收，或者自己的退款、收款交易成功，订单才算结束
- 如果测试链是重新开始的，旧订单不会再出现，请给卖家换一个新目录，否则它们会一直占用名额
- 上限设得很小时，几份没人付款的报价就能占满名额，直到付款截止
- 调低上限不会丢弃已有订单，降到上限以下后才接受新询价
- **推理名额**用完时仍会报价。已付款的订单收到 `busy`，买家程序在 `--wait` 时间内自动重试

**`max_concurrency` 不等于模型服务的实际并发。** 它统计的是卖家程序占用的名额。推理超时后，订单会退款，名额立即空出，后续订单可以继续；但模型服务如果没有响应断开的连接，可能仍在处理旧请求。这时即使 `max_concurrency = 1`，模型服务也可能同时处理两个请求。请在模型服务自身限制并发：

- llama.cpp 的 `llama-server`：`--parallel 1`（[官方说明](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)）
- Ollama：环境变量 `OLLAMA_NUM_PARALLEL=1`（[官方说明](https://docs.ollama.com/faq)）

超过限制的请求会在模型服务里排队，排队时间也计入 `inference_timeout`。这两项设置取自官方文档，本项目没有实测。

`provider status` 显示当前用量：

| 字段 | 含义 |
|---|---|
| `quotes.open` | 现在是否报价 |
| `quotes.reason` | 不报价的原因：`paused` 暂停、`resuming` 正在恢复、`checking` 正在和链上对账、`full` 未结订单已满；`explanation` 是文字说明 |
| `capacity.open_orders` | 未结订单的上限 `limit`、占用 `used`、剩余 `free` |
| `capacity.inference` | 卖家程序推理名额的上限、占用、剩余和超时秒数，不含模型服务仍在处理的旧请求 |

这些只在本机管理接口显示，公开接口不透露容量数字。

密钥目录（`--home`）必须是新目录或空目录，程序会把它设为仅本人可访问，不会改动已有其他文件的目录。

测试链收到交易立即出块，空闲时每秒出一个空块，这样到期的退款和收款不依赖其他交易。退款和收款以区块时间为准，可能比电脑时钟晚一两秒。

重启 `dev chain` 会得到一条全新的链，旧订单随之消失。

多个卖家挂牌、买家比价和 1% 维护费见[市场指南](market.zh-CN.md)。本页的直接交易不收费。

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

Windows PowerShell 改用 `$env:PEERCOMPUTE_RPC = "http://卖家机器名.你的网络.ts.net:8545"`。然后购买：

```bash
uv run peercompute buyer buy https://卖家机器名.你的网络.ts.net --max-spend 250000 --seller 卖家地址 --prompt "你好"
```

验收：双方执行 `buyer orders` 与 `provider status`，订单应为 `Settled`，卖家余额增加 250000。两台电脑的时钟误差应小于一分钟。结束后只关闭本次增加的两个转发，不影响你原有的 Tailscale 配置。如果 443 或 8545 端口原本就有转发，请先换用别的端口：

```bash
tailscale serve --https=443 off
```

```bash
tailscale serve --tcp=8545 off
```

| 双机测试清单 | 在哪台做 |
|---|---|
| 启动测试链、卖家、模型，建立转发 | 卖家 |
| 用 `buyer info` 打开卖家地址，确认能连上 | 买家（必须在另一网络） |
| 完成一笔购买并确认，核对双方余额 | 两台都要 |
| 付款后断开买家网络，恢复后用 `buyer fetch` 取回结果 | 买家 |
| 买家付款后立即离线，卖家暂停，确认订单退款 | 两台都要 |
| 付款后关闭卖家程序，过期后买家用 `buyer refund` 退款 | 两台都要 |

拒收、超限输出、重复付款、崩溃恢复已有单机自动测试，不必重复。双机通过只证明连通性和交易流程，不证明模型真实性，也不证明可以安全接入真实资产。

如果改用会在第三方服务器解密的 HTTPS 隧道，该服务商也能看到提示词和结果。

## 7. 安全设计与已知局限

已做：
- 所有服务只监听 127.0.0.1；管理接口使用独立端口和令牌
- 对外只有 4 个接口，没有执行命令、访问文件或转发网址的功能；模型地址只能是本机
- 限制请求大小、频率、并发和推理时间
- 付款前校验报价，不采信卖家自报的合约地址；请求和取结果都要买家签名
- 日志不含提示词、结果和密钥；卖家不存储提示词，结果到期后删除（见第 2 节）
- 密钥目录仅限当前用户：Linux 用文件权限位，Windows 用访问控制列表，两者都有自动测试。管理员始终可以读取；加密磁盘、备份和同步盘不在保护范围内

局限：
- **拒收规则可被双方利用**：买家可以拿到结果后只付一半，卖家可以交垃圾结果拿一半。因此合约限制单笔不超过 10 mUSD
- **卖家提交摘要后可以不给结果**，买家只能拒收拿回一半
- **不能证明模型**；用量由卖家的模型服务报告，按次收费，用量不影响金额。超限检查也依赖这个自报数字，能拦住出错的模型服务，拦不住故意少报的卖家
- 卖家能看到提示词；买家本地的订单文件含提示词和结果，权限仅限本人，不会自动删除
- 退款和收款依赖有人发起交易：卖家程序关闭期间不会自动收款或退款，重新启动后会补做；买家可以在交付期限后自己退款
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
