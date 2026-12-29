"""The acceptance run of reservations as a user starts it."""

import json
import os
from pathlib import Path

import reservation_nodes
from test_two_nodes import finish, start


def test_reservation_run(tmp_path):
    report = finish(start(tmp_path, Path(reservation_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("RESERVATION_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert report["books"]["fees_booked"] == 4 * reservation_nodes.FEE
