# Security policy · 安全说明

[English](#english) · [简体中文](#中文) · [PeerCompute](README.md)

## English

**[Report a vulnerability privately](https://github.com/Viper-Boss/PeerCompute/security/advisories/new)** using GitHub private reporting. Keep sensitive details out of public issues, pull requests and discussions.

Include the affected commit, environment, expected and observed behavior, and a minimal reproduction using disposable accounts on the local test chain. Remove keys, tokens, machine addresses and private prompts from logs and screenshots.

### Scope of the prototype

- V0.1 is experimental and unaudited. Use only authorized hardware, synthetic prompts and valueless mUSD on local chain `31337`. No release has a published security support period.
- Keep `.peercompute/`, credentials and order records private. Never expose Anvil to the public internet. Keep the model endpoint and provider admin API on loopback.
- Limit workload size and spending. Isolate inference workers. Do not grant remote shell access or unrestricted file access. A signed receipt cannot establish answer quality or model identity.
- Production settlement requires independent security review and consideration of applicable payment, tax, privacy and other obligations.

[Read the operational limits](docs/guide.en.md#limits) · [Check the V0.1 test scope](docs/test-report.en.md)

## 中文

请通过 GitHub [私下报告漏洞](https://github.com/Viper-Boss/PeerCompute/security/advisories/new)。请勿在公开的 Issue、PR 或讨论区披露敏感细节。

请附上受影响的提交号、运行环境、预期行为和实际现象。用本地测试链与临时账户给出最小复现步骤。提交前请从日志和截图中移除密钥、令牌、机器地址与私人提示词。

### 原型的使用范围

- V0.1 仍处于实验阶段，未经安全审计。只使用获得授权的设备、虚构提示词与本地链 `31337` 上无价值的 mUSD。项目尚未公布各版本的安全维护期限。
- 妥善保管 `.peercompute/`、凭证和订单记录。严禁将 Anvil 暴露到公网。模型端口和卖家管理接口只允许本机访问。
- 限制请求规模和支出，隔离推理进程。不要开放远程命令执行或无限制文件访问。签名收据不能证明回答质量或模型身份。
- 正式结算前需要独立安全审查，并考虑适用的支付、税务、隐私等要求。

[查看使用限制](docs/guide.zh-CN.md#limits) · [核对 V0.1 测试范围](docs/test-report.zh-CN.md)
