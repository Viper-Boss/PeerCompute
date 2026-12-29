# 协议升级与回退手册

[路线图](exchange.zh-CN.md) · [当前协议](protocol.zh-CN.md) · [动态定价与闲时出售](pricing.zh-CN.md)

这是一套拟采用的变更流程。当前市场快照为 [709e59c](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/README.md)。先写清旧订单由哪套程序和合约收尾，再决定新版本何时接单。版本不能只看软件发行号。

## 改哪个部分

| 需求 | 先查这些文件 | 需要同步维护 |
| --- | --- | --- |
| 添加卖家配置、闲时调度 | [config.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/config.py)、[provider.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/provider.py)、[load_report.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/load_report.py) | 配置缺省值、模型适配、共享池、暂停及崩溃恢复 |
| 改挂牌、预留或定价 | [market.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/market.py)、[nodes.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/nodes.py)、[buyer.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/buyer.py) | 买卖两端校验、费用预览、合约约束、旧挂牌 |
| 新增签名消息或改计费单位 | [protocol.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/protocol.py)、[chain.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/chain.py) | 版本协商、测试向量、签名域、结算合约、序列化顺序 |
| 改订单持久化与重试 | [store.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/store.py)、[local.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/local.py) | 迁移、备份恢复、进程互斥、结果保留窗口 |
| 改评分、认证或比较页 | [insights.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/insights.py)、[evidence.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/evidence.py)、[worldid.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/worldid.py)、[comparison.py](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/comparison.py) | 规则版本、证据时段、缺失值、排序、离线页面和隐私门槛 |
| 改分账、争议或收费地址 | [市场合约](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/contracts/src/PeerComputeMarket.sol)、[节点市场](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/contracts/src/PeerComputeNodeMarket.sol)、[测试链部署](https://github.com/Viper-Boss/PeerCompute/blob/709e59c07e2efee70b3949acca8ecd57daf9e99c/src/peercompute/devchain.py) | 新合约、部署清单、构建产物、历史索引、对账和说明书 |

## 先判断兼容性

```mermaid
flowchart TD
    A[提出变更并确定旧订单处理办法] --> B{会改变签名或金额含义吗}
    B -->|否| C{旧端能识别新增字段吗}
    C -->|能| D[保留旧默认值并测试兼容]
    C -->|不能| E[新消息版本或独立端点]
    B -->|会| E
    E --> F{改变链上约束或分账吗}
    F -->|会| G[部署新的本地测试合约]
    F -->|不会| H[双方显式选择能力]
    G --> H
    H --> I[新旧并行，旧单按原条款收尾]
    D --> I
    I --> J{对账与恢复通过吗}
    J -->|否| K[停新单，保留旧单处理和取回]
    J -->|是| L[记录版本与证据，提交评审]
```

- **消息格式**。当前 `Message` 拒绝额外字段。新增可选字段也可能破坏旧客户端。节点订单的 `binding` 在不适用时省略。新能力优先用独立端点或明确版本选择，不能悄悄修改旧签名的含义。
- **链上规则**。当前市场费率为常量，维护地址在部署时固定。若要改变费率、收款地址、仲裁权或锁款条件，需另行评审、部署新的测试合约并发布对应清单。旧单按原合约、原签名和原期限收尾。
- **本地状态**。变更前停止新接单，记录未终结订单、在途交易、未过期报价与当前区块。在隔离目录验证备份可恢复，保留旧格式读取能力。禁止将密钥、管理令牌、部署文件或个人订单库提交仓库。
- **索引与评分**。以链、合约、区块哈希、交易和日志位置标识事件。遇到重组回到共同祖先重放。不修改历史事件，评分修订展示新旧规则差异，缺证仍标未知。

## 例子：给固定价加入动态报价

| 组合 | 预期行为 |
| --- | --- |
| 旧买家 × 旧卖家 | 固定量纲和原签名有效，直连免收维护费 |
| 旧买家 × 新卖家 | 仅提供卖家明确允许的旧版固定价。只支持动态报价时清楚拒绝，不收款 |
| 新买家 × 旧卖家 | 标注缺少动态能力和预留能力。买家要求强制预留时跳过 |
| 新买家 × 新卖家 | 双方选择相同报价版本，重算价格、匹配快照并核验预留，再按买家确认总额锁款 |
| 升级中已有订单 | 分别在已授权、已锁款、已交付和已结单时中断。恢复后不重复锁款、推理或收费 |

**回退不等于撤销链上交易。** 暂停新版本挂牌和授权入口，保留其已签报价和订单处理器。核对链上锁款、剩余授权、在途交易和持久化记录。仅在旧程序能读状态时回退程序，否则由兼容版本继续处理现有订单。不得覆盖新成交记录或抹去争议。所有旧单终结且结果保留期结束后再淘汰旧读取器。

## 提交前检查

在包含相关功能的分支上安装依赖，再按变更范围执行。以下是验证入口，不代表本次文档已执行这些产品测试。

```bash
npm ci --prefix contracts
uv sync
npm run build --prefix contracts
npm test --prefix contracts
uv run python scripts/sync_artifacts.py --check
uv run python -m pytest
uv run python scripts/two_nodes.py
uv run python scripts/market_nodes.py
uv run python scripts/certified_nodes.py
uv run peercompute market compare --demo --html preview.html
node tests/test_comparison_ui.cjs preview.html
```

- [ ] 检查正常验收、沉默收款、拒收、退款和直连。每笔终态满足“退款 + 卖家净得 + 维护费 = 锁款额”，重放不重复计入。
- [ ] 覆盖报价过期、预算差一个单位、链重组、旧合约、并发占位、重启以及双方断线。对外发出的错误和截图不含敏感信息。
- [ ] 对实际提交核对 Linux 与 Windows CI。分别列明模拟、真实设备、跨机和安全审查的验证范围，未执行的项目单列。
- [ ] 更新操作指南、对应图表、旧版兼容期和回退条件。只在对应版本验证后更新功能状态。

### 可复用的变更记录

```text
任务编号 / PR / 基线提交 / 新提交
改变的用户行为 / 未改变的行为
消息版本 / 签名域 / 合约版本 / 计费单位 / 配置与数据库版本
依赖与启用条件 / 未支持能力时的处理
旧报价与旧订单如何结束 / 哪些场景触发回退 / 恢复步骤
测试命令、操作系统及结果 / 未覆盖场景 / 已知风险
脱敏证据 / 相关文档与图表
```
