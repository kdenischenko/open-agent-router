"""Process handoff for a drained gateway: wait for the old PID and start its replacement."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

_WAIT_TIMEOUT = 0x00000102
_SYNCHRONIZE = 0x00100000
_ERROR_ACCESS_DENIED = 5


def start_process(
    command: Sequence[str],
    *,
    home: Path,
    platform: str = sys.platform,
    popen: Callable[..., object] = subprocess.Popen,
) -> None:
    """Start a detached replacement with the gateway home in its environment and cwd."""
    environment = os.environ.copy()
    environment["AGENT_ROUTER_HOME"] = str(home)
    options = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": environment,
        "cwd": str(home),
        "close_fds": True,
    }
    if platform == "win32":
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
        try:
            popen(list(command), creationflags=flags, **options)
        except OSError:
            # a job that forbids breakaway refuses the flag; the detached process still starts
            popen(list(command), creationflags=flags & ~CREATE_BREAKAWAY_FROM_JOB, **options)
        return
    popen(list(command), start_new_session=True, **options)


def _process_alive(pid: int, platform: str = sys.platform) -> bool:
    if platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        if platform == "linux":
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
            except FileNotFoundError:
                return False
            except OSError:
                return True
            return stat.rpartition(")")[2].split()[0] != "Z"
        return True

    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.restype = ctypes.c_void_p
    handle = open_process(_SYNCHRONIZE, False, pid)
    if not handle:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        return kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0) == _WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


class RestartError(RuntimeError):
    """The old gateway did not finish its process handoff."""


def wait_for_exit(
    pid: int,
    *,
    timeout_s: float | None = None,
    alive: Callable[[int], bool] = _process_alive,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Return after the old process dies so its OS lock is released before the new start."""
    deadline = None if timeout_s is None else monotonic() + timeout_s
    while alive(pid):
        if deadline is None:
            sleep(0.1)
            continue
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RestartError(f"old gateway process {pid} did not exit")
        sleep(min(0.1, remaining))
