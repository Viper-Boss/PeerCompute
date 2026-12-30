#!/usr/bin/env python3
"""Offline deterministic 24h idle-policy replay tool for PeerCompute sellers.

Reuses the unmodified ``peercompute.idle.IdleGuard``, ``peercompute.config.IdleConfig``,
and ``peercompute.config.ProviderConfig`` with deterministic fake clocks and a
zero-side-effect service stub. Uses only synthetic in-memory/temp-dir signals:
no real hardware telemetry, no user configs/keys, no signing, no listings, no network,
and no real orders.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from pydantic import ValidationError  # noqa: E402

from peercompute import idle  # noqa: E402
from peercompute.config import ProviderConfig  # noqa: E402

BASE_EPOCH = 1_700_000_000  # fixed synthetic epoch for deterministic wall clock
MAX_INT_DIGITS = 100
MAX_FLOAT_LEN = 100
MAX_DURATION_SECONDS = 7 * 86400
MAX_SEGMENTS = 500
VALID_MODES = frozenset(("live", "stale", "missing", "corrupt"))
IDLE_INT_FIELDS = frozenset((
    "signal_timeout",
    "min_idle_seconds",
    "margin_percent",
    "settle_seconds",
    "listing_lifetime",
    "withdraw_after",
    "min_change_interval",
    "max_changes_per_day",
))
IDLE_FLOAT_FIELDS = frozenset((
    "min_vram_gb",
    "max_power_w",
    "max_temperature_c",
))
IDLE_ALLOWED_KEYS = frozenset(("enabled", "listing", "hours", *IDLE_INT_FIELDS, *IDLE_FLOAT_FIELDS))
ALLOWED_SCENARIO_KEYS = frozenset((
    "name",
    "description",
    "duration_seconds",
    "start_minute",
    "consent_granted",
    "idle",
    "segments",
))
ALLOWED_SEGMENT_KEYS = frozenset((
    "start_s",
    "end_s",
    "label",
    "mode",
    "owner_active",
    "idle_seconds",
    "auto_increment_idle",
    "other_jobs",
    "vram_available_gb",
    "power_w",
    "temperature_c",
    "manual_paused",
    "shared_hardware_busy",
))

REASON_ZH = {
    "the owner has not allowed it, or changed the configuration since": "未授权或配置变更后需重新授权",
    "no fresh signal": "信号缺失、损坏或已过期",
    "owner is active": "机主正在使用电脑",
    "not idle for long enough": "连续空闲时长不足",
    "other work on this computer": "本机存在其他任务",
    "too little graphics memory": "可用显存不足",
    "too much power": "功耗超过阈值（含回差）",
    "too hot": "温度超过阈值（含回差）",
    "outside the hours": "不在允许售卖时段",
    "waiting for a steady state": "满足条件，等待连续稳定期",
    "the shared hardware is in use": "共享硬件正忙",
    "paused by the owner, or the chain cannot be reached": "机主手动暂停（或链不可达）",
    "starting": "启动初始化",
}

UNCOVERED_POLICIES = [
    {
        "id": "listing_lifecycle",
        "en": "On-chain listing publish/renew/withdraw (listing_lifetime, withdraw_after, min_change_interval, max_changes_per_day) is stubbed out and never sends transactions.",
        "zh": "链上挂牌/续期/下架策略（listing_lifetime、withdraw_after、min_change_interval、max_changes_per_day）已被无副作用替身屏蔽，不会发交易。",
    },
    {
        "id": "real_telemetry",
        "en": "No real GPU/power/temperature/keyboard/mouse telemetry is read; all signals are synthetic JSON files in a temporary directory.",
        "zh": "不读取真实显卡/功耗/温度/键鼠状态；全部信号为临时目录中的合成数据。",
    },
    {
        "id": "real_orders_and_signing",
        "en": "No quote signing, payment escrow, buyer demand, or inference execution occurs; 'guard_open' means IdleGuard permits opening, not real orders received.",
        "zh": "不进行报价签名、托管付款、真实买家需求或推理执行；“Guard 模拟开放”仅表示策略允许接单，不代表真实成交。",
    },
    {
        "id": "fleet_and_pricing",
        "en": "Multi-machine [fleet] quorum, dynamic pricing rules, and per-order loss limits are not modeled in this replay.",
        "zh": "不含多机 [fleet] 法定人数、动态定价规则及单笔损失限额校验。",
    },
]

SYNTHETIC_BASE_CONFIG: dict[str, Any] = {
    "server": {"public_port": 8000, "admin_port": 0},  # placeholder only; no socket is ever opened
    "offer": {"price": 250000},
    "terms": {
        "model": "simulated",
        "revision": "none",
        "weights_sha256": "none",
        "quantization": "none",
        "license": "none",
        "backend": "simulated",
        "max_prompt_chars": 8000,
        "max_output_tokens": 512,
    },
}


class ReplayError(ValueError):
    """Sanitized validation error safe to print in CLI and --json output."""


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _is_strict_bool(value: Any) -> bool:
    return type(value) is bool


def _is_finite_number(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _parse_int(raw: str) -> int:
    digits = raw[1:] if raw.startswith("-") else raw
    if len(digits) > MAX_INT_DIGITS:
        raise ValueError("integer exceeds maximum digit limit")
    return int(raw)


def _parse_float(raw: str) -> float:
    if len(raw) > MAX_FLOAT_LEN:
        raise ValueError("float exceeds maximum length limit")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError("non-finite or overflowing JSON number is not allowed")
    return val


def _dumps_strict_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)


def _reject_constant(_token: str) -> Any:
    raise ValueError("non-finite JSON constant is not allowed")


class _SanitizedArgumentParser(argparse.ArgumentParser):
    """Prevents argparse from echoing raw flags, paths, or control characters."""

    def error(self, message: str) -> None:  # noqa: ARG002
        raise ReplayError("invalid command-line arguments")


def _calm_segment(start_s: int, end_s: int, label: str, **overrides: Any) -> dict[str, Any]:
    seg: dict[str, Any] = {
        "start_s": start_s,
        "end_s": end_s,
        "label": label,
        "mode": "live",
        "owner_active": False,
        "idle_seconds": 1200,
        "auto_increment_idle": False,
        "other_jobs": 0,
        "vram_available_gb": 24,
        "power_w": 55,
        "temperature_c": 42,
        "manual_paused": False,
        "shared_hardware_busy": False,
    }
    seg.update(overrides)
    return seg


def _h(hour: int, minute: int = 0, second: int = 0) -> int:
    return hour * 3600 + minute * 60 + second


PRESETS: dict[str, dict[str, Any]] = {
    "typical-overnight": {
        "name": "typical-overnight",
        "description": "24h synthetic timeline: cross-midnight hours (22:00-07:00), settle wait, power/temp hysteresis jitter, stale/missing signal, sudden local busy, continuous idle ramp, and recovery.",
        "duration_seconds": 86400,
        "start_minute": 0,
        "consent_granted": True,
        "idle": {
            "enabled": True,
            "signal_timeout": 5,
            "listing": "idle",
            "min_idle_seconds": 600,
            "min_vram_gb": 8,
            "max_power_w": 200,
            "max_temperature_c": 70,
            "margin_percent": 10,
            "hours": ["22:00-07:00"],
            "settle_seconds": 60,
        },
        "segments": [
            _calm_segment(_h(0, 0), _h(2, 0), "night-calm"),
            _calm_segment(_h(2, 0), _h(2, 30), "jitter-while-open", power_w=190, temperature_c=66),
            _calm_segment(_h(2, 30), _h(2, 45), "thermal-spike", power_w=215, temperature_c=73),
            _calm_segment(_h(2, 45), _h(3, 15), "jitter-while-closed-margin-hold", power_w=190, temperature_c=66),
            _calm_segment(_h(3, 15), _h(4, 0), "cool-recovery"),
            _calm_segment(_h(4, 0), _h(4, 15), "stale-signal", mode="stale"),
            _calm_segment(_h(4, 15), _h(4, 30), "missing-signal", mode="missing"),
            _calm_segment(_h(4, 30), _h(5, 30), "signal-recovery"),
            _calm_segment(_h(5, 30), _h(6, 0), "sudden-local-busy", owner_active=True, other_jobs=1, idle_seconds=0),
            _calm_segment(_h(6, 0), _h(6, 30), "continuous-idle-ramp", idle_seconds=0, auto_increment_idle=True),
            _calm_segment(_h(6, 30), _h(7, 0), "late-night-open"),
            _calm_segment(_h(7, 0), _h(22, 0), "daytime-outside-hours"),
            _calm_segment(_h(22, 0), _h(24, 0), "evening-cross-midnight-open"),
        ],
    },
    "consent-missing": {
        "name": "consent-missing",
        "description": "24h calm signals without owner consent: conditions are calm, but IdleGuard stays closed all day.",
        "duration_seconds": 86400,
        "start_minute": 0,
        "consent_granted": False,
        "idle": {
            "enabled": True,
            "signal_timeout": 5,
            "listing": "idle",
            "min_idle_seconds": 600,
            "min_vram_gb": 8,
            "max_power_w": 200,
            "max_temperature_c": 70,
            "margin_percent": 10,
            "hours": [],
            "settle_seconds": 60,
        },
        "segments": [
            _calm_segment(0, 86400, "calm-without-consent"),
        ],
    },
    "manual-pause-or-pool": {
        "name": "manual-pause-or-pool",
        "description": "24h calm signals inside allowed hours with manual pause and shared-hardware busy windows, separating eligible time from guard-open time.",
        "duration_seconds": 86400,
        "start_minute": 0,
        "consent_granted": True,
        "idle": {
            "enabled": True,
            "signal_timeout": 5,
            "listing": "idle",
            "min_idle_seconds": 600,
            "min_vram_gb": 8,
            "max_power_w": 200,
            "max_temperature_c": 70,
            "margin_percent": 10,
            "hours": [],
            "settle_seconds": 60,
        },
        "segments": [
            _calm_segment(_h(0, 0), _h(2, 0), "shared-hardware-busy", shared_hardware_busy=True),
            _calm_segment(_h(2, 0), _h(4, 0), "manual-paused", manual_paused=True),
            _calm_segment(_h(4, 0), _h(24, 0), "rest-of-day-open"),
        ],
    },
}


class NoOpListingStore:
    """Prevents IdleGuard._list() from ever attempting an on-chain publish/withdraw."""

    def __init__(self, wall_fn, max_changes_per_day: int) -> None:
        self._wall = wall_fn
        self._max_changes = max_changes_per_day

    def setting(self, key: str) -> int:
        now = int(self._wall())
        if key == "idle_listed_until":
            return 0
        if key == "idle_day":
            return now // idle.DAY
        if key == "idle_changes":
            return self._max_changes
        if key == "idle_changed_at":
            return now
        return 0

    def put(self, _key: str, _value: Any) -> None:
        raise RuntimeError("offline replay must not write listing state")


class NoOpChain:
    bound = False
    deployment = SimpleNamespace(escrow="0x" + "0" * 40)

    def max_amount(self) -> int:
        return 10_000_000

    def withdraw(self, *_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("offline replay must never call chain.withdraw")


class StubService:
    """Zero-side-effect service double driven by the real IdleGuard."""

    def __init__(self, store: NoOpListingStore) -> None:
        self.address = "0x" + "0" * 40
        self.open_by_guard = False
        self.manual_paused = False
        self.shared_hardware_busy = False
        self.store = store
        self.chain = NoOpChain()
        self.guard = None

    def close_for_owner(self) -> None:
        self.open_by_guard = False

    def open_for_guard(self) -> bool:
        if self.manual_paused:
            return False
        self.open_by_guard = True
        return True

    def pool_free(self) -> bool:
        return not self.shared_hardware_busy


def validate_scenario(raw: Any, *, trusted_preset: str | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ReplayError("scenario must be a JSON object")
    for k in raw.keys():
        if not isinstance(k, str):
            raise ReplayError("scenario contains a non-string key")
    unknown = sorted(set(raw.keys()) - ALLOWED_SCENARIO_KEYS)
    if unknown:
        raise ReplayError(f"scenario contains {len(unknown)} unsupported key(s)")

    if "name" in raw:
        raw_name = raw["name"]
        if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name) > 80:
            raise ReplayError("scenario.name must be a non-empty string (<= 80 chars)")
    if "description" in raw:
        raw_desc = raw["description"]
        if not isinstance(raw_desc, str) or len(raw_desc) > 400:
            raise ReplayError("scenario.description must be a string (<= 400 chars)")

    if trusted_preset is not None:
        if trusted_preset not in PRESETS:
            raise ReplayError("unknown built-in preset")
        name = trusted_preset
        description = PRESETS[trusted_preset]["description"]
    else:
        # Never echo user-supplied free text (name/description) from custom scenarios.
        name = "custom"
        description = ""

    duration = raw.get("duration_seconds", 86400)
    if not _is_strict_int(duration) or duration <= 0 or duration > MAX_DURATION_SECONDS:
        raise ReplayError(f"duration_seconds must be strict int in 1..{MAX_DURATION_SECONDS}")

    start_minute = raw.get("start_minute", 0)
    if not _is_strict_int(start_minute) or not (0 <= start_minute < 1440):
        raise ReplayError("start_minute must be strict int in 0..1439")

    consent_granted = raw.get("consent_granted", True)
    if not _is_strict_bool(consent_granted):
        raise ReplayError("consent_granted must be strict bool")

    idle_cfg = raw.get("idle")
    if not isinstance(idle_cfg, dict):
        raise ReplayError("idle must be a JSON object")
    for k in idle_cfg.keys():
        if not isinstance(k, str):
            raise ReplayError("idle contains a non-string key")
    if "signals_file" in idle_cfg:
        raise ReplayError("idle.signals_file is forbidden in offline replay (synthetic temp file only)")
    idle_unknown = set(idle_cfg.keys()) - IDLE_ALLOWED_KEYS
    if idle_unknown:
        raise ReplayError(f"idle contains {len(idle_unknown)} unsupported key(s)")

    if idle_cfg.get("enabled") is not True:
        raise ReplayError("idle.enabled must be JSON boolean true")

    for field_name in IDLE_INT_FIELDS:
        if field_name in idle_cfg and not _is_strict_int(idle_cfg[field_name]):
            raise ReplayError(f"idle.{field_name} must be strict int")

    for field_name in IDLE_FLOAT_FIELDS:
        if field_name in idle_cfg:
            val = idle_cfg[field_name]
            if not _is_finite_number(val) or not (0.0 < float(val) < 1e9):
                raise ReplayError(f"idle.{field_name} must be a finite number in (0, 1e9)")

    if "listing" in idle_cfg and type(idle_cfg["listing"]) is not str:
        raise ReplayError("idle.listing must be a string")

    if "hours" in idle_cfg:
        hours = idle_cfg["hours"]
        if type(hours) is not list or not all(type(h) is str for h in hours):
            raise ReplayError("idle.hours must be a list of strings")

    # Validate against real ProviderConfig / IdleConfig using a placeholder path
    try:
        validated = ProviderConfig.model_validate({
            **SYNTHETIC_BASE_CONFIG,
            "idle": {**idle_cfg, "signals_file": "synthetic-placeholder.json"},
        })
    except ValidationError:
        raise ReplayError("idle configuration failed ProviderConfig/IdleConfig validation") from None

    if validated.idle is None or validated.idle.enabled is not True:
        raise ReplayError("idle.enabled must be JSON boolean true")
    for field_name in IDLE_FLOAT_FIELDS:
        if not math.isfinite(getattr(validated.idle, field_name)):
            raise ReplayError(f"idle.{field_name} must be finite")

    segments = raw.get("segments")
    if not isinstance(segments, list) or not segments or len(segments) > MAX_SEGMENTS:
        raise ReplayError(f"segments must be a non-empty list (<= {MAX_SEGMENTS})")

    normalized_segments: list[dict[str, Any]] = []
    cursor = 0
    for idx, seg in enumerate(segments):
        if not isinstance(seg, dict):
            raise ReplayError(f"segments[{idx}] must be a JSON object")
        for k in seg.keys():
            if not isinstance(k, str):
                raise ReplayError(f"segments[{idx}] contains a non-string key")
        seg_unknown = set(seg.keys()) - ALLOWED_SEGMENT_KEYS
        if seg_unknown:
            raise ReplayError(f"segments[{idx}] contains {len(seg_unknown)} unsupported key(s)")

        start_s = seg.get("start_s")
        end_s = seg.get("end_s")
        if not _is_strict_int(start_s) or not _is_strict_int(end_s):
            raise ReplayError(f"segments[{idx}] start_s/end_s must be strict int")
        if start_s != cursor:
            raise ReplayError(f"segments[{idx}] must start at {cursor} (contiguous, no gap/overlap)")
        if end_s <= start_s or end_s > duration:
            raise ReplayError(f"segments[{idx}] end_s must satisfy start_s < end_s <= duration_seconds")

        label = seg.get("label", f"segment-{idx + 1}")
        if not isinstance(label, str) or len(label) > 80:
            raise ReplayError(f"segments[{idx}].label must be a string (<= 80 chars)")

        mode = seg.get("mode", "live")
        if not isinstance(mode, str) or mode not in VALID_MODES:
            raise ReplayError(f"segments[{idx}].mode must be one of {sorted(VALID_MODES)}")

        owner_active = seg.get("owner_active", False)
        auto_inc = seg.get("auto_increment_idle", False)
        manual_paused = seg.get("manual_paused", False)
        shared_busy = seg.get("shared_hardware_busy", False)
        for field_name, field_val in (
            ("owner_active", owner_active),
            ("auto_increment_idle", auto_inc),
            ("manual_paused", manual_paused),
            ("shared_hardware_busy", shared_busy),
        ):
            if not _is_strict_bool(field_val):
                raise ReplayError(f"segments[{idx}].{field_name} must be strict bool")

        other_jobs = seg.get("other_jobs", 0)
        if not _is_strict_int(other_jobs) or other_jobs < 0:
            raise ReplayError(f"segments[{idx}].other_jobs must be non-negative strict int")

        idle_seconds = seg.get("idle_seconds", 0)
        vram = seg.get("vram_available_gb", 0)
        power_w = seg.get("power_w", 0)
        temp_c = seg.get("temperature_c", 0)
        for field_name, field_val in (
            ("idle_seconds", idle_seconds),
            ("vram_available_gb", vram),
            ("power_w", power_w),
            ("temperature_c", temp_c),
        ):
            if not _is_finite_number(field_val) or float(field_val) < 0 or float(field_val) >= 1e9:
                raise ReplayError(f"segments[{idx}].{field_name} must be a finite number in [0, 1e9)")

        normalized_segments.append({
            "start_s": start_s,
            "end_s": end_s,
            "label": label,
            "mode": mode,
            "owner_active": owner_active,
            "idle_seconds": float(idle_seconds),
            "auto_increment_idle": auto_inc,
            "other_jobs": other_jobs,
            "vram_available_gb": float(vram),
            "power_w": float(power_w),
            "temperature_c": float(temp_c),
            "manual_paused": manual_paused,
            "shared_hardware_busy": shared_busy,
        })
        cursor = end_s

    if cursor != duration:
        raise ReplayError("segments must cover [0, duration_seconds) completely")

    return {
        "name": name,
        "description": description,
        "duration_seconds": duration,
        "start_minute": start_minute,
        "consent_granted": consent_granted,
        "idle": dict(idle_cfg),
        "segments": normalized_segments,
    }


def format_clock(total_seconds: int, start_minute: int) -> str:
    abs_sec = start_minute * 60 + total_seconds
    day = abs_sec // 86400
    rem = abs_sec % 86400
    hh = rem // 3600
    mm = (rem % 3600) // 60
    ss = rem % 60
    if day > 0:
        return f"D+{day} {hh:02d}:{mm:02d}:{ss:02d}"
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def format_duration(seconds: int) -> str:
    hh = seconds // 3600
    mm = (seconds % 3600) // 60
    ss = seconds % 60
    return f"{hh:02d}:{mm:02d}:{ss:02d} ({seconds}s)"


def _write_segment_signal(signals_path: Path, seg: dict[str, Any], wall_ts: float, cur_idle: float) -> None:
    if seg["mode"] == "missing":
        try:
            signals_path.unlink()
        except FileNotFoundError:
            pass
        return
    if seg["mode"] == "corrupt":
        signals_path.write_text("{corrupt", encoding="utf-8")
        return
    idle.write_signals(
        signals_path,
        at=wall_ts,
        owner_active=seg["owner_active"],
        idle_seconds=cur_idle,
        other_jobs=seg["other_jobs"],
        vram_available_gb=seg["vram_available_gb"],
        power_w=seg["power_w"],
        temperature_c=seg["temperature_c"],
    )


def replay_preset(preset_name: str, *, naive_1s: bool = False) -> dict[str, Any]:
    if preset_name not in PRESETS:
        raise ReplayError("unknown built-in preset")
    return replay_scenario(PRESETS[preset_name], trusted_preset=preset_name, naive_1s=naive_1s)


def replay_scenario(
    raw_scenario: dict[str, Any],
    *,
    trusted_preset: str | None = None,
    naive_1s: bool = False,
) -> dict[str, Any]:
    scenario = validate_scenario(raw_scenario, trusted_preset=trusted_preset)
    duration = scenario["duration_seconds"]
    start_minute = scenario["start_minute"]

    with tempfile.TemporaryDirectory(prefix="peercompute-idle-replay-") as tmp_dir:
        home = Path(tmp_dir)
        signals_path = home / "signals.json"
        config = ProviderConfig.model_validate({
            **SYNTHETIC_BASE_CONFIG,
            "idle": {**scenario["idle"], "signals_file": str(signals_path)},
        })
        rules = config.idle
        assert rules is not None

        now_s = 0

        def fake_wall() -> float:
            return float(BASE_EPOCH + now_s)

        def fake_clock() -> float:
            return float(now_s)

        def fake_minute() -> int:
            return (start_minute + (now_s // 60)) % 1440

        store = NoOpListingStore(fake_wall, rules.max_changes_per_day)
        service = StubService(store)
        if scenario["consent_granted"]:
            idle.allow(home, config, service.address)

        guard = idle.IdleGuard(
            service,
            config,
            home,
            wall=fake_wall,
            clock=fake_clock,
            minute=fake_minute,
        )

        intervals: list[dict[str, Any]] = []
        guard_open_s = 0
        eligible_s = 0
        steady_wait_s = 0
        blocked_after_eligible_s = 0
        open_transitions = 0
        close_transitions = 0
        primary_reason_s: dict[str, int] = {}
        all_reason_s: dict[str, int] = {}
        prev_open = service.open_by_guard

        seg_idx = 0
        stale_at: float | None = None
        last_seg_idx = -1

        t = 0
        while t < duration:
            while seg_idx < len(scenario["segments"]) and t >= scenario["segments"][seg_idx]["end_s"]:
                seg_idx += 1
            seg = scenario["segments"][seg_idx]
            entered_seg = seg_idx != last_seg_idx
            last_seg_idx = seg_idx

            now_s = t
            service.manual_paused = seg["manual_paused"]
            service.shared_hardware_busy = seg["shared_hardware_busy"]
            elapsed_in_seg = t - seg["start_s"]
            cur_idle = seg["idle_seconds"] + (elapsed_in_seg if seg["auto_increment_idle"] else 0.0)

            if seg["mode"] == "stale":
                if entered_seg:
                    stale_at = fake_wall()
                    _write_segment_signal(signals_path, seg, stale_at, cur_idle)
            else:
                stale_at = None
                _write_segment_signal(signals_path, seg, fake_wall(), cur_idle)

            # Evaluate real eligibility & run real IdleGuard.tick()
            has_consent = idle.allowed(home, config, service.address)
            if not has_consent:
                instant_eligible = False
            else:
                seen = idle.read_signals(signals_path)
                instant_eligible = len(
                    idle.obstacles(rules, seen, fake_wall(), fake_minute(), is_open=service.open_by_guard)
                ) == 0

            guard.tick()
            is_open = bool(service.open_by_guard)
            reasons = [] if is_open else list(guard.reasons)

            if is_open != prev_open:
                if is_open:
                    open_transitions += 1
                else:
                    close_transitions += 1
                prev_open = is_open

            if naive_1s:
                t_next = t + 1
            else:
                candidates = [seg["end_s"]]
                if rules.hours:
                    candidates.append(((t // 60) + 1) * 60)
                if seg["mode"] == "live" and seg["auto_increment_idle"] and cur_idle < rules.min_idle_seconds:
                    delta = max(1, math.ceil(rules.min_idle_seconds - cur_idle))
                    candidates.append(t + delta)
                if seg["mode"] == "stale" and stale_at is not None:
                    expire_t = int(stale_at - BASE_EPOCH) + rules.signal_timeout + 1
                    if expire_t > t:
                        candidates.append(expire_t)
                if not is_open and guard._good_since is not None and rules.settle_seconds > 0:
                    steady_t = int(guard._good_since) + rules.settle_seconds
                    if steady_t > t:
                        candidates.append(steady_t)
                t_next = min(c for c in candidates if c > t)
                t_next = min(t_next, duration)

            step_s = t_next - t
            if is_open:
                guard_open_s += step_s
            else:
                primary = reasons[0] if reasons else "unknown"
                primary_reason_s[primary] = primary_reason_s.get(primary, 0) + step_s
                for r in reasons:
                    all_reason_s[r] = all_reason_s.get(r, 0) + step_s

            if instant_eligible:
                eligible_s += step_s
                if not is_open:
                    if reasons == ["waiting for a steady state"]:
                        steady_wait_s += step_s
                    else:
                        blocked_after_eligible_s += step_s

            if (
                intervals
                and intervals[-1]["guard_open"] == is_open
                and intervals[-1]["instant_eligible"] == instant_eligible
                and intervals[-1]["reasons"] == reasons
            ):
                intervals[-1]["end_s"] = t_next
                intervals[-1]["duration_s"] += step_s
                intervals[-1]["end_clock"] = format_clock(t_next, start_minute)
            else:
                intervals.append({
                    "start_s": t,
                    "end_s": t_next,
                    "duration_s": step_s,
                    "start_clock": format_clock(t, start_minute),
                    "end_clock": format_clock(t_next, start_minute),
                    "guard_open": is_open,
                    "instant_eligible": instant_eligible,
                    "reasons": reasons,
                    "reasons_zh": [REASON_ZH.get(r, r) for r in reasons],
                })

            t = t_next

    guard_paused_s = duration - guard_open_s
    not_eligible_s = duration - eligible_s
    interval_sum_s = sum(iv["duration_s"] for iv in intervals)
    primary_reason_sum_s = sum(primary_reason_s.values())
    duration_conserved = (
        guard_open_s + guard_paused_s == duration
        and eligible_s + not_eligible_s == duration
        and interval_sum_s == duration
        and primary_reason_sum_s == guard_paused_s
    )

    return {
        "ok": True,
        "simulated": True,
        "real_orders_taken": False,
        "scenario_name": scenario["name"],
        "description": scenario["description"],
        "duration_seconds": duration,
        "start_minute": start_minute,
        "consent_granted": scenario["consent_granted"],
        "policy": {
            "hours": list(rules.hours),
            "min_idle_seconds": rules.min_idle_seconds,
            "min_vram_gb": rules.min_vram_gb,
            "max_power_w": rules.max_power_w,
            "max_temperature_c": rules.max_temperature_c,
            "margin_percent": rules.margin_percent,
            "settle_seconds": rules.settle_seconds,
            "signal_timeout": rules.signal_timeout,
        },
        "summary": {
            "total_seconds": duration,
            "eligible_seconds": eligible_s,
            "not_eligible_seconds": not_eligible_s,
            "guard_open_seconds": guard_open_s,
            "guard_paused_seconds": guard_paused_s,
            "steady_wait_seconds": steady_wait_s,
            "blocked_after_eligible_seconds": blocked_after_eligible_s,
            "open_transitions": open_transitions,
            "close_transitions": close_transitions,
            "total_transitions": open_transitions + close_transitions,
            "duration_conserved": duration_conserved,
            "interval_count": len(intervals),
            "paused_seconds_by_primary_reason": dict(
                sorted(primary_reason_s.items(), key=lambda kv: (-kv[1], kv[0]))
            ),
            "paused_seconds_by_any_reason": dict(
                sorted(all_reason_s.items(), key=lambda kv: (-kv[1], kv[0]))
            ),
        },
        "intervals": intervals,
        "uncovered_policies": UNCOVERED_POLICIES,
    }


def render_zh(result: dict[str, Any]) -> str:
    s = result["summary"]
    p = result["policy"]
    display_name = result["scenario_name"] if result["scenario_name"] in PRESETS else "自定义场景（已匿名）"
    lines = [
        "【离线闲时策略预演 · 仅合成模拟，不代表真实接单】",
        f"场景：{display_name}（总时长 {format_duration(result['duration_seconds'])}）",
        f"策略：时段 {p['hours'] or ['全天']} | 连续空闲 >= {p['min_idle_seconds']}s | 显存 >= {p['min_vram_gb']}GB | 功耗 <= {p['max_power_w']}W | 温度 <= {p['max_temperature_c']}°C | 回差 {p['margin_percent']}% | 稳定期 {p['settle_seconds']}s | 信号超时 {p['signal_timeout']}s",
        f"授权状态：{'已模拟授权' if result['consent_granted'] else '未授权'}",
        "",
        "时长汇总（严格区分瞬时条件与 Guard 实际开关）：",
        f"- 满足瞬时条件：{format_duration(s['eligible_seconds'])} / 不满足：{format_duration(s['not_eligible_seconds'])}",
        f"- Guard 模拟开放（允许开卖，非真实接单）：{format_duration(s['guard_open_seconds'])}",
        f"- Guard 暂停：{format_duration(s['guard_paused_seconds'])}",
        f"  - 其中等待稳定期：{format_duration(s['steady_wait_seconds'])}",
        f"  - 其中条件满足但被手动暂停/共享硬件拦截：{format_duration(s['blocked_after_eligible_seconds'])}",
        f"- 切换次数：共 {s['total_transitions']} 次（开卖 {s['open_transitions']} 次，暂停 {s['close_transitions']} 次）",
        f"- 时长守恒校验：{'通过（差额 0s）' if s['duration_conserved'] else '失败'}",
    ]
    if s["paused_seconds_by_primary_reason"]:
        lines.append("")
        lines.append("暂停主原因累计时长：")
        for reason, secs in s["paused_seconds_by_primary_reason"].items():
            lines.append(f"- {REASON_ZH.get(reason, reason)}（{reason}）：{format_duration(secs)}")

    lines.append("")
    lines.append(f"时间线明细（共 {len(result['intervals'])} 段）：")
    for iv in result["intervals"]:
        tag = "模拟开放" if iv["guard_open"] else ("等待稳定" if iv["instant_eligible"] and iv["reasons"] == ["waiting for a steady state"] else "暂停")
        why = "；".join(iv["reasons_zh"]) if iv["reasons_zh"] else "允许接单（模拟）"
        lines.append(f"  {iv['start_clock']} → {iv['end_clock']} | {tag} | {iv['duration_s']}s | {why}")

    lines.append("")
    lines.append("未覆盖策略与限制：")
    for item in result["uncovered_policies"]:
        lines.append(f"- {item['zh']}")
    return "\n".join(lines)


def _read_json_file(path: Path) -> tuple[Any, str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "scenario file not found"
    except IsADirectoryError:
        return None, "scenario path is a directory, not a file"
    except PermissionError:
        return None, "permission denied reading scenario file"
    except UnicodeDecodeError:
        return None, "scenario file is not valid UTF-8"
    except OSError:
        return None, "failed to read scenario file"
    try:
        data = json.loads(
            text,
            parse_int=_parse_int,
            parse_float=_parse_float,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON syntax at line {exc.lineno}, column {exc.colno}"
    except ValueError:
        return None, "invalid JSON numeric value (overly long number, overflow, or non-finite constant)"
    except RecursionError:
        return None, "JSON nesting depth exceeded"
    return data, None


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
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--preset",
        choices=sorted(PRESETS),
        default="typical-overnight",
        help="built-in synthetic scenario preset",
    )
    group.add_argument(
        "--scenario",
        type=Path,
        default=None,
        help="path to custom synthetic scenario JSON (signals_file forbidden)",
    )
    parser.add_argument("--list-presets", action="store_true", help="list built-in presets and exit")
    parser.add_argument("--json", action="store_true", help="output sanitized JSON")

    try:
        args = parser.parse_args(raw_argv)
    except ReplayError as exc:
        return _emit_error(str(exc), want_json)

    try:
        if args.list_presets:
            items = [{"name": k, "description": v["description"]} for k, v in PRESETS.items()]
            if args.json:
                print(_dumps_strict_json({"ok": True, "presets": items}))
            else:
                for item in items:
                    print(f"{item['name']}: {item['description']}")
            return 0

        if args.scenario is not None:
            raw, load_err = _read_json_file(args.scenario)
            if load_err is not None:
                return _emit_error(load_err, args.json)
            result = replay_scenario(raw)
        else:
            result = replay_preset(args.preset)

        if args.json:
            print(_dumps_strict_json(result))
        else:
            print(render_zh(result))
        return 0
    except ReplayError as exc:
        return _emit_error(str(exc), want_json)
    except Exception:
        return _emit_error("internal replay error", want_json)


if __name__ == "__main__":
    raise SystemExit(main())
