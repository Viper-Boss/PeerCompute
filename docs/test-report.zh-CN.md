# V0.1 测试报告

日期：2026-12-28。环境：Linux x86-64 云端容器，4 核 CPU，无显卡；Python 3.13.18，Foundry 1.7.1，Solc 0.8.30。

## 结果

| 项目 | 结果 |
|---|---|
| 合约测试（含 512 次随机输入） | ✅ 12 项通过 |
| Python 测试（每项使用全新的真实 Anvil 链） | ✅ 55 项通过 |
| 模拟端：测试链、卖家、买家分进程交易 | ✅ 通过 |
| 真实推理端：Qwen2.5-0.5B，llama-cpp-python 0.3.38，CPU | ✅ 通过 |
| 真实推理端：模型服务不可用 | ✅ 买家收到失败提示，未付款给卖家 |
| Python 3.11 | ✅ 通过（补充最后一项并发测试之前的 54 项） |
| 显卡、Ollama、macOS、Windows | ⚠️ 未测试 |
| 两台电脑、不同网络 | ⚠️ 未测试，步骤见使用指南第 6 节 |

## 真实推理交易记录

| | |
|---|---|
| 订单 | `0xc42eb35f814781df8cc29b845232b846643e91801b53ca55083326f4ab530df8` |
| 付款交易 | `0xe15c67802557f8fe71ceb3dfd4699a3fd2fec3f294b25c51ca7356d732c50ab8` |
| 交付交易 | `0xcc700686399bbc57e338b4df00a00256b19797706f57e136267e2c77cb57a880` |
| 结算交易 | `0xca51dfcaa5dcef11119da34f62719e35c659160bff6ef4fbce7bbaae77eca486` |
| 最终状态 | Settled |
| 买家余额 | 5,000,000 → 4,750,000 |
| 卖家余额 | 0 → 250,000 |
| 合约余额 | 0 |
| 用量（模型服务报告） | 输入 40，输出 36 |
| 从询价到结算 | 2.44 秒 |

提示词：`In one short sentence, what does a GPU do?`
输出：`A GPU (Graphics Processing Unit) is a specialized computer processor designed to handle complex mathematical and computational tasks, …`

这些哈希属于一条临时测试链，演示结束即销毁，无法在任何区块浏览器查到。重新运行会得到新的哈希。

## 验收项对照

| 要求 | 测试 |
|---|---|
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

## 测试本身是否可靠

故意改坏 5 处关键代码后重跑：去掉买家签名校验、去掉支出上限、未上链就返回结果，都有测试失败；去掉付款检查会使测试卡住直到超时；去掉"每单只启动一次"的原子保护**起初没有被发现**，已补充测试，现在能发现。

## 未解决的问题

1. 拒收和垃圾结果没有公平的解决办法，需要能判断结果质量的验证方式。
2. 没有证明实际运行的模型。
3. 跨网络演示需要两台真实电脑来完成。
