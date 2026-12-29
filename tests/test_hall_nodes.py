"""The acceptance run of the two local pages as a user starts it."""

import json
import os
from pathlib import Path

import hall_nodes
from test_two_nodes import finish, start


def test_hall_run(tmp_path):
    report = finish(start(tmp_path, Path(hall_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("HALL_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert len(report["scenarios"]) == hall_nodes.HallRun.scenarios
