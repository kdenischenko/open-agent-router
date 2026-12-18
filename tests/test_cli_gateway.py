"""Command-line interface for Windows gateway autostart."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from agent_router import autostart, cli, cli_gateway
from test_autostart import _TASK_NOT_FOUND, _done, _query_result

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows Task Scheduler is required"
)


class Scheduler:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.registered = False
        self.fail_create = False
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, Path.cwd())
        if "/Create" in argv:
            if self.fail_create:
                return _done(argv, 1, b"task scheduler unavailable")
            self.registered = True
            return _done(argv)
        if "/Query" in argv:
            assert "/HRESULT" in argv
            if not self.registered:
                return _done(argv, _TASK_NOT_FOUND, b"not found")
            return _query_result(argv, self.home)
        assert "/Delete" in argv
        self.registered = False
        return _done(argv)


@pytest.fixture
def executable(tmp_path: Path) -> Path:
    path = tmp_path / "bin" / "agent-router.exe"
    path.parent.mkdir()
    path.touch()
    return path


@pytest.fixture
def scheduler(home: Path) -> Scheduler:
    return Scheduler(home)


@pytest.fixture(autouse=True)
def isolated_home(
    home: Path,
    executable: Path,
    scheduler: Scheduler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home.mkdir()
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.setenv("USERDOMAIN", "TESTDOMAIN")
    monkeypatch.setenv("USERNAME", "gateway-user")
    for name in ("LOGNAME", "LNAME", "USER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli_gateway, "_autostart_executable", lambda: executable)
    monkeypatch.setattr(autostart.subprocess, "run", scheduler)


def test_autostart_install_uses_the_current_gateway_home(
    home: Path, executable: Path, scheduler: Scheduler
) -> None:
    result = CliRunner().invoke(cli.app, ["autostart", "install"])

    assert result.exit_code == 0, result.output
    assert result.output == "autostart: installed\n"
    assert scheduler.registered is True
    launcher = (home / autostart.SCRIPT_NAME).read_text(encoding="utf-16")
    assert str(executable.resolve()) in launcher
    create = next(argv for argv in scheduler.calls if "/Create" in argv)
    assert Path(create[create.index("/XML") + 1]).parent == home


@pytest.mark.parametrize("state", ["installed", "absent", "stale"])
def test_autostart_status_reports_the_task_state(home: Path, executable: Path, state: str) -> None:
    if state != "absent":
        autostart.install(home, executable)
    if state == "stale":
        (home / autostart.SCRIPT_NAME).write_text("changed", encoding="utf-16")

    result = CliRunner().invoke(cli.app, ["autostart", "status"])

    assert result.exit_code == (1 if state == "stale" else 0)
    assert result.output == f"autostart: {state}\n"


def test_autostart_remove_is_successful_when_already_absent() -> None:
    result = CliRunner().invoke(cli.app, ["autostart", "remove"])

    assert result.exit_code == 0
    assert result.output == "autostart: absent\n"


def test_autostart_errors_have_no_traceback(scheduler: Scheduler) -> None:
    scheduler.fail_create = True

    result = CliRunner().invoke(cli.app, ["autostart", "install"])

    assert result.exit_code == 1
    assert result.output == "task scheduler failed: task scheduler unavailable\n"
    assert "Traceback" not in result.output


@pytest.mark.parametrize("command", ["install", "status", "remove"])
def test_autostart_timeout_is_an_error_without_a_traceback(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hang(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, Path.cwd())
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(autostart.subprocess, "run", hang)

    result = CliRunner().invoke(cli.app, ["autostart", command])

    # an exception other than the exit would reach the user as a traceback
    assert isinstance(result.exception, SystemExit)
    assert result.exit_code == 1
    assert result.output == (
        f"task scheduler failed: schtasks.exe timed out after "
        f"{autostart._SCHEDULER_TIMEOUT_S:g} seconds\n"
    )


def test_autostart_run_starts_on_the_configured_port_without_external_prechecks(
    home: Path, executable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_gateway, "_config", lambda home: SimpleNamespace(port=8791))
    seen: list[tuple[Path, Path, int]] = []
    monkeypatch.setattr(
        autostart,
        "start_gateway",
        lambda home, executable, port: seen.append((home, executable, port)),
    )

    result = CliRunner().invoke(cli.app, ["autostart", "run"])

    assert result.exit_code == 0, result.output
    assert seen == [(home, executable, 8791)]
