"""Per-provider slot accounting, short reservations and opt-in, coarse load estimates.

Tickets are opaque, process-local handles. No buyer, order or prompt is needed.
Released work contributes only to a fixed, completed one-minute bucket.
"""

from dataclasses import dataclass
from math import ceil, isfinite
from threading import Lock
from time import monotonic, time

from .insights import forecast
from .local import LockedError

WINDOW = 60
MIN_SAMPLES = 20
MAX_SAMPLES = 8192
_POOL_UNREADABLE = (LockedError, OSError, ValueError, KeyError, TypeError, AttributeError)


@dataclass(frozen=True)
class PoolDiagnosis:
    """Read-only view of whether a shared pool is unreadable, used by another node, or full."""

    unavailable: bool
    other_in_use: bool
    pool_full: bool


@dataclass
class _Run:
    started: float
    full_at_start: float
    maximum: int | None
    profile: str | None
    lease: object = None
    ended: bool = False
    sample: tuple[float, int, bool] | None = None
    waited: float = 0.0


@dataclass(frozen=True)
class _Sample:
    profile: str
    backend: float
    tokens: int
    held: float
    full: bool
    waited: float = 0.0


def _tokens(n):
    return type(n) is int and 0 < n < 2**64


def _seconds(n):
    return type(n) in (float, int) and 0 < n <= 86400 and isfinite(n)


def _at_least(count):
    """How many samples, but only roughly: exact numbers of every minute would add up to a seller's sales."""
    return max(n for n in (MIN_SAMPLES, 50, 100, 200, 500, 1000, 2000, 5000) if n <= count)


def _percentile(values, p):
    return sorted(values)[ceil(len(values) * p / 100) - 1]


class LoadReport:
    """Admit at most limit concurrent requests. Never queue one; a slot can be kept for a short time.

    Use a new instance for different hardware, model, or concurrency settings.
    The profile should identify the model and terms of the running service.
    """

    def __init__(self, limit: int, *, clock=monotonic, wall=time, pool=None, timeout=None):
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("expected 1 to 64 slots")
        self.limit = limit
        self.pool = pool  # hardware shared with other providers, see nodes.Pool
        self._timeout = timeout  # after which this provider gives up on a run
        self._holds: dict[str, int] = {}  # order -> end of its reservation
        self._pending_cancels: dict[str, int] = {}  # order -> expected expiry still awaiting pool removal
        self._unverified_until: int | None = None  # latest expiry while pool state could not be fully checked
        self._lock = Lock()
        self._clock, self._wall = clock, wall
        self._active: dict[object, _Run] = {}
        self._last = self._origin = clock()
        self._full_seconds = 0.0
        self._minute = 0
        self._current: list[_Sample] = []
        self._published: tuple[_Sample, ...] = ()
        self._published_at = None

    @property
    def used(self):
        with self._lock:
            return len(self._active)

    @property
    def reserved(self):
        with self._lock:
            return self._reserved()

    @property
    def pending_cancels(self) -> int:
        with self._lock:
            self._prune_pending(self._wall())
            return len(self._pending_cancels) + (1 if self._unverified_until is not None else 0)

    def _prune_pending(self, now: float) -> None:
        """Called under the mutex. Drop pending cancellations once their expiry has passed."""
        for key in [k for k, until in self._pending_cancels.items() if until <= now]:
            del self._pending_cancels[key]
        if self._unverified_until is not None and self._unverified_until <= now:
            self._unverified_until = None

    def set_unverified(self, until: int | None) -> None:
        """Track an upper-bound expiry while shared-pool recovery could not inspect all holds."""
        with self._lock:
            now = self._wall()
            self._prune_pending(now)
            self._unverified_until = until if (self.pool is not None and until is not None and until > now) else None

    def needs_recovery(self) -> bool:
        """True while shared-pool recovery still needs to be re-run against the pool."""
        with self._lock:
            self._prune_pending(self._wall())
            return self._unverified_until is not None

    def _flush_cancels_locked(self) -> bool:
        """Called under the mutex. Bounded single pass retrying pending pool cancellations."""
        self._prune_pending(self._wall())
        if self.pool is None:
            self._pending_cancels.clear()
            self._unverified_until = None
            return True
        for key, until in list(self._pending_cancels.items()):
            if self.pool.cancel(key, expected_until=until):
                self._pending_cancels.pop(key, None)
        return not self._pending_cancels and self._unverified_until is None

    def flush_cancels(self) -> bool:
        """Retry any pending shared-pool cancellations once. True when none remain."""
        with self._lock:
            return self._flush_cancels_locked()

    def recover_cancel(self, key: str, expected_until: int) -> bool:
        """Verify an ended hold is absent from the shared pool, or track it as pending without re-reserving."""
        with self._lock:
            now = self._wall()
            self._prune_pending(now)
            if self.pool is None or expected_until <= now or key in self._holds:
                return True
            if self.pool.cancel(key, expected_until=expected_until):
                self._pending_cancels.pop(key, None)
                return True
            self._pending_cancels[key] = expected_until
            return False

    def _reserved(self):
        """Called under the mutex. How many reservations keep a slot right now."""
        now = self._wall()
        for key in [k for k, until in self._holds.items() if until <= now]:
            del self._holds[key]
        self._prune_pending(now)
        count = len(self._holds) + len(self._pending_cancels)
        return max(count, self.limit) if self._unverified_until is not None else count

    def can_start(self) -> bool:
        with self._lock:
            if len(self._active) + self._reserved() >= self.limit:
                return False
        return self.pool_free()

    def pool_free(self) -> bool:
        if self.pool is None:
            return True
        running, reserved, _ = self.pool.state()
        return running + reserved < self.pool.limit

    def pool_diagnosis(self) -> PoolDiagnosis:
        """Read-only diagnosis distinguishing unreadable state, another node's active use, and own holds.

        Never writes or prunes shared-pool files or local reservation maps.
        """
        with self._lock:
            if self.pool is None:
                return PoolDiagnosis(unavailable=False, other_in_use=False, pool_full=False)
            now = self._wall()
            own_active = len(self._active)
            own_keys = {k for k, until in self._holds.items() if until > now} | {
                k for k, until in self._pending_cancels.items() if until > now
            }
            cap = max(64, self.pool.limit)
            pool_snapshot = getattr(self.pool, "pool_snapshot", None)
            if callable(pool_snapshot):
                snap = pool_snapshot(max_entries=cap)
                if snap is None:
                    return PoolDiagnosis(unavailable=True, other_in_use=False, pool_full=True)
                holds = snap["holds"]
                overflow_until = snap["overflow_until"]
                running = snap["running"]
                other_in_use = (
                    overflow_until is not None
                    or any(key not in own_keys for key in holds)
                    or running > own_active
                )
                return PoolDiagnosis(
                    unavailable=False,
                    other_in_use=other_in_use,
                    pool_full=bool(snap["pool_full"]),
                )
            active_holds = getattr(self.pool, "active_holds", None)
            if callable(active_holds):
                try:
                    seen = active_holds(max_entries=cap)
                except _POOL_UNREADABLE:
                    return PoolDiagnosis(unavailable=True, other_in_use=False, pool_full=True)
                if seen is None:
                    return PoolDiagnosis(unavailable=True, other_in_use=False, pool_full=True)
                holds, overflow_until = seen
                look = getattr(self.pool, "_look", None)
                if callable(look):
                    try:
                        with look() as (free, _, _):
                            running = self.pool.limit - len(free)
                    except _POOL_UNREADABLE:
                        return PoolDiagnosis(unavailable=True, other_in_use=False, pool_full=True)
                else:
                    try:
                        running, _, _ = self.pool.state()
                    except _POOL_UNREADABLE:
                        return PoolDiagnosis(unavailable=True, other_in_use=False, pool_full=True)
                other_in_use = (
                    overflow_until is not None
                    or any(key not in own_keys for key in holds)
                    or running > own_active
                )
                pool_full = overflow_until is not None or running + len(holds) >= self.pool.limit
                return PoolDiagnosis(unavailable=False, other_in_use=other_in_use, pool_full=pool_full)
            try:
                running, reserved, _ = self.pool.state()
            except _POOL_UNREADABLE:
                return PoolDiagnosis(unavailable=True, other_in_use=False, pool_full=True)
            return PoolDiagnosis(
                unavailable=False,
                other_in_use=running > own_active or reserved > len(own_keys),
                pool_full=running + reserved >= self.pool.limit,
            )

    def other_pool_in_use(self) -> bool:
        """Read-only check: True when another provider holds or runs on the shared pool."""
        return self.pool_diagnosis().other_in_use

    def reserve(self, key: str, until: int) -> bool:
        """Keep a slot for one order until then, here and in the shared pool. Repeating it changes nothing."""
        with self._lock:
            self._flush_cancels_locked()
            if key in self._pending_cancels:
                return False
            if self._reserved() and key in self._holds:
                return True
            if len(self._active) + self._reserved() >= self.limit:
                return False
            if self.pool and not self.pool.reserve(key, until):
                return False
            self._holds[key] = until
            return True

    def prolong(self, key: str, until: int) -> None:
        """Keep a slot that is kept already until then instead. Gives none to who has none."""
        with self._lock:
            if self._reserved() and key in self._holds:
                old = self._holds[key]
                if old == until:
                    return
                if self.pool:
                    if not self.pool.cancel(key, expected_until=old):
                        return
                    if not self.pool.reserve(key, until):
                        self._holds.pop(key, None)
                        return
                self._holds[key] = until

    def cancel(self, key: str) -> bool:
        """Release a local hold and remove its matching entry from the shared pool.

        If the pool cannot be updated, keep the key in `_pending_cancels` so capacity stays conservative
        until a later retry succeeds or the hold expires.
        """
        with self._lock:
            now = self._wall()
            self._prune_pending(now)
            until = self._holds.pop(key, None)
            if until is None:
                until = self._pending_cancels.get(key)
                if until is None:
                    return True
            if until <= now or self.pool is None:
                self._pending_cancels.pop(key, None)
                return True
            if self.pool.cancel(key, expected_until=until):
                self._pending_cancels.pop(key, None)
                return True
            self._pending_cancels[key] = until
            return False

    def next_free(self) -> int | None:
        """Seconds until a slot is free at the latest, unless somebody else takes it. None if unknown."""
        with self._lock:
            return self._next_free()

    def _next_free(self):
        now, ends = self._wall(), []
        if len(self._active) + self._reserved() >= self.limit:
            ends = [*self._holds.values(), *self._pending_cancels.values()]
            if self._unverified_until is not None:
                ends.append(self._unverified_until)
            if self._timeout:
                ends += [now + self._timeout - (self._clock() - run.started) for run in self._active.values()]
        elif self.pool:
            ends = [at for at in self.pool.state()[2:] if at is not None]
        return max(1, ceil(min(ends) - now)) if ends else None

    def _advance(self):
        """Called under the mutex, before changing any slot's state."""
        now = self._clock()
        minute = int((now - self._origin) // WINDOW)
        if minute != self._minute:
            complete = minute == self._minute + 1 and len(self._current) <= MAX_SAMPLES
            self._published = tuple(self._current) if complete else ()
            self._published_at = int(self._wall() - (now - self._origin) % WINDOW)
            self._minute, self._current = minute, []
        if len(self._active) == self.limit:
            profile = next(iter(self._active.values())).profile
            if profile and all(not r.ended and r.profile == profile for r in self._active.values()):
                self._full_seconds += now - self._last
        self._last = now
        return now

    def acquire(self, maximum=None, profile=None, key=None, waited=0.0):
        """Return a unique ticket or None if busy. A no-argument hold is unmeasured.

        Slots kept for others count as taken. The one kept for `key` is used up by success only.
        """
        if (maximum is not None or profile is not None) and (
            not _tokens(maximum) or type(profile) is not str or not 1 <= len(profile) <= 256
        ):
            raise ValueError("expected a positive token bound and a model profile")
        with self._lock:
            self._flush_cancels_locked()
            if len(self._active) + self._reserved() - (key in self._holds) >= self.limit:
                return None
            end = int(self._wall() + self._timeout) + 1 if self._timeout else None
            lease = self.pool.acquire(key, end) if self.pool else None
            if self.pool and lease is None:
                return None
            self._holds.pop(key, None)
            now = self._advance()
            ticket = object()
            self._active[ticket] = _Run(now, self._full_seconds, maximum, profile, lease, waited=waited)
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
                self._current.append(_Sample(run.profile, elapsed, tokens, held, full, run.waited))
            return True

    def report(self, *, profile, output_tokens, deadline, timeout, accepting):
        """Publish only aggregate fields. A busy estimate describes a retry opportunity."""
        with self._lock:
            now = self._advance()
            observed_at = int(self._wall())
            active = [(r.profile, r.maximum, now - r.started, r.ended) for r in self._active.values()]
            samples, sampled_at = self._published, self._published_at
            latest = self._next_free()
            reserved, shared = self._reserved(), None
            if self.pool:
                running, kept, _ = self.pool.state()
                shared = {"slots": self.pool.limit, "running": max(running, len(active)), "reserved": kept}
        busy = len(active) + reserved >= self.limit or (
            shared is not None and shared["running"] + shared["reserved"] >= shared["slots"])
        status = "closed" if not accepting else "busy" if busy else "available"
        result = {
            "admission": status,
            "running": len(active),
            "slots": self.limit,
            "reserved": reserved,
            "queued": 0,
            "policy": "no queue; a slot is kept for a short time before payment",
            "source": "provider report",
            "observed_at": observed_at,
            "estimated_wait_s": None,
            "free_within_s": latest if busy and accepting else None,  # a bound, not an estimate
            "ttft_ms": None,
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
            wait_seconds_p50=round(_percentile([s.waited for s in matched], 50), 3),
            end_to_end_seconds_p50=round(_percentile([s.waited + s.held for s in matched], 50), 3),
            samples_at_least=_at_least(len(matched)),
            sampled_until=sampled_at,
            sample_state="descriptive",
        )
        # Nobody here knows what the others in a shared pool are doing, so there is no estimate for it.
        # Whether a reservation will be used is not known either.
        if shared or reserved or not accepting or not _tokens(output_tokens) or not _seconds(timeout) or not _seconds(deadline):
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
