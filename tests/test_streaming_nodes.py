"""The acceptance runs of answers paid by use and of two simulated segments, as a user starts them."""

import json
import os
import subprocess
import sys
from pathlib import Path

import segments_demo
import streaming_nodes
from test_two_nodes import finish, start


def test_streaming_run(tmp_path):
    report = finish(start(tmp_path, Path(streaming_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("STREAMING_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert len(report["scenarios"]) == streaming_nodes.StreamingRun.scenarios


def test_two_segments():
    done = subprocess.run([sys.executable, segments_demo.__file__], capture_output=True, encoding="utf-8", timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr[-500:]
    assert len(json.loads(done.stdout)["steps"]) == 8
