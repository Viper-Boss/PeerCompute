[PeerCompute](../README.md) / V0.1.1 test report　·　[简体中文，完整记录](test-report-v0.1.1.zh-CN.md)　·　[V0.1 report](test-report.en.md)　·　[Orders and intake](orders.en.md)

# V0.1.1 test report

**2026-12-28** · Baseline `cce147c` · Local test chain and valueless mUSD only

V0.1.1 makes orders survive crashes, disconnects and pauses, and runs on Windows. The contract and its settlement rules did not change. This page is a summary. The [Chinese report](test-report-v0.1.1.zh-CN.md) lists every scenario with the state, all three balances and the number of inferences.

## What the review found

The five acceptance tests of the first review all failed on the baseline and all pass since, without a change to the tests ([test_review_acceptance.py](../tests/test_review_acceptance.py)).

| Problem on the baseline | Since V0.1.1 |
| --- | --- |
| With an idle chain, overdue refunds and collections were impossible | An idle test chain makes a block every second, and deadlines follow the block time |
| Results were erased during the review | Kept until the review is over, and at least `result_ttl` after the digest was posted |
| Paying the same quote again overwrote the order | The same request goes on with the original order. A different one is refused |
| Output above the buyer's limit was still paid | Checked before the digest is posted, and refunded in full |
| Pausing left paid orders open | Refunded without being asked, normally within about 5 seconds |

Later rounds closed gaps between pausing, resuming and starting, refused a second provider in the same folder, and reused an approval after a failed payment. They also added [order recovery, offline lists and intake limits](orders.en.md).

## One computer, two nodes

`scripts/two_nodes.py` runs buyer and provider as separate programs with a stand-in model that counts its calls. Changes in base units:

| Scenario | State | Buyer / provider / escrow | Payments | Inferences |
| --- | --- | --- | ---: | ---: |
| Normal trade | `Settled` | -250000 / +250000 / 0 | 1 | 1 |
| Wrong seller address | No order | 0 / 0 / 0 | 0 | 0 |
| Quote above the limit | No order | 0 / 0 / 0 | 0 | 0 |
| Buyer killed during inference, order found again | `Settled` | -250000 / +250000 / 0 | 1 | 1 |
| Provider killed during inference and restarted | `Refunded` | 0 / 0 / 0 | 1 | 1 |
| New order after the restart | `Settled` | -250000 / +250000 / 0 | 1 | 1 |

## Automatic tests

Every pull request runs on Linux with Python 3.11 and 3.13 and on Windows Server 2025 with Python 3.12. Each job installs the locked dependencies, builds and tests the contracts, compares the committed artifacts, runs all Python tests with the two-node run, and makes two simulated trades.

Qwen2.5-0.5B on a Linux CPU completed one trade in 2.56 seconds with llama-cpp-python 0.3.38. It shows that the connection works, not which model a stranger runs.

## Not tested

- Two computers on different networks ([checklist](orders.en.md#checklist))
- GPUs, Ollama, macOS, desktop editions of Windows, and a real model on Windows
- A test chain running for more than about 1.5 hours. A simulated 5,700 blocks peaked at about 530 MB of memory

## Remaining risks

- Either side can still abuse the rejection rule, and nothing proves which model ran.
- The provider reports its own usage. The output limit does not stop one who reports too little.
- While the provider's program is off, nothing is collected or refunded automatically. It catches up after a restart.
- The lock against a second provider depends on a local file system. Do not keep the key folder on a network share or run one key from two folders.
- An unused approval stays with the escrow contract. Only a payment by the buyer can use it.
- Windows access lists do not keep out administrators and do not cover backups or synchronized folders.

[Reproduce the tests](guide.en.md#tests)
