"""Local, per-provider, bounded monotonic measurements. Never retain request contents."""

from collections import deque
from math import ceil
from statistics import median
from threading import Lock
from time import monotonic, time


def summary(answers, until):
    """Of streamed answers, each with the milliseconds to its first character and its characters per second. Either may
    be unknown (None). The number of answers is given roughly, as in the load report."""
    first, pace = sorted(a for a, _ in answers if a is not None), sorted(b for _, b in answers if b is not None)
    return {
        "first_ms_p50": round(median(first)) if first else None,
        "chars_per_s_p50": round(median(pace), 1) if pace else None,
        # What 95 of 100 answers kept to. From fewer than 20 that would be a guess.
        "first_ms_p95": round(first[ceil(0.95 * len(first)) - 1]) if len(first) >= 20 else None,
        "chars_per_s_p5": round(pace[ceil(0.05 * len(pace)) - 1], 1) if len(pace) >= 20 else None,
        "samples_at_least": max((n for n in (1, 20, 50, 100, 200, 500, 1000) if n <= len(answers)), default=0),
        "sampled_until": until,
    }


class Performance:
    def __init__(self, clock=monotonic, capacity=8192, wall=time):
        self._clock, self._wall = clock, wall
        self._ends = deque(maxlen=capacity)  # answers that went out: waiting and whole time
        self._last = None
        self._lock = Lock()
        self._recent = deque(maxlen=capacity)
        self._lost = None
        self._start = clock()

    def completed(self, elapsed, tokens):
        with self._lock:
            if len(self._recent) == self._recent.maxlen:
                self._lost = self._recent[0][0]
            self._recent.append((self._clock(), elapsed, tokens))
            self._last = int(self._wall())

    def answered(self, waited, total):
        """From the first request for a paid order: until it got a slot, and until its answer was on the chain."""
        with self._lock:
            self._ends.append((self._clock(), waited, total))

    def summary(self):
        with self._lock:
            now = self._clock()
            while self._recent and self._recent[0][0] <= now - 60:
                self._recent.popleft()
            while self._ends and self._ends[0][0] <= now - 60:
                self._ends.popleft()
            rows, ends, last = list(self._recent), list(self._ends), self._last
            cut = len(ends) == self._ends.maxlen
            partial = self._lost is not None and self._lost > now - 60
        seconds = min(60, now - self._start)
        durations = sorted(dt for _, dt, _ in rows)
        speeds = sorted(tokens / dt for _, dt, tokens in rows if dt > 0)

        def percentile(samples, p):
            return round(samples[ceil(p * len(samples)) - 1], 6) if samples and not partial else None

        def answered(position, p):
            values = sorted(row[position] for row in ends)
            return round(values[ceil(p * len(values)) - 1], 6) if values and not cut else None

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
            "wait_seconds_p50": answered(1, 0.5),
            "wait_seconds_p95": answered(1, 0.95),
            "end_to_end_seconds_p50": answered(2, 0.5),
            "end_to_end_seconds_p95": answered(2, 0.95),
            "answered_count": len(ends),
            "updated_at": last,
            "basis": "measured",
            "ttft_ms": None,
            "decode_tokens_per_s": None,
            "source": "local backend completions, reported usage, non-streaming",
        }
