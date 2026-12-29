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

from pydantic import Field, ValidationError

from .chain import ChainError
from .evidence import HOUR, Chunk, PoolConfig, ReviewedHour
from .protocol import Bytes32, Message, MeterStatement, ProtocolError, Signature, UInt, require_signer, sign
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


class Evidence(Message):
    version: Literal[1] = 1
    hours: Annotated[tuple[SignedHour, ...], Field(max_length=5_000)]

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
    if config is None or said.workload != "0x" + config.profile or not config.start // HOUR * HOUR == said.hour:
        return "does not fit what was declared at that time"
    return None


def check(files: list[Evidence], trust: Trust | None, configs: list[PoolConfig], now: int, board: str) -> tuple[
        list[ReviewedHour], dict]:
    """What `evidence.pool_report` may use, and an account of the rest. Order and repetition do not matter."""
    known = {(c.pool, "0x" + c.version): c for c in configs if c.profile}
    ignored, good, places = Counter(), {}, defaultdict(set)
    for record in (r for file in files for r in file.hours):
        if reason := _problem(record, trust, now, board, known) if trust else "no meter is trusted":
            ignored[reason] += 1
            continue
        said = record.statement
        config = known[said.pool, said.config]
        found = ReviewedHour(said.hour, config, said.ceilingMilli / 1000, frozenset(
            Chunk(said.pool, o.node, config.version, o.key, o.at, o.tokens, o.cached) for o in record.outputs))
        if found in good:  # again, or another meter that says exactly the same
            ignored["repeated"] += 1
        good.setdefault(found, set()).add(said.meter)
        for o in record.outputs:
            places[o.key].add(said.pool)
    # One piece of output cannot come from two pools. Nobody knows which claim is right, so none of them counts.
    twice = {key for key, pools in places.items() if len(pools) > 1}
    used = [hour for hour in good if not any(c.key in twice for c in hour.outputs)]
    if len(used) < len(good):
        ignored["claimed for two pools"] += len(good) - len(used)
    return used, {
        "environment": trust.environment if trust else None,
        "simulated": trust.environment != "production" if trust else None,
        "meters": len({m for hour in used for m in good[hour]}),
        "used": len(used),
        "ignored": dict(ignored),
    }


def simulate(configs: list[PoolConfig], pool: str, times: float, hours: int, now: int, board: str, account) -> Evidence:
    """TEST ONLY. `times` the conservative capacity in each of the last complete hours that can be measured."""
    pieces = defaultdict(list)
    for config in configs:
        if config.pool == pool and config.profile and config.cards:
            pieces[config.start // HOUR * HOUR].append(config)
    chosen = sorted(pieces)[-hours:] if hours else []
    if len(chosen) < hours:
        raise ChainError("this pool was not declared, listed and complete for that many hours yet")
    found = []
    for config in sorted((c for h in chosen for c in pieces[h]), key=lambda c: c.start):
        ceiling, nodes = 100, sorted(config.listings)
        total = round(times * 1.25 * config.cards * (config.end - config.start) * ceiling)
        outputs = tuple(
            Generated(node=node, at=config.start, tokens=total // len(nodes) + (n < total % len(nodes)),
                      key="0x" + hashlib.sha256(f"made up {config.version} {n}".encode()).hexdigest())
            for n, node in enumerate(nodes))
        said = MeterStatement(
            meter=account.address, pool=pool, config="0x" + config.version, workload="0x" + config.profile,
            hour=config.start // HOUR * HOUR, ceilingMilli=ceiling * 1000, outputs=outputs_digest(outputs),
            environment=ENVIRONMENTS.index("test"), issuedAt=now)
        found.append(SignedHour(statement=said, outputs=outputs, signature=sign(said, board, account)))
    return Evidence(hours=tuple(found))
