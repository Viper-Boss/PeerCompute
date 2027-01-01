"""CI-safe VM, namespace, classifier, and optional Chromium tests for case.js async display races."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

_OPTIONAL_DEP_RE = re.compile(r"^OPTIONAL_DEP_MISSING:(playwright|chromium)\r?$", re.MULTILINE)


def classify_browser_exit(returncode: int, stderr: str) -> str | None:
    """Return missing optional dep name only for exit 78 with an exact marker line."""
    if returncode != 78:
        return None
    matches = set(_OPTIONAL_DEP_RE.findall(stderr or ""))
    if len(matches) != 1:
        return None
    return next(iter(matches))


def test_case_refresh_order_vm_without_browser():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    web_dir = Path(str(files("peercompute") / "web"))
    script = Path(__file__).with_name("case_refresh_order_vm.cjs")
    done = subprocess.run(
        [node, str(script), str(web_dir)],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, f"stdout:\n{done.stdout}\nstderr:\n{done.stderr}"


def test_optional_browser_error_classification():
    assert classify_browser_exit(78, "OPTIONAL_DEP_MISSING:playwright\n") == "playwright"
    assert classify_browser_exit(78, "OPTIONAL_DEP_MISSING:chromium\r\n") == "chromium"
    assert classify_browser_exit(78, "noise\nOPTIONAL_DEP_MISSING:playwright\n") == "playwright"

    assert classify_browser_exit(1, "OPTIONAL_DEP_MISSING:playwright\n") is None
    assert classify_browser_exit(1, "AssertionError [ERR_ASSERTION]: expected 1 to equal 2\n") is None
    assert classify_browser_exit(78, "") is None
    assert classify_browser_exit(78, "Error: unrelated\n") is None
    assert classify_browser_exit(78, "OPTIONAL_DEP_MISSING:unknown\n") is None
    assert classify_browser_exit(78, "OPTIONAL_DEP_MISSING:playwright extra\n") is None
    assert classify_browser_exit(78, "prefix OPTIONAL_DEP_MISSING:chromium\n") is None
    assert classify_browser_exit(0, "OPTIONAL_DEP_MISSING:playwright\n") is None
    assert classify_browser_exit(
        78,
        "OPTIONAL_DEP_MISSING:playwright\nOPTIONAL_DEP_MISSING:chromium\n",
    ) is None


@pytest.mark.parametrize("page", ["console.html", "hall.html"])
def test_page_scripts_no_global_collision(page: str):
    web = files("peercompute") / "web"
    scripts = re.findall(r"/static/([\w-]+\.js)", (web / page).read_text(encoding="utf-8"))
    names = [
        name
        for script in scripts
        for name in re.findall(
            r"^(?:const|let|class|function|async function) +(\w+)",
            (web / script).read_text(encoding="utf-8"),
            re.M,
        )
    ]
    assert "case.js" in scripts and sorted(names) == sorted(set(names))


def test_case_refresh_order_browser():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    web_dir = Path(str(files("peercompute") / "web"))
    script = Path(__file__).with_name("case_refresh_order_browser.cjs")
    done = subprocess.run(
        [node, str(script), str(web_dir)],
        capture_output=True,
        encoding="utf-8",
        timeout=90,
        env=os.environ.copy(),
    )
    missing_dep = classify_browser_exit(done.returncode, done.stderr)
    if missing_dep:
        pytest.skip(f"optional browser dependency missing: {missing_dep}")
    assert done.returncode == 0, f"stdout:\n{done.stdout}\nstderr:\n{done.stderr}"
