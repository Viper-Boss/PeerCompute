"""The acceptance run of nodes and the simulated World ID check as a user starts it."""

import json
import os
from pathlib import Path

import certified_nodes
from test_two_nodes import finish, start


def test_certified_run(tmp_path):
    report = finish(start(tmp_path, Path(certified_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("CERTIFIED_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert report["books"]["fees_booked"] == 4 * certified_nodes.FEE + 1_250
