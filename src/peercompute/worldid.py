"""Optional: the operator of a node shows once, through World ID, to be a unique person.

Parties: a seller asks for it; a verifier (any address) checks it and says so on chain; each buyer decides which
verifiers to trust, and by default trusts none. A valid statement only affects the order of a list. It proves
nothing about hardware, models or reliability, and the 1% fee and all rules of an order stay the same.

`environment` keeps made-up checks apart from real ones all the way: configuration, request, World's answer, the
statement on chain and the buyer's trust file each name it, and they must agree. "test" never leaves this computer.

The proof and the nullifier are never logged or published. The verifier stores only a keyed hash of the
nullifier, to notice when the same person comes back with another node.

World's interface as documented on 2026-12-28:
https://docs.world.org/api-reference/developer-portal/verify and https://docs.world.org/world-id/idkit/signatures
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak
from fastapi import Depends, FastAPI
from pydantic import Field, ValidationError, model_validator

from .chain import UNREACHABLE, ChainError, NodeMarketChain
from .config import Strict
from .local import hold_lock, write_private
from .protocol import Address, Bytes32, Message, NodeChallenge, ProtocolError, Signature, digest, require_signer
from .provider import BodyLimit, RateLimit, Refused, _new_app

log = logging.getLogger("peercompute.verifier")
ENVIRONMENTS = ("none", "test", "staging", "sandbox", "production")  # as numbered by the contract
Environment = Literal["test", "staging", "sandbox", "production"]
WORLD = "https://developer.world.org/api/v4/verify/"
CREDENTIAL, SCHEMA = "proof_of_human", 1
TEST_RP, TEST_APP = "rp_test_local", "app_test_local"
SIMULATED = "SIMULATED TEST: no person was checked"
MAX_RESULT = 200_000


# -- World's rules ----------------------------------------------------------------------------------
def hash_to_field(data: bytes) -> str:
    return "0x" + (int.from_bytes(keccak(data), "big") >> 8).to_bytes(32, "big").hex()


def rp_message(nonce: str, created_at: int, expires_at: int, action: str) -> bytes:
    return (b"\x01" + bytes.fromhex(nonce[2:]) + created_at.to_bytes(8, "big") + expires_at.to_bytes(8, "big")
            + bytes.fromhex(hash_to_field(action.encode())[2:]))


def sign_request(key: str, nonce: str, created_at: int, expires_at: int, action: str) -> str:
    """The relying party's signature, without which World ID answers no request."""
    message = encode_defunct(rp_message(nonce, created_at, expires_at, action))
    return "0x" + bytes(Account.sign_message(message, key).signature).hex()


class Rejected(Exception):
    """The proof is not acceptable. Carries only words written in this file."""


class Unavailable(Exception):
    """Nobody could say whether the proof is good."""


class WorldAPI:
    """World's own check. Needs a registered app; never used for "test"."""

    def __init__(self, rp_id: str, client: httpx.Client | None = None):
        self.url = WORLD + rp_id
        self.http = client or httpx.Client(timeout=15, follow_redirects=False)

    def verify(self, result: dict) -> dict:
        try:
            with self.http.stream("POST", self.url, json=result) as response:
                data = bytearray()
                for chunk in response.iter_bytes():
                    data += chunk
                    if len(data) > MAX_RESULT:
                        raise Unavailable
            answer = json.loads(data)
        except (httpx.HTTPError, ValueError):
            raise Unavailable from None
        if response.status_code == 400 and isinstance(answer, dict) and answer.get("success") is False:
            raise Rejected("World ID did not accept the proof")
        if response.status_code != 200 or not isinstance(answer, dict):
            raise Unavailable
        return answer


class Simulator:
    """Stands in for World ID app and server. Whoever holds the key can make up persons, so it proves nothing."""

    def __init__(self, key: bytes):
        self.key = key

    def _proof(self, *parts: str) -> list[str]:
        return ["0x" + hmac.new(self.key, json.dumps([n, *parts]).encode(), hashlib.sha256).hexdigest()
                for n in range(5)]

    def prove(self, request: dict, person: str) -> dict:
        nullifier = hash_to_field(json.dumps(["made-up person", person, request["action"]]).encode())
        signal = hash_to_field(request["signal"].encode())
        return {
            "protocol_version": "4.0", "nonce": request["nonce"], "action": request["action"], "environment": "test",
            "responses": [{"identifier": CREDENTIAL, "issuer_schema_id": SCHEMA, "nullifier": nullifier,
                           "expires_at_min": request["rp_context"]["created_at"], "signal_hash": signal,
                           "proof": self._proof(request["nonce"], request["action"], signal, nullifier)}],
        }

    def verify(self, result: dict) -> dict:
        item = result["responses"][0]
        good = self._proof(result["nonce"], result["action"], item["signal_hash"], item["nullifier"])
        if result.get("environment") != "test" or item["proof"] != good:
            raise Rejected("the simulated proof is not valid")
        return {"success": True, "action": result["action"], "environment": "test", "nullifier": item["nullifier"],
                "results": [{"identifier": item["identifier"], "success": True, "nullifier": item["nullifier"]}]}


# -- verifier ---------------------------------------------------------------------------------------
class VerifierConfig(Strict):
    environment: Environment
    action: str = Field("peercompute-node", pattern=r"^[a-z0-9][a-z0-9-]{0,59}$")
    rp_id: str = Field(TEST_RP, pattern=r"^rp_[A-Za-z0-9_]{1,80}$")
    app_id: str = Field(TEST_APP, pattern=r"^app_[A-Za-z0-9_]{1,80}$")
    signing_key_file: Path | None = Field(None, description="private file with the key of the registered app")
    port: int = Field(8710, ge=0, le=65535)
    valid_days: int = Field(30, ge=1, le=365)
    challenge_seconds: int = Field(300, ge=30, le=900)
    requests_per_minute: int = Field(30, ge=1)

    @model_validator(mode="after")
    def _real_or_test(self):
        real = (self.rp_id != TEST_RP, self.app_id != TEST_APP, self.signing_key_file is not None)
        if self.environment == "test" and any(real):
            raise ValueError("a test verifier takes no rp_id, app_id or signing_key_file")
        if self.environment != "test" and not all(real):
            raise ValueError("a verifier for World ID needs rp_id, app_id and signing_key_file of its registered app")
        return self

    @classmethod
    def load(cls, path: Path) -> "VerifierConfig":
        return cls.model_validate(tomllib.loads(Path(path).read_text(encoding="utf-8-sig")))


class Submission(Message):
    nonce: Bytes32
    signature: Signature  # of the seller, over the same challenge
    result: dict


class ChallengeRequest(Message):
    node: Bytes32


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS challenges (
  nonce TEXT PRIMARY KEY, node TEXT NOT NULL, seller TEXT NOT NULL, expires_at INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS persons (person TEXT PRIMARY KEY, node TEXT NOT NULL UNIQUE);
"""


def private_key_file(path: Path) -> bytes:
    """Random bytes that stay in this file."""
    if not path.exists():
        write_private(path, secrets.token_hex(32), exclusive=True)
    return bytes.fromhex(path.read_text(encoding="utf-8").strip())


class VerifierService:
    MAX_OPEN = 1000

    def __init__(self, config: VerifierConfig, chain: NodeMarketChain, home: Path, backend=None):
        self.config, self.chain = config, chain
        self.address, self.board = chain.account.address, chain.deployment.attestations
        # Persons and keys of one environment are never mixed with those of another.
        self.home = home / config.environment
        self._pepper = private_key_file(self.home / "person-key")
        if config.environment == "test":
            self.backend = backend or simulator(home)
            self._rp_key = "0x" + private_key_file(self.home / "simulated-app-key").hex()
        else:
            self.backend = backend or WorldAPI(config.rp_id)
            self._rp_key = config.signing_key_file.read_text(encoding="utf-8").strip()
        self._running = hold_lock(self.home / ".lock")
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.home / "verifier.sqlite", check_same_thread=False)
        self._db.executescript(SCHEMA_SQL)

    def close(self) -> None:
        """May be repeated: closing a descriptor twice could hit a file that somebody else opened since."""
        self._db.close()
        running, self._running = self._running, None
        if running is not None:
            os.close(running)

    def _run(self, sql: str, *args) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, args).rowcount

    def _one(self, sql: str, *args):
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _message(self, nonce: str, node: str, seller: str, expires_at: int) -> NodeChallenge:
        return NodeChallenge(
            verifier=self.address, seller=seller, node=node, action=hash_to_field(self.config.action.encode()),
            environment=ENVIRONMENTS.index(self.config.environment), nonce=nonce, expiresAt=expires_at)

    def challenge(self, node: str) -> dict:
        """Everything that IDKit needs for a request about this node, and that the seller has to sign."""
        found = self.chain.node(node)
        if found is None:
            raise Refused(404, "unknown_node", "this node is not registered")
        now = self.chain.now()
        self._run("DELETE FROM challenges WHERE expires_at < ?", now)
        if self._one("SELECT COUNT(*) FROM challenges")[0] >= self.MAX_OPEN:
            raise Refused(503, "busy", "too many open challenges; try again later")
        nonce, until = hash_to_field(secrets.token_bytes(32)), now + self.config.challenge_seconds
        self._run("INSERT INTO challenges (nonce, node, seller, expires_at) VALUES (?, ?, ?, ?)",
                  nonce, node, found.seller, until)
        action = self.config.action
        return {
            "environment": self.config.environment,
            "notice": SIMULATED if self.config.environment == "test" else "real World ID check",
            "verifier": self.address, "seller": found.seller, "node": node, "nonce": nonce, "expires_at": until,
            "app_id": self.config.app_id, "action": action, "credential": CREDENTIAL,
            "signal": signal_of(self._message(nonce, node, found.seller, until), self.board),
            "rp_context": {"rp_id": self.config.rp_id, "nonce": nonce, "created_at": now, "expires_at": until,
                           "signature": sign_request(self._rp_key, nonce, now, until, action)},
        }

    def submit(self, sent: Submission) -> dict:
        """Check a proof once and publish the outcome. Whatever goes wrong, nobody becomes certified."""
        row = self._one("SELECT node, seller, expires_at, state FROM challenges WHERE nonce=?", sent.nonce)
        if row is None or row[3] != "open":
            raise Refused(409, "challenge_used", "unknown or used challenge; ask for a new one")
        node, seller, until, _ = row
        if self.chain.now() > until:
            raise Refused(410, "expired", "the challenge has expired; ask for a new one")
        message = self._message(sent.nonce, node, seller, until)
        try:
            require_signer(message, self.board, sent.signature, seller)
        except ProtocolError:
            raise Refused(401, "bad_signature", "not signed by the seller of this node") from None
        nullifier = self._expected(sent, message)
        if not self._run("UPDATE challenges SET state='used' WHERE nonce=? AND state='open'", sent.nonce):
            raise Refused(409, "challenge_used", "unknown or used challenge; ask for a new one")
        try:
            self._accepted(self.backend.verify(sent.result), nullifier)
        except Unavailable:
            self._run("UPDATE challenges SET state='open' WHERE nonce=?", sent.nonce)
            log.warning("cannot verify now node=%s", node)
            raise Refused(503, "verification_unavailable", "World ID cannot be asked now; retry") from None
        except Rejected as error:
            log.info("not accepted node=%s", node)
            raise Refused(400, "not_verified", str(error)) from None
        self._remember(nullifier, node)
        expires_at = self.chain.block_time() + self.config.valid_days * 86400
        try:
            tx = self.chain.attest(node, ENVIRONMENTS.index(self.config.environment), expires_at)
        except (ChainError, *UNREACHABLE):
            log.warning("statement not published node=%s", node)
            raise Refused(503, "not_published", "verified, but not published; start again") from None
        log.info("certified node=%s environment=%s tx=%s", node, self.config.environment, tx)
        return {"node": node, "environment": self.config.environment, "expires_at": expires_at, "tx": tx}

    def _expected(self, sent: Submission, message: NodeChallenge) -> int:
        """Is this result about this very challenge? World checks the proof, but not what we asked for."""
        result, items = sent.result, sent.result.get("responses")
        item = items[0] if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict) else {}
        nullifier = _field(item.get("nullifier"))
        for what, good in (
            ("protocol version", result.get("protocol_version") == "4.0"),
            ("environment", result.get("environment") == self.config.environment),
            ("challenge", _field(result.get("nonce")) == int(sent.nonce, 16)),
            ("action", result.get("action") == self.config.action),
            ("credential", (item.get("identifier"), item.get("issuer_schema_id")) == (CREDENTIAL, SCHEMA)),
            ("node", _field(item.get("signal_hash")) == int(hash_to_field(signal_of(message, self.board).encode()), 16)),
            ("nullifier", nullifier not in (None, 0)),
            ("proof", isinstance(item.get("proof"), list) and len(item["proof"]) == 5),
        ):
            if not good:
                raise Refused(400, "wrong_result", f"the result is for another {what}")
        return nullifier

    def _accepted(self, answer: dict, nullifier: int) -> None:
        """World's answer must confirm the same things again. Anything missing counts as a no."""
        results = answer.get("results")
        item = results[0] if isinstance(results, list) and len(results) == 1 and isinstance(results[0], dict) else {}
        if not (answer.get("success") is True and answer.get("action") == self.config.action
                and answer.get("environment") == self.config.environment and _field(answer.get("nullifier")) == nullifier
                and item.get("success") is True and item.get("identifier") == CREDENTIAL
                and _field(item.get("nullifier")) == nullifier):
            raise Rejected("the answer of World ID does not confirm this request")

    def _person(self, nullifier: int) -> str:
        return hmac.new(self._pepper, f"{self.config.action}:{nullifier}".encode(), hashlib.sha256).hexdigest()

    def _remember(self, nullifier: int, node: str) -> None:
        """One person, one node. Coming back for the same node renews it."""
        person = self._person(nullifier)
        try:
            self._run("INSERT INTO persons (person, node) VALUES (?, ?)", person, node)
        except sqlite3.IntegrityError:
            if self._one("SELECT 1 FROM persons WHERE person=? AND node=?", person, node) is None:
                raise Refused(409, "already_used", "this person or this node is certified in another combination;"
                                                   " the verifier has to revoke that first") from None

    def revoke(self, node: str) -> str:
        """First on chain, where it counts; then the person may certify another node."""
        tx = self.chain.revoke(node)
        self._run("DELETE FROM persons WHERE node=?", node)
        return tx


def simulator(home: Path) -> Simulator:
    return Simulator(private_key_file(home / "test" / "simulator-key"))


def signal_of(message: NodeChallenge, board: str) -> str:
    """Not a plain hex string on purpose: World's libraries would hash such a string as bytes, not as text."""
    return "peercompute-node:" + digest(message, board)[2:]


def _field(value) -> int | None:
    try:
        return int(value, 16) if isinstance(value, str) and value.startswith("0x") else None
    except ValueError:
        return None


def verifier_app(service: VerifierService) -> FastAPI:
    app = _new_app()
    limit = Depends(RateLimit(service.config.requests_per_minute))
    app.add_middleware(BodyLimit, limit=MAX_RESULT)

    @app.post("/v0/challenges", dependencies=[limit])
    def challenge(sent: ChallengeRequest):
        return service.challenge(sent.node)

    @app.post("/v0/certifications", dependencies=[limit])
    def certify(sent: Submission):
        return service.submit(sent)

    return app


# -- seller -----------------------------------------------------------------------------------------
def message_of(request: dict, chain: NodeMarketChain) -> NodeChallenge:
    """What the seller is about to sign, worked out again instead of believing the verifier."""
    try:
        message = NodeChallenge(
            verifier=request["verifier"], seller=request["seller"], node=request["node"], nonce=request["nonce"],
            action=hash_to_field(request["action"].encode()), environment=ENVIRONMENTS.index(request["environment"]),
            expiresAt=request["expires_at"])
    except (KeyError, ValueError, AttributeError, TypeError, ValidationError):
        raise ProtocolError("unusable request of the verifier") from None
    if message.seller != chain.account.address or request.get("signal") != signal_of(message, chain.deployment.attestations):
        raise ProtocolError("the verifier's request is not about a node of this seller")
    return message


# -- buyer ------------------------------------------------------------------------------------------
class Trust(Strict):
    """Which verifiers and meters this buyer believes. One environment for the whole file, so tests and real checks
    never mix. Without a list nobody of that kind is believed."""

    environment: Environment
    verifiers: Annotated[list[Address], Field(max_length=50)] = []
    meters: Annotated[list[Address], Field(max_length=50)] = []
    reviewers: Annotated[list[Address], Field(max_length=50)] = []  # of appeals

    @model_validator(mode="after")
    def _somebody(self):
        if not self.verifiers and not self.meters and not self.reviewers:
            raise ValueError("name at least one verifier, meter or reviewer")
        return self

    @classmethod
    def load(cls, path: Path) -> "Trust":
        return cls.model_validate(tomllib.loads(Path(path).read_text(encoding="utf-8-sig")))


@dataclass(frozen=True)
class Certification:
    status: str  # "certified", "expired" or "revoked"
    environment: str
    verifier: str
    expires_at: int

    def view(self) -> dict:
        real = self.environment == "production"
        return {
            "status": self.status if real else f"{self.status} ({self.environment}, not a real check)",
            "environment": self.environment,
            "simulated": self.environment == "test",
            "verifier": self.verifier,
            "expires_at": self.expires_at,
            "meaning": ("a verifier you trust says that the operator showed once to be a unique person"
                        if real else SIMULATED if self.environment == "test" else "World ID test environment")
            + "; says nothing about hardware, model or reliability",
        }


def certifications(chain: NodeMarketChain, trust: Trust | None, block: int | None = None) -> dict[str, Certification]:
    """The last word of each trusted verifier about each node; a valid one wins. Rebuilt from the chain."""
    if trust is None:
        return {}
    block = chain.height() if block is None else block
    now, events, last = chain.w3.eth.get_block(block)["timestamp"], chain.attestations.events, {}
    for log_entry in chain.logs(block, events.Attested, events.Revoked):
        args = log_entry["args"]
        if args["verifier"] not in trust.verifiers:
            continue
        key = (args["verifier"], "0x" + bytes(args["node"]).hex())
        if log_entry["event"] == "Revoked":
            if key in last:
                last[key] = Certification("revoked", last[key].environment, key[0], last[key].expires_at)
        elif ENVIRONMENTS[args["environment"]] == trust.environment:
            status = "certified" if args["expiresAt"] > now else "expired"
            last[key] = Certification(status, trust.environment, key[0], args["expiresAt"])
        else:  # a trusted verifier that speaks about another environment does not vouch for this one
            last.pop(key, None)
    best: dict[str, Certification] = {}
    for (_, node), found in sorted(last.items()):
        if node not in best or (found.status == "certified", found.expires_at) > (
            best[node].status == "certified", best[node].expires_at
        ):
            best[node] = found
    return best
