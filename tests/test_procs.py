"""Ending a program from outside, also one that a script started in the background."""

import os
import signal
import subprocess
import sys

import pytest

from peercompute.procs import spawn, stop

PROGRAM = """
import signal, sys, time
from peercompute.procs import interrupt_on_termination
if sys.argv[1] == "background":
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # as a shell does for `program &` in a script
interrupt_on_termination()
try:
    print("ready", flush=True)
    time.sleep(60)
except KeyboardInterrupt:
    print("asked to end", flush=True)
finally:
    print("cleaned up", flush=True)
"""


@pytest.mark.skipif(os.name == "nt", reason="Windows has no request to terminate that a program could answer")
@pytest.mark.parametrize("started", ["foreground", "background"])
def test_a_request_to_terminate_runs_the_cleaning_up(started):
    program = subprocess.Popen([sys.executable, "-c", PROGRAM, started], stdout=subprocess.PIPE, text=True)
    try:
        assert program.stdout.readline() == "ready\n"
        program.send_signal(signal.SIGTERM)
        assert program.communicate(timeout=20)[0] == "asked to end\ncleaned up\n" and program.returncode == 0
    finally:
        program.kill()


@pytest.mark.skipif(os.name == "nt", reason="Windows starts and stops groups in another way")
def test_what_a_background_program_starts_can_be_stopped_too():
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        program = spawn([sys.executable, "-c", PROGRAM, "foreground"], stdout=subprocess.PIPE, text=True)
    finally:
        signal.signal(signal.SIGINT, before)
    assert program.stdout.readline() == "ready\n"
    assert stop(program), "it had to be killed"
    assert program.stdout.read() == "asked to end\ncleaned up\n"
