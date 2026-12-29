"""The acceptance run of the two local pages as a user starts it."""

import json
import os
from pathlib import Path

import hall_nodes
import httpx
import pytest
from test_two_nodes import finish, start


def test_hall_run(tmp_path):
    report = finish(start(tmp_path, Path(hall_nodes.__file__), "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("HALL_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    assert len(report["scenarios"]) == hall_nodes.HallRun.scenarios


def test_a_page_that_refuses_is_named_with_its_reason_and_nothing_else():
    page = hall_nodes.Page.__new__(hall_nodes.Page)
    page.name = "console"
    for body, code in (({"json": {"error": "wrong_folder", "message": "the words"}}, "wrong_folder"), ({"text": "a secret"}, None),
                       ({"json": {"error": "a secret 0x12"}}, None)):
        page.http = httpx.Client(base_url="http://page/", transport=httpx.MockTransport(lambda _, body=body: httpx.Response(409, **body)))
        with pytest.raises(hall_nodes.Failed) as failed:
            page("quotes/an-id/pay", {})
        assert failed.value.details == {"category": "check failed", "step": "answer of a page", "status": 409, "expected": 200,
                                        "page": "console", "asked": "quotes", "code": code}
