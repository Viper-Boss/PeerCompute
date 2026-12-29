[PeerCompute](../README.zh-CN.md) / 测试报告　·　[English](test-report.en.md)　·　[复现测试](guide.zh-CN.md#tests)　·　[V0.1.1 报告](test-report-v0.1.1.zh-CN.md)

# V0.1 测试报告

**2026-12-28** · Linux x86-64 · 云端容器，4 核 CPU，无显卡<br>
Python 3.13.18 · Foundry 1.7.1 · Solc 0.8.30

本次记录中，**12 项合约测试**和 **55 项 Python 测试**通过。使用 CPU 模型完成一笔本地订单，从询价到结算共 **2.44 秒**。这个单次耗时包含交易步骤，无法单独反映模型推理速度。

## 测试范围

| 场景 | 当次结果 |
| --- | --- |
| [合约测试](../contracts/test/) | 12 项通过，含 512 次随机输入 |
| [Python 3.13](../tests/) | 55 项通过，每项使用独立的 Anvil 链 |
| Python 3.11 | 54 项通过，执行时尚未加入最后一项并发测试 |
| 模拟后端 | 买家、卖家和测试链分进程完成交易 |
| Qwen2.5-0.5B · llama-cpp-python 0.3.38 | CPU 推理成功并完成结算 |
| 模型服务不可用 | 买家收到失败提示，卖家未收到付款。 |

> **本次未测**<br>
> 显卡、Ollama、macOS、Windows 及[两台电脑跨网交易](guide.zh-CN.md#network)。

<a name="receipt"></a>

## 一笔 CPU 实测订单

卖家报告输入 40 个 token、输出 36 个 token。订单按固定价 **0.25 mUSD** 结算，最终状态为 `Settled`。

| 账户 | 交易前（最小单位） | 交易后（最小单位） |
| --- | ---: | ---: |
| 买家 | 5,000,000 | 4,750,000 |
| 卖家 | 0 | 250,000 |
| 托管合约 | 0 | 0 |

**提示词**

> In one short sentence, what does a GPU do?

**回答节选**

> A GPU (Graphics Processing Unit) is a specialized computer processor designed to handle complex mathematical and computational tasks, …

<details>
<summary>查看临时链上的订单号与交易哈希</summary>

演示结束后临时链已销毁。公共区块浏览器查不到这些记录，重新运行也会生成不同的标识。

```text
order   0xc42eb35f814781df8cc29b845232b846643e91801b53ca55083326f4ab530df8
fund    0xe15c67802557f8fe71ceb3dfd4699a3fd2fec3f294b25c51ca7356d732c50ab8
deliver 0xcc700686399bbc57e338b4df00a00256b19797706f57e136267e2c77cb57a880
settle  0xca51dfcaa5dcef11119da34f62719e35c659160bff6ef4fbce7bbaae77eca486
```

</details>

## 测试能发现什么

原测试逐一修改了五处关键逻辑。移除买家签名校验、忽略支出上限、上链前返回结果，都会触发测试失败。跳过付款检查会导致测试超时。**移除每单只执行一次的原子保护，最初没有触发失败。** 后来补充的并发测试能识别这一问题。

<details>
<summary>展开 15 类验收场景与测试名称</summary>

| 场景 | 测试名称 |
| --- | --- |
| 错误或被篡改的报价 | `test_tampered_offers_are_refused_before_paying`、`testBadQuotesAreRefused` |
| 余额不足 | `test_insufficient_balance` |
| 重复确认、重复扣款 | `test_happy_path_pays_once`、`test_same_quote_cannot_be_paid_twice` |
| 过期订单 | `test_expired_quote`、`test_late_request_is_refunded_instead_of_started` |
| 推理失败 | `test_failed_inference_is_refunded_at_once` |
| 断线后取回结果 | `test_lost_response_is_fetched_again_without_a_second_run` |
| 超时退款 | `test_seller_that_never_delivers_is_not_paid` |
| 买家收货后不确认 | `test_silent_buyer_is_charged_after_review_window` |
| 拒收 | `test_rejection_splits_the_price` |
| 冒用订单号 | `test_stolen_order_id_is_useless` |
| 确认与超时并发 | `test_confirm_and_claim_race_pays_once` |
| 并发请求只推理一次 | `test_two_requests_past_every_check_still_run_once` |
| 卖家崩溃后恢复 | `test_crash_while_running_is_refunded_and_not_repeated` 等 3 项 |
| 错误链 ID | `test_wrong_chain_id_is_refused`、`testOtherChainsAreRefused` |
| 日志与链上无提示词、结果、密钥 | `test_nothing_private_in_logs_or_on_chain` |

</details>

## 仍需验证

测试无法认定答案质量或证明实际运行的模型。拒收规则仍可能让任一方承担损失。跨网运行还需完成[双机实测](guide.zh-CN.md#network)。
