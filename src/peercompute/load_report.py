"""Per-provider slot accounting and opt-in, coarse load estimates.

Tickets are opaque, process-local handles. No buyer, order or prompt is needed.
Released work contributes only to a fixed, completed one-minute bucket.
"""

from dataclasses import dataclass
from math import ceil, isfinite
from threading import Lock
from time import monotonic, time

from .insights import forecast

WINDOW = 60
MIN_SAMPLES = 20
MAX_SAMPLES = 8192


@dataclass
class _Run:
    started: float
    full_at_start: float
    maximum: int | None
    profile: str | None
    lease: object = None
    ended: bool = False
    sample: tuple[float, int, bool] | None = None


@dataclass(frozen=True)
class _Sample:
    profile: str
    backend: float
    tokens: int
    held: float
    full: bool


def _tokens(n):
    return type(n) is int and 0 < n < 2**64


def _seconds(n):
    return type(n) in (float, int) and 0 < n <= 86400 and isfinite(n)


def _percentile(values, p):
    return sorted(values)[ceil(len(values) * p / 100) - 1]


class LoadReport:
    """Admit at most limit concurrent requests, never queue or reserve one.

    Use a new instance for different hardware, model, or concurrency settings.
    The profile should identify the model and terms of the running service.
    """

    def __init__(self, limit: int, *, clock=monotonic, wall=time, pool=None):
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("expected 1 to 64 slots")
        self.limit = limit
        self.pool = pool  # hardware shared with other providers, see nodes.Pool
        self._lock = Lock()
        self._clock, self._wall = clock, wall
        self._active: dict[object, _Run] = {}
        self._last = self._origin = clock()
        self._full_seconds = 0.0
        self._minute = 0
        self._current: list[_Sample] = []
        self._published: tuple[_Sample, ...] = ()

    @property
    def used(self):
        with self._lock:
            return len(self._active)

    def pool_free(self) -> bool:
        return self.pool is None or self.pool.used() < self.pool.limit

    def _advance(self):
        """Called under the mutex, before changing any slot's state."""
        now = self._clock()
        minute = int((now - self._origin) // WINDOW)
        if minute != self._minute:
            complete = minute == self._minute + 1 and len(self._current) <= MAX_SAMPLES
            self._published = tuple(self._current) if complete else ()
            self._minute, self._current = minute, []
        if len(self._active) == self.limit:
            profile = next(iter(self._active.values())).profile
            if profile and all(not r.ended and r.profile == profile for r in self._active.values()):
                self._full_seconds += now - self._last
        self._last = now
        return now

    def acquire(self, maximum=None, profile=None):
        """Return a unique ticket or None if busy. A no-argument hold is unmeasured."""
        if (maximum is not None or profile is not None) and (
            not _tokens(maximum) or type(profile) is not str or not 1 <= len(profile) <= 256
        ):
            raise ValueError("expected a positive token bound and a model profile")
        with self._lock:
            if len(self._active) == self.limit:
                return None
            lease = self.pool.acquire() if self.pool else None
            if self.pool and lease is None:
                return None
            now = self._advance()
            ticket = object()
            self._active[ticket] = _Run(now, self._full_seconds, maximum, profile, lease)
            return ticket

    def completed(self, ticket, elapsed, tokens):
        """Mark one backend completion. Invalid measurements cannot change admission or payment."""
        with self._lock:
            run = self._active.get(ticket)
            if run is None or run.ended:
                return False
            now = self._advance()
            run.ended = True
            if (
                not run.profile
                or not _seconds(elapsed)
                or not _tokens(tokens)
                or tokens > run.maximum
                or tokens / elapsed >= 1e9
            ):
                return False
            # Limit optimistic samples from partially loaded starts, short overlaps and idle slots.
            span = now - run.started
            full = self._full_seconds - run.full_at_start >= 0.90 * max(span, elapsed)
            run.sample = elapsed, tokens, full
            return True

    def release(self, ticket=None):
        """Free exactly this lease, including on failure. Bare release only matches a bare hold."""
        with self._lock:
            now = self._advance()
            if ticket is None:
                ticket = next((k for k, r in self._active.items() if r.profile is None), None)
            run = self._active.pop(ticket, None)
            if run is None:
                return False
            if self.pool:
                self.pool.release(run.lease)
            # A single extra element invalidates the entire bucket on overflow.
            if run.sample and len(self._current) <= MAX_SAMPLES:
                elapsed, tokens, full = run.sample
                held = max(elapsed, now - run.started)
                self._current.append(_Sample(run.profile, elapsed, tokens, held, full))
            return True

    def report(self, *, profile, output_tokens, deadline, timeout, accepting):
        """Publish only aggregate fields. A busy estimate describes a retry opportunity."""
        with self._lock:
            now = self._advance()
            observed_at = int(self._wall())
            active = [(r.profile, r.maximum, now - r.started, r.ended) for r in self._active.values()]
            samples = self._published
            shared = {"slots": self.pool.limit, "running": max(self.pool.used(), len(active))} if self.pool else None
        busy = len(active) == self.limit or (shared is not None and shared["running"] >= shared["slots"])
        status = "closed" if not accepting else "busy" if busy else "available"
        result = {
            "admission": status,
            "running": len(active),
            "slots": self.limit,
            "queued": 0,
            "policy": "retry only, no reservations",
            "source": "provider report",
            "observed_at": observed_at,
            "estimated_wait_s": None,
            "reference_tokens": output_tokens if _tokens(output_tokens) else None,
            "retry_after_s": None,
            "slow_retry_after_s": None,
            "estimated_finish_s": None,
            "slow_finish_s": None,
            "deadline_risk": None,
            "sample_state": "insufficient",
        }
        if shared:
            result["pool"] = shared
        matched = [s for s in samples if s.profile == profile]
        if len(matched) < MIN_SAMPLES:
            return result
        result.update(
            backend_seconds_p50=round(_percentile([s.backend for s in matched], 50), 3),
            backend_seconds_p95=round(_percentile([s.backend for s in matched], 95), 3),
            request_output_tokens_per_s_p50=round(
                _percentile([s.tokens / s.backend for s in matched], 50), 1
            ),
            completed_output_tokens_per_s=round(sum(s.tokens for s in matched) / WINDOW, 1),
            sample_state="descriptive",
        )
        # Nobody here knows what the others in a shared pool are doing, so there is no estimate for it.
        if shared or not accepting or not _tokens(output_tokens) or not _seconds(timeout) or not _seconds(deadline):
            return result
        # Use similar output sizes at sustained full occupancy. Slot time includes post-processing.
        comparable = [s for s in matched if s.full and output_tokens <= 2 * s.tokens <= 4 * output_tokens]
        if len(comparable) < MIN_SAMPLES:
            return result
        if busy and any(
            done or kind != profile or age >= timeout or not output_tokens <= 2 * n <= 4 * output_tokens
            for kind, n, age, done in active
        ):
            return result
        rates = [s.tokens / s.held for s in comparable]
        typical, slow = _percentile(rates, 50), _percentile(rates, 5)
        # The model's timeout excludes storage and chain submission. Slot availability doesn't.
        backend_slow = _percentile([s.tokens / s.backend for s in comparable], 5)

        def plan(rate):
            remaining = [max(0.0, n - age * rate) for _, n, age, _ in active] if busy else []
            return forecast(
                remaining,
                [],
                (0, output_tokens),
                slots=self.limit,
                typical=rate,
                slow=rate,
                deadline=deadline,
            )

        fast, late = plan(typical), plan(slow)
        if busy and not fast["wait"]:
            # A supposedly finished job is still running. Do not advertise immediate capacity.
            return result
        result.update(
            retry_after_s=ceil(fast["wait"]) if busy else None,
            slow_retry_after_s=ceil(late["wait"]) if busy else None,
            estimated_finish_s=ceil(fast["finish"]),
            slow_finish_s=ceil(late["finish"]),
            deadline_risk=late["finish"] > deadline or output_tokens / backend_slow > timeout,
            sample_state="estimated",
        )
        return result
