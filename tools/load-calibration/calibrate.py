#!/usr/bin/env python3
"""Offline predict-then-observe completion-time calibration for LoadReport.

Drives the unmodified ``peercompute.load_report.LoadReport`` with a deterministic
fake millisecond clock and synthetic workloads across five scenarios:
  - stable
  - degrading
  - jitter
  - insufficient_samples
  - reserved_unknown

Strictly separates the training window [0, 60s) from the validation window [60s, 120s)
so no future/validation sample ever enters a prediction. Uses aggregate metrics only:
no per-order records, no buyer/seller identities, no real hardware telemetry, no network,
no signing, and no real orders or queue guarantees.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from peercompute.load_report import MIN_SAMPLES, WINDOW, LoadReport  # noqa: E402

BASE_EPOCH = 1_800_000_000
OPAQUE_PROFILE = "synthetic-calibration-profile-v1"
SLOTS = 2
REFERENCE_TOKENS = 100
TIMEOUT_S = 12
DEADLINE_S = 18

CATEGORY_ORDER = ("available_finish", "busy_first_retry", "busy_finish_after_retry")
CATEGORY_ZH = {
    "available_finish": "可立即接单完成",
    "busy_first_retry": "满载后首次可重试",
    "busy_finish_after_retry": "满载假设立即重试成功后的完成",
}
SCENARIO_ZH = {
    "stable": "稳定负载（stable）",
    "degrading": "后端减速（degrading）",
    "jitter": "负载抖动（jitter）",
    "insufficient_samples": "样本不足（insufficient_samples）",
    "reserved_unknown": "存在预留导致未知（reserved_unknown）",
}
DISCLAIMERS = [
    {
        "id": "no_queue_no_guarantee",
        "en": "PeerCompute rejects requests above slot capacity (queued=0, estimated_wait_s=null). Busy finish forecasts assume a retry succeeds the instant a slot frees; neither retry nor finish times are real queue promises or guarantees.",
        "zh": "当前版本拒绝超额请求（queued=0、estimated_wait_s=null），没有真实排队名次。满载完成时间仅假设释放瞬间重试成功；首次可重试与完成时间都不是排队承诺或保证。",
    },
    {
        "id": "synthetic_offline_only",
        "en": "All timings, capacities, and workloads are deterministic local synthetic fixtures driven by a fake clock. No real hardware, identities, wallets, user configs, network calls, or payments are used.",
        "zh": "全部耗时、槽位与负载均为假时钟驱动的本地确定性合成数据；不读取真实硬件、身份、钱包或用户配置，不联网交易，不改变产品评分。",
    },
    {
        "id": "strict_temporal_split",
        "en": "Training runs strictly in window 0 ([0, 60s)) and is frozen at t=60s before validation runs in window 1 ([60s, 120s)). No future or validation sample feeds any prediction.",
        "zh": "训练样本严格位于第 0 个 60s 窗口（[0, 60s)）并在 t=60s 冻结发布；验证严格位于第 1 个 60s 窗口（[60s, 120s)），不使用任何未来样本。",
    },
    {
        "id": "unknowns_not_zero",
        "en": "Unknown/suppressed forecasts (insufficient, descriptive, overdue, or active reservation) are counted in unknown_count and excluded from error denominators; zero valid samples emit null.",
        "zh": "未知/被抑制的预测（insufficient、descriptive、疑似超时或存在预留）计入 unknown_count，绝不当作零误差；无有效样本时误差与比例输出 null。",
    },
]


class CalibrationError(ValueError):
    """Sanitized CLI/configuration error safe to print without leaking paths or free text."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise CalibrationError(message)


class _SanitizedArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: ARG002
        raise CalibrationError("invalid command-line arguments")


class FakeClock:
    """Deterministic integer-millisecond clock to avoid floating-point drift."""

    def __init__(self, start_ms: int = 0) -> None:
        self.now_ms = start_ms

    def clock(self) -> float:
        return self.now_ms / 1000.0

    def wall(self) -> float:
        return BASE_EPOCH + (self.now_ms / 1000.0)

    def advance_ms(self, delta_ms: int) -> None:
        if delta_ms < 0:
            raise ValueError("fake clock cannot move backwards")
        self.now_ms += delta_ms


def _dumps_strict_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    idx = math.ceil(len(ordered) * 95 / 100) - 1
    return ordered[idx]


def summarize_category(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    states: dict[str, int] = {}
    abs_errors_s: list[float] = []
    slow_denom = 0
    exceeded_slow = 0
    unknown = 0
    free_within_bounds = 0

    for rec in records:
        state = rec["sample_state"]
        states[state] = states.get(state, 0) + 1
        if rec.get("free_within_s") is not None:
            free_within_bounds += 1
        pred_typ = rec["pred_typical_s"]
        pred_slow = rec["pred_slow_s"]
        actual_ms = rec["actual_ms"]

        if pred_typ is None:
            unknown += 1
        else:
            abs_errors_s.append(abs(actual_ms - pred_typ * 1000) / 1000.0)

        if pred_slow is not None:
            slow_denom += 1
            if actual_ms > pred_slow * 1000:
                exceeded_slow += 1

    valid = total - unknown
    return {
        "total_probes": total,
        "valid_predictions": valid,
        "unknown_count": unknown,
        "typical_abs_error_median_s": round(statistics.median(abs_errors_s), 6) if abs_errors_s else None,
        "typical_abs_error_p95_s": round(_p95(abs_errors_s), 6) if abs_errors_s else None,
        "exceeded_slow_count": exceeded_slow,
        "slow_prediction_denominator": slow_denom,
        "exceeded_slow_ratio": round(exceeded_slow / slow_denom, 6) if slow_denom else None,
        "sample_states": dict(sorted(states.items())),
        "free_within_bound_observed_count": free_within_bounds,
    }


def _train_full_load_pairs(
    slots: LoadReport,
    clock: FakeClock,
    pair_durations_ms: list[int],
) -> int:
    count = 0
    for duration_ms in pair_durations_ms:
        _require(clock.now_ms + duration_ms < WINDOW * 1000, "training exceeded window 0")
        t1 = slots.acquire(REFERENCE_TOKENS, OPAQUE_PROFILE)
        t2 = slots.acquire(REFERENCE_TOKENS, OPAQUE_PROFILE)
        _require(t1 is not None and t2 is not None, "failed to acquire training slot pair")
        clock.advance_ms(duration_ms)
        elapsed_s = duration_ms / 1000.0
        _require(slots.completed(t1, elapsed_s, REFERENCE_TOKENS), "failed to record training completion")
        _require(slots.completed(t2, elapsed_s, REFERENCE_TOKENS), "failed to record training completion")
        _require(slots.release(t1), "failed to release training slot")
        _require(slots.release(t2), "failed to release training slot")
        count += 2
    return count


def _run_scenario_spec(
    *,
    name: str,
    description_en: str,
    description_zh: str,
    train_pair_durations_ms: list[int],
    available_probes_ms: list[int],
    busy_probes: list[tuple[int, int, int]],
    hold_reservation: bool = False,
) -> dict[str, Any]:
    clock = FakeClock(0)
    slots = LoadReport(SLOTS, clock=clock.clock, wall=clock.wall, timeout=TIMEOUT_S)

    train_samples = _train_full_load_pairs(slots, clock, train_pair_durations_ms)
    train_end_s = round(clock.now_ms / 1000.0, 3)

    # Freeze training bucket into _published at t = 60s before any validation probe runs.
    _require(clock.now_ms < WINDOW * 1000, "training ended outside window 0")
    clock.advance_ms(WINDOW * 1000 - clock.now_ms)
    warmup = slots.report(
        profile=OPAQUE_PROFILE,
        output_tokens=REFERENCE_TOKENS,
        deadline=DEADLINE_S,
        timeout=TIMEOUT_S,
        accepting=True,
    )
    published_snapshot = slots._published
    _require(warmup["observed_at"] == BASE_EPOCH + WINDOW, "unexpected window freeze timestamp")
    validation_start_ms = clock.now_ms

    avail_records: list[dict[str, Any]] = []
    retry_records: list[dict[str, Any]] = []
    busy_finish_records: list[dict[str, Any]] = []
    queued_always_zero = True
    estimated_wait_always_null = True

    def check_invariants(snap: dict[str, Any]) -> None:
        nonlocal queued_always_zero, estimated_wait_always_null
        if snap["queued"] != 0:
            queued_always_zero = False
        if snap["estimated_wait_s"] is not None:
            estimated_wait_always_null = False
        _require(clock.now_ms < 2 * WINDOW * 1000, "validation exceeded window 1")
        _require(slots._published == published_snapshot, "published bucket mutated during validation")

    # 1. Available-admission completion probes.
    for idx, dur_ms in enumerate(available_probes_ms):
        hold_key = f"avail-hold-{idx}"
        if hold_reservation:
            _require(slots.reserve(hold_key, int(clock.wall()) + 30), "failed to reserve slot")
        snap = slots.report(
            profile=OPAQUE_PROFILE,
            output_tokens=REFERENCE_TOKENS,
            deadline=DEADLINE_S,
            timeout=TIMEOUT_S,
            accepting=True,
        )
        check_invariants(snap)
        _require(snap["admission"] == "available", "expected available admission")
        _require(
            snap["retry_after_s"] is None and snap["slow_retry_after_s"] is None,
            "unexpected retry estimate on available admission",
        )

        t_obs_ms = clock.now_ms
        ticket = slots.acquire(REFERENCE_TOKENS, OPAQUE_PROFILE)
        _require(ticket is not None, "failed to acquire available slot")
        clock.advance_ms(dur_ms)
        _require(slots.completed(ticket, dur_ms / 1000.0, REFERENCE_TOKENS), "failed to complete probe")
        _require(slots.release(ticket), "failed to release probe slot")
        actual_ms = clock.now_ms - t_obs_ms

        avail_records.append({
            "sample_state": snap["sample_state"],
            "pred_typical_s": snap["estimated_finish_s"],
            "pred_slow_s": snap["slow_finish_s"],
            "actual_ms": actual_ms,
            "free_within_s": snap["free_within_s"],
        })
        if hold_reservation:
            slots.cancel(hold_key)

    # 2. Busy-admission first-retry & assumed-successful-retry finish probes.
    for idx, (age_ms, rem_ms, retry_job_ms) in enumerate(busy_probes):
        hold_key = f"busy-hold-{idx}"
        t1 = slots.acquire(REFERENCE_TOKENS, OPAQUE_PROFILE)
        _require(t1 is not None, "failed to acquire first busy slot")
        if hold_reservation:
            _require(slots.reserve(hold_key, int(clock.wall()) + 30), "failed to reserve second busy slot")
            t2 = None
        else:
            t2 = slots.acquire(REFERENCE_TOKENS, OPAQUE_PROFILE)
            _require(t2 is not None, "failed to acquire second busy slot")

        clock.advance_ms(age_ms)
        snap = slots.report(
            profile=OPAQUE_PROFILE,
            output_tokens=REFERENCE_TOKENS,
            deadline=DEADLINE_S,
            timeout=TIMEOUT_S,
            accepting=True,
        )
        check_invariants(snap)
        _require(snap["admission"] == "busy", "expected busy admission")
        _require(snap["running"] == (1 if hold_reservation else 2), "unexpected running slot count")
        _require(snap["reserved"] == (1 if hold_reservation else 0), "unexpected reserved slot count")

        t_obs_ms = clock.now_ms
        # Advance to the earliest running slot release.
        clock.advance_ms(rem_ms)
        elapsed_t1_s = (age_ms + rem_ms) / 1000.0
        _require(slots.completed(t1, elapsed_t1_s, REFERENCE_TOKENS), "failed to complete first busy slot")
        _require(slots.release(t1), "failed to release first busy slot")
        actual_retry_ms = clock.now_ms - t_obs_ms

        retry_records.append({
            "sample_state": snap["sample_state"],
            "pred_typical_s": snap["retry_after_s"],
            "pred_slow_s": snap["slow_retry_after_s"],
            "actual_ms": actual_retry_ms,
            "free_within_s": snap["free_within_s"],
        })

        # Assumed immediate successful retry on the newly freed slot (NOT a real queue).
        retry_ticket = slots.acquire(REFERENCE_TOKENS, OPAQUE_PROFILE)
        _require(retry_ticket is not None, "failed to acquire retry slot")
        t2_extra_ms = 200
        if t2 is not None and t2_extra_ms < retry_job_ms:
            clock.advance_ms(t2_extra_ms)
            _require(
                slots.completed(t2, (age_ms + rem_ms + t2_extra_ms) / 1000.0, REFERENCE_TOKENS),
                "failed to complete second busy slot",
            )
            _require(slots.release(t2), "failed to release second busy slot")
            t2 = None
            clock.advance_ms(retry_job_ms - t2_extra_ms)
        else:
            clock.advance_ms(retry_job_ms)
        _require(slots.completed(retry_ticket, retry_job_ms / 1000.0, REFERENCE_TOKENS), "failed to complete retry")
        _require(slots.release(retry_ticket), "failed to release retry slot")
        actual_finish_ms = clock.now_ms - t_obs_ms

        busy_finish_records.append({
            "sample_state": snap["sample_state"],
            "pred_typical_s": snap["estimated_finish_s"],
            "pred_slow_s": snap["slow_finish_s"],
            "actual_ms": actual_finish_ms,
            "free_within_s": snap["free_within_s"],
        })

        if t2 is not None:
            clock.advance_ms(t2_extra_ms)
            _require(
                slots.completed(t2, (age_ms + rem_ms + retry_job_ms + t2_extra_ms) / 1000.0, REFERENCE_TOKENS),
                "failed to complete second busy slot",
            )
            _require(slots.release(t2), "failed to release second busy slot")
        if hold_reservation:
            slots.cancel(hold_key)

    _require(clock.now_ms < 2 * WINDOW * 1000, "validation ended outside window 1")
    _require(slots._published == published_snapshot, "published bucket mutated during validation")
    _require(slots.used == 0 and slots.reserved == 0, "slots or reservations leaked after validation")

    return {
        "scenario": name,
        "label_zh": SCENARIO_ZH[name],
        "description_en": description_en,
        "description_zh": description_zh,
        "training_window_s": [0, WINDOW],
        "training_end_s": train_end_s,
        "training_samples": train_samples,
        "min_samples_threshold": MIN_SAMPLES,
        "validation_window_s": [WINDOW, 2 * WINDOW],
        "validation_span_s": [round(validation_start_ms / 1000.0, 3), round(clock.now_ms / 1000.0, 3)],
        "future_samples_used": False,
        "queued_always_zero": queued_always_zero,
        "estimated_wait_always_null": estimated_wait_always_null,
        "metrics": {
            "available_finish": summarize_category(avail_records),
            "busy_first_retry": summarize_category(retry_records),
            "busy_finish_after_retry": summarize_category(busy_finish_records),
        },
    }


SCENARIO_SPECS: dict[str, dict[str, Any]] = {
    "stable": {
        "description_en": "Steady 2.0s full-load training and steady 2.0s validation across available and busy probes.",
        "description_zh": "训练与验证均保持稳定 2.0s 满载耗时，验证可立即接单与满载重试预测。",
        "train_pair_durations_ms": [2000] * 12,
        "available_probes_ms": [2000] * 6,
        "busy_probes": [
            (500, 1500, 2000),
            (800, 1200, 2000),
            (1000, 1000, 2000),
            (1200, 800, 2000),
            (1400, 600, 2000),
            (1600, 400, 2000),
        ],
        "hold_reservation": False,
    },
    "degrading": {
        "description_en": "Mostly 2.0s training followed by progressive backend slowdown in validation, including one overdue busy job suppressed as unknown.",
        "description_zh": "训练期以 2.0s 为主，验证期后端逐步减速，并含 1 次疑似超时作业（被抑制为未知）。",
        "train_pair_durations_ms": [2000] * 11 + [2500],
        "available_probes_ms": [2400, 2900, 3400, 3900, 4400],
        "busy_probes": [
            (500, 2000, 2600),
            (800, 2200, 3000),
            (1100, 2400, 3400),
            (1400, 2600, 3800),
            (2200, 1200, 3400),  # age 2.2s >= expected 2.0s at typical=50 tok/s -> LoadReport suppresses forecast
        ],
        "hold_reservation": False,
    },
    "jitter": {
        "description_en": "Wide deterministic spread in both training (1.2s-4.0s) and validation (1.3s-4.6s) with rare tail spikes exceeding P5 slow forecasts.",
        "description_zh": "训练期（1.2s-4.0s）与验证期（1.3s-4.6s）均有明显抖动，极端尾延迟超过 P5 偏慢预测。",
        "train_pair_durations_ms": [1200, 1400, 1600, 1800, 2000, 2000, 2200, 2400, 2600, 3000, 3500, 4000],
        "available_probes_ms": [1300, 1700, 2000, 2600, 3600, 4600],
        "busy_probes": [
            (500, 900, 1400),
            (700, 1200, 1900),
            (900, 1100, 2200),
            (1000, 1600, 2600),
            (1000, 2600, 3600),
            (1000, 3600, 4600),
        ],
        "hold_reservation": False,
    },
    "insufficient_samples": {
        "description_en": "Only 16 training samples (< MIN_SAMPLES=20): all forecasts remain insufficient/unknown (null errors).",
        "description_zh": "仅 16 条训练样本（低于门槛 20）：全部预测保持 insufficient/未知，误差与比例输出 null。",
        "train_pair_durations_ms": [2000] * 8,
        "available_probes_ms": [2000] * 4,
        "busy_probes": [(500, 1500, 2000)] * 4,
        "hold_reservation": False,
    },
    "reserved_unknown": {
        "description_en": "Sufficient 24 training samples, but an active reservation suppresses all estimates to descriptive/unknown while keeping free_within_s as a busy upper bound.",
        "description_zh": "训练样本充足（24 条），但验证时存在有效预留，全部预测降级为 descriptive/未知，满载仅给出 free_within_s 上限。",
        "train_pair_durations_ms": [2000] * 12,
        "available_probes_ms": [2000] * 4,
        "busy_probes": [(500, 1500, 2000)] * 4,
        "hold_reservation": True,
    },
}


def run_calibration(selected: list[str] | None = None) -> dict[str, Any]:
    names = list(SCENARIO_SPECS) if selected is None else selected
    for name in names:
        if name not in SCENARIO_SPECS:
            raise CalibrationError("unknown scenario")
    scenarios = [
        _run_scenario_spec(name=name, **SCENARIO_SPECS[name])
        for name in names
    ]
    return {
        "ok": True,
        "simulated": True,
        "real_queue": False,
        "guarantee": False,
        "future_samples_used": False,
        "queued_always_zero": all(s["queued_always_zero"] for s in scenarios),
        "estimated_wait_always_null": all(s["estimated_wait_always_null"] for s in scenarios),
        "config": {
            "slots": SLOTS,
            "window_seconds": WINDOW,
            "min_samples": MIN_SAMPLES,
            "reference_tokens": REFERENCE_TOKENS,
            "timeout_s": TIMEOUT_S,
            "deadline_s": DEADLINE_S,
        },
        "error_formulas": {
            "typical_abs_error_s": "abs(actual_s - predicted_typical_s) over valid (non-null) predictions only",
            "typical_abs_error_p95_s": "nearest-rank 95th percentile (ceil(0.95 * n) - 1) over valid typical absolute errors",
            "exceeded_slow_ratio": "count(actual_s > predicted_slow_s) / count(predicted_slow_s is not None); null if denominator == 0",
        },
        "scenarios": scenarios,
        "disclaimers": DISCLAIMERS,
    }


def _fmt_num(value: float | None, suffix: str = "") -> str:
    return "null" if value is None else f"{value}{suffix}"


def _fmt_ratio(exceeded: int, denom: int, ratio: float | None) -> str:
    if ratio is None:
        return f"null ({exceeded}/{denom})"
    return f"{ratio * 100:.2f}% ({exceeded}/{denom})"


def render_zh(report: dict[str, Any]) -> str:
    cfg = report["config"]
    lines = [
        "【买家预计完成时间离线校准 · 仅合成模拟，非真实排队/非保证】",
        f"配置：槽位 {cfg['slots']} | 窗口 {cfg['window_seconds']}s | 样本门槛 {cfg['min_samples']} | 参考输出 {cfg['reference_tokens']} | 超时 {cfg['timeout_s']}s | 交付上限 {cfg['deadline_s']}s",
        f"边界核验：queued 恒为 0 = {report['queued_always_zero']} | estimated_wait_s 恒为 null = {report['estimated_wait_always_null']} | 使用未来样本 = {report['future_samples_used']}",
        "",
    ]
    for sc in report["scenarios"]:
        lines.append(f"场景：{sc['label_zh']}（训练 {sc['training_samples']} 条 [0,{sc['training_window_s'][1]}s) → 验证 [{sc['validation_span_s'][0]},{sc['validation_span_s'][1]}s)）")
        for cat in CATEGORY_ORDER:
            m = sc["metrics"][cat]
            lines.append(
                f"  - {CATEGORY_ZH[cat]}：有效/总数 {m['valid_predictions']}/{m['total_probes']} | 未知 {m['unknown_count']} "
                f"| 中位误差 {_fmt_num(m['typical_abs_error_median_s'], 's')} | P95误差 {_fmt_num(m['typical_abs_error_p95_s'], 's')} "
                f"| 超慢预测 {_fmt_ratio(m['exceeded_slow_count'], m['slow_prediction_denominator'], m['exceeded_slow_ratio'])}"
            )
        lines.append("")
    lines.append("说明与限制：")
    for item in report["disclaimers"]:
        lines.append(f"- {item['zh']}")
    return "\n".join(lines)


def _emit_error(message: str, want_json: bool) -> int:
    if want_json:
        print(_dumps_strict_json({"ok": False, "errors": [message]}))
    else:
        print(f"FAIL: {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv

    parser = _SanitizedArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIO_SPECS),
        default=None,
        help="run a single built-in synthetic calibration scenario",
    )
    parser.add_argument("--list-scenarios", action="store_true", help="list built-in scenarios and exit")
    parser.add_argument("--json", action="store_true", help="output sanitized strict JSON")

    try:
        args = parser.parse_args(raw_argv)
    except CalibrationError as exc:
        return _emit_error(str(exc), want_json)

    try:
        if args.list_scenarios:
            items = [
                {"name": name, "description": spec["description_en"], "label_zh": SCENARIO_ZH[name]}
                for name, spec in SCENARIO_SPECS.items()
            ]
            if args.json:
                print(_dumps_strict_json({"ok": True, "scenarios": items}))
            else:
                for item in items:
                    print(f"{item['name']}: {item['label_zh']}")
            return 0

        selected = [args.scenario] if args.scenario is not None else None
        result = run_calibration(selected)
        if args.json:
            print(_dumps_strict_json(result))
        else:
            print(render_zh(result))
        return 0
    except CalibrationError as exc:
        return _emit_error(str(exc), want_json)
    except Exception:
        return _emit_error("internal calibration error", want_json)


if __name__ == "__main__":
    raise SystemExit(main())
