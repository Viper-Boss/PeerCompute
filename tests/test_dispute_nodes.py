"""The exercise of spot checks and appeals as a user starts it."""

import json
import os
from pathlib import Path

import dispute_nodes
from test_two_nodes import finish, start


def test_dispute_run(tmp_path):
    report = finish(start(tmp_path, Path(dispute_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("DISPUTE_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert report["books"]["fees_booked"] == 2 * dispute_nodes.FEE
