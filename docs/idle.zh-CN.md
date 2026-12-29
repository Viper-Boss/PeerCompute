# 闲时自动出售

> **目前只支持模拟信号。** 程序不会读取你电脑的真实状态，也不能用在真实设备上。要接入真实设备，需要另行开发并由你授权。

## 1. 工作方式

你离开电脑后，程序自动开始接单。你一回来，程序立即停止接新单。

**默认关闭**。需要同时满足两点才会出售：配置中写了 `enabled = true`，并且你运行过授权命令。

`enabled = false` 时，`[idle]` 不起作用，程序和以前一样由你手动启动和暂停。

## 2. 开启步骤

复制 [`config/provider.idle.toml`](../config/provider.idle.toml)，把 `enabled` 改成 `true`，按需要修改条件。

授权。程序会先列出条件，再请你确认：

```bash
uv run peercompute provider idle-allow my-idle.toml
```

配置有任何改动，授权都会失效，需要重新确认。

另开一个终端，写入模拟信号：

```bash
uv run peercompute dev idle-signals idle-signals.json --seconds 600
```

检查现在是否满足条件：

```bash
uv run peercompute provider idle-check my-idle.toml
```

启动：

```bash
uv run peercompute provider run my-idle.toml --market
```

模拟机主回来：先按 Ctrl+C 停掉上面的信号程序，再运行：

```bash
uv run peercompute dev idle-signals idle-signals.json --owner-active --seconds 600
```

撤销授权，运行中的程序会马上停止接单：

```bash
uv run peercompute provider idle-revoke
```

## 3. 开放条件

以下条件必须同时满足，并持续 `settle_seconds`（默认 60 秒）：

| 条件 | 配置项 |
|---|---|
| 机主不在，且已离开足够久 | `min_idle_seconds` |
| 本机没有其他任务 | 固定要求 |
| 可用显存足够 | `min_vram_gb` |
| 功耗、温度不超限 | `max_power_w`、`max_temperature_c` |
| 在允许的时段内，可跨午夜 | `hours` |
| 信号没有过期 | `signal_timeout` |
| 共享资源池有空位 | 按[资源池](compare.zh-CN.md)的实际占用 |

重新开放时，功耗和温度须低于上限一定比例（`margin_percent`），避免在临界值附近反复开关。

## 4. 你回来时会发生什么

信号变化、过期或文件损坏，都按“有人在用”处理。每次报价、预留和开始推理前都会重新检查，不必等下一次定时检查。

| 当时的订单 | 处理 |
|---|---|
| 只有报价 | 不能再预留 |
| 已预留，未付款 | 取消预留，名额立即释放；买家付款前的复核会发现并停止 |
| 已付款，未开始 | 全额退款 |
| 正在推理 | 做完并交付，正常结算 |

**正在推理的那一单会继续占用显卡，直到完成。** 最长时间由 `[backend]` 的超时决定。

几个模型共用一张显卡时，见[单卡多模型调度](card-scheduling.zh-CN.md)。

其他规则：

- 程序重启后先保持关闭，重新满足条件才开放
- 你手动暂停后，程序不会自动恢复。运行 `provider resume` 后，仍要满足条件才开放
- 授权只对这台电脑上的这个卖家有效

## 5. 自动挂牌

停止接单不需要上链，所以很快。挂牌则尽量少变动：

- 第一次开放时挂牌，快到期时续期
- 短暂关闭不下架，持续关闭 `withdraw_after`（默认 30 分钟）后才下架
- 两次挂牌交易至少间隔 `min_change_interval`，每天最多 `max_changes_per_day` 次，重启不会清零
- 次数用完后不再上链。旧挂牌到期自动失效，这期间仍不会误接单

## 6. 隐私

- 信号和关闭原因只留在本机。别人只会看到“暂停接单”
- 日志只写开放或关闭，不写原因和数值
- **挂牌和下架时间在链上公开**，别人可能据此推测你的大致作息。介意的话，请调大 `withdraw_after`，或手动挂牌

查看当前状态和原因，只有本机能看到：

```bash
uv run peercompute provider status
```

## 7. 自己验证

约一分钟，使用模拟信号和模拟负载：

```bash
uv run python scripts/idle_nodes.py
```

**未测试**：真实的显卡、功耗、温度和用户活动读取，以及真实模型运行时的抢占。
