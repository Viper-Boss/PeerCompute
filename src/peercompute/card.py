"""One graphics card for several models: which of them may be loaded and run now, and how long a new order would wait.

SIMULATED: the memory of the card, the size of a model and the time for loading it are numbers from the configuration.
Loading is a pause. No device is looked at and nothing is really loaded or unloaded.

Every model is sold by a program of its own, with its own price, listing and idle rules. The programs share a folder,
as with any pool. On top of the number of answers at a time this one knows the memory:

- Models run side by side as long as they fit together. Otherwise the one that is not needed goes, the longest unused
  first, and the new one is loaded. A model that is running, or kept for a buyer, never goes.
- Loading starts with the reservation, so that it is mostly over when the payment has arrived. One model after the other.
- A model that was just loaded stays for a while, or two buyers could keep the card busy with nothing but loading.
- With idle rules (`idle`) no more memory is used than the signals say is free. If the owner needs it, new orders end at
  once; a running answer is finished, then its model goes.

There is no queue: nobody has a place in a line. What is shown is when an order could start if nobody else came first.
"""

import json
import os
import secrets
import threading
import time
from collections import deque
from contextlib import suppress
from math import ceil

from . import idle
from .backends import Backend
from .chain import ChainError
from .config import ProviderConfig
from .load_report import LoadReport, _at_least, _percentile
from .local import read_private, write_private
from .nodes import UNREADABLE, Pool, pool

ENOUGH = 20  # measurements, before anything is told to others or a 95th percentile is given
TYPICAL = 5  # finished answers of a model, before anybody says how long one usually takes
DAY = 86400


def earliest(model: str, gb: float, now: float, *, seats: int, own: int, memory: float, stay: float, loaded: dict,
             taken: list[tuple[str, float | None]]) -> tuple[float, bool] | None:
    """When `model` could get a slot if nobody else came first, and whether it has to be loaded then. None: nobody can tell.

    loaded: name -> (GB, since). taken: the model and the end of every run and reservation; None is an unknown end.
    own: how many answers of this model there may be at a time."""
    known = [end for _, end in taken if end is not None]
    changes = {now, *known, *(since + stay for _, since in loaded.values())}
    for at in sorted(t for t in changes if t >= now):
        busy = [name for name, end in taken if end is None or end > at]
        if len(busy) >= seats or busy.count(model) >= own:
            continue
        others = {name: about for name, about in loaded.items() if name != model}
        if model in loaded:
            if gb + sum(size for name, (size, _) in others.items() if name in busy) <= memory:
                return at, False
            continue
        if gb + sum(size for name, (size, since) in others.items() if name in busy or since + stay > at) <= memory:
            return at, True
    return None


class CardPool(Pool):
    """The slots of one card for one of its models. `card.json` says what is loaded and which model each slot serves."""

    def __init__(self, rules, model: str, *, own: int = 1, timeout: float = 0, clock=lambda: time.time(), memory=None):
        """memory: how much may be used right now, asked each time; without it always all of the card."""
        super().__init__(rules.folder.resolve(), rules.seats, clock)
        self.rules, self.model, self.own, self.timeout = rules, model, own, timeout
        self._memory = memory or (lambda: rules.memory_gb)
        self._numbers: dict[int, int] = {}  # handle -> slot

    # -- what is on the card --------------------------------------------------------------------------
    def _card(self) -> dict:
        try:
            card = json.loads(read_private(self.folder / "card.json"))
        except FileNotFoundError:
            return {"id": secrets.token_hex(16), "is": self._is(), "models": {}, "holds": {}, "runs": {}, "took": {}}
        now = self._clock()
        for name, times in card["models"].items():
            size, since, ready, used = times
            if not all(type(n) in (int, float) for n in times):
                raise ValueError("damaged")
            if since > now:  # the clock was set back; nobody shall wait for a time that was over
                card["models"][name] = [size, now, max(now, ready - since + now), min(used, now)]
        if card["is"] != self._is():
            raise ValueError("another card")
        return {name: card[name] for name in ("id", "is", "models", "holds", "runs", "took")}

    def _is(self) -> list:
        return [float(self.rules.memory_gb), self.limit]

    def require_same(self) -> None:
        """All programs must mean the same card, or together they would sell more than there is."""
        try:
            with self._look():
                card = self._card()
                if not (self.folder / "card.json").exists():
                    self._keep(card)
        except UNREADABLE:
            raise ChainError("the folder of [card] is damaged, or another program describes this card with other memory_gb"
                             " or seats; make them equal, stop all of them and delete the folder") from None

    def _keep(self, card: dict) -> None:
        write_private(self.folder / "card.json", json.dumps(card))

    def _tidy(self, card: dict, holds: dict, free: list) -> dict:
        """Without reservations that ended and runs that are over, whatever happened to the programs."""
        numbers = {str(number) for number, _ in free}
        card["holds"] = {k: v for k, v in card["holds"].items() if k in holds}
        card["runs"] = {n: v for n, v in card["runs"].items() if n not in numbers}
        return card

    # `now` is given everywhere, because a second look at the clock would already be later.
    def _taken(self, card: dict, holds: dict, runs: dict, now: float, typical: bool = False) -> list[tuple[str, float | None]]:
        """typical: with the end that is usual. Otherwise the latest possible one, also of what is only reserved yet.
        The time for loading comes on top of what an answer may take."""
        found = []
        for key, until in holds.items():
            name, longest = card["holds"].get(key, ("", 0))
            ready = card["models"].get(name, (0, 0, 0))[2]
            found.append((name, None if typical or not longest else max(until, ready) + longest))
        for number, (name, began) in card["runs"].items():
            ready = max(began, card["models"].get(name, (0, 0, 0))[2])
            end = runs[number] + ceil(ready - began) if number in runs else None
            if typical:
                usual = card["took"].get(name, [])
                end = ready + _percentile(usual, 50) if len(usual) >= TYPICAL else None
                end = end if end is not None and end > now else None  # it should be over and is not
            found.append((name, end))
        return found

    def _when(self, card: dict, taken: list, now: float, own: int | None = None) -> tuple[float, bool] | None:
        rules = self.rules
        return earliest(self.model, rules.model_gb, now, seats=self.limit, own=own or self.own, taken=taken,
                        stay=rules.stay_seconds, memory=min(rules.memory_gb, self._memory()),
                        loaded={name: tuple(at[:2]) for name, at in card["models"].items()})

    def _ready(self, card: dict, at: float) -> float:
        """When this model would be loaded, if that is asked for then: after the others, one at a time."""
        return max([at, *(m[2] for m in card["models"].values())]) + self.rules.load_seconds

    def _load(self, card: dict, holds: dict, runs: dict) -> bool:
        """Makes room and starts loading, unless the model is there. False if it cannot be now."""
        now, models, rules = self._clock(), card["models"], self.rules
        taken = self._taken(card, holds, runs, now)
        when = self._when(card, taken, now, self.limit)  # `LoadReport` knows its own limit better
        if when is None or when[0] > now:
            return False
        there = self.model in models
        busy = {self.model, *(name for name, _ in taken)}
        memory = min(rules.memory_gb, self._memory()) - (0 if there else rules.model_gb)
        for name in sorted(models, key=lambda n: models[n][3]):
            if sum(m[0] for m in models.values()) <= memory:
                break
            if name not in busy and (there or models[name][1] + rules.stay_seconds <= now):
                del models[name]
        if not there:
            models[self.model] = [rules.model_gb, now, self._ready(card, now), now]
        models[self.model][3] = now
        return True

    # -- as a pool ------------------------------------------------------------------------------------
    def _may_hold(self, key, until, holds, runs, free) -> bool:
        card = self._tidy(self._card(), holds, free)
        if not self._load(card, holds, runs):
            return False
        card["holds"][key] = self.model, self.timeout
        self._keep(card)
        return True

    def _may_run(self, key, until, holds, runs, free) -> bool:
        card = self._tidy(self._card(), holds, free)  # the reservation of `key` is gone from `holds` already
        if not self._load(card, holds, runs):
            return False
        card["runs"][str(free[0][0])] = self.model, self._clock()
        self._keep(card)
        self._numbers[free[0][1]] = free[0][0]
        return True

    def release(self, handle: int) -> None:
        number = self._numbers.pop(handle, None)
        with suppress(*UNREADABLE), self._look():
            card = self._card()
            name, began = card["runs"].pop(str(number), (None, 0))
            if name in card["models"]:
                ready = card["models"][name][2]
                now = self._clock()
                if (took := round(now - max(began, ready), 3)) > 0:  # one that ended while loading tells nothing
                    card["took"][name] = [*card["took"].get(name, []), took][-50:]
                card["models"][name][3] = now
                self._keep(card)
        os.close(handle)

    def state(self) -> tuple[int, int, int | None]:
        """As for any pool. If this model could not start now, the card is full for it, whatever runs there."""
        try:
            with self._look() as (free, holds, runs):
                card, now = self._tidy(self._card(), holds, free), self._clock()
                when = self._when(card, self._taken(card, holds, runs, now), now)
                running = self.limit - len(free)
                if when is None or when[0] > now:
                    return max(running, self.limit - len(holds)), len(holds), when and ceil(when[0])
                return running, len(holds), None
        except UNREADABLE:
            return self.limit, 0, None

    def pool_snapshot(self, max_entries: int | None = None) -> dict | None:
        """Read-only snapshot of card and pool state without writing or pruning files.

        Returns None when either `state.json` or `card.json` is unreadable or corrupt.
        """
        try:
            with self._look() as (free, holds, runs):
                card = self._tidy(self._card(), holds, free)
                running = self.limit - len(free)
                if max_entries is not None and len(holds) > max_entries:
                    items = list(holds.items())
                    seen_holds = dict(items[:max_entries])
                    overflow_until = max(at for _, at in items[max_entries:])
                else:
                    seen_holds, overflow_until = dict(holds), None
                now = self._clock()
                when = self._when(card, self._taken(card, holds, runs, now), now)
                blocked = when is None or when[0] > now
                return {
                    "running": running,
                    "holds": seen_holds,
                    "overflow_until": overflow_until,
                    "pool_full": running + len(holds) >= self.limit or blocked,
                }
        except UNREADABLE:
            return None

    # -- for people -------------------------------------------------------------------------------------
    def plan(self, kept: bool = False) -> dict:
        """When an order of this model could start, from now. kept: for one that has its slot already."""
        nothing = {"start_typical_s": None, "start_within_s": None, "loaded": None, "why": "unknown"}
        try:
            with self._look() as (free, holds, runs):
                card, now = self._tidy(self._card(), holds, free), self._clock()
                here = card["models"].get(self.model)
                left = max(0.0, here[2] - now) if here else None

                def start(typical: bool) -> tuple[float | None, bool]:
                    when = (now, False) if kept else self._when(card, self._taken(card, holds, runs, now, typical), now)
                    if when is None:
                        return None, False
                    ready = self._ready(card, when[0]) if when[1] or here is None else max(when[0], here[2])
                    return ready - now, when[0] > now

                usual, latest = start(True), start(False)
                if latest[0] is None:
                    return {**nothing, "loaded": left == 0}
                blocked = latest[1]
                others = {name for name, _ in self._taken(card, holds, runs, now)} - {self.model}
                full = len(card["runs"]) + len(holds) >= self.limit
                return {"start_typical_s": None if usual[0] is None else round(min(usual[0], latest[0]), 1),
                        "start_within_s": round(latest[0], 1), "loaded": left == 0,
                        "why": ("seats" if full or not others else "other model") if blocked else "loading" if latest[0] else "now"}
        except UNREADABLE:
            return nothing

    def loading(self) -> float:
        """Seconds until this model is there."""
        with suppress(*UNREADABLE):
            if here := self._card()["models"].get(self.model):
                return max(0.0, here[2] - self._clock())
        return 0.0

    def identity(self) -> str | None:
        """Random, and the same for all programs of this card, so that its seats are not counted once for each model."""
        with suppress(*UNREADABLE):
            return self._card()["id"]
        return None

    def unload(self) -> bool:
        """Because the owner wants the memory back. Not while it runs or is kept for a buyer."""
        with suppress(*UNREADABLE), self._look() as (free, holds, runs):
            card = self._tidy(self._card(), holds, free)
            if self.model in {name for name, _ in self._taken(card, holds, runs, self._clock())}:
                return False
            card["models"].pop(self.model, None)
            self._keep(card)
            return True
        return False

    def view(self) -> dict | None:
        """For the owner only: all models of the card."""
        try:
            with self._look() as (free, holds, _):
                card, now = self._tidy(self._card(), holds, free), self._clock()
                using = [name for name, _ in card["runs"].values()], [name for name, _ in card["holds"].values()]
                return {"simulated": True, "memory_gb": self.rules.memory_gb, "usable_gb": min(self.rules.memory_gb, self._memory()),
                        "seats": self.limit, "models": [
                            {"name": name, "gb": gb, "loading_s": max(0, ceil(ready - now)), "running": using[0].count(name),
                             "reserved": using[1].count(name), "own": name == self.model}
                            for name, (gb, _, ready, _) in sorted(card["models"].items())]}
        except UNREADABLE:
            return None


class CardBackend:
    """Waits until the model is loaded, then asks the backend. SIMULATED like all of this module."""

    def __init__(self, backend: Backend, card: CardPool, sleep=time.sleep):
        self.backend, self._card, self._sleep = backend, card, sleep

    def _wait(self) -> None:
        while (left := self._card.loading()) > 0:
            self._sleep(min(left, 0.5))

    def generate(self, *args):
        self._wait()
        return self.backend.generate(*args)

    def stream(self, *args):
        self._wait()
        yield from self.backend.stream(*args)


# -- predicted and measured ------------------------------------------------------------------------------
class Slots(LoadReport):
    """The slots of a provider, and for each order what was predicted about its start and what became of it.

    In memory only: seconds and the time of day, no order and no buyer."""

    def __init__(self, limit: int, **more):
        super().__init__(limit, **more)
        self._notes, self._first, self._past = threading.Lock(), {}, deque(maxlen=5000)
        self._foreseen: dict[str, dict] = {}
        self._switch: dict[object, float] = {}
        self._leaving = False

    @property
    def card(self) -> CardPool | None:
        return self.pool if isinstance(self.pool, CardPool) else None

    def plan(self, kept: bool = False) -> dict:
        """For one more order: the usual and the latest start, in seconds from now, if nobody else comes first."""
        if self.card:
            return self.card.plan(kept)
        now = {"start_typical_s": 0.0, "start_within_s": 0.0, "loaded": None, "why": "now"}
        if kept or self.can_start():
            return now
        return now | {"start_typical_s": None, "start_within_s": self.next_free(), "why": "seats"}

    def _foresee(self, key: str, kept: bool) -> None:
        said = self.plan(kept)
        with self._notes:
            while len(self._foreseen) >= 1000:
                self._foreseen.pop(next(iter(self._foreseen)))
            self._foreseen.setdefault(key, (self._clock(), said["start_typical_s"], said["start_within_s"]))

    def _next_free(self):
        """On a card it also depends on the other models, which only the card knows."""
        if not self.card:
            return super()._next_free()
        at = self.card.state()[2]
        return max(1, ceil(at - self._wall())) if at else None

    def reserve(self, key: str, until: int) -> bool:
        if not super().reserve(key, until):
            return False
        self._foresee(key, True)
        return True

    def cancel(self, key: str) -> bool:
        done = super().cancel(key)
        with self._notes:
            self._foreseen.pop(key, None)
            self._first.pop(key, None)
        return done

    def acquire(self, maximum=None, profile=None, key=None, waited=0.0):
        now = self._clock()
        if key is not None and key not in self._foreseen:
            self._foresee(key, key in self._holds)
        ticket = super().acquire(maximum, profile, key, waited)
        with self._notes:
            if key is None:
                return ticket
            while len(self._first) >= 1000:
                self._first.pop(next(iter(self._first)))
            began = self._first.setdefault(key, now)
            if ticket is None:
                return None
            self._first.pop(key)
            said_at, *said = self._foreseen.pop(key, (now, None, None))
        loading = self.card.loading() if self.card else 0.0
        self._switch[ticket] = loading
        # Both count from the first try to start: of a forecast made with the reservation, what was left of it then.
        usual, latest = (s if s is None else max(0.0, s - (began - said_at)) for s in said)
        with self._notes:
            self._past.append((self._wall(), usual, latest, now - began + loading, loading))
        return ticket

    def switched(self, ticket) -> float:
        """Seconds that this run had to wait for its model, which are not the model's own."""
        return self._switch.get(ticket, 0.0)

    def release(self, ticket=None):
        done = super().release(ticket)
        self._switch.pop(ticket, None)
        if self._leaving and self.card:
            self.card.unload()
        return done

    def leave(self) -> None:
        """The owner needs the computer: the model goes, or as soon as the running answer is finished. Until `back`, also
        for a run that was let in at that very moment."""
        self._leaving = True
        if self.card:
            self.card.unload()

    def back(self) -> None:
        self._leaving = False

    def loading(self) -> float:
        """Seconds that an order would have to wait for its model if it had a slot now. The time for the answer comes on top."""
        return self.plan(True)["start_within_s"] or 0.0

    # -- for people -----------------------------------------------------------------------------------
    def waits(self, since: float, until: float, least: int = 1) -> dict | None:
        """What was predicted and what was measured, of the orders that started in this time."""
        with self._notes:
            rows = [row for row in self._past if since <= row[0] < until]
        if len(rows) < least:
            return None

        def both(values) -> tuple[float | None, float | None]:
            values = [v for v in values if v is not None]
            return (round(_percentile(values, 50), 1) if values else None,
                    round(_percentile(values, 95), 1) if len(values) >= ENOUGH else None)

        typical, real = both(r[1] for r in rows), both(r[3] for r in rows)
        bounded = [r for r in rows if r[2] is not None]
        return {"foreseen_p50": typical[0], "foreseen_p95": typical[1],
                "foreseen_percent": 100 * sum(r[1] is not None for r in rows) // len(rows),  # the others had no forecast
                "wait_p50": real[0], "wait_p95": real[1],
                "in_time_percent": 100 * sum(r[3] <= r[2] + 1 for r in bounded) // len(bounded) if bounded else None,
                "switches_percent": 100 * sum(r[4] > 0 for r in rows) // len(rows), "answers": len(rows)}

    def public(self) -> dict:
        """For buyers, where the owner publishes the load: this moment, and full hours of the last day if there are enough."""
        until = self._wall() // 3600 * 3600
        said = {"simulated": self.card is not None, "observed_at": int(self._wall()), **self.plan()}
        if past := self.waits(until - DAY, until, ENOUGH):
            past["samples_at_least"] = _at_least(past.pop("answers"))
            said["past"] = {**past, "sampled_until": int(until)}
        return said

    def view(self) -> dict:
        """For the owner."""
        now = self._wall()
        return {"now": self.plan(), "past": self.waits(now - DAY, now + 1), "card": self.card and self.card.view(),
                "simulated": self.card is not None}


def slots(config: ProviderConfig, wall=lambda: time.time()) -> Slots:
    offer = config.offer
    shared = None
    if config.card:
        watched = config.idle and config.idle.enabled

        def usable() -> float:
            """Without a fresh signal nothing is sold anyway, see `idle`; here it must not make room either."""
            seen = idle.read_signals(config.idle.signals_file)
            fresh = seen and wall() - config.idle.signal_timeout <= seen.at <= wall() + idle.AHEAD
            return seen.vram_available_gb if fresh else 0.0

        shared = CardPool(config.card, config.terms.model, own=offer.max_concurrency, timeout=offer.inference_timeout,
                          clock=wall, memory=usable if watched else None)
        shared.require_same()
    return Slots(offer.max_concurrency, pool=shared or pool(config), timeout=offer.inference_timeout, wall=wall)


def backend(config: ProviderConfig, inner: Backend, own: Slots) -> Backend:
    return CardBackend(inner, own.card) if own.card else inner
