"""Start and stop helper programs the same way on every system, without leaving children behind."""

import os
import signal
import subprocess

WINDOWS = os.name == "nt"


def spawn(command: list, **options) -> subprocess.Popen:
    """In a group of its own, so that it can be asked to stop without also stopping the caller."""
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
    return subprocess.Popen(command, **group, **options)


def stop(process: subprocess.Popen, grace: float = 15) -> bool:
    """Ask a spawned program to stop; after `grace` seconds kill it with its children. True if it obeyed.

    It is asked a second time after two thirds of that: Python drops an interrupt that arrives at certain moments
    of an import ("Exception ignored in ... _get_module_lock"), so a program that has just started may miss it.
    """
    if process.poll() is not None:
        return True
    for wait in (grace * 2 / 3, grace / 3):
        try:
            # Windows cannot send SIGINT to a group; Ctrl+Break is its equivalent there.
            process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGINT)
            process.wait(wait)
            return True
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            break
    kill_tree(process)
    return False


def kill_tree(process: subprocess.Popen) -> None:
    if WINDOWS:
        taskkill = os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe")
        subprocess.run([taskkill, "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(10)


def interrupt_on_termination() -> None:
    """Treat a request to terminate like Ctrl+C, so that every `finally` runs.

    A script starts its background jobs with Ctrl+C ignored, and whatever these start inherits that. Passing the
    request on as Ctrl+C would then do nothing at all, and `stop` would have to kill every program.
    """
    if not WINDOWS and signal.getsignal(signal.SIGINT) == signal.SIG_IGN and os.getsid(0) == os.getpid():
        signal.signal(signal.SIGINT, signal.default_int_handler)  # started by `spawn`: only `stop` sends this one

    def end(*_):
        if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
            raise KeyboardInterrupt
        signal.raise_signal(signal.SIGINT)

    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), end)
