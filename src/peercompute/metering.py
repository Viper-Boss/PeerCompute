"""Signed statements of independent meters about what a pool really computed in one clock hour.

A buyer names the meters they trust, as with verifiers, and gets the files from anywhere: the signature counts, not
the source. A statement is used only if it fits what the chain says was declared at that time. What sellers say
about themselves has no way in here.

This package measures nothing. No meter exists yet; `simulate` makes up statements, for tests only, and they are
marked as such in what is signed.
"""

import hashlib
import json
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, ValidationError, model_serializer, model_validator

from .chain import ChainError
from .evidence import HOUR, Chunk, PoolConfig, ReviewedHour
from .protocol import (
    Bytes32,
    Message,
    MeterCorrection,
    MeterStatement,
    Independence,
    Objection,
    ProtocolError,
    Signature,
    UInt,
    digest,
    require_signer,
    sign,
)
from .worldid import ENVIRONMENTS, Trust

SIMULATED = "SIMULATED: made-up measurements, no meter was involved"
MAX_FILE = 20_000_000
CLOCKS_DIFFER = 120  # seconds


class Generated(Message):
    """One piece of output. `key` is an opaque digest of the meter's own, the same whenever this piece is seen again,
    whatever listing it is claimed for. Never an order, a buyer or a text."""

    node: Bytes32
    key: Bytes32
    at: UInt
    tokens: UInt
    cached: Annotated[bool, Field(strict=True)] = False


class SignedHour(Message):
    statement: MeterStatement
    outputs: Annotated[tuple[Generated, ...], Field(max_length=50_000)]
    signature: Signature


CORRECTIONS = {1: "wrong benchmark", 2: "output counted twice", 3: "cached output counted", 4: "wrong pool", 5: "other mistake"}
OBJECTIONS = {1: "the measurement is wrong", 2: "output counted twice", 3: "other hardware or pool",
              4: "the answer was as agreed", 5: "other"}


class SignedCorrection(Message):
    correction: MeterCorrection
    signature: Signature


class SignedObjection(Message):
    objection: Objection
    signature: Signature


class SignedIndependence(Message):
    independence: Independence
    signature: Signature


class Evidence(Message):
    """Version 2 adds corrections and objections, version 3 what reviewers say about linked customers.
    A file without them stays readable for earlier programs."""

    version: Literal[1, 2, 3] = 1
    hours: Annotated[tuple[SignedHour, ...], Field(max_length=5_000)]
    corrections: Annotated[tuple[SignedCorrection, ...], Field(max_length=5_000)] = ()
    objections: Annotated[tuple[SignedObjection, ...], Field(max_length=5_000)] = ()
    independence: Annotated[tuple[SignedIndependence, ...], Field(max_length=5_000)] = ()

    @model_validator(mode="after")
    def _version(self):
        if self.version == 1 and (self.corrections or self.objections):
            raise ValueError("version 1 has only hours")
        if self.version < 3 and self.independence:
            raise ValueError("version 2 says nothing about customers")
        return self

    @model_serializer(mode="wrap")
    def _as_before(self, handler):
        data = handler(self)
        later = {1: ("corrections", "objections", "independence"), 2: ("independence",)}.get(self.version, ())
        return {k: v for k, v in data.items() if k not in later}

    @classmethod
    def load(cls, path: Path) -> "Evidence":
        if path.stat().st_size > MAX_FILE:
            raise ChainError("the evidence file is too large")
        try:
            return cls.model_validate_json(path.read_bytes())
        except ValidationError:
            raise ChainError("not a file with evidence of a meter") from None


def outputs_digest(outputs) -> str:
    listed = sorted([o.key, o.node, o.at, o.tokens, o.cached] for o in outputs)
    return "0x" + hashlib.sha256(json.dumps(listed, separators=(",", ":")).encode()).hexdigest()


def _problem(record: SignedHour, trust: Trust, now: int, board: str, known: dict) -> str | None:
    """Why a statement is not used. The first reason counts."""
    said, stop = record.statement, now // HOUR * HOUR
    if said.meter not in trust.meters:
        return "meter not trusted"
    if said.environment >= len(ENVIRONMENTS) or ENVIRONMENTS[said.environment] != trust.environment:
        return "other environment"
    try:
        require_signer(said, board, record.signature, said.meter)
    except ProtocolError:
        return "bad signature"
    if outputs_digest(record.outputs) != said.outputs:
        return "content changed"
    if said.hour % HOUR or not stop - 24 * HOUR <= said.hour < stop:
        return "not one of the last 24 complete hours"
    if not said.hour + HOUR <= said.issuedAt <= max(now, time.time()) + CLOCKS_DIFFER:
        return "stated before the hour was over, or in the future"
    config = known.get((said.pool, said.config))
    if config is None or said.workload not in ["0x" + w for w in (config.profile, *config.workloads)] or not config.start // HOUR * HOUR == said.hour:
        return "does not fit what was declared at that time"
    return None


def corrections(files: list[Evidence], trust: Trust | None, now: int, board: str) -> tuple[dict, Counter]:
    """Statements that their own meter took back, by (meter, digest), and why other corrections do not count."""
    found, ignored = {}, Counter()
    for record in dict.fromkeys(c for file in files for c in file.corrections):
        said = record.correction
        try:
            if trust is None or said.meter not in trust.meters:
                raise ProtocolError("meter not trusted")
            if said.environment >= len(ENVIRONMENTS) or ENVIRONMENTS[said.environment] != trust.environment:
                raise ProtocolError("other environment")
            if said.issuedAt > max(now, time.time()) + CLOCKS_DIFFER or said.reason not in CORRECTIONS:
                raise ProtocolError("not valid")
            try:
                require_signer(said, board, record.signature, said.meter)
            except ProtocolError:
                raise ProtocolError("bad signature") from None
        except ProtocolError as error:
            ignored[str(error)] += 1
            continue
        key = said.meter, said.statement
        if key not in found or said.issuedAt < found[key].issuedAt:
            found[key] = said
    return found, ignored


def check(files: list[Evidence], trust: Trust | None, configs: list[PoolConfig], now: int, board: str,
          corrected: bool = True, trail: list | None = None) -> tuple[list[ReviewedHour], dict]:
    """What `evidence.pool_report` may use, and an account of the rest. Order and repetition do not matter.

    corrected: without it, as if no meter had ever taken anything back, to show what a correction changed.
    trail: gets one entry for each properly signed statement and what became of it."""
    taken_back, unused = corrections(files, trust, now, board)
    trail, named = [] if trail is None else trail, set()
    known = {(c.pool, "0x" + c.version): c for c in configs if c.profile}
    ignored, good, places = Counter(), {}, defaultdict(set)
    for record in (r for file in files for r in file.hours):
        if reason := _problem(record, trust, now, board, known) if trust else "no meter is trusted":
            ignored[reason] += 1
            continue
        said = record.statement
        config = known[said.pool, said.config]
        name = digest(said, board)
        note = {"pool": said.pool, "hour": said.hour, "statement": name, "status": "counted", "config": config}
        if name not in named:  # the same statement in two files is one statement
            named.add(name)
            trail.append(note)
        back = taken_back.get((said.meter, name))
        if back and back.issuedAt >= said.issuedAt:
            note |= {"reason": CORRECTIONS[back.reason], "corrected_at": back.issuedAt}
            if corrected:
                ignored["taken back by the meter"] += 1
                note["status"] = "taken back"
                continue
        found = ReviewedHour(said.hour, config, said.ceilingMilli / 1000, frozenset(
            Chunk(said.pool, o.node, config.version, o.key, o.at, o.tokens, o.cached) for o in record.outputs),
            "" if said.workload == "0x" + config.profile else said.workload[2:])
        if found in good:  # again, or another meter that says exactly the same
            ignored["repeated"] += 1
            note["status"] = "repeated"
        note["found"] = found
        good.setdefault(found, set()).add(said.meter)
        for o in record.outputs:
            places[o.key].add(said.pool)
    # One piece of output cannot come from two pools. Nobody knows which claim is right, so none of them counts.
    twice = {key for key, pools in places.items() if len(pools) > 1}
    used = [hour for hour in good if not any(c.key in twice for c in hour.outputs)]
    if len(used) < len(good):
        ignored["claimed for two pools"] += len(good) - len(used)
    places_of = Counter((hour.hour, hour.config, hour.workload) for hour in good)
    for note in trail:
        if (hour := note.pop("found", None)) is None:
            continue
        if any(c.key in twice for c in hour.outputs):
            note["status"] = "claimed for two pools"
        elif places_of[hour.hour, hour.config, hour.workload] > 1:  # nobody can tell which one is right, so neither counts
            note["status"] = "contradicted"
    return used, {
        "environment": trust.environment if trust else None,
        "simulated": trust.environment != "production" if trust else None,
        "meters": len({m for hour in used for m in good[hour]}),
        "used": len(used),
        "ignored": dict(ignored),
        **({"corrections": {"used": sum(n["status"] == "taken back" for n in trail), "ignored": dict(unused)}}
           if any(file.corrections for file in files) else {}),
    }


def correct(files: list[Evidence], reason: int, now: int, board: str, account, hour: int | None = None) -> Evidence:
    """All that these files say, and that `account` takes back its own statements, or those about one hour."""
    if reason not in CORRECTIONS:
        raise ChainError("no such reason")
    hours = tuple(dict.fromkeys(h for f in files for h in f.hours))
    own = [h.statement for h in hours if h.statement.meter == account.address and hour in (None, h.statement.hour)]
    if not own:
        raise ChainError("these files have no such statement of this meter")
    made = [MeterCorrection(meter=account.address, statement=digest(said, board), reason=reason,
                            environment=said.environment, issuedAt=max(now, said.issuedAt)) for said in own]
    independence = tuple(i for f in files for i in f.independence)
    return Evidence(version=3 if independence else 2, hours=hours, independence=independence, objections=tuple(o for f in files for o in f.objections), corrections=(
        *(c for f in files for c in f.corrections),
        *(SignedCorrection(correction=c, signature=sign(c, board, account)) for c in made)))


def simulate(configs: list[PoolConfig], pool: str, times: float, hours: int, now: int, board: str, account,
             ceilings: tuple[int, ...] = ()) -> Evidence:
    """TEST ONLY. `times` the conservative capacity in each of the last complete hours that can be measured.
    ceilings: of each model of the pool, in tokens per second; then there is one statement for each of them, and all
    have the same part of the time."""
    pieces = defaultdict(list)
    for config in configs:
        if config.pool == pool and config.profile and config.cards:
            pieces[config.start // HOUR * HOUR].append(config)
    chosen = sorted(pieces)[-hours:] if hours else []
    if len(chosen) < hours:
        raise ChainError("this pool was not declared, listed and complete for that many hours yet")
    found = []
    for config in sorted((c for h in chosen for c in pieces[h]), key=lambda c: c.start):
        if ceilings and len(ceilings) != len(config.workloads):
            raise ChainError(f"this pool has {len(config.workloads) or 1} model(s), so it needs as many ceilings")
        models = tuple(zip(config.workloads, ceilings)) if ceilings else ((config.profile, 100),)
        nodes = sorted(config.listings)
        for workload, ceiling in models:
            total = round(times * 1.25 * config.cards * (config.end - config.start) * ceiling / len(models))
            about = config.version + (f" {workload}" if ceilings else "")
            outputs = tuple(
                Generated(node=node, at=config.start, tokens=total // len(nodes) + (n < total % len(nodes)),
                          key="0x" + hashlib.sha256(f"made up {about} {n}".encode()).hexdigest())
                for n, node in enumerate(nodes))
            said = MeterStatement(
                meter=account.address, pool=pool, config="0x" + config.version, workload="0x" + workload,
                hour=config.start // HOUR * HOUR, ceilingMilli=ceiling * 1000, outputs=outputs_digest(outputs),
                environment=ENVIRONMENTS.index("test"), issuedAt=now)
            found.append(SignedHour(statement=said, outputs=outputs, signature=sign(said, board, account)))
    return Evidence(hours=tuple(found))
