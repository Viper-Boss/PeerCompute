"""Seller console idle status UI tests (VM, optional-dep classifier, namespace, optional browser)."""

import re
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest


def classify_optional_browser_exit(returncode: int, stderr: str) -> str | None:
    """Return a skip reason only for explicit exit-78 optional browser dependency markers."""
    if returncode != 78:
        return None
    lines = {line.strip() for line in stderr.splitlines()}
    if "OPTIONAL_DEP_MISSING:playwright" in lines:
        return "playwright is not installed (optional browser test skipped)"
    if "OPTIONAL_DEP_MISSING:chromium" in lines:
        return "chromium browser binary is not installed (optional browser test skipped)"
    return None


def test_idle_status_ui_vm():
    script = Path(__file__).with_name("idle_status_ui_vm.cjs")
    done = subprocess.run(
        [shutil.which("node"), str(script), str(files("peercompute") / "web")],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr


def test_optional_dep_classifier():
    pw = classify_optional_browser_exit(78, "OPTIONAL_DEP_MISSING:playwright\n")
    assert pw is not None and "playwright" in pw
    cr = classify_optional_browser_exit(78, "OPTIONAL_DEP_MISSING:chromium\n")
    assert cr is not None and "chromium" in cr
    assert classify_optional_browser_exit(78, "") is None
    assert classify_optional_browser_exit(78, "OPTIONAL_DEP_MISSING:other\n") is None
    assert classify_optional_browser_exit(1, "OPTIONAL_DEP_MISSING:playwright\n") is None
    assert classify_optional_browser_exit(1, "OPTIONAL_DEP_MISSING:chromium\n") is None
    assert classify_optional_browser_exit(0, "OPTIONAL_DEP_MISSING:playwright\n") is None


def test_no_two_scripts_of_the_console_use_the_same_name():
    """Scripts loaded by console.html share one global scope."""
    web = files("peercompute") / "web"
    scripts = re.findall(r"/static/([\w-]+\.js)", (web / "console.html").read_text(encoding="utf-8"))
    names = [
        name
        for script in scripts
        for name in re.findall(
            r"^(?:const|let|class|function|async function) +(\w+)",
            (web / script).read_text(encoding="utf-8"),
            re.M,
        )
    ]
    assert "console.js" in scripts and sorted(names) == sorted(set(names))


def test_idle_status_ui_browser():
    script = Path(__file__).with_name("idle_status_ui_browser.cjs")
    done = subprocess.run(
        [shutil.which("node"), str(script), str(files("peercompute") / "web")],
        capture_output=True,
        encoding="utf-8",
        timeout=120,
    )
    skip_reason = classify_optional_browser_exit(done.returncode, done.stderr)
    if skip_reason is not None:
        pytest.skip(skip_reason)
    assert done.returncode == 0, done.stderr
