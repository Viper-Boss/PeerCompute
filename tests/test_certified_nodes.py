"""The acceptance run of nodes and the simulated World ID check as a user starts it."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import certified_nodes
import pytest
import two_nodes
from test_two_nodes import finish, start


def test_certified_run(tmp_path):
    report = finish(start(tmp_path, Path(certified_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("CERTIFIED_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert report["books"]["fees_booked"] == 4 * certified_nodes.FEE + 1_250


@pytest.mark.parametrize("silent, asked, seen", [(1, 2, 2), (99, 4, 1)])
def test_a_seller_that_answers_late_once_is_asked_again(silent, asked, seen):
    """Seen on Windows in the CI: one of two sellers was missing in the list, and nothing had changed."""
    answers = []

    class Slow(two_nodes.Run):
        def __init__(self):
            pass

        def cli(self, node, *parts, code=0):
            answers.append(parts)
            late = len(answers) <= silent
            rows = [{"listing": "a"}] + ([] if late else [{"listing": "b"}])
            return SimpleNamespace(stdout=json.dumps({"listings": rows, "not_taking_orders": [{"listing": "b", "now": "unreachable"}] * late}))

    assert len(Slow().market_list("buyer")["listings"]) == seen
    assert len(answers) == asked
