"""Update a uv tool install of the gateway to the latest release on PyPI."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from agent_router import __version__

PACKAGE = "open-agent-router"
PYPI_URL = f"https://pypi.org/pypi/{PACKAGE}/json"
# set on the gateway started after an update, so a failed install cannot loop
SKIP_ENV = "AGENT_ROUTER_SKIP_UPDATE"
CHECK_TIMEOUT_S = 5.0
_RELEASE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")

_CREATE_NEW_PROCESS_GROUP = 0x00000200
_DETACHED_PROCESS = 0x00000008
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

Fetch = Callable[[str, float], bytes]
Run = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class UpdateError(Exception):
    """The update could not be checked or applied."""


@dataclass(frozen=True)
class Update:
    """A newer release and the uv tool install it replaces."""

    current: str
    latest: str
    uv: str
    bin_dir: Path

    @property
    def requirement(self) -> str:
        return f"{PACKAGE}=={self.latest}"


def _fetch(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https URL
        return response.read()


def _run(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - uv from PATH with fixed arguments
        list(args), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600
    )


def _release(version: str) -> tuple[int, int, int] | None:
    match = _RELEASE.match(version.strip())
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def is_newer(latest: str, current: str) -> bool:
    """True when both are plain X.Y.Z releases and latest is greater."""
    latest_release = _release(latest)
    current_release = _release(current)
    if latest_release is None or current_release is None:
        return False
    return latest_release > current_release


def latest_version(fetch: Fetch = _fetch, timeout: float = CHECK_TIMEOUT_S) -> str:
    """The newest release on PyPI."""
    try:
        payload = json.loads(fetch(PYPI_URL, timeout))
        version = payload["info"]["version"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UpdateError(f"failed to read the latest version from PyPI: {exc}") from exc
    if not isinstance(version, str):
        raise UpdateError("failed to read the latest version from PyPI: no version string")
    return version


def _uv_dir(uv: str, run: Run, *extra: str) -> Path:
    try:
        result = run([uv, "tool", "dir", *extra])
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"failed to run uv: {exc}") from exc
    if result.returncode != 0 or not result.stdout.strip():
        raise UpdateError(f"uv tool dir failed: {result.stderr.strip() or result.returncode}")
    return Path(result.stdout.strip().splitlines()[-1])


def check(
    *,
    current: str = __version__,
    prefix: str = sys.prefix,
    fetch: Fetch = _fetch,
    run: Run = _run,
    which: Callable[[str], str | None] = shutil.which,
) -> Update | None:
    """The update to apply, or None when this install is already the latest release."""
    if _release(current) is None:
        raise UpdateError(f"version {current} is not a release: update this install by hand")
    uv = which("uv")
    if uv is None:
        raise UpdateError("uv is not on PATH: the gateway updates itself only as a uv tool")
    tool_dir = _uv_dir(uv, run)
    if Path(prefix).resolve().parent != tool_dir.resolve():
        raise UpdateError(
            f"not installed with uv tool install (prefix {prefix}): update this install by hand"
        )
    latest = latest_version(fetch)
    if not is_newer(latest, current):
        return None
    return Update(current=current, latest=latest, uv=uv, bin_dir=_uv_dir(uv, run, "--bin"))


def _exe(update: Update) -> Path:
    name = "agent-router.exe" if os.name == "nt" else "agent-router"
    return update.bin_dir / name


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def windows_script(
    update: Update, pid: int, relaunch: Sequence[str] | None, log_path: Path | None = None
) -> str:
    """PowerShell that waits for pid to exit, installs the release and starts relaunch."""
    output = "Write-Output"
    if log_path is not None:
        output = (
            "ForEach-Object { "
            f'Add-Content -LiteralPath {_ps_quote(str(log_path))} -Encoding UTF8 -Value "$_"; '
            "Write-Output $_ }"
        )
    lines = [
        f"Wait-Process -Id {pid} -ErrorAction SilentlyContinue",
        f"Write-Output 'installing {update.requirement}' | {output}",
        f"& {_ps_quote(update.uv)} tool install {_ps_quote(update.requirement)} 2>&1 | {output}",
    ]
    if relaunch is not None:
        args = " ".join(_ps_quote(arg) for arg in relaunch)
        lines += [
            f"$env:{SKIP_ENV} = '1'",
            f"& {_ps_quote(str(_exe(update)))} {args}",
        ]
    return "; ".join(lines)


def apply(
    update: Update,
    relaunch: Sequence[str] | None,
    *,
    log_path: Path | None = None,
    popen: Callable[..., object] = subprocess.Popen,
    run: Run = _run,
    execv: Callable[[str, Sequence[str]], object] = os.execv,
) -> None:
    """Install the release and start `agent-router <relaunch>` on it.

    Windows keeps agent-router.exe locked while it runs, so a detached PowerShell does the
    install after this process exits; the caller must exit promptly. Elsewhere the install
    runs now and the process replaces itself with the new version.
    """
    if os.name == "nt":
        script = windows_script(update, os.getpid(), relaunch, log_path)
        flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP | _CREATE_BREAKAWAY_FROM_JOB
        command = ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]
        try:
            popen(command, stdin=subprocess.DEVNULL, creationflags=flags)
        except OSError:
            # a job that forbids breakaway refuses the flag; the helper then lives in that job
            flags &= ~_CREATE_BREAKAWAY_FROM_JOB
            popen(command, stdin=subprocess.DEVNULL, creationflags=flags)
        return
    try:
        result = run([update.uv, "tool", "install", update.requirement])
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"failed to run uv: {exc}") from exc
    if result.returncode != 0:
        raise UpdateError(f"uv tool install failed: {result.stderr.strip() or result.returncode}")
    if relaunch is not None:
        os.environ[SKIP_ENV] = "1"
        exe = str(_exe(update))
        execv(exe, [exe, *relaunch])
