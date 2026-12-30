[English](README.md) · **简体中文**

# PeerCompute 卖家收益测算模拟器

独立的离线可打开、中英双语、深色响应式卖家收益测算工具。仅使用**本地虚构数据**与纯整数（`BigInt`）精度计算——无外部网络请求、不连接钱包、不涉及真实资产、零第三方依赖，也不构成任何收益承诺。

## 离线打开方式

直接双击 [index.html](index.html) 或通过 `file://` 在浏览器打开：

```bash
open tools/seller-economics/index.html
```

可选 URL 查询参数（便于直接打开特定演示场景）：
- `?lang=en` 或 `?lang=zh`
- `?preset=balanced|zero_load|micro_order|high_power_loss|direct_free`

示例：`index.html?lang=zh&preset=high_power_loss`

## 展示内容

- **模拟总收入**：以模拟 USDC 和精确整数 `µUSDC` 展示。
- **市场逐单 1% 维护费**（`floor(gross × 100 / 10000)`）vs **直连免费（0%）** 并排对比。
- **忙闲功耗与电费**：分别列出忙碌与闲置耗电量（`kWh`）、对应电费及合计。
- **净收益 / 亏损**（周期总额、日均、状态标签）与精确 **单次请求保本价**。
- **可视化成本与收益比例条**及实时双语输入校验提示。

## 计价单位、假设、舍入与估算边界

| 类别 | 说明 |
| --- | --- |
| **计价单位** | `1 模拟 USDC = 1,000,000 µUSDC`（6 位小数，对齐 ERC-20 USDC 与 PeerCompute `config/provider.simulated.toml`）。功率单位为瓦（`W`），电量内部按整数 `cWh`（`10^-5 kWh`）计算并展示为 `kWh`，时长精度为 `0.01 h`。 |
| **关键假设** | **每请求等于一笔独立结算订单**（多笔订单不会合并后再取整）。电费换算按 `1 USD = 1 模拟 USDC`；单次请求报价统一；假设 100% 确认结算（无拒收或超时）；忙/闲期间整机墙插功耗恒定。 |
| **逐单 1% 维护费舍入** | 全程纯 `BigInt` 整数计算，对齐 PeerCompute #39（`9afab84b`）的 `PeerComputeMarket`、`PeerComputeMetered`、`PeerComputeStaged` 合约：市场维护费按每单独立结算额向下取整 `floor(gross × 100 / 10000)` µUSDC，再按订单数汇总。低于 `100 µUSDC`（`0.000100 USDC`）的单笔结算订单维护费截断为 `0 µUSDC`。直连路径收费 `0` µUSDC。 |
| **电费舍入** | 忙碌电费与闲置电费分别**向上取整（`ceil`）**至 `1 µUSDC`，确保总成本不被低估。 |
| **保本单价** | 总请求数为 `0` 时未定义（显示 `—`）。否则为在合约向下取整维护费（或直连 `0%`）下满足 `净收益 >= 0` 的最小整数 `µUSDC` 单价。 |
| **未纳入模型（边界）** | 不含硬件折旧、制冷/空调开销、网络/中继带宽费、链上 Gas 或跨链费用、税费、汇率滑点、宕机惩罚、买家拒收（五五分账）、退款、动态定价及真实市场需求。 |

## 内置虚构预设

| 预设 | 用途 |
| --- | --- |
| `balanced` | 市场路径（1% 向下取整），`0.250000` 模拟 USDC/次，日均 `120` 次，`30` 天——常规盈利基线（保本价 `0.003447 USDC`）。 |
| `zero_load` | 每日 `0` 请求、`24.00 h/天` 待机 `40 W`——展示纯待机电费亏损与未定义保本价。 |
| `micro_order` | `0.000050` 模拟 USDC/次（`50 µUSDC`）——展示逐单 `floor(gross × 100 / 10000)` 截断为 `0 µUSDC` 维护费（实际费率 `0.00%`）与提示横幅。 |
| `high_power_loss` | 高功耗（忙碌 `650 W` / 闲置 `90 W`）+ `$0.32/kWh` + 低报价——亏损案例（保本价 `0.031353 USDC`）。 |
| `direct_free` | 直连路径（`0%` 费率）盈利示例，便于并排对比。 |

## 运行单元测试

仅需 Node.js（零外部依赖，使用内置 `node:test` 和 `node:assert/strict`）：

```bash
node --test tools/seller-economics/economics.test.js
```

测试覆盖：零负载（亏损与持平）、`0, 1, 50, 99, 100, 101, 199, 200 µUSDC` 精确合约向下取整费率、多笔不合并取整、无效输入拒绝、亏损与单笔/多笔保本边界不变量、市场与直连代数恒等式、超过 `Number.MAX_SAFE_INTEGER` 的大整数 `BigInt` 精度、负数格式化以及全部内置虚构预设。

## 文件清单

- `economics.js` — 纯 `BigInt` 计算与格式化引擎（UMD 格式，兼容浏览器 `file://` 和 Node.js）。
- `economics.test.js` — Node.js 内置单元测试。
- `index.html`、`styles.css`、`app.js` — 离线深色双语响应式界面。
- `README.md`、`README.zh-CN.md` — 中英双语说明文档。
