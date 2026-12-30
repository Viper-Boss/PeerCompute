"""The whole trade with one command, as a user starts it, and the report that people read."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import acceptance
from test_two_nodes import finish, start


def test_the_whole_trade(tmp_path):
    report = finish(start(tmp_path, Path(acceptance.__file__), "--json", "--timeout", 550), tmp_path, 600)
    if path := os.environ.get("ACCEPTANCE_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)
    scenes = report["scenarios"]
    assert len(scenes) == acceptance.AcceptanceRun.scenarios and {s["kind"] for s in scenes} == set(acceptance.KINDS)
    for scene in scenes:
        assert sum(after - before for before, after in scene["balances"].values()) == 0, scene["name"]
        assert all(type(n) is int for pair in scene["balances"].values() for n in pair)
    before, after = report["totals"]["together"]
    assert before == after == 10_000_000
    assert report["simulated"] and set(report["not_proven"]) >= {"model", "quality", "network", "money"}
    text = acceptance.markdown(report)
    guide = (Path(__file__).resolve().parents[1] / "docs" / "acceptance.zh-CN.md").read_text(encoding="utf-8")
    assert [line for line in text.splitlines() if line.startswith("|") and line not in guide] == []  # the tables there are these
    assert "没有全部通过" not in text and all(s["title"] in text for s in scenes) and all(t in text for t in report["not_proven"].values())


def test_amounts_are_whole_numbers():
    assert [acceptance.coins(n) for n in (0, 1, -1, 250_001, -1_158_004, 10**7)] == [
        "0.000000", "0.000001", "-0.000001", "0.250001", "-1.158004", "10.000000"]


def test_a_failure_is_told_as_one():
    failed = {"kind": "refund", "title": "示例", "state": "Refunded", "passed": False, "buyer_was": "buyer", "seller_was": "alice",
              "balances": {"buyer": [5, 4], "alice": [0, 0], "maintenance": [0, 0]}}
    text = acceptance.markdown({"passed": False, "scenarios": [failed, {"name": "ended before it was measured", "passed": False}]})
    assert "**没有全部通过。**" in text and "| **失败** |" in text and text.count("退款：示例") == 1
    assert "| -1 |" in text  # what is missing is shown


def test_says_what_is_missing(monkeypatch):
    def none():
        raise acceptance.ChainError("anvil not found")

    assert acceptance.missing(False) is None
    monkeypatch.setattr(acceptance.shutil, "which", lambda name: None)
    assert "--pictures" in acceptance.missing(True)
    monkeypatch.setattr(acceptance.shutil, "which", lambda name: name)
    for code in (1, 0):  # Node.js alone is not enough: found out now, not after the whole run
        monkeypatch.setattr(acceptance.subprocess, "run", lambda *_, **__: SimpleNamespace(returncode=code))
        assert ("playwright install" in (acceptance.missing(True) or "")) == bool(code)
    monkeypatch.setattr(acceptance, "find_anvil", none)
    assert "npm ci" in acceptance.missing(False)
