[PeerCompute](../README.md) / Test report　·　[简体中文](test-report.zh-CN.md)　·　[Reproduce the tests](guide.en.md#tests)　·　[V0.1.1 report](test-report-v0.1.1.en.md)

# V0.1 test report

**2026-12-28** · Linux x86-64 · Cloud container, 4 CPU cores, no GPU<br>
Python 3.13.18 · Foundry 1.7.1 · Solc 0.8.30

The recorded run passed **12 contract tests** and **55 Python tests**. A CPU model completed one local trade in **2.44 seconds** from quote to settlement. This single observation includes the transaction steps. It does not measure inference speed in isolation.

## Coverage

| Scenario | Recorded result |
| --- | --- |
| [Contract suite](../contracts/test/) | 12 passed, including 512 randomized inputs |
| [Python 3.13](../tests/) | 55 passed, each on a fresh Anvil chain |
| Python 3.11 | 54 passed before the final concurrency case was added |
| Simulated backend | Buyer, provider and chain completed a trade in separate processes |
| Qwen2.5-0.5B · llama-cpp-python 0.3.38 | CPU inference settled successfully |
| Unavailable model server | Buyer saw an error. The provider received no payment. |

> **Outside this run**<br>
> GPU, Ollama, macOS, Windows and [two machines on different networks](guide.en.md#network).

<a name="receipt"></a>

## One recorded CPU trade

The provider reported 40 input tokens and 36 output tokens. The fixed price was **0.25 mUSD**. The order closed as `Settled`.

| Account | Before (base units) | After (base units) |
| --- | ---: | ---: |
| Buyer | 5,000,000 | 4,750,000 |
| Provider | 0 | 250,000 |
| Escrow | 0 | 0 |

**Prompt**

> In one short sentence, what does a GPU do?

**Answer excerpt**

> A GPU (Graphics Processing Unit) is a specialized computer processor designed to handle complex mathematical and computational tasks, …

<details>
<summary>Order and transaction IDs on the temporary chain</summary>

The demo discarded the chain on exit. Public explorers cannot look up these IDs. A new run generates different IDs.

```text
order   0xc42eb35f814781df8cc29b845232b846643e91801b53ca55083326f4ab530df8
fund    0xe15c67802557f8fe71ceb3dfd4699a3fd2fec3f294b25c51ca7356d732c50ab8
deliver 0xcc700686399bbc57e338b4df00a00256b19797706f57e136267e2c77cb57a880
settle  0xca51dfcaa5dcef11119da34f62719e35c659160bff6ef4fbce7bbaae77eca486
```

</details>

## What the tests caught

The original team changed five checks one at a time. Tests failed when they removed buyer signature verification, ignored the spending cap or returned the result before posting the digest. Skipping the funding check caused a timeout. **Removing the atomic guard against duplicate execution initially went undetected.** A new concurrency test now catches that case.

<details>
<summary>Map 15 acceptance scenarios to named tests</summary>

| Scenario | Test names |
| --- | --- |
| Tampered or invalid offer | `test_tampered_offers_are_refused_before_paying`, `testBadQuotesAreRefused` |
| Insufficient balance | `test_insufficient_balance` |
| Repeated confirmation or funding | `test_happy_path_pays_once`, `test_same_quote_cannot_be_paid_twice` |
| Expired order | `test_expired_quote`, `test_late_request_is_refunded_instead_of_started` |
| Inference failure | `test_failed_inference_is_refunded_at_once` |
| Retrieval after disconnect | `test_lost_response_is_fetched_again_without_a_second_run` |
| Missed delivery deadline | `test_seller_that_never_delivers_is_not_paid` |
| Silent buyer | `test_silent_buyer_is_charged_after_review_window` |
| Rejected delivery | `test_rejection_splits_the_price` |
| Stolen order ID | `test_stolen_order_id_is_useless` |
| Confirmation and claim race | `test_confirm_and_claim_race_pays_once` |
| Concurrent requests for one order | `test_two_requests_past_every_check_still_run_once` |
| Provider crash recovery | `test_crash_while_running_is_refunded_and_not_repeated` and two related cases |
| Unexpected chain ID | `test_wrong_chain_id_is_refused`, `testOtherChainsAreRefused` |
| No prompts, results or keys in logs or on chain | `test_nothing_private_in_logs_or_on_chain` |

</details>

## Open questions

The tests cannot establish answer quality or which model ran. Rejection can still disadvantage either party. Cross-network operation still needs a [two-machine trial](guide.en.md#network).
