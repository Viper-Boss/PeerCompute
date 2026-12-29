"""The acceptance run without a centre, as a user starts it."""

import json
import os
import sys
from pathlib import Path

import no_center_nodes
from test_two_nodes import finish, start


def test_trade_without_a_centre(tmp_path):
    report = finish(start(tmp_path, Path(no_center_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("NO_CENTER_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert len(report["scenarios"]) == no_center_nodes.NoCenterRun.scenarios
    if sys.platform.startswith("linux"):  # elsewhere only the folders were looked at
        used = report["scenarios"][0]["programs"]
        assert len(used) == 9 and all(p["listens_on_127.0.0.1"] and p["checked"] == "open files and sockets" for p in used)
