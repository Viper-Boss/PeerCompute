# 节点登记与可选的 World ID 认证

**目前只做过本地模拟验证。** 没有向 World 发过任何请求，没有验证过任何真人。

## 1. 它说明什么，不说明什么

有效认证只说明一件事：某个验证方声称，该节点的经营者曾通过 World ID 证明自己是唯一真人。

- **不能证明**硬件、模型、速度、可靠性或回答质量
- **完全自愿**。未认证的节点照常挂牌、成交、结算和退款，费用同为 1%
- **只影响列表顺序**。不绕过预算，不替买家选择，也不付款

## 2. 列表顺序

1. 去掉不符合模型、预算、卖家条件的，以及过期、下架、暂停或连不上的
2. 认证有效的节点排在前面
3. 组内按信用分从高到低，同分按买家总价从低到高，再按节点编号排序

`market list` 每项都会显示 `operator_check`（认证状态）、`listed_first`（优先原因）、`score`（信用分）和 `record`（履约与退款次数）。信用分中认证最多占 5 分，其余只看履约。正常结算不足 20 笔或买家不足 10 个时，笔数显示为空。

买家不指定信任名单时，没有任何节点会被优先。

## 3. 登记节点（卖家）

在卖家配置中加一段：

```toml
[node]
id = "node-1"          # 长期不变；换了就是新节点
pool = "rig-1"         # 硬件资源池；共用同一套硬件的节点填同一个
gpu = "RTX 4090"
gpu_count = 1
vram_gb = 24
engine = "Ollama"
pool_concurrency = 1   # 整个资源池最多同时推理几个
# pool_folder = "/path/to/shared"   # 共用硬件的节点填同一个目录，不会公开
```

```bash
uv run peercompute market register config/provider.toml
```

```bash
uv run peercompute provider run config/provider.toml --market
```

```bash
uv run peercompute market publish config/provider.toml chat
```

- **硬件是卖家自己填的，未经验证。** 不要填序列号、IP 或姓名
- 改了 `[node]` 后，要重新登记、重启、重新挂牌。旧版本保留在链上，各有生效区间
- 订单绑定付款时的配置版本。旧版本的报价不能再付款；已付款未开始的订单在配置变更后不再推理，会退款
- 改挂牌名称不影响节点历史。没有节点信息的旧订单只计入卖家，不会猜测节点
- 共用硬件的容量限制只在同一台电脑、同一个 `pool_folder` 下有效

查看一个节点的配置历史、拒收与退款记录和认证：

```bash
uv run peercompute market node 节点编号
```

## 4. 本地模拟认证

所有“人”都是编造的，界面始终标注 `SIMULATED`。请勿填写真实姓名。

验证方配置 `verifier.toml`：

```toml
environment = "test"
port = 8710
```

生成验证方地址，再给它领取测试手续费：

```bash
uv run peercompute verifier address
```

```bash
uv run peercompute dev faucet 验证方地址 --amount 0
```

启动验证方：

```bash
uv run peercompute verifier run verifier.toml
```

卖家索取挑战：

```bash
uv run peercompute market certify-request config/provider.toml --verifier http://127.0.0.1:8710 --out request.json
```

代替 World App 生成模拟结果：

```bash
uv run peercompute verifier simulate request.json --person made-up --out result.json
```

卖家签名并提交：

```bash
uv run peercompute market certify-submit request.json result.json --verifier http://127.0.0.1:8710
```

买家的信任名单 `trust.toml`：

```toml
environment = "test"
verifiers = ["验证方地址"]
```

```bash
uv run peercompute market list --verifiers trust.toml
```

撤销（先停止 `verifier run`）：

```bash
uv run peercompute verifier revoke verifier.toml 节点编号
```

一键验收，约一分半钟：

```bash
uv run python scripts/certified_nodes.py
```

## 5. 将来接入真实 World ID

需要项目所有者另行批准，并在 World 开发者后台注册应用。配置如下，三项缺一不可：

```toml
environment = "staging"            # 或 sandbox、production
rp_id = "rp_..."
app_id = "app_..."
action = "peercompute-node"
signing_key_file = "/private/path/app-signing-key"
```

- 适配器向 `https://developer.world.org/api/v4/verify/{rp_id}` 原样转发 IDKit 返回的结果
- `certify-request` 输出的 `app_id`、`action`、`signal` 和 `rp_context` 就是 IDKit 所需的参数。**还缺一个调用 IDKit、显示二维码的页面**
- `test` 不接受真实应用的参数，其他环境缺少参数则拒绝启动。各环境的密钥和记录分开存放

依据的官方文档：[验证接口](https://docs.world.org/api-reference/developer-portal/verify)、[请求签名](https://docs.world.org/world-id/idkit/signatures)。

## 6. 防冒用

- 证明绑定验证方、卖家地址、节点编号、用途、环境和一次性挑战，挑战默认 5 分钟过期，还须由卖家密钥签名
- 逐项核对 World 的答复：总结果、单项结果、用途、环境、凭证种类、匿名标识，缺一项即视为未通过
- 一个人在同一验证方只能认证一个节点。换节点须先撤销，到期也不会自动解除
- 认证默认 30 天过期。过期、撤销、验证方不可用都只会失去优先，不影响交易
- 卖家不能给自己的节点发认证；换个地址自称验证方也没用，因为买家不信任它
- 证明和匿名标识不写日志、不上链。验证方只保存带密钥的摘要，用来识别重复

## 7. 信任边界

- **认证的可信度等于验证方的可信度。** 验证方可以说谎，买家只能选择信谁。合约本身不核对 World ID 证明
- **认证可以被转让**：通过认证的人可以把密钥交给别人
- **链上公开**某地址的节点已获认证，可能让同一地址的其他活动更容易被关联
- **硬件与配置始终是自述**
- 真实接口的答复格式只按文档和本地替身测试过。文档把用途、环境等字段标为可选，若真实答复省略它们，目前会判为未通过
