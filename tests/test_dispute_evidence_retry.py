"""Pure-Python zero-signing tests for dispute evidence preservation across retries and lag.

Uses only in-memory stand-ins for ledger, register, and chain: no Anvil, no signing, no transactions.
"""

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from eth_utils import to_checksum_address
from pydantic import ValidationError
from web3.exceptions import ContractLogicError

from peercompute import casefile, disputes
from peercompute.chain import UNREACHABLE, ChainError, NotSigned, Refused, Unsure
from peercompute.disputes import Case, DisputeError, Entry, Statement
from peercompute.hall import DisputeWanted, Hall
from peercompute.owner import AppealWanted, Owner
from peercompute.protocol import Progress, new_salt, salted_digest
from peercompute.provider import Refused as OwnerRefused

ORDER = "0x" + "11" * 32
ESCROW = to_checksum_address("0x" + "aa" * 20)
SELLER = to_checksum_address("0x" + "bb" * 20)
BUYER = to_checksum_address("0x" + "cc" * 20)
REVIEWER = to_checksum_address("0x" + "dd" * 20)
ANS_TEXT = "secret-delivered-answer-payload"
ANS_SALT = "0x" + "22" * 32
ALPHA = "alpha-private-appeal-statement"
BETA = "beta-replacement-appeal-statement"


class FakeLedger:
    """In-memory stand-in ledger supporting lagged visibility and scripted send outcomes."""

    def __init__(self, *, output_digest: str | None = None):
        self.mined: list[Entry] = []
        self.visible_count = 0
        self.sends: list[Statement] = []
        self.behaviors: list = []
        self.case_errors: list[BaseException] = []
        self.output_digest = output_digest or salted_digest(ANS_SALT, ANS_TEXT)

    def reveal(self) -> None:
        self.visible_count = len(self.mined)

    def next_behavior(self):
        return self.behaviors.pop(0) if self.behaviors else "mine_visible"


class FakeRegister:
    def __init__(self, ledger: FakeLedger):
        self.ledger = ledger

    def case(self, order: str, block: int | None = None) -> Case:
        if self.ledger.case_errors:
            raise self.ledger.case_errors.pop(0)
        return Case(
            order=order,
            now=100,
            entries=list(self.ledger.mined[: self.ledger.visible_count]),
            review_by=9999,
        )

    def send(self, said: Statement) -> str:
        self.ledger.sends.append(said)
        action = self.ledger.next_behavior()
        if callable(action):
            return action(self.ledger, said)
        if isinstance(action, BaseException):
            raise action
        if action == "mine_hidden_and_lose":
            self._append(said)
            raise ConnectionError("lost receipt")
        if action == "mine_hidden_and_unsure":
            self._append(said)
            raise Unsure("no answer about transaction")
        if action == "mine_hidden_ok":
            self._append(said)
            return "0x" + f"{len(self.ledger.mined):064x}"
        if action == "mine_visible":
            self._append(said)
            self.ledger.reveal()
            return "0x" + f"{len(self.ledger.mined):064x}"
        raise AssertionError(f"unknown behavior: {action!r}")

    def _append(self, said: Statement) -> None:
        self.ledger.mined.append(
            Entry(
                kind=said.kind,
                by=said.by,
                digest=said.digest(),
                position=said.position,
                block=len(self.ledger.mined) + 1,
                index=0,
                at=100 + len(self.ledger.mined),
            )
        )


def make_chain(account: str = SELLER, *, sending: bool = False):
    return SimpleNamespace(account=SimpleNamespace(address=account), sending=lambda: sending)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Install fast deterministic stand-ins for _contract_of, register_of, and _find timing."""
    ledger = FakeLedger()
    found_order = SimpleNamespace(
        state="Rejected",
        seller=SELLER,
        buyer=BUYER,
        output_digest=ledger.output_digest,
    )
    contract = SimpleNamespace(deployment=SimpleNamespace(escrow=ESCROW))
    monkeypatch.setattr(disputes, "_contract_of", lambda chain, order: (contract, found_order))
    monkeypatch.setattr(disputes, "register_of", lambda chain, c: FakeRegister(ledger))
    # Avoid real 5-second waits in _find while preserving loop execution.
    clock = [0.0]

    def fast_monotonic():
        clock[0] += 10.0
        return clock[0]

    monkeypatch.setattr(disputes.time, "monotonic", fast_monotonic)
    monkeypatch.setattr(disputes.time, "sleep", lambda _: None)
    return SimpleNamespace(ledger=ledger, home=tmp_path, chain=make_chain(SELLER), contract=contract, order=found_order)


def test_export_rechecks_the_contents_even_when_the_filename_matches(env):
    """A restored backup can contain another order's data under a plausible name."""
    disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)
    own = env.ledger.sends[0]
    other = "0x" + "33" * 32
    folder = env.home / "disputes"
    for n, fields in enumerate(({"order": other}, {"by": BUYER}, {"escrow": REVIEWER})):
        foreign = own.model_copy(update={**fields, "text": BETA, "output": ANS_TEXT, "output_salt": ANS_SALT})
        (folder / f"{ORDER}-review-{n}.json").write_text(foreign.model_dump_json(), encoding="utf-8")
    progress = Progress(orderId=ORDER, inputUnits=1, outputUnits=2, textDigest=ANS_SALT)
    receipt = casefile.Proof(order=ORDER, escrow=ESCROW, progress=progress, signature="0x" + "00" * 65)
    held = casefile.Held(ESCROW, proofs=[receipt, receipt.model_copy(update={"order": other}),
                                        receipt.model_copy(update={"progress": progress.model_copy(update={"orderId": other})})])
    exported = casefile.evidence(env.chain, ORDER, held, env.home, with_answer=True)
    assert [item["order"] for item in exported["files"]] == [ORDER, ORDER]
    assert exported["files"][1]["text"] == ALPHA and exported["left_out"] == 5
    _assert_no_leak(json.dumps(exported), BETA, ANS_TEXT, other)
    assert len(list(folder.glob("*.json"))) == 4  # nothing was deleted


def _assert_no_leak(message: str, *secrets: str) -> None:
    for secret in secrets:
        assert secret not in message, f"error message leaked sensitive value: {secret!r}"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _contract_logic_chain_error(msg: str = "AlreadyDone") -> ChainError:
    err = ChainError(msg)
    err.__cause__ = ContractLogicError(msg)
    return err


# 1. AG95 Case 4 fixed
def test_ag95_case4_lost_receipt_lagged_read_preserves_original_and_refuses_different_text(env):
    env.ledger.behaviors.append("mine_hidden_and_lose")
    path = disputes._file(env.home, ORDER, "appeal", 0)

    with pytest.raises(ConnectionError):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)

    assert len(env.ledger.sends) == 1
    assert len(env.ledger.mined) == 1
    assert env.ledger.visible_count == 0
    assert env.chain.sending() is False
    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)
    assert original_stmt.text == ALPHA

    with pytest.raises(DisputeError) as exc:
        disputes.submit(env.chain, env.home, "appeal", ORDER, BETA)

    assert exc.value.code == "in_progress"
    assert "already_entered" not in exc.value.code
    assert len(env.ledger.sends) == 1
    assert path.read_bytes() == original_bytes
    assert Statement.load(path).salt == original_stmt.salt
    assert env.ledger.mined[0].digest == original_stmt.digest()
    _assert_no_leak(str(exc.value), ALPHA, BETA, original_stmt.salt, str(env.home), str(path))


# 2. Same text + same attachment retry reuses exact file & salt
@pytest.mark.parametrize("output", [None, (ANS_TEXT, ANS_SALT)])
def test_same_text_and_same_attachment_retry_reuses_exact_file_and_salt(env, monkeypatch, output):
    env.ledger.behaviors.extend(["mine_hidden_and_lose", "mine_visible"])
    path = disputes._file(env.home, ORDER, "appeal", 0)

    with pytest.raises(ConnectionError):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA, output=output)

    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)

    writes = []
    real_write = disputes.write_private

    def spy_write(p, text):
        writes.append(p)
        return real_write(p, text)

    monkeypatch.setattr(disputes, "write_private", spy_write)

    done = disputes.submit(env.chain, env.home, "appeal", ORDER, f"  {ALPHA}\n", output=output)

    assert writes == []
    assert done["already"] is False
    assert done["digest"] == original_stmt.digest()
    assert path.read_bytes() == original_bytes
    assert Statement.load(path).salt == original_stmt.salt
    assert len(env.ledger.sends) == 2
    assert env.ledger.sends[0].salt == env.ledger.sends[1].salt
    assert env.ledger.sends[0].digest() == env.ledger.sends[1].digest()


# 3. Attachment preference change (None <-> (ans, ans_salt))
@pytest.mark.parametrize(
    "first_output, second_output",
    [(None, (ANS_TEXT, ANS_SALT)), ((ANS_TEXT, ANS_SALT), None)],
)
def test_attachment_preference_change_is_refused_while_pending_and_when_entered(env, first_output, second_output):
    env.ledger.behaviors.append("mine_hidden_and_lose")
    path = disputes._file(env.home, ORDER, "appeal", 0)

    with pytest.raises(ConnectionError):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA, output=first_output)

    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)

    # While undetermined (lagged)
    with pytest.raises(DisputeError) as pending_exc:
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA, output=second_output)

    assert pending_exc.value.code == "in_progress"
    assert len(env.ledger.sends) == 1
    assert path.read_bytes() == original_bytes
    assert Statement.load(path).salt == original_stmt.salt
    _assert_no_leak(str(pending_exc.value), ALPHA, ANS_TEXT, ANS_SALT, original_stmt.salt, str(env.home), str(path))

    # Once visible on chain: must refuse with already_entered, never already=True
    env.ledger.reveal()
    with pytest.raises(DisputeError) as entered_exc:
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA, output=second_output)

    assert entered_exc.value.code == "already_entered"
    assert len(env.ledger.sends) == 1
    assert path.read_bytes() == original_bytes
    assert Statement.load(path).salt == original_stmt.salt
    _assert_no_leak(str(entered_exc.value), ALPHA, ANS_TEXT, ANS_SALT, original_stmt.salt, str(env.home), str(path))


# 4. Restart persistence with fresh stand-in Chain/Register pointing at same home
def test_restart_persistence_preserves_evidence_and_reuses_salt(env, monkeypatch):
    env.ledger.behaviors.append("mine_hidden_and_lose")
    path = disputes._file(env.home, ORDER, "appeal", 0)

    with pytest.raises(ConnectionError):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)

    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)

    # Simulate process restart with brand-new stand-in Chain and Register objects
    fresh_chain = make_chain(SELLER)
    monkeypatch.setattr(disputes, "register_of", lambda chain, c: FakeRegister(env.ledger))

    with pytest.raises(DisputeError) as exc:
        disputes.submit(fresh_chain, env.home, "appeal", ORDER, BETA)
    assert exc.value.code == "in_progress"
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1

    env.ledger.behaviors.append("mine_visible")
    done = disputes.submit(fresh_chain, env.home, "appeal", ORDER, ALPHA)
    assert done["digest"] == original_stmt.digest()
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 2
    assert env.ledger.sends[1].salt == original_stmt.salt


# 5. Eventually visible on chain: same-text returns already=True; different-text raises already_entered
def test_eventually_visible_on_chain_same_succeeds_different_refused(env):
    env.ledger.behaviors.append("mine_hidden_and_lose")
    path = disputes._file(env.home, ORDER, "appeal", 0)

    with pytest.raises(ConnectionError):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA, output=(ANS_TEXT, ANS_SALT))

    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)

    env.ledger.reveal()

    done = disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA, output=(ANS_TEXT, ANS_SALT))
    assert done["already"] is True
    assert done["digest"] == original_stmt.digest()
    assert done["digest"] == env.ledger.mined[0].digest
    assert len(env.ledger.sends) == 1
    assert path.read_bytes() == original_bytes

    # Examine-style verification
    loaded = Statement.load(path)
    assert (loaded.order, loaded.escrow) == (ORDER, ESCROW)
    assert (loaded.kind, loaded.by, loaded.digest()) == (
        env.ledger.mined[0].kind,
        env.ledger.mined[0].by,
        env.ledger.mined[0].digest,
    )
    assert salted_digest(loaded.output_salt, loaded.output) == env.order.output_digest

    with pytest.raises(DisputeError) as exc:
        disputes.submit(env.chain, env.home, "appeal", ORDER, BETA, output=(ANS_TEXT, ANS_SALT))
    assert exc.value.code == "already_entered"
    assert len(env.ledger.sends) == 1
    assert path.read_bytes() == original_bytes
    _assert_no_leak(str(exc.value), ALPHA, BETA, ANS_TEXT, ANS_SALT, loaded.salt, str(env.home), str(path))


# 6. Lagged AlreadyDone on same-text retry (created=False) must NOT unlink pre-existing file
@pytest.mark.parametrize("retry_error", [Refused("AlreadyDone"), _contract_logic_chain_error("AlreadyDone")])
def test_lagged_already_done_on_same_text_retry_does_not_unlink_existing_file(env, retry_error):
    env.ledger.behaviors.extend(["mine_hidden_and_lose", retry_error])
    path = disputes._file(env.home, ORDER, "appeal", 0)

    with pytest.raises(ConnectionError):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)

    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)

    with pytest.raises(type(retry_error)):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)

    assert path.exists()
    assert path.read_bytes() == original_bytes
    assert Statement.load(path).salt == original_stmt.salt
    assert len(env.ledger.sends) == 2

    # Once visible, same-text retry still succeeds with already=True
    env.ledger.reveal()
    done = disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)
    assert done["already"] is True
    assert done["digest"] == original_stmt.digest()


# 7. Definite refusal cleans up newly created file; ambiguous/interrupt errors preserve it
@pytest.mark.parametrize(
    "refusal",
    [Refused("NotAllowed"), NotSigned("user rejected"), _contract_logic_chain_error("execution reverted")],
)
def test_definite_refusal_cleans_up_new_file_so_next_attempt_succeeds(env, refusal):
    env.ledger.behaviors.extend([refusal, "mine_visible"])
    path = disputes._file(env.home, ORDER, "appeal", 0)

    with pytest.raises(type(refusal)):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)

    assert not path.exists()

    # Subsequent legal attempt with different text succeeds cleanly (no permanent wedge)
    done = disputes.submit(env.chain, env.home, "appeal", ORDER, BETA)
    assert done["already"] is False
    assert path.exists()
    assert Statement.load(path).text == BETA


@pytest.mark.parametrize(
    "ambiguous",
    [KeyboardInterrupt(), ConnectionError("dropped"), Unsure("unknown tx outcome")],
)
def test_ambiguous_or_interrupted_error_preserves_newly_created_file(env, ambiguous):
    env.ledger.behaviors.append(ambiguous)
    path = disputes._file(env.home, ORDER, "appeal", 0)

    with pytest.raises(type(ambiguous)):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)

    assert path.exists()
    stmt = Statement.load(path)
    assert stmt.text == ALPHA
    # Different text must now be refused to preserve kept evidence
    with pytest.raises(DisputeError) as exc:
        disputes.submit(env.chain, env.home, "appeal", ORDER, BETA)
    assert exc.value.code == "in_progress"
    assert Statement.load(path).salt == stmt.salt


# 8. review-correction multiple rounds: slot naming, lag protection, retry, refusal recovery
def test_review_correction_multiple_rounds_lag_protection_retry_and_refusal_recovery(env):
    reviewer = make_chain(REVIEWER)
    # Seed initial appeal and reviewer's initial review (position=1)
    env.ledger.mined.extend([
        Entry("appeal", SELLER, "0x" + "33" * 32, 0, block=1, index=0, at=50),
        Entry("review", REVIEWER, "0x" + "44" * 32, 1, block=2, index=0, at=60),
    ])
    env.ledger.reveal()

    slot0 = disputes._file(env.home, ORDER, "review-correction", 0)
    slot1 = disputes._file(env.home, ORDER, "review-correction", 1)
    slot2 = disputes._file(env.home, ORDER, "review-correction", 2)
    assert slot0.name.endswith("-review-correction.json")
    assert slot1.name.endswith("-review-correction-1.json")
    assert slot2.name.endswith("-review-correction-2.json")

    # Correction #1 succeeds -> slot 0 (no numeric suffix)
    env.ledger.behaviors.append("mine_visible")
    c1 = disputes.submit(reviewer, env.home, "review-correction", ORDER, "correction-one", position=2)
    assert c1["already"] is False
    assert slot0.exists() and not slot1.exists()
    slot0_bytes = slot0.read_bytes()

    # Correction #2 receipt lost + lag -> creates -1.json
    env.ledger.behaviors.append("mine_hidden_and_lose")
    with pytest.raises(ConnectionError):
        disputes.submit(reviewer, env.home, "review-correction", ORDER, "correction-two", position=1)
    assert slot1.exists()
    slot1_bytes = slot1.read_bytes()
    slot1_stmt = Statement.load(slot1)

    # While correction #2 is lagged: different text on same position raises in_progress
    with pytest.raises(DisputeError) as diff_text:
        disputes.submit(reviewer, env.home, "review-correction", ORDER, "different-two", position=1)
    assert diff_text.value.code == "in_progress"
    assert slot1.read_bytes() == slot1_bytes

    # While correction #2 is lagged: different position raises in_progress
    with pytest.raises(DisputeError) as diff_pos:
        disputes.submit(reviewer, env.home, "review-correction", ORDER, "correction-two", position=3)
    assert diff_pos.value.code == "in_progress"
    assert slot1.read_bytes() == slot1_bytes

    # Same (position, text) retry reuses exact slot1 file & salt; the original hidden tx becomes visible
    env.ledger.behaviors.append(lambda ledger, said: (ledger.reveal(), "0x" + "55" * 32)[1])
    c2_retry = disputes.submit(reviewer, env.home, "review-correction", ORDER, "correction-two", position=1)
    assert c2_retry["digest"] == slot1_stmt.digest()
    assert slot1.read_bytes() == slot1_bytes
    assert env.ledger.sends[-1].salt == slot1_stmt.salt

    # Once visible, retrying correction #2 reports already=True
    c2_already = disputes.submit(reviewer, env.home, "review-correction", ORDER, "correction-two", position=1)
    assert c2_already["already"] is True
    assert c2_already["digest"] == slot1_stmt.digest()

    # Correction #3 definite refusal cleans up -2.json without touching slot 0 or slot 1
    env.ledger.behaviors.append(Refused("temporarily refused"))
    with pytest.raises(Refused):
        disputes.submit(reviewer, env.home, "review-correction", ORDER, "correction-three-bad", position=0)
    assert not slot2.exists()
    assert slot0.read_bytes() == slot0_bytes
    assert slot1.read_bytes() == slot1_bytes

    # Correction #3 legal retry succeeds cleanly -> creates -2.json
    env.ledger.behaviors.append("mine_visible")
    c3 = disputes.submit(reviewer, env.home, "review-correction", ORDER, "correction-three-ok", position=3)
    assert c3["already"] is False
    assert slot2.exists()
    assert Statement.load(slot2).text == "correction-three-ok"
    assert Statement.load(slot2).position == 3
    assert slot0.read_bytes() == slot0_bytes
    assert slot1.read_bytes() == slot1_bytes


# 9. Legacy v1 file compatibility & private permissions
def test_legacy_v1_file_compatibility_and_private_permissions(env):
    path = disputes._file(env.home, ORDER, "appeal", 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy_salt = new_salt()
    legacy_payload = {
        "version": 1,
        "order": ORDER,
        "escrow": ESCROW,
        "by": SELLER,
        "kind": "appeal",
        "position": 0,
        "text": ALPHA,
        "salt": legacy_salt,
    }
    legacy_bytes = json.dumps(legacy_payload).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(legacy_bytes)

    expected_stmt = Statement.load(path)
    assert expected_stmt.version == 1
    assert expected_stmt.output is None and expected_stmt.output_salt is None
    if os.name == "posix":
        assert _mode(path) == 0o600

    # Different text while undetermined -> in_progress, legacy bytes & mode preserved
    with pytest.raises(DisputeError) as diff_exc:
        disputes.submit(env.chain, env.home, "appeal", ORDER, BETA)
    assert diff_exc.value.code == "in_progress"
    assert path.read_bytes() == legacy_bytes
    if os.name == "posix":
        assert _mode(path) == 0o600
    _assert_no_leak(str(diff_exc.value), ALPHA, BETA, legacy_salt, str(env.home), str(path))

    # Adding attachment while undetermined -> in_progress, legacy bytes & mode preserved
    with pytest.raises(DisputeError) as att_exc:
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA, output=(ANS_TEXT, ANS_SALT))
    assert att_exc.value.code == "in_progress"
    assert path.read_bytes() == legacy_bytes
    _assert_no_leak(str(att_exc.value), ALPHA, ANS_TEXT, ANS_SALT, legacy_salt, str(env.home), str(path))

    # Exact match reuses legacy file & salt without rewriting
    env.ledger.behaviors.append("mine_visible")
    done = disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)
    assert done["already"] is False
    assert done["digest"] == expected_stmt.digest()
    assert path.read_bytes() == legacy_bytes
    if os.name == "posix":
        assert _mode(path) == 0o600

    # Once visible: exact match returns already=True, adding output raises already_entered
    assert disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)["already"] is True
    with pytest.raises(DisputeError) as entered_att:
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA, output=(ANS_TEXT, ANS_SALT))
    assert entered_att.value.code == "already_entered"
    assert path.read_bytes() == legacy_bytes

    # Newly created files are also private (0o600 on POSIX)
    buyer_chain = make_chain(BUYER)
    env.ledger.behaviors.append("mine_visible")
    disputes.submit(buyer_chain, env.home, "answer", ORDER, "buyer-private-answer")
    answer_path = disputes._file(env.home, ORDER, "answer", 0)
    if os.name == "posix":
        assert _mode(answer_path) == 0o600


def _make_hall(env, *, stream=None):
    hall = object.__new__(Hall)
    hall.chain = make_chain(BUYER)
    hall.home = env.home
    hall._by_use = lambda order_id: stream
    purchase = SimpleNamespace(delivery=SimpleNamespace(output=ANS_TEXT, output_salt=ANS_SALT))
    service = SimpleNamespace(chain=hall.chain)
    hall._record = lambda order_id: (purchase, service)
    hall.dispute = lambda order_id: {"order": order_id, "status": "answered"}
    return hall


def _make_owner(env, *, has_answer: bool = True):
    owner = object.__new__(Owner)
    owner.home = env.home
    delivery_json = (
        json.dumps({"output": ANS_TEXT, "output_salt": ANS_SALT, "output_digest": env.order.output_digest})
        if has_answer
        else None
    )
    row = {"delivery": delivery_json} if delivery_json is not None else None
    store = SimpleNamespace(get=lambda order_id: row)
    staged = SimpleNamespace(answer=lambda order_id: (ANS_TEXT, ANS_SALT) if has_answer else None)
    owner.service = SimpleNamespace(chain=make_chain(SELLER), store=store, staged=staged)
    return owner


def _seed_appeal(env) -> None:
    env.ledger.mined.append(Entry("appeal", SELLER, "0x" + "33" * 32, 0, block=1, index=0, at=50))
    env.ledger.reveal()


# 10. Strict schema keeps with_answer non-nullable on both buyer and seller models
def test_with_answer_remains_strict_bool():
    with pytest.raises(ValidationError):
        DisputeWanted(entry="answer", text=ALPHA, with_answer=None, agreed=True)
    with pytest.raises(ValidationError):
        AppealWanted(order=ORDER, entry="appeal", text=ALPHA, with_answer=None, agreed=True)


# 11. Buyer Hall.enter (fixed-price and metered stream): omitted vs explicit with_answer
@pytest.mark.parametrize("mode", ["fixed", "stream"])
def test_hall_enter_omitted_vs_explicit_with_answer_with_attachment(env, monkeypatch, mode):
    _seed_appeal(env)
    stream = (
        SimpleNamespace(text=ANS_TEXT, end=SimpleNamespace(output_salt=ANS_SALT), problems=[])
        if mode == "stream"
        else None
    )
    if mode == "fixed":
        monkeypatch.setattr(
            "peercompute.hall.SavedAnswer.of",
            lambda purchase: SimpleNamespace(viewable=True),
        )
    hall = _make_hall(env, stream=stream)
    path = disputes._file(env.home, ORDER, "answer", 0)

    # First submission attaches the answer, receipt lost & lagged
    env.ledger.behaviors.append("mine_hidden_and_lose")
    with pytest.raises(ConnectionError):
        hall.enter(ORDER, DisputeWanted(entry="answer", text=ALPHA, with_answer=True, agreed=True))

    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)
    assert original_stmt.output == ANS_TEXT
    assert original_stmt.output_salt == ANS_SALT
    assert len(env.ledger.sends) == 1

    # While undetermined: omitted OR explicit with_answer=False both raise in_progress and preserve file & salt
    for body in (
        {"entry": "answer", "text": ALPHA, "agreed": True},
        {"entry": "answer", "text": ALPHA, "with_answer": False, "agreed": True},
    ):
        with pytest.raises(DisputeError) as exc:
            hall.enter(ORDER, DisputeWanted(**body))
        assert exc.value.code == "in_progress"
        assert path.read_bytes() == original_bytes
        assert Statement.load(path).salt == original_stmt.salt
        assert len(env.ledger.sends) == 1

    # Once entered on chain: omitted with_answer returns already=True without rewriting, deleting, leaking, or resending
    env.ledger.reveal()
    writes = []
    monkeypatch.setattr(disputes, "write_private", lambda p, text: writes.append(p))

    done = hall.enter(ORDER, DisputeWanted(entry="answer", text=ALPHA, agreed=True))
    assert done["already"] is True
    assert ANS_TEXT not in json.dumps(done)
    assert ANS_SALT not in json.dumps(done)
    assert writes == []
    assert path.exists() and path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1

    # Explicit with_answer=False MUST fail with already_entered without modifying file
    with pytest.raises(DisputeError) as refused:
        hall.enter(ORDER, DisputeWanted(entry="answer", text=ALPHA, with_answer=False, agreed=True))
    assert refused.value.code == "already_entered"
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1


@pytest.mark.parametrize("mode", ["fixed", "stream"])
def test_hall_enter_already_entered_without_attachment(env, monkeypatch, mode):
    _seed_appeal(env)
    stream = (
        SimpleNamespace(text=ANS_TEXT, end=SimpleNamespace(output_salt=ANS_SALT), problems=[])
        if mode == "stream"
        else None
    )
    if mode == "fixed":
        monkeypatch.setattr(
            "peercompute.hall.SavedAnswer.of",
            lambda purchase: SimpleNamespace(viewable=True),
        )
    hall = _make_hall(env, stream=stream)
    path = disputes._file(env.home, ORDER, "answer", 0)

    env.ledger.behaviors.append("mine_visible")
    first = hall.enter(ORDER, DisputeWanted(entry="answer", text=ALPHA, agreed=True))
    assert first["already"] is False
    original_bytes = path.read_bytes()
    assert Statement.load(path).output is None

    # Omitted with_answer returns already=True
    retry = hall.enter(ORDER, DisputeWanted(entry="answer", text=ALPHA, agreed=True))
    assert retry["already"] is True
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1

    # Explicit with_answer=True fails with already_entered
    with pytest.raises(DisputeError) as refused:
        hall.enter(ORDER, DisputeWanted(entry="answer", text=ALPHA, with_answer=True, agreed=True))
    assert refused.value.code == "already_entered"
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1


# 12. Seller Owner.appeal: omitted vs explicit with_answer (with and without attachment)
def test_owner_appeal_omitted_vs_explicit_with_answer_with_attachment(env, monkeypatch):
    owner = _make_owner(env, has_answer=True)
    monkeypatch.setattr(
        "peercompute.owner.Delivery.model_validate_json",
        lambda raw: SimpleNamespace(**json.loads(raw)),
    )
    path = disputes._file(env.home, ORDER, "appeal", 0)

    # First submission attaches answer, receipt lost & lagged
    env.ledger.behaviors.append("mine_hidden_and_lose")
    with pytest.raises(ConnectionError):
        owner.appeal(AppealWanted(order=ORDER, entry="appeal", text=ALPHA, with_answer=True, agreed=True))

    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)
    assert original_stmt.output == ANS_TEXT
    assert len(env.ledger.sends) == 1

    # While undetermined: omitted OR explicit with_answer=False both raise 409 dispute_in_progress
    for body in (
        {"order": ORDER, "entry": "appeal", "text": ALPHA, "agreed": True},
        {"order": ORDER, "entry": "appeal", "text": ALPHA, "with_answer": False, "agreed": True},
    ):
        with pytest.raises(OwnerRefused) as exc:
            owner.appeal(AppealWanted(**body))
        assert exc.value.status == 409 and exc.value.code == "dispute_in_progress"
        assert path.read_bytes() == original_bytes
        assert Statement.load(path).salt == original_stmt.salt
        assert len(env.ledger.sends) == 1

    # Once visible: omitted with_answer returns already=True without rewriting, deleting, leaking, or resending
    env.ledger.reveal()
    writes = []
    monkeypatch.setattr(disputes, "write_private", lambda p, text: writes.append(p))

    done = owner.appeal(AppealWanted(order=ORDER, entry="appeal", text=ALPHA, agreed=True))
    assert done["already"] is True
    assert done["digest"] == original_stmt.digest()
    assert ANS_TEXT not in json.dumps(done)
    assert ANS_SALT not in json.dumps(done)
    assert writes == []
    assert path.exists() and path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1

    # Explicit with_answer=False MUST fail with 409 dispute_already_entered without modifying file
    with pytest.raises(OwnerRefused) as refused:
        owner.appeal(AppealWanted(order=ORDER, entry="appeal", text=ALPHA, with_answer=False, agreed=True))
    assert refused.value.status == 409 and refused.value.code == "dispute_already_entered"
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1


def test_owner_appeal_already_entered_without_attachment(env, monkeypatch):
    owner = _make_owner(env, has_answer=True)
    monkeypatch.setattr(
        "peercompute.owner.Delivery.model_validate_json",
        lambda raw: SimpleNamespace(**json.loads(raw)),
    )
    path = disputes._file(env.home, ORDER, "appeal", 0)

    env.ledger.behaviors.append("mine_visible")
    first = owner.appeal(AppealWanted(order=ORDER, entry="appeal", text=ALPHA, agreed=True))
    assert first["already"] is False
    original_bytes = path.read_bytes()

    retry = owner.appeal(AppealWanted(order=ORDER, entry="appeal", text=ALPHA, agreed=True))
    assert retry["already"] is True
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1

    with pytest.raises(OwnerRefused) as refused:
        owner.appeal(AppealWanted(order=ORDER, entry="appeal", text=ALPHA, with_answer=True, agreed=True))
    assert refused.value.status == 409 and refused.value.code == "dispute_already_entered"
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1


# 13. Legacy v1 file WITH attachment + omitted output
def test_legacy_v1_file_with_attachment_and_omitted_output(env, monkeypatch):
    path = disputes._file(env.home, ORDER, "appeal", 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy_salt = new_salt()
    legacy_payload = {
        "version": 1,
        "order": ORDER,
        "escrow": ESCROW,
        "by": SELLER,
        "kind": "appeal",
        "position": 0,
        "text": ALPHA,
        "output": ANS_TEXT,
        "output_salt": ANS_SALT,
        "salt": legacy_salt,
    }
    legacy_bytes = json.dumps(legacy_payload).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(legacy_bytes)
    expected_stmt = Statement.load(path)

    # Undetermined: omitted output raises in_progress and preserves legacy file & salt
    with pytest.raises(DisputeError) as pending:
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)
    assert pending.value.code == "in_progress"
    assert path.read_bytes() == legacy_bytes
    assert Statement.load(path).salt == legacy_salt

    # Entered on chain: omitted output returns already=True without rewriting, deleting, leaking, or sending
    env.ledger.mined.append(
        Entry("appeal", SELLER, expected_stmt.digest(), 0, block=1, index=0, at=100)
    )
    env.ledger.reveal()
    writes = []
    monkeypatch.setattr(disputes, "write_private", lambda p, text: writes.append(p))

    done = disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)
    assert done["already"] is True
    assert done["digest"] == expected_stmt.digest()
    assert ANS_TEXT not in json.dumps(done)
    assert writes == []
    assert path.read_bytes() == legacy_bytes
    assert len(env.ledger.sends) == 0


# 14. Refused + RPC becomes UNREACHABLE during _find MUST NOT delete newly created file
def test_refused_with_unreachable_find_preserves_new_file(env):
    path = disputes._file(env.home, ORDER, "appeal", 0)
    unreachable_exc = next(
        (cls for cls in UNREACHABLE if issubclass(cls, ConnectionError)),
        UNREACHABLE[0],
    )("rpc down during _find")

    def refuse_then_disconnect(ledger, said):
        ledger.case_errors.append(unreachable_exc)
        raise Refused("maybe refused")

    env.ledger.behaviors.append(refuse_then_disconnect)

    with pytest.raises(Refused):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)

    assert path.exists()
    stmt = Statement.load(path)
    assert stmt.text == ALPHA
    # Different text must still be refused as in_progress to avoid re-salting
    with pytest.raises(DisputeError) as exc:
        disputes.submit(env.chain, env.home, "appeal", ORDER, BETA)
    assert exc.value.code == "in_progress"
    assert Statement.load(path).salt == stmt.salt


# 15. Definite Refused + RPC reachable + absent deletes newly created file for clean recovery
def test_refused_with_reachable_find_absent_deletes_new_file_and_recovers(env):
    path = disputes._file(env.home, ORDER, "appeal", 0)
    env.ledger.behaviors.extend([Refused("NotAllowed"), "mine_visible"])

    with pytest.raises(Refused):
        disputes.submit(env.chain, env.home, "appeal", ORDER, ALPHA)

    assert not path.exists()

    done = disputes.submit(env.chain, env.home, "appeal", ORDER, BETA)
    assert done["already"] is False
    assert path.exists()
    assert Statement.load(path).text == BETA


# 16. CLI dispute answer: omitted --with-answer vs explicit --no-with-answer
def test_cli_dispute_answer_omitted_vs_explicit_with_answer(env, monkeypatch):
    from typer.testing import CliRunner
    from peercompute import cli

    _seed_appeal(env)
    buyer_chain = make_chain(BUYER)
    monkeypatch.setattr(cli, "_market", lambda *args, **kwargs: buyer_chain)
    monkeypatch.setattr(
        cli,
        "stored_purchase",
        lambda home, order: SimpleNamespace(delivery=SimpleNamespace(output=ANS_TEXT, output_salt=ANS_SALT)),
    )
    monkeypatch.setattr(cli.SavedAnswer, "of", lambda purchase: SimpleNamespace(viewable=True))

    words = env.home / "words.txt"
    words.write_text(ALPHA, encoding="utf-8")
    other = env.home / "other.txt"
    other.write_text(BETA, encoding="utf-8")
    path = disputes._file(env.home, ORDER, "answer", 0)
    runner = CliRunner()
    base = ["dispute", "answer", ORDER, "--home", str(env.home)]

    # First submission with --with-answer: receipt lost & lagged
    env.ledger.behaviors.append("mine_hidden_and_lose")
    first = runner.invoke(cli.app, [*base, "--text-file", str(words), "--with-answer"])
    assert first.exit_code == 1
    original_bytes = path.read_bytes()
    original_stmt = Statement.load(path)
    assert original_stmt.output == ANS_TEXT and original_stmt.output_salt == ANS_SALT
    assert len(env.ledger.sends) == 1

    # While undetermined: omitted --with-answer fails with in_progress and preserves evidence
    pending = runner.invoke(cli.app, [*base, "--text-file", str(words)])
    assert pending.exit_code == 1
    assert isinstance(pending.exception, DisputeError) and pending.exception.code == "in_progress"
    assert path.read_bytes() == original_bytes
    assert Statement.load(path).salt == original_stmt.salt
    assert len(env.ledger.sends) == 1

    # Once visible: omitted --with-answer returns already=True (exit 0) without rewriting or leaking
    env.ledger.reveal()
    writes = []
    monkeypatch.setattr(disputes, "write_private", lambda p, text: writes.append(p))

    retry = runner.invoke(cli.app, [*base, "--text-file", str(words)])
    assert retry.exit_code == 0, retry.output
    said = json.loads(retry.stdout)
    assert said["already"] is True
    assert ANS_TEXT not in retry.stdout and ANS_SALT not in retry.stdout
    assert writes == []
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1

    # Explicit --no-with-answer MUST fail with already_entered without modifying file
    explicit_false = runner.invoke(cli.app, [*base, "--text-file", str(words), "--no-with-answer"])
    assert explicit_false.exit_code == 1
    assert isinstance(explicit_false.exception, DisputeError) and explicit_false.exception.code == "already_entered"
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1

    # Omitted --with-answer with changed text MUST fail with already_entered without modifying file
    changed_text = runner.invoke(cli.app, [*base, "--text-file", str(other)])
    assert changed_text.exit_code == 1
    assert isinstance(changed_text.exception, DisputeError) and changed_text.exception.code == "already_entered"
    assert path.read_bytes() == original_bytes
    assert len(env.ledger.sends) == 1
