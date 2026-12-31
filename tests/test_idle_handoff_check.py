"""Unit and real-Pool tests for `idle_nodes.handoff_ready` and `IdleRun.wait_handoff`."""

import copy
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from idle_nodes import IdleRun, handoff_ready  # noqa: E402

from peercompute.load_report import LoadReport  # noqa: E402
from peercompute.nodes import Pool  # noqa: E402


def _ready_status() -> dict:
    return {
        "idle": {
            "open": False,
            "handoff_complete": True,
            "releasing": False,
        },
        "capacity": {
            "inference": {
                "reserved": 0,
                "pending_releases": 0,
            }
        },
        "load": {
            "pool": {
                "slots": 1,
                "running": 0,
                "reserved": 0,
            }
        },
    }


def _status_with_pool(pool: dict) -> dict:
    status = _ready_status()
    status["load"]["pool"] = pool
    return status


def test_accepts_clean_ready_status():
    assert handoff_ready(_ready_status()) is True


def test_rejects_unreadable_pool_even_when_other_fields_look_ready():
    status = _ready_status()
    status["load"]["pool"] = {"slots": 1, "running": 1, "reserved": 0}
    assert handoff_ready(status) is False


@pytest.mark.parametrize(
    "bad_root",
    [None, [], "ready", 0, 1, True, False],
)
def test_rejects_non_dict_root(bad_root):
    assert handoff_ready(bad_root) is False


@pytest.mark.parametrize(
    "path",
    [
        ("idle",),
        ("idle", "open"),
        ("idle", "handoff_complete"),
        ("idle", "releasing"),
        ("capacity",),
        ("capacity", "inference"),
        ("capacity", "inference", "reserved"),
        ("capacity", "inference", "pending_releases"),
        ("load",),
        ("load", "pool"),
        ("load", "pool", "slots"),
        ("load", "pool", "running"),
        ("load", "pool", "reserved"),
    ],
)
def test_rejects_missing_keys(path):
    status = _ready_status()
    target = status
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    assert handoff_ready(status) is False


@pytest.mark.parametrize(
    ("container_path", "bad_value"),
    [
        (("idle",), None),
        (("idle",), []),
        (("idle",), "closed"),
        (("capacity",), None),
        (("capacity",), []),
        (("capacity", "inference"), None),
        (("capacity", "inference"), "empty"),
        (("load",), None),
        (("load",), []),
        (("load", "pool"), None),
        (("load", "pool"), []),
    ],
)
def test_rejects_non_dict_containers(container_path, bad_value):
    status = _ready_status()
    target = status
    for key in container_path[:-1]:
        target = target[key]
    target[container_path[-1]] = bad_value
    assert handoff_ready(status) is False


@pytest.mark.parametrize(
    ("path", "bad_value"),
    [
        # bool masquerading as int
        (("capacity", "inference", "reserved"), False),
        (("capacity", "inference", "pending_releases"), False),
        (("load", "pool", "slots"), True),
        (("load", "pool", "running"), False),
        (("load", "pool", "reserved"), False),
        # invalid slots / negatives / floats / strings / None
        (("load", "pool", "slots"), 0),
        (("load", "pool", "slots"), -1),
        (("load", "pool", "slots"), 1.0),
        (("load", "pool", "slots"), "1"),
        (("load", "pool", "slots"), None),
        (("capacity", "inference", "reserved"), -1),
        (("capacity", "inference", "reserved"), 0.0),
        (("capacity", "inference", "reserved"), "0"),
        (("capacity", "inference", "pending_releases"), -1),
        (("capacity", "inference", "pending_releases"), 0.0),
        (("capacity", "inference", "pending_releases"), "0"),
        (("load", "pool", "running"), -1),
        (("load", "pool", "running"), 0.0),
        (("load", "pool", "running"), "0"),
        (("load", "pool", "reserved"), -1),
        (("load", "pool", "reserved"), 0.0),
        (("load", "pool", "reserved"), "0"),
        # non-bool values for idle flags
        (("idle", "open"), 0),
        (("idle", "open"), None),
        (("idle", "handoff_complete"), 1),
        (("idle", "handoff_complete"), None),
        (("idle", "releasing"), 0),
        (("idle", "releasing"), None),
    ],
)
def test_rejects_wrong_types_and_bounds(path, bad_value):
    status = _ready_status()
    target = status
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = bad_value
    assert handoff_ready(status) is False


@pytest.mark.parametrize(
    ("path", "bad_value"),
    [
        (("idle", "open"), True),
        (("idle", "handoff_complete"), False),
        (("idle", "releasing"), True),
        (("capacity", "inference", "reserved"), 1),
        (("capacity", "inference", "pending_releases"), 1),
        (("load", "pool", "reserved"), 1),
        (("load", "pool", "running"), 1),
    ],
)
def test_rejects_non_idle_states(path, bad_value):
    status = _ready_status()
    target = status
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = bad_value
    assert handoff_ready(status) is False


def test_wait_handoff_blocks_until_clean_ready_state():
    unreadable = _ready_status()
    unreadable["load"]["pool"] = {"slots": 1, "running": 1, "reserved": 0}

    still_reserved = _ready_status()
    still_reserved["capacity"]["inference"]["reserved"] = 1
    still_reserved["load"]["pool"]["reserved"] = 1

    releasing = _ready_status()
    releasing["idle"]["releasing"] = True
    releasing["idle"]["handoff_complete"] = False

    pending_release = _ready_status()
    pending_release["capacity"]["inference"]["pending_releases"] = 1

    recovered = _ready_status()
    sequence = [unreadable, still_reserved, releasing, pending_release, recovered]

    class _FakeRun(IdleRun):
        def __init__(self):
            self.seen: list[dict] = []
            self._items = iter(sequence)

        def status(self) -> dict:
            item = copy.deepcopy(next(self._items))
            self.seen.append(item)
            return item

        def until(self, check, what: str):
            for _ in range(len(sequence) + 1):
                result = check()
                if result is not None:
                    return result
            raise AssertionError(f"never became ready: {what}")

    run = _FakeRun()
    got = run.wait_handoff()
    assert got == recovered
    assert len(run.seen) == len(sequence)
    assert [handoff_ready(item) for item in run.seen] == [False, False, False, False, True]


def test_real_pool_corrupt_state_blocks_handoff_ready_until_restored(tmp_path):
    pool_dir = tmp_path / "shared-pool"
    pool_dir.mkdir()
    state_file = pool_dir / "state.json"

    pool = Pool(pool_dir, limit=1)
    slots = LoadReport(1, pool=pool)

    def report() -> dict:
        return slots.report(
            profile="test-profile",
            output_tokens=16,
            deadline=30,
            timeout=20,
            accepting=False,
        )

    # Corrupt state.json -> Pool.state() treats unreadable pool as full (1, 0, None).
    state_file.write_text("{not valid json", encoding="utf-8")
    corrupt_report = report()
    assert corrupt_report["pool"] == {"slots": 1, "running": 1, "reserved": 0}
    assert handoff_ready(_status_with_pool(corrupt_report["pool"])) is False

    # Restore valid empty state.json -> Pool.state() reports (0, 0, None) and handoff is ready.
    state_file.write_text(json.dumps({"holds": {}, "runs": {}}), encoding="utf-8")
    clean_report = report()
    assert clean_report["pool"] == {"slots": 1, "running": 0, "reserved": 0}
    assert handoff_ready(_status_with_pool(clean_report["pool"])) is True
