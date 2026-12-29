"""The acceptance run of an upgrade with the real programs of two earlier versions, as a user starts it."""

import json
import os
from pathlib import Path

import pytest
import upgrade_nodes
from test_two_nodes import finish, start


@pytest.mark.parametrize("revision", ["709e59c", "af4d387"])
def test_upgrade_run(tmp_path, revision):
    report = finish(start(tmp_path, Path(upgrade_nodes.__file__), "--timeout", 550, "--old", revision), tmp_path, 600)
    if path := os.environ.get("UPGRADE_REPORT"):
        Path(path).with_suffix(f".{revision}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
