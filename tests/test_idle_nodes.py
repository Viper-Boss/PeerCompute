"""The acceptance run of selling while idle as a user starts it."""

import json
import os
from pathlib import Path

import idle_nodes
from test_two_nodes import finish, start


def test_idle_run(tmp_path):
    report = finish(start(tmp_path, Path(idle_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("IDLE_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert len(report["scenarios"]) == idle_nodes.IdleRun.scenarios
