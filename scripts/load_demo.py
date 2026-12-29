"""Repeatable, in-memory two-slot exercise. Run with uv run python scripts/load_demo.py.

The threads, admission logic and metric calculations are real. Time and output are
simulated. No model server, credentials, chain, network connection or files are used.
"""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from math import isclose
from threading import Barrier, Event

from peercompute.backends import SimulatedBackend
from peercompute.insights import telemetry
from peercompute.load_report import LoadReport
from peercompute.performance import Performance

TOKENS = 8
PROFILE = "simulated"


def run():
    # The coordinator only advances time at barriers, never during a worker's measurement.
    now = 0.0

    def clock():
        return now

    slots = LoadReport(2, clock=clock, wall=clock)
    model = SimulatedBackend()

    def state():
        return slots.report(profile=PROFILE, output_tokens=TOKENS, timeout=6, deadline=6, accepting=True)

    def generate(ticket, elapsed, meter=None):
        count = model.generate("", TOKENS, 0, 0).completion_tokens
        if not slots.completed(ticket, elapsed, count):
            raise RuntimeError("invalid completion")
        if meter is not None:
            meter.completed(elapsed, count)
        return count

    # Produce a previous complete minute with 20 comparable observations.
    cold = state()
    for duration in [2] * 9 + [4]:
        pair = [slots.acquire(TOKENS, PROFILE) for _ in range(2)]
        try:
            now += duration
            for ticket in pair:
                generate(ticket, duration)
        finally:
            for ticket in pair:
                slots.release(ticket)
    now = 60.0
    # Start a fresh local meter so warm-up observations do not inflate the benchmark.
    meter = Performance(clock=clock)
    ready, finish = Barrier(3, timeout=10), Event()

    def worker():
        ticket = slots.acquire(TOKENS, PROFILE)
        began = clock()
        try:
            ready.wait()
            if ticket is None or not finish.wait(10):
                raise RuntimeError("worker failed to start")
            return generate(ticket, clock()-began, meter)
        finally:
            if ticket is not None:
                slots.release(ticket)

    with ThreadPoolExecutor(2, thread_name_prefix="load-demo") as pool:
        work = [pool.submit(worker) for _ in range(2)]
        try:
            ready.wait()
            now += 1
            first_try = clock()
            third = slots.acquire(TOKENS, PROFILE)
            refused = third is None
            if not refused:
                slots.release(third)
            busy = state()
            # Independent of the estimate, both original jobs run for two virtual seconds.
            now += 1
        finally:
            finish.set()
        first_wave = sum(f.result(timeout=10) for f in work)

    released = state()
    parallel = meter.summary()
    retried_at = clock()
    retry = slots.acquire(TOKENS, PROFILE)
    if retry is None:
        raise RuntimeError("retry refused after release")
    try:
        now += 2
        received = generate(retry, clock()-retried_at, meter)
    finally:
        slots.release(retry)
    server = meter.summary()
    restored = state()
    finished = clock()
    now += 0.5  # Simulated response transfer and verification on the client.
    buyer = telemetry(clock()-first_try, received)
    checks = {
        "cold_start_private": cold["sample_state"]=="insufficient" and cold["estimated_finish_s"] is None,
        "rejected_when_full": refused and busy["running"]==2 and busy["admission"]=="busy",
        "no_reservation": busy["queued"]==0 and busy["estimated_wait_s"] is None,
        "retry_prediction": busy["retry_after_s"]==retried_at-first_try and busy["slow_retry_after_s"]==3,
        "finish_prediction": busy["estimated_finish_s"]==finished-first_try,
        "slow_scenario_flagged": busy["deadline_risk"] is True and busy["slow_finish_s"]==7,
        "ready_after_release": released["running"]==0 and released["admission"]=="available",
        "completed_once_on_retry": received==TOKENS and server["sample_count"]==3,
        "no_slots_held": restored["running"]==0 and restored["admission"]=="available",
        "parallel_throughput": parallel["completed_output_tokens_per_s"]==first_wave/2,
        "server_throughput": server["completed_output_tokens_per_s"]==(first_wave+received)/4,
        "buyer_speed_includes_retry": isclose(buyer["effective"],TOKENS/3.5),
        "no_synthetic_first_token": buyer["ttft"] is None and buyer["decode"] is None,
    }
    return {
        "passed":all(checks.values()),
        "mode":"simulation",
        "说明":"两个真实线程竞争计算槽位。模型、计时、传输和校验均为模拟，数值不能代表真实显卡或网络。",
        "过程":"满载时第三个请求被拒。两个槽位释放后重试成功，未排队或预留资源。",
        "full":{
            "running":busy["running"],"slots":busy["slots"],"queued":busy["queued"],"rejected":refused,
            "retry_after_s":busy["retry_after_s"],"slow_retry_after_s":busy["slow_retry_after_s"],
            "estimated_finish_s":busy["estimated_finish_s"],"slow_finish_s":busy["slow_finish_s"],
            "deadline_s":6,"deadline_risk":busy["deadline_risk"],
        },
        "recovery":{"admission_after_release":released["admission"],"running_at_end":restored["running"]},
        "provider":{
            "说明":"并行阶段和整个窗口分别按完成的输出量除以经过的秒数计算，均排除热身。",
            "parallel_tokens_per_s":parallel["completed_output_tokens_per_s"],
            "completed_tokens":first_wave+received,
            **server,
        },
        "buyer":{
            "说明":"从首次请求开始计时，计入重试、收取和校验。非流式响应没有首 token 和纯解码计时。",
            "retry_elapsed_s":retried_at-first_try,"response_elapsed_s":clock()-finished,
            "elapsed_s":buyer["elapsed"],"effective_tokens_per_s":round(buyer["effective"],6),
            "ttft_s":buyer["ttft"],"decode_tokens_per_s":buyer["decode"],
        },
        "checks":checks,
    }


def main():
    try:
        result = run()
    except Exception:
        # Keep CLI output parseable and never echo worker exceptions, prompts or local paths.
        result={"passed":False,"mode":"simulation","说明":"模拟未能完成。请检查本地线程与计量模块。"}
    payload=json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)
    sys.stdout.buffer.write((payload+"\n").encode("utf-8"))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
