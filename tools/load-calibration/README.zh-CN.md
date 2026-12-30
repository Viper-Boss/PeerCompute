[English](README.md) · **简体中文**

# 买家预计完成时间离线校准工具（`tools/load-calibration/`）

> **仅本地合成模拟。** 使用确定性整数毫秒假时钟与虚构负载直接驱动未修改的 `peercompute.load_report.LoadReport`，对照 [docs/load-report.zh-CN.md](../../docs/load-report.zh-CN.md) 生成先预测后观测的离线校准报告。**不读取**真实硬件、身份、钱包或用户配置；**不联网、不交易、不改产品代码和评分**。

## 1. 边界与口径

- **非真实排队、非保证**：当前版本拒绝超出并发上限的请求（`queued=0`、`estimated_wait_s=null`）。
- **三类指标严格分开**：
  1. `available_finish`：当前可立即接单时的预计完成耗时（`admission=available`、`retry_after_s=null`）。
  2. `busy_first_retry`：满载时预计最早有槽位释放可重试的耗时（`admission=busy`）。
  3. `busy_finish_after_retry`：满载时假设槽位释放瞬间重试立即成功后的总完成耗时（不保证抢到槽位）。
- **训练与验证严格分离及 `-O` 安全**：每个场景的训练样本均在第 0 个 60s 窗口（`[0, 60s)`）完成并在 `t=60s` 冻结发布；验证探测全部位于第 1 个 60s 窗口（`[60s, 120s)`）。所有槽位状态变更与不变量校验均无条件执行（零 `assert`），保证 `python` 与 `python -O` 输出字节级完全一致，校验失败脱敏报错并非零退出。
- **仅聚合指标与未知语义**：不包含逐单记录、买家/订单号、内部 profile 字符串或本地路径。未知/被抑制的预测（`insufficient`、`descriptive`、疑似超时或存在预留）计入 `unknown_count`，绝不当作零误差；无有效样本时误差与比例输出 `null`。

## 2. 误差与比例口径

- `typical_abs_error_s = abs(actual_s - predicted_typical_s)`，仅在有效（非 `null`）预测上计算。
- `typical_abs_error_p95_s`：有效典型绝对误差的最近秩第 95 百分位（`ceil(0.95 * n) - 1`）。
- `exceeded_slow_ratio = count(actual_s > predicted_slow_s) / count(predicted_slow_s is not None)`；分母为 `0` 时输出 `null`。

## 3. 复现方式

将 `<repo-dir>` 与 `<isolated-tools>` 替换为你的本地目录：

```bash
git clone --branch claude/node-loss-limits --single-branch https://github.com/Viper-Boss/PeerCompute.git <repo-dir>
cd <repo-dir>
git checkout -b ag/load-calibration 9afab84bf4444f79b14e92ebe3e8c55257c762de

UV_PYTHON_INSTALL_DIR=<isolated-tools>/uv-python UV_CACHE_DIR=<isolated-tools>/uv-cache \
  <isolated-tools>/uv-venv/bin/uv sync --frozen --python 3.15.3

# 运行单元测试与 CLI 校验
.venv/bin/python -m unittest discover -s tools/load-calibration -p "test_*.py" -v

# 运行全部或单个校准场景（中文摘要或严格 JSON）
.venv/bin/python tools/load-calibration/calibrate.py --list-scenarios
.venv/bin/python tools/load-calibration/calibrate.py
.venv/bin/python tools/load-calibration/calibrate.py --json
.venv/bin/python tools/load-calibration/calibrate.py --scenario degrading --json
```

## 4. 实测指标（`slots=2`、`window=60s`、`min_samples=20`、`reference_tokens=100`、`timeout=12s`、`deadline=18s`）

| 场景 | 训练样本 / 验证区间 | 类别 | 有效/总数 | 未知 | 中位绝对误差 | P95 绝对误差 | 超过慢预测比例（分子/分母） |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| `stable` | `24` / `[60.0, 96.0s)` | `available_finish` | `6/6` | `0` | `0.0s` | `0.0s` | `0.00% (0/6)` |
| `stable` | `24` / `[60.0, 96.0s)` | `busy_first_retry` | `6/6` | `0` | `0.45s` | `0.8s` | `0.00% (0/6)` |
| `stable` | `24` / `[60.0, 96.0s)` | `busy_finish_after_retry` | `6/6` | `0` | `0.45s` | `0.8s` | `0.00% (0/6)` |
| `degrading` | `24` / `[60.0, 109.6s)` | `available_finish` | `5/5` | `0` | `1.4s` | `2.4s` | `60.00% (3/5)` |
| `degrading` | `24` / `[60.0, 109.6s)` | `busy_first_retry` | `4/5` | `1` | `0.8s` | `1.6s` | `75.00% (3/4)` |
| `degrading` | `24` / `[60.0, 109.6s)` | `busy_finish_after_retry` | `4/5` | `1` | `2.0s` | `3.4s` | `75.00% (3/4)` |
| `jitter` | `24` / `[60.0, 108.2s)` | `available_finish` | `6/6` | `0` | `1.15s` | `1.7s` | `16.67% (1/6)` |
| `jitter` | `24` / `[60.0, 108.2s)` | `busy_first_retry` | `6/6` | `0` | `0.85s` | `1.6s` | `16.67% (1/6)` |
| `jitter` | `24` / `[60.0, 108.2s)` | `busy_finish_after_retry` | `6/6` | `0` | `1.3s` | `4.2s` | `16.67% (1/6)` |
| `insufficient_samples` | `16` / `[60.0, 84.0s)` | `available_finish` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `insufficient_samples` | `16` / `[60.0, 84.0s)` | `busy_first_retry` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `insufficient_samples` | `16` / `[60.0, 84.0s)` | `busy_finish_after_retry` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `reserved_unknown` | `24` / `[60.0, 84.0s)` | `available_finish` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `reserved_unknown` | `24` / `[60.0, 84.0s)` | `busy_first_retry` | `0/4` | `4` | `null` | `null` | `null (0/0)` |
| `reserved_unknown` | `24` / `[60.0, 84.0s)` | `busy_finish_after_retry` | `0/4` | `4` | `null` | `null` | `null (0/0)` |

说明：`stable` 满载场景的中位 `0.45s` / P95 `0.8s` 误差来自 `LoadReport` 对剩余耗时向上取整到整秒（`ceil(...)`），`exceeded_slow_ratio` 仍为 `0.00%`；`degrading` 第 5 次满载探测的在途作业已运行 `2.2s`（超过典型预期 `2.0s`），`LoadReport` 正确抑制估计并返回 `descriptive`/未知而非给出 `retry_after_s=0`；`reserved_unknown` 满载探测仍输出 `free_within_s` 上限，但全部估计字段保持 `null`。

**单元测试与 CLI 校验**：`.venv/bin/python -m unittest discover -s tools/load-calibration -p "test_*.py" -v` 与 `.venv/bin/python -O -m unittest discover -s tools/load-calibration -p "test_*.py" -v` → **`6 / 6` 通过**（含零 `assert` AST 检查、普通与 `-O` 全场景 JSON 字节级一致及 `-O` 下不变量失败脱敏非零退出）。

## 5. 局限与边界

- 固定条款合成负载（`100` 参考输出、`2` 槽位）不包含真实 GPU 动态批处理、KV 缓存命中、输入长度差异、宿主机其他进程争用及超时后仍在后台执行的情况。
- 未覆盖多服务共用资源池（参见 `docs/card-scheduling.zh-CN.md` 的 `queue` 字段）、网络抖动以及其他买家抢占释放槽位的竞争。
- 仅在 macOS `arm64` + Python `3.15.3` + 整数毫秒假时钟上完成离线校准；真实时间与网络环境下会有额外波动。
