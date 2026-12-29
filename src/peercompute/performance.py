"""Local, per-provider, bounded monotonic measurements. Never retain request contents."""

from collections import deque
from math import ceil
from threading import Lock
from time import monotonic


class Performance:
    def __init__(self, clock=monotonic, capacity=8192):
        self._clock = clock
        self._lock = Lock()
        self._recent = deque(maxlen=capacity)
        self._lost = None
        self._start = clock()

    def completed(self, elapsed, tokens):
        with self._lock:
            if len(self._recent) == self._recent.maxlen:
                self._lost = self._recent[0][0]
            self._recent.append((self._clock(), elapsed, tokens))

    def summary(self):
        with self._lock:
            now = self._clock()
            while self._recent and self._recent[0][0] <= now - 60:
                self._recent.popleft()
            rows = list(self._recent)
            partial = self._lost is not None and self._lost > now - 60
        seconds = min(60, now - self._start)
        durations = sorted(dt for _, dt, _ in rows)
        speeds = sorted(tokens / dt for _, dt, tokens in rows if dt > 0)

        def percentile(samples, p):
            return round(samples[ceil(p * len(samples)) - 1], 6) if samples and not partial else None

        def rate(count):
            return round(count / seconds, 6) if seconds > 0 and not partial else None

        return {
            "window_seconds": round(seconds, 6),
            "sample_count": len(rows),
            "truncated": partial,
            "requests_per_s": rate(len(rows)),
            "completed_output_tokens_per_s": rate(sum(row[2] for row in rows)),
            "backend_seconds_p50": percentile(durations, 0.5),
            "backend_seconds_p95": percentile(durations, 0.95),
            "request_output_tokens_per_s_p50": percentile(speeds, 0.5),
            "request_output_tokens_per_s_p95": percentile(speeds, 0.95),
            "ttft_ms": None,
            "decode_tokens_per_s": None,
            "source": "local backend completions, reported usage, non-streaming",
        }
