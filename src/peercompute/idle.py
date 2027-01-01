"""Selling only while the owner does not need this computer. Off unless the owner switches it on and says yes.

SIMULATED: this prototype measures nothing on a real machine. The state of the computer is read from a file that a
test program writes. A reader for real devices does not exist and would have to be written and allowed separately.

Two decisions are kept apart. Taking orders stops at once, without the chain, when the owner comes back or the
signals stop. The public listing follows slowly and rarely: every change costs a transaction, and its times would
tell others something about the owner's day. What the signals say never leaves this computer.
"""

import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from . import market
from .chain import UNREACHABLE, ChainError
from .config import IdleConfig, ProviderConfig
from .local import read_private, write_private
from .protocol import Message

log = logging.getLogger("peercompute.idle")
Number = Annotated[float, Field(ge=0, lt=1e9, allow_inf_nan=False)]
CONSENT = "idle-consent.json"
AHEAD = 5  # seconds a signal may seem to come from the future
DAY = 86400
_REASON_CODES = {
    "the owner has not allowed it, or changed the configuration since": "not_allowed",
    "no fresh signal": "no_fresh_signal",
    "owner is active": "owner_active",
    "not idle for long enough": "not_idle_long_enough",
    "other work on this computer": "other_work",
    "too little graphics memory": "low_vram",
    "too much power": "high_power",
    "too hot": "high_temperature",
    "outside the hours": "outside_hours",
    "waiting for a steady state": "settling",
    "releasing previous reservations": "releasing",
    "the shared hardware is in use": "shared_hardware_in_use",
    "paused by the owner": "manual_pause",
    "the chain cannot be reached": "chain_unreachable",
    "the admin port has ended": "owner_unreachable",
}


class Signals(Message):
    """The state of the computer at one moment, leaving out what this provider's own work causes."""

    simulated: Literal[True]
    at: Annotated[float, Field(ge=0, lt=1e11, allow_inf_nan=False)]
    owner_active: Annotated[bool, Field(strict=True)]
    idle_seconds: Number
    other_jobs: Annotated[int, Field(ge=0, strict=True)]
    vram_available_gb: Number  # free, or held by the model server that this provider uses
    power_w: Number
    temperature_c: Number


def read_signals(path: Path) -> Signals | None:
    """None if there is nothing usable: a missing, half-written or damaged file all mean "unknown"."""
    try:
        return Signals.model_validate_json(read_private(Path(path)))
    except (OSError, ValidationError, ValueError):
        return None


def write_signals(path: Path, **values) -> None:
    """TEST ONLY."""
    write_private(Path(path), Signals(simulated=True, **values).model_dump_json())


def in_hours(hours: list[str], minute: int) -> bool:
    """minute: of the local day. "22:00-07:00" goes over midnight. Without any hours, always."""
    if not hours:
        return True
    for span in hours:
        start, end = (int(h) * 60 + int(m) for h, m in re.findall(r"(\d\d):(\d\d)", span))
        if start <= minute < end if start < end else minute >= start or minute < end:
            return True
    return False


def obstacles(rules: IdleConfig, seen: Signals | None, now: float, minute: int, *, is_open: bool) -> list[str]:
    """Why nothing may be sold now. While closed, power and temperature must be below their limit by a margin, so
    that a value around it does not switch back and forth."""
    if seen is None or not now - rules.signal_timeout <= seen.at <= now + AHEAD:
        return ["no fresh signal"]
    easier = 0 if is_open else rules.margin_percent / 100
    found = [
        ("owner is active", seen.owner_active),
        ("not idle for long enough", seen.idle_seconds < rules.min_idle_seconds),
        ("other work on this computer", seen.other_jobs > 0),
        ("too little graphics memory", seen.vram_available_gb < rules.min_vram_gb),
        ("too much power", seen.power_w > rules.max_power_w * (1 - easier)),
        ("too hot", seen.temperature_c > rules.max_temperature_c * (1 - easier)),
        ("outside the hours", not in_hours(rules.hours, minute)),
    ]
    return [why for why, true in found if true]


# -- consent ----------------------------------------------------------------------------------------
def _about(config: ProviderConfig, address: str) -> str:
    """Consent covers what may be sold and when. If any of that changes, it has to be given again."""
    said = config.model_dump(mode="json")
    if config.card is None:  # a section that earlier versions did not know must not end a consent given to them
        del said["card"]
    text = json.dumps({"seller": address, **said}, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def allow(home: Path, config: ProviderConfig, address: str) -> None:
    _needed(config)
    write_private(home / CONSENT, json.dumps({"covers": _about(config, address), "at": int(time.time())}))


def revoke(home: Path) -> bool:
    try:
        (home / CONSENT).unlink()
        return True
    except FileNotFoundError:
        return False


def allowed(home: Path, config: ProviderConfig, address: str) -> bool:
    try:
        return json.loads(read_private(home / CONSENT))["covers"] == _about(config, address)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _needed(config: ProviderConfig) -> IdleConfig:
    if config.idle is None or not config.idle.enabled:
        raise ChainError("selling while idle is off; set enabled = true in [idle] first")
    return config.idle


def local_minute() -> int:
    now = time.localtime()
    return now.tm_hour * 60 + now.tm_min


# -- the guard --------------------------------------------------------------------------------------
class IdleGuard:
    """Opens and closes one provider. `ready` is asked by the provider itself before each promise, so nobody has to
    wait for the next `tick`, and a guard that has died cannot leave the provider open."""

    def __init__(self, service, config: ProviderConfig, home: Path, *, wall: Callable[[], float] = lambda: time.time(),
                 clock: Callable[[], float] = time.monotonic, minute: Callable[[], int] = local_minute):
        self.service, self.config, self.rules, self.home = service, config, _needed(config), home
        self._wall, self._clock, self._minute = wall, clock, minute
        self._good_since: float | None = None
        self._closed_since: float | None = clock()
        self._lock = threading.RLock()
        self._listing: market.Listing | None = None
        self.reasons: list[str] = ["starting"]
        service.close_for_owner()  # whatever was before: nothing is sold until this start has seen enough
        service.guard = self

    def _look(self) -> list[str]:
        if not allowed(self.home, self.config, self.service.address):
            return ["the owner has not allowed it, or changed the configuration since"]
        return obstacles(self.rules, read_signals(self.rules.signals_file), self._wall(), self._minute(),
                         is_open=self.service.open_by_guard)

    def ready(self, *, retry_release: bool = False) -> bool:
        """May anything be promised or started right now? Closes the provider if not."""
        with self._lock:
            self.reasons = self._look()
            if not self.reasons:
                return True
            self._good_since = None
            if self.service.open_by_guard:
                log.info("closed: this computer is needed or its state is unknown")  # no details, not even here
                self._closed_since = self._clock()
        self.service.close_for_owner(retry=retry_release)
        return False

    def _clear_guard_error(self) -> None:
        clear = getattr(self.service, "clear_guard_error", None)
        if callable(clear):
            clear()

    def _pool_diagnosis(self) -> tuple[bool, bool]:
        """Return (pool_unavailable, other_in_use) without mutating pool state."""
        check = getattr(self.service, "pool_diagnosis", None)
        if callable(check):
            diag = check()
            return bool(diag.unavailable), bool(diag.other_in_use)
        check_other = getattr(self.service, "other_pool_in_use", None)
        if callable(check_other):
            return False, bool(check_other())
        return False, not self.service.pool_free()

    def _other_pool_in_use(self) -> bool:
        return self._pool_diagnosis()[1]

    def _guard_open_reasons(self) -> list[str]:
        paused_by_owner = getattr(self.service, "paused_by_owner", None)
        last_error = getattr(self.service, "last_guard_error", None)
        if paused_by_owner is True or last_error == "owner_paused":
            return ["paused by the owner"]
        if last_error == "owner_unreachable":
            return ["the admin port has ended"]
        if last_error == "releasing":
            return ["the shared hardware is in use"]
        if last_error == "chain_unavailable":
            return ["the chain cannot be reached"]
        return ["paused by the owner, or the chain cannot be reached"]

    def tick(self) -> None:
        """Once a second, from one thread. The chain may be slow, so it is never waited for under the lock: others
        must be able to close the provider meanwhile."""
        if not self.ready(retry_release=True):
            self._clear_guard_error()
        elif not self.service.open_by_guard:
            if getattr(self.service, "releasing_reservations", False):
                self.service.close_for_owner(retry=True)
            if self._steady():
                if getattr(self.service, "releasing_reservations", False) or not self.service.pool_free():
                    self._clear_guard_error()
                    self.reasons = ["the shared hardware is in use"]
                elif not self.service.open_for_guard():
                    self.reasons = self._guard_open_reasons()
                elif self.ready():  # the owner may have come back while the chain was asked
                    self._closed_since = None
                    log.info("open: this computer is idle")
            else:
                self._clear_guard_error()
        if self._closed_since is None and not self.service.open_by_guard:  # paused by hand
            self._closed_since = self._clock()
        self._list()

    def _steady(self) -> bool:
        with self._lock:
            now = self._clock()
            self._good_since = now if self._good_since is None else self._good_since
            if now - self._good_since >= self.rules.settle_seconds:
                return True
            self.reasons = ["waiting for a steady state"]
            return False

    # -- the public listing -------------------------------------------------------------------------
    def _list(self) -> None:
        """Publishes once open, renews before the end, withdraws only after a long time closed. All of it within a
        budget that a restart does not refill. Without budget the listing just ends by itself, unanswered before."""
        store, rules, chain = self.service.store, self.rules, self.service.chain
        now = int(self._wall())
        opened, until = self.service.open_by_guard, store.setting("idle_listed_until") or 0
        if opened:
            changed = store.setting("idle_listed_as") != self._version()
            wanted = changed or until - now < rules.listing_lifetime // 4
        else:
            closed_for = self._clock() - (self._closed_since if self._closed_since is not None else self._clock())
            wanted = until > now and closed_for >= rules.withdraw_after
        if not wanted or not self._spend(now):
            return
        try:
            if opened:
                made = market.publish(chain, self._listing, rules.listing_lifetime)
                store.put("idle_listed_until", now + rules.listing_lifetime)
                store.put("idle_listed_as", self._version())
                log.info("listed revision=%s", made["revision"])
            else:
                entry = market.own_listing(chain, rules.listing)
                if entry.state == "active":
                    chain.withdraw(entry.service, entry.revision + 1)
                store.put("idle_listed_until", 0)
                log.info("withdrawn")
        except (ChainError, market.BuyerError, *UNREACHABLE) as error:
            # The transaction may already be mined. Check once without spending another daily
            # change, so a restart neither republishes an active listing nor assumes a withdrawn one.
            log.warning("listing change unconfirmed: %s", type(error).__name__)
            try:
                current = market.own_listing(chain, rules.listing)
            except (ChainError, market.BuyerError, *UNREACHABLE):
                return
            if opened and current.state == "active" and current.listing == self._listing:
                store.put("idle_listed_until", current.expires_at)
                store.put("idle_listed_as", self._version())
            elif not opened and current.state == "withdrawn":
                store.put("idle_listed_until", 0)

    def _version(self) -> int:
        """Changes with everything a listing says."""
        if self._listing is None:
            self._listing = market.listing_from(self.config, self.rules.listing, self.service.chain)
        return int(hashlib.sha256(self._listing.to_bytes()).hexdigest()[:12], 16)

    def _spend(self, now: int) -> bool:
        """Counted before the attempt, so that failures cannot repeat without end either."""
        store, rules = self.service.store, self.rules
        if now - (store.setting("idle_changed_at") or 0) < rules.min_change_interval:
            return False
        day = now // DAY
        used = store.setting("idle_changes") or 0 if store.setting("idle_day") == day else 0
        if used >= rules.max_changes_per_day:
            return False
        for name, value in (("idle_day", day), ("idle_changes", used + 1), ("idle_changed_at", now)):
            store.put(name, value)
        return True

    def _listing_budget_used(self, now: int) -> int:
        store = self.service.store
        day = now // DAY
        return (store.setting("idle_changes") or 0) if store.setting("idle_day") == day else 0

    def _status_reasons(self, *, is_open: bool, budget_exhausted: bool) -> list[str]:
        codes: list[str] = []

        def add(code: str) -> None:
            if code not in codes:
                codes.append(code)

        paused_by_owner = bool(getattr(self.service, "paused_by_owner", False))
        if paused_by_owner:
            add("manual_pause")
        if not is_open:
            last_error = getattr(self.service, "last_guard_error", None)
            if last_error == "chain_unavailable" and not paused_by_owner:
                add("chain_unreachable")
            elif last_error == "owner_unreachable":
                add("owner_unreachable")
        releasing = bool(getattr(self.service, "releasing_reservations", False))
        if releasing:
            add("releasing")
        pool_unavailable, other_in_use = self._pool_diagnosis()
        if pool_unavailable:
            add("shared_pool_unavailable")
        elif other_in_use:
            add("shared_hardware_in_use")
        live = self._look()
        for reason in live:
            code = _REASON_CODES.get(reason)
            if code is not None:
                add(code)
        if not is_open and not live and "waiting for a steady state" in self.reasons:
            add("settling")
        if budget_exhausted:
            add("listing_budget_exhausted")
        return codes

    def view(self) -> dict:
        """For the owner only, on this computer."""
        now_f = self._wall()
        now = int(now_f)
        until = self.service.store.setting("idle_listed_until") or 0
        used_today = self._listing_budget_used(now)
        is_open = self.service.open_by_guard
        budget_exhausted = used_today >= self.rules.max_changes_per_day
        return {
            "open": is_open,
            "reasons": self.reasons,
            "simulated_signals": True,
            "releasing": self.service.releasing_reservations,
            "handoff_complete": self.service.handoff_complete,
            "listed_until": until if until > now_f else None,
            "listing_changes_today": used_today,
            "listing_changes_limit": self.rules.max_changes_per_day,
            "listing_budget_exhausted": budget_exhausted,
            "status_reasons": self._status_reasons(is_open=is_open, budget_exhausted=budget_exhausted),
        }
