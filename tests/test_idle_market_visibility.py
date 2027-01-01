"""Seller console market listing visibility tests (VM, optional-dep classifier, optional browser)."""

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


def test_idle_market_visibility_vm():
    script = Path(__file__).with_name("idle_market_visibility_vm.cjs")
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


def test_idle_market_visibility_browser():
    script = Path(__file__).with_name("idle_market_visibility_browser.cjs")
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
