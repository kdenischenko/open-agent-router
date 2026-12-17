"""Executor launch: a blocking process in a worker thread."""

from __future__ import annotations

import calendar
import contextlib
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Protocol

from agent_router.activity import ACTIVITY_SAMPLE_S, ActivitySampler, cpu_reader_for, newest_mtime
from agent_router.liveness import Liveness
from agent_router.winjob import (
    CREATE_SUSPENDED,
    JobQueryError,
    WindowsJob,
    create_job,
    resume_process,
)

SHIM_SUFFIXES = (".cmd", ".bat")
_SHIM_SAFE = frozenset(" ._:/\\=@+-")
_TRUNCATED_MARK = b"\n[agent-router: output truncated]\n"
# Two queries at launch (image and creation time), tree termination, waits,
# two rounds of reader joins, and one stdin join.
STOP_BUDGET_S = 50.0
PROC_START_TOLERANCE_S = 1.0
_POLL_S = 0.05
QUERY_WAIT_S = 5.0
KILL_WAIT_S = 5.0
_READER_WAIT_S = 5.0
_LINE_BUFFER_MAX = 2**20
_LINE_BUFFER_HEAD = 64  # bytes of a dropped line kept to tell whether it was a JSON event
_MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}


@dataclass(frozen=True)
class Invocation:
    argv: tuple[str, ...]
    stdin_text: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int | None
    stdout_path: Path
    stderr_path: Path
    duration_s: float
    timed_out: bool = False
    idle: bool = False  # stopped on silence: no output for idle_timeout_s (implies timed_out)
    cancelled: bool = False
    truncated: bool = False
    forced_after_final: bool = False
    survived: bool = False  # process did not exit after the tree was stopped
    last_signal: str | None = None  # the sign of life seen last: output, cpu, or files
    last_signal_age_s: float | None = None  # how long ago that sign of life was


@dataclass(frozen=True)
class ResolvedExecutable:
    path: Path | None
    is_shim: bool  # a .cmd or .bat shim: cmd.exe parses its arguments


class ProcessQueryError(Exception):
    """Process query failed: no answer, or a malformed one (this is not "no such process")."""


class ShimUnsafeArgs(Exception):
    """A .cmd/.bat shim argument has characters the command interpreter would parse."""


def is_shim(path: str | Path) -> bool:
    return Path(str(path)).suffix.lower() in SHIM_SUFFIXES


def resolve_executable(name_or_path: str) -> ResolvedExecutable:
    """Resolve a PATH name or path to the real file; None if it does not exist."""
    found: str | None
    candidate = Path(name_or_path).expanduser()
    candidate_text = str(candidate)
    if candidate.is_absolute() or os.sep in candidate_text or "/" in candidate_text:
        found = candidate_text if candidate.is_file() else shutil.which(candidate_text)
    else:
        found = shutil.which(candidate_text)
    if found is None:
        return ResolvedExecutable(None, False)
    path = Path(os.path.abspath(found))  # Popen would resolve a relative path from the job's cwd
    return ResolvedExecutable(path, is_shim(path))


def check_shim_args(argv: Sequence[str]) -> None:
    """For a .cmd/.bat shim, argv[1:] allows only letters, digits, space, and . _ : / \\ = @ + -."""
    if not argv or not is_shim(argv[0]):
        return
    for arg in argv[1:]:
        for char in arg:
            if not (char.isalnum() or char in _SHIM_SAFE):
                raise ShimUnsafeArgs(
                    f"shim argument contains an unsafe character {char!r}: launch rejected"
                )


def _run_quiet(
    argv: Sequence[str], timeout: float = 30, env: Mapping[str, str] | None = None
) -> str | None:
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.decode("utf-8", "replace")


def _group_alive(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid: int) -> None:
    """Terminate the process tree: taskkill /T /F on Windows; killpg with SIGTERM then SIGKILL."""
    if sys.platform == "win32":
        _run_quiet(["taskkill", "/PID", str(int(pid)), "/T", "/F"], timeout=KILL_WAIT_S)
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGTERM)
    deadline = time.monotonic() + KILL_WAIT_S
    while time.monotonic() < deadline and _group_alive(pid):
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)  # our own child: reap the zombie
        time.sleep(_POLL_S)
    if _group_alive(pid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)


def _survived(pid: int, parent_alive: bool, job: WindowsJob | None = None) -> bool:
    """Whether the process outlived the stop; on POSIX, finishes a live group whose parent died."""
    if parent_alive:
        return True
    if job is not None:
        return _job_alive(job)
    if sys.platform == "win32":
        return False  # children of a dead parent are not visible on Windows
    if not _group_alive(pid):
        return False
    kill_tree(pid)
    return _group_alive(pid)


def _job_alive(job: WindowsJob) -> bool:
    """Whether the job still holds a process after the stop; an unreadable list counts as alive."""
    deadline = time.monotonic() + KILL_WAIT_S
    while True:
        try:
            alive = bool(job.pids())
        except JobQueryError:
            return True
        if not alive:
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(_POLL_S)


def _run_query(
    argv: Sequence[str], timeout: float, env: Mapping[str, str] | None = None
) -> tuple[int, str, str]:
    """Query exit code, stdout, and stderr; launch failure or timeout → ProcessQueryError."""
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcessQueryError(f"process query failed: {exc}") from exc
    return (
        done.returncode,
        done.stdout.decode("utf-8", "replace"),
        (done.stderr or b"").decode("utf-8", "replace"),
    )


def process_image(pid: int) -> str | None:
    """Image name of a live process; None if absent; query failure → ProcessQueryError."""
    if sys.platform == "win32":
        code, out, _err = _run_query(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/NH", "/FO", "CSV"],
            timeout=QUERY_WAIT_S,
        )
        if code != 0:
            raise ProcessQueryError(f"process query exited with code {code}")
        for line in out.splitlines():
            parts = [part.strip('"') for part in line.strip().split('","')]
            if len(parts) >= 2 and parts[1] == str(int(pid)):
                return parts[0] or None
        return None
    # A valid screen size keeps procps from warning about a bogus size on stderr, and the
    # wide value keeps long macOS command names from being truncated
    env = dict(os.environ, LINES="24", COLUMNS="4096")
    code, out, err = _run_query(
        ["ps", "-p", str(int(pid)), "-o", "stat=,comm="], timeout=QUERY_WAIT_S, env=env
    )
    if code == 1 and not out and not err.strip():
        return None  # PID not found; text in stderr means ps itself failed
    if code != 0:
        raise ProcessQueryError(f"process query exited with code {code}")
    parts = out.split(maxsplit=1)
    if len(parts) != 2 or parts[0].startswith("Z"):
        return None
    return parts[1].strip() or None


def _filetime_to_epoch(low: int, high: int) -> float:
    return ((high << 32) | low) / 1e7 - 11644473600


def process_started(pid: int) -> float | None:
    """Creation time of a live process in epoch seconds; None if unavailable."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            get_times = kernel32.GetProcessTimes
            filetime_pointer = ctypes.POINTER(wintypes.FILETIME)
            get_times.argtypes = [
                wintypes.HANDLE,
                filetime_pointer,
                filetime_pointer,
                filetime_pointer,
                filetime_pointer,
            ]
            get_times.restype = wintypes.BOOL
            get_exit_code = kernel32.GetExitCodeProcess
            get_exit_code.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            get_exit_code.restype = wintypes.BOOL
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL
            handle = open_process(0x1000, False, int(pid))
            if not handle:
                return None
            try:
                exit_code = wintypes.DWORD()
                if not get_exit_code(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
                    return None
                creation = wintypes.FILETIME()
                exit_time = wintypes.FILETIME()
                kernel_time = wintypes.FILETIME()
                user_time = wintypes.FILETIME()
                if not get_times(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_time),
                    ctypes.byref(kernel_time),
                    ctypes.byref(user_time),
                ):
                    return None
                return _filetime_to_epoch(creation.dwLowDateTime, creation.dwHighDateTime)
            finally:
                close_handle(handle)
        except (OSError, ValueError, OverflowError, ctypes.ArgumentError):
            return None
    # ps prints time in the TZ zone: UTC0 drops the local zone and daylight-saving shifts
    env = dict(os.environ, LC_ALL="C", TZ="UTC0")
    out = _run_quiet(["ps", "-p", str(int(pid)), "-o", "lstart="], timeout=QUERY_WAIT_S, env=env)
    parts = (out or "").split()
    if len(parts) != 5 or parts[1] not in _MONTHS:
        return None
    try:
        hour, minute, second = (int(part) for part in parts[3].split(":"))
        return calendar.timegm(
            (int(parts[4]), _MONTHS[parts[1]], int(parts[2]), hour, minute, second)
        )
    except (OSError, OverflowError, ValueError):
        return None


class Runner(Protocol):
    id: str

    def run(
        self,
        inv: Invocation,
        cwd: Path,
        timeout_s: float,
        log_dir: Path,
        cancel: threading.Event,
        is_final_line: Callable[[str], bool] | None = None,
        is_progress_line: Callable[[str], bool] | None = None,
        exit_grace_s: float = 60,
        on_start: Callable[[int], None] | None = None,
        idle_timeout_s: float | None = None,
        quiet_while_working: bool = False,
        on_liveness: Callable[[Liveness], None] | None = None,
        on_spawn: Callable[[int, str], None] | None = None,
    ) -> ProcessResult: ...


class _Pump(threading.Thread):
    """Pump a process stream into a file; past the limit it truncates but drains the pipe."""

    def __init__(
        self,
        stream: IO[bytes],
        path: Path,
        limit: int,
        on_line: Callable[[str], None] | None = None,
        on_activity: Callable[[], None] | None = None,
        is_progress_line: Callable[[str], bool] | None = None,
    ) -> None:
        super().__init__(daemon=True, name=f"runner-pump-{path.name}")
        self._stream = stream
        self._path = path
        self._limit = limit
        self._on_line = on_line
        self._on_activity = on_activity
        self._is_progress_line = is_progress_line
        self._stop_event = threading.Event()
        self.truncated = False

    def stop(self) -> None:
        self._stop_event.set()

    def _read(self) -> bytes:
        if sys.platform == "win32" or not hasattr(self._stream, "fileno"):
            return self._stream.read1(65536)  # type: ignore[attr-defined]
        # Closing a POSIX descriptor does not wake a read already blocked in another thread.
        while not self._stop_event.is_set():
            readable, _, _ = select.select([self._stream], [], [], _POLL_S)
            if readable:
                return self._stream.read1(65536)  # type: ignore[attr-defined]
        return b""

    def run(self) -> None:
        written = 0
        pending = b""
        # an overlong line is dropped up to its newline; its tail must not pass for a new line
        discarding = False
        line_activity = self._on_activity is not None and self._is_progress_line is not None

        def handle_line(raw: bytes) -> bool:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if self._on_line is not None:
                self._on_line(line)
            return line_activity and self._is_progress_line(line)

        def fragment_is_progress(fragment: bytes) -> bool:
            # an unterminated JSON event waits for its newline to be judged; other output is
            # progress right away, so a harness printing without newlines stays alive
            return line_activity and not fragment.lstrip().startswith(b"{")

        with contextlib.suppress(OSError, ValueError), self._path.open("wb", buffering=0) as out:
            while True:
                chunk = self._read()
                if not chunk:
                    break
                if self._on_activity is not None and self._is_progress_line is None:
                    self._on_activity()  # a drained pipe is still a live harness
                if not self.truncated:
                    room = self._limit - written
                    if len(chunk) > room:
                        out.write(chunk[:room])
                        out.write(_TRUNCATED_MARK)
                        self.truncated = True
                    else:
                        out.write(chunk)
                        written += len(chunk)
                if self._on_line is None and not line_activity:
                    continue
                progress = False
                if discarding:
                    _, newline, chunk = chunk.partition(b"\n")
                    if not newline:
                        progress = fragment_is_progress(pending)
                        chunk = b""
                    else:
                        pending = b""
                    discarding = not newline
                if not discarding:
                    data = pending + chunk
                    *lines, rest = data.split(b"\n")
                    for line in lines:
                        progress = handle_line(line) or progress
                    if len(rest) > _LINE_BUFFER_MAX:
                        discarding = True
                        rest = rest[:_LINE_BUFFER_HEAD]
                    elif rest:
                        progress = progress or fragment_is_progress(rest)
                    pending = rest
                if progress:
                    self._on_activity()  # type: ignore[misc]
            tracking = self._on_line is not None or line_activity
            if tracking and pending and not discarding and handle_line(pending):
                self._on_activity()  # type: ignore[misc]
        with contextlib.suppress(OSError, ValueError):
            self._stream.close()


def _feed(stream: IO[bytes], text: str, stop: threading.Event | None = None) -> None:
    """Write the prompt to the process stdin and close the stream right away."""
    with contextlib.suppress(OSError, ValueError):
        if stop is None or sys.platform == "win32" or not hasattr(stream, "fileno"):
            stream.write(text.encode("utf-8"))
        else:
            remaining = text.encode("utf-8")
            os.set_blocking(stream.fileno(), False)
            while remaining and not stop.is_set():
                _, writable, _ = select.select([], [stream], [], _POLL_S)
                if not writable:
                    continue
                try:
                    written = os.write(stream.fileno(), remaining)
                except BlockingIOError:
                    continue
                remaining = remaining[written:]
    with contextlib.suppress(OSError, ValueError):
        stream.close()


def _close_pipe(stream: IO[bytes]) -> None:
    """Close the underlying pipe without flushing or waiting for its buffered wrapper."""
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        with contextlib.suppress(OSError, ValueError, AttributeError):
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            cancel_io_ex = kernel32.CancelIoEx
            cancel_io_ex.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
            cancel_io_ex.restype = wintypes.BOOL
            cancel_io_ex(msvcrt.get_osfhandle(stream.fileno()), None)
    raw = getattr(stream, "raw", stream)
    with contextlib.suppress(OSError, ValueError):
        raw.close()


def _close_process_pipes(
    proc: subprocess.Popen[bytes],
    out_pump: _Pump | None,
    err_pump: _Pump | None,
    stdin_feeder: threading.Thread | None,
    stdin_stop: threading.Event,
) -> None:
    for pump in (out_pump, err_pump):
        if pump is not None:
            pump.stop()
    stdin_stop.set()
    for stream in (proc.stdout, proc.stderr, proc.stdin):
        if stream is not None:
            _close_pipe(stream)
    for thread in (out_pump, err_pump, stdin_feeder):
        if thread is not None and thread.ident is not None:
            thread.join(_READER_WAIT_S)


class LocalRunner:
    """A process on this machine: no shell, stdin closed, output to files in the job directory."""

    id = "local"
    max_stream_bytes = 20 * 2**20

    def run(
        self,
        inv: Invocation,
        cwd: Path,
        timeout_s: float,
        log_dir: Path,
        cancel: threading.Event,
        is_final_line: Callable[[str], bool] | None = None,
        is_progress_line: Callable[[str], bool] | None = None,
        exit_grace_s: float = 60,
        on_start: Callable[[int], None] | None = None,
        idle_timeout_s: float | None = None,
        quiet_while_working: bool = False,
        on_liveness: Callable[[Liveness], None] | None = None,
        on_spawn: Callable[[int, str], None] | None = None,
    ) -> ProcessResult:
        check_shim_args(inv.argv)
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = log_dir / "stdout.log"
        stderr_path = log_dir / "stderr.log"
        started = time.monotonic()
        if cancel.is_set():
            stdout_path.write_bytes(b"")
            stderr_path.write_bytes(b"")
            return ProcessResult(
                exit_code=None,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                duration_s=time.monotonic() - started,
                cancelled=True,
            )
        env = dict(os.environ)
        env["NO_COLOR"] = "1"
        # opencode run takes the project directory from PWD, not from the process cwd; the
        # gateway's inherited PWD would send the job record where the gateway started
        env["PWD"] = str(cwd)
        env.update(inv.env)
        options: dict[str, object] = {}
        if sys.platform == "win32":
            options["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            )
        else:
            options["start_new_session"] = True  # its own group: the whole tree terminates

        final_at: list[float] = []

        def on_line(line: str) -> None:
            if not final_at and is_final_line is not None and is_final_line(line):
                final_at.append(time.monotonic())

        job = create_job()  # one job per attempt: everything the harness starts stops with it
        suspended = job is not None and sys.platform == "win32"
        if suspended:
            # The main thread cannot start children before it is assigned to the job
            options["creationflags"] = int(options["creationflags"]) | CREATE_SUSPENDED
        try:
            proc = subprocess.Popen(  # no shell, arguments passed as a list
                list(inv.argv),
                cwd=str(cwd),
                env=env,
                stdin=subprocess.PIPE if inv.stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                **options,  # type: ignore[arg-type]
            )
        except BaseException:  # the launch failed: the job holds no process, its handle is closed
            if job is not None:
                job.close()
            raise
        out_pump: _Pump | None = None
        err_pump: _Pump | None = None
        stdin_feeder: threading.Thread | None = None
        stdin_stop = threading.Event()
        try:
            if job is not None and not job.assign(proc.pid):
                job.close()  # the tree stays outside the job: the taskkill fallback applies
                job = None
            if on_spawn is not None:
                containment = "posix_group"
                if sys.platform == "win32":
                    containment = "windows_job" if job is not None else "uncontained"
                on_spawn(proc.pid, containment)
            if suspended:
                resume_process(proc.pid)
            launched = time.monotonic()
            assert proc.stdout is not None and proc.stderr is not None
            liveness = Liveness(
                started, max(0.0, float(timeout_s)), idle_timeout_s, launched=launched
            )
            if on_liveness is not None:
                # the dispatcher watches the attempt's signs of life while it runs
                on_liveness(liveness)
            if on_start is not None:
                on_start(proc.pid)

            def on_activity() -> None:
                liveness.touch(time.monotonic())

            out_pump = _Pump(
                proc.stdout,
                stdout_path,
                self.max_stream_bytes,
                on_line if is_final_line is not None else None,
                on_activity,
                is_progress_line,
            )
            err_pump = _Pump(
                proc.stderr, stderr_path, self.max_stream_bytes, on_activity=on_activity
            )
            out_pump.start()
            err_pump.start()
            if inv.stdin_text is not None:
                assert proc.stdin is not None
                stdin_feeder = threading.Thread(
                    target=_feed,
                    args=(proc.stdin, inv.stdin_text, stdin_stop),
                    daemon=True,
                    name="runner-stdin",
                )
                stdin_feeder.start()

            timed_out = cancelled = forced = idle = False
            sampler = self._sampler(cwd, log_dir, job, proc.pid, quiet_while_working)
            next_sample = time.monotonic() + ACTIVITY_SAMPLE_S
            while proc.poll() is None:
                now = time.monotonic()
                if sampler is not None and now >= next_sample:
                    next_sample = now + ACTIVITY_SAMPLE_S
                    signal = sampler.sample(now)
                    if signal is not None:
                        liveness.touch(now, signal)
                verdict = liveness.verdict(now)
                if cancel.is_set():
                    cancelled = True
                elif verdict == "hard":
                    timed_out = True
                elif final_at and now - final_at[0] >= exit_grace_s:
                    forced = True  # known harness hang after the final line
                elif verdict == "idle" and not final_at:
                    # after the final line only exit_grace_s decides how long to wait
                    timed_out = idle = True
                if cancelled or timed_out or forced:
                    self._kill(proc, job)
                    break
                time.sleep(_POLL_S)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=KILL_WAIT_S)
            if job is not None:
                job.terminate()  # a descendant that outlived the harness stops with the attempt
            out_pump.join(_READER_WAIT_S)
            err_pump.join(_READER_WAIT_S)
            if (
                out_pump.is_alive()
                or err_pump.is_alive()
                or (stdin_feeder is not None and stdin_feeder.is_alive())
            ):
                # A descendant can hold the inherited ends open; the parent's ends must close
                # before the reader and feeder threads can release their log files.
                _close_process_pipes(proc, out_pump, err_pump, stdin_feeder, stdin_stop)
            parent_alive = proc.poll() is None
            survived = _survived(proc.pid, parent_alive, job)
            exit_code = None if parent_alive else proc.returncode
            if forced and not parent_alive:
                exit_code = 0
            last_signal_at = liveness.last_signal_at
            return ProcessResult(
                exit_code=exit_code,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                duration_s=time.monotonic() - started,
                timed_out=timed_out,
                idle=idle,
                cancelled=cancelled,
                truncated=out_pump.truncated or err_pump.truncated,
                forced_after_final=forced,
                survived=survived,
                last_signal=liveness.last_signal,
                last_signal_age_s=None
                if last_signal_at is None
                else max(0.0, time.monotonic() - last_signal_at),
            )
        except BaseException:  # after cleanup the exception propagates
            with contextlib.suppress(Exception):
                self._kill(proc, job)
            with contextlib.suppress(Exception):
                proc.wait(timeout=KILL_WAIT_S)
            _close_process_pipes(proc, out_pump, err_pump, stdin_feeder, stdin_stop)
            raise
        finally:
            if job is not None:
                job.close()

    @staticmethod
    def _sampler(
        cwd: Path,
        log_dir: Path,
        job: WindowsJob | None,
        pid: int,
        quiet_while_working: bool,
    ) -> ActivitySampler | None:
        """The sampler of the extra signs of life; None when the adapter does not want them.

        Only a harness that stays quiet while it works needs them: a streaming harness
        already proves its life with every line of output.
        """
        if not quiet_while_working:
            return None
        cpu_reader = cpu_reader_for(job, pid)

        def mtime_reader() -> float | None:
            return newest_mtime(cwd, log_dir)

        return ActivitySampler(cwd, cpu_reader=cpu_reader, mtime_reader=mtime_reader)

    @staticmethod
    def _kill(proc: subprocess.Popen[bytes], job: WindowsJob | None = None) -> None:
        if job is not None:
            job.terminate()
            return
        if sys.platform == "win32":
            kill_tree(proc.pid)
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=KILL_WAIT_S)
        # the parent may have exited on SIGTERM while other processes in the group did not
        if proc.poll() is None or _group_alive(proc.pid):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
