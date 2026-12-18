"""Windows per-user autostart task definition and gateway launcher."""

from __future__ import annotations

import codecs
import socket
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import pytest

from agent_router import autostart

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows Task Scheduler is required"
)

USER = r"TESTDOMAIN\gateway-user"
USER_SID = "S-1-5-21-100200300-400500600-700800900-1001"
OTHER_USER_SID = "S-1-5-21-100200300-400500600-700800900-1002"
_TASK_NOT_FOUND = 0x80070002
_TASK_EXPORT = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>agent-router gateway</Description>
    <URI>\\agent-router</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <UserId>TESTDOMAIN\\gateway-user</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-21-100200300-400500600-700800900-1001</UserId>
      <LogonType>InteractiveToken</LogonType>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>C:\\Windows\\System32\\wscript.exe</Command>
      <Arguments>"{home}\\autostart.vbs"</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _done(
    argv: list[str], returncode: int = 0, stderr: bytes = b"", stdout: bytes = b""
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _exported_task(
    home: Path,
    principal: str = USER_SID,
    *,
    trigger: str = USER,
    encoding: str = "utf-16",
) -> bytes:
    document = _TASK_EXPORT.replace("{home}", escape(str(home.resolve())))
    document = document.replace(USER_SID, "{principal}")
    document = document.replace(f"<UserId>{USER}</UserId>", f"<UserId>{trigger}</UserId>", 1)
    document = document.replace("{principal}", principal)
    return document.encode(encoding)


def _query_result(
    argv: list[str], home: Path, principal: str = USER_SID, *, trigger: str = USER
) -> subprocess.CompletedProcess:
    if Path(argv[0]).name.lower() == "whoami.exe":
        identity = f'"{USER}","{USER_SID}"\r\n'
        return _done(argv, stdout=identity.encode(codecs.lookup("oem").name))
    return _done(argv, stdout=_exported_task(home, principal, trigger=trigger))


def _install_fixture(tmp_path: Path) -> tuple[Path, Path, str]:
    home = tmp_path / "gateway home"
    home.mkdir()
    executable = tmp_path / "bin" / "agent-router.exe"
    executable.parent.mkdir()
    executable.touch()
    return home, executable, USER


def test_install_creates_unprivileged_interactive_logon_task(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)
    calls: list[list[str]] = []
    task_documents: list[bytes] = []

    def create(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        calls.append(argv)
        assert kwargs["capture_output"] is True
        assert kwargs["check"] is False
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        task_documents.append(Path(argv[argv.index("/XML") + 1]).read_bytes())
        return _done(argv)

    autostart.install(home, executable, user=user, run=create)

    assert calls == [
        [
            "schtasks.exe",
            "/Create",
            "/TN",
            f"{autostart.TASK_NAME}-{USER_SID}",
            "/XML",
            calls[0][5],
            "/F",
        ]
    ]
    assert not Path(calls[0][5]).exists()
    task = ElementTree.fromstring(task_documents[0])
    assert task.findtext(".//{*}LogonTrigger/{*}UserId") == user
    assert task.findtext(".//{*}LogonTrigger/{*}Enabled") == "true"
    assert task.findtext(".//{*}Principal/{*}UserId") == user
    assert task.findtext(".//{*}Principal/{*}LogonType") == "InteractiveToken"
    assert task.findtext(".//{*}Principal/{*}RunLevel") == "LeastPrivilege"
    assert task.findtext(".//{*}RunOnlyIfNetworkAvailable") == "false"
    command = Path(task.findtext(".//{*}Exec/{*}Command") or "")
    assert command.is_absolute()
    assert command.name.lower() == "wscript.exe"
    script = home / autostart.SCRIPT_NAME
    assert task.findtext(".//{*}Exec/{*}Arguments") == f'"{script.resolve()}"'
    launcher = script.read_text(encoding="utf-16")
    assert str(executable.resolve()) in launcher
    assert str(home.resolve()) in launcher
    assert "autostart run" in launcher
    assert ", 0, False" in launcher
    assert "/RU" not in calls[0]
    assert "/RP" not in calls[0]


def test_install_uses_the_account_name_returned_by_whoami(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, executable, _ = _install_fixture(tmp_path)
    monkeypatch.setenv("LOGNAME", "posix-user")
    monkeypatch.setenv("USERDOMAIN", "WORKGROUP")
    task_documents: list[bytes] = []

    def create(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        task_documents.append(Path(argv[argv.index("/XML") + 1]).read_bytes())
        return _done(argv)

    autostart.install(home, executable, run=create)

    task = ElementTree.fromstring(task_documents[0])
    assert task.findtext(".//{*}LogonTrigger/{*}UserId") == USER
    assert task.findtext(".//{*}Principal/{*}UserId") == USER


def test_install_derives_distinct_task_names_from_user_sids(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)
    user_sid = USER_SID
    task_names: list[str] = []

    def scheduler(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            identity = f'"{user}","{user_sid}"\r\n'
            return _done(argv, stdout=identity.encode(codecs.lookup("oem").name))
        task_names.append(argv[argv.index("/TN") + 1])
        return _done(argv)

    autostart.install(home, executable, user=user, run=scheduler)
    user_sid = OTHER_USER_SID
    autostart.install(home, executable, user=user, run=scheduler)

    assert task_names == [f"agent-router-{USER_SID}", f"agent-router-{OTHER_USER_SID}"]


def test_failed_reinstall_preserves_the_active_launcher(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)
    replacement_executable = tmp_path / "bin" / "replacement-agent-router.exe"
    replacement_executable.touch()
    fail_create = False

    def scheduler(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        if fail_create:
            return _done(argv, 1, b"task scheduler unavailable")
        return _done(argv)

    autostart.install(home, executable, user=user, run=scheduler)
    script = home / autostart.SCRIPT_NAME
    active_launcher = script.read_bytes()
    fail_create = True

    with pytest.raises(autostart.AutostartError, match="task scheduler unavailable"):
        autostart.install(home, replacement_executable, user=user, run=scheduler)

    assert script.read_bytes() == active_launcher
    assert list(home.iterdir()) == [script]


@pytest.mark.parametrize("principal", [USER, USER_SID])
@pytest.mark.parametrize("trigger", [USER, USER_SID])
def test_status_distinguishes_installed_absent_and_stale(
    tmp_path: Path, principal: str, trigger: str
) -> None:
    home, executable, user = _install_fixture(tmp_path)

    def create(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        return _done(argv)

    autostart.install(home, executable, user=user, run=create)

    def installed(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        return _query_result(argv, home, principal, trigger=trigger)

    assert autostart.status(home, executable, user=user, run=installed) == "installed"

    def absent(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        assert "/HRESULT" in argv
        return _done(argv, _TASK_NOT_FOUND, b"not found")

    assert autostart.status(home, executable, user=user, run=absent) == "absent"

    (home / autostart.SCRIPT_NAME).write_text("changed", encoding="utf-16")
    assert autostart.status(home, executable, user=user, run=installed) == "stale"


@pytest.mark.parametrize("operation", ["status", "remove"])
def test_invalid_launcher_encoding_is_stale_not_a_traceback(tmp_path: Path, operation: str) -> None:
    home, executable, user = _install_fixture(tmp_path)

    def scheduler(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        if "/Create" in argv:
            return _done(argv)
        return _query_result(argv, home)

    autostart.install(home, executable, user=user, run=scheduler)
    (home / autostart.SCRIPT_NAME).write_bytes(b"\xff")

    if operation == "status":
        assert autostart.status(home, executable, user=user, run=scheduler) == "stale"
    else:
        with pytest.raises(autostart.AutostartError, match="does not belong"):
            autostart.remove(home, executable, user=user, run=scheduler)


def test_status_reports_a_disabled_task_as_stale(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)

    def create(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        return _done(argv)

    autostart.install(home, executable, user=user, run=create)
    document = (
        _exported_task(home)
        .decode("utf-16")
        .replace("<Enabled>true</Enabled>", "<Enabled>false</Enabled>")
        .encode("utf-16")
    )

    def disabled(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        return _done(argv, stdout=document)

    assert autostart.status(home, executable, user=user, run=disabled) == "stale"


def test_status_honors_the_enabled_task_default(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)

    def create(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        return _done(argv)

    autostart.install(home, executable, user=user, run=create)
    document = (
        _exported_task(home)
        .decode("utf-16")
        .replace("<Enabled>true</Enabled>", "")
        .encode("utf-16")
    )

    def enabled_by_default(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        return _done(argv, stdout=document)

    assert autostart.status(home, executable, user=user, run=enabled_by_default) == "installed"


def test_status_decodes_non_ascii_task_paths_as_oem(tmp_path: Path) -> None:
    home = tmp_path / "gateway-Ω"
    home.mkdir()
    executable = tmp_path / "agent-router.exe"
    executable.touch()

    def create(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        return _done(argv)

    autostart.install(home, executable, user=USER, run=create)

    def installed(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        document = _exported_task(home, encoding=codecs.lookup("oem").name)
        return _done(argv, stdout=document)

    assert autostart.status(home, executable, user=USER, run=installed) == "installed"


@pytest.mark.parametrize("operation", ["status", "remove"])
def test_task_query_errors_are_not_reported_as_absent(tmp_path: Path, operation: str) -> None:
    home, executable, user = _install_fixture(tmp_path)

    def query(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        assert "/HRESULT" in argv
        return _done(argv, 0x80070005, b"access denied")

    with pytest.raises(autostart.AutostartError, match="access denied"):
        getattr(autostart, operation)(home, executable, user=user, run=query)


def test_absence_needs_only_one_structured_task_query(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)
    calls: list[list[str]] = []

    def query(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        calls.append(argv)
        assert "/HRESULT" in argv
        return _done(argv, _TASK_NOT_FOUND, b"not found")

    assert autostart.status(home, executable, user=user, run=query) == "absent"
    assert len(calls) == 1


def test_remove_deletes_only_the_matching_task_and_is_repeatable(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)
    registered = False
    calls: list[list[str]] = []

    def scheduler(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        nonlocal registered
        calls.append(argv)
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        if "/Create" in argv:
            registered = True
            return _done(argv)
        if "/Query" in argv:
            assert "/HRESULT" in argv
            if not registered:
                return _done(argv, _TASK_NOT_FOUND, b"not found")
            return _query_result(argv, home)
        assert "/Delete" in argv
        registered = False
        return _done(argv)

    autostart.install(home, executable, user=user, run=scheduler)
    assert autostart.remove(home, executable, user=user, run=scheduler) is True
    assert not (home / autostart.SCRIPT_NAME).exists()
    assert autostart.remove(home, executable, user=user, run=scheduler) is False
    assert sum("/Delete" in argv for argv in calls) == 1


def test_remove_refuses_a_task_owned_by_another_installation(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)

    def create(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        return _done(argv)

    autostart.install(home, executable, user=user, run=create)
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    other_executable = tmp_path / "other-agent-router.exe"
    other_executable.touch()
    calls: list[list[str]] = []

    def query(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        calls.append(argv)
        return _query_result(argv, home)

    with pytest.raises(autostart.AutostartError, match="does not belong"):
        autostart.remove(other_home, other_executable, user=user, run=query)
    assert all("/Delete" not in argv for argv in calls)


def test_executable_path_restores_the_uv_trampoline_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "agent-router.exe"
    executable.touch()
    monkeypatch.setattr(autostart.sys, "argv", [str(executable.with_suffix(""))])

    def unexpected_which(name: str) -> None:
        raise AssertionError("PATH lookup must not replace an existing invocation")

    monkeypatch.setattr(autostart.shutil, "which", unexpected_which)

    assert autostart.executable_path() == executable.resolve()


def test_executable_path_falls_back_to_path_for_a_missing_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "bin" / "agent-router.exe"
    executable.parent.mkdir()
    executable.touch()
    monkeypatch.setattr(autostart.sys, "argv", [str(tmp_path / "missing" / "agent-router")])
    monkeypatch.setattr(autostart.shutil, "which", lambda name: str(executable))

    assert autostart.executable_path() == executable.resolve()


@pytest.mark.parametrize(
    "declaration",
    [
        b"<!DOCTYPE Task>",
        b'<!DOCTYPE Task [<!ENTITY owner "agent-router">]>',
    ],
)
def test_parse_task_rejects_doctype_and_entity_declarations(declaration: bytes) -> None:
    with pytest.raises(autostart.AutostartError, match="invalid task definition"):
        autostart._parse_task(declaration + b"<Task />")


def test_parse_task_rejects_entity_expansion() -> None:
    document = (
        b'<!DOCTYPE Task [<!ENTITY word "agent-router">'
        b'<!ENTITY line "&word; &word; &word; &word;">]>'
        b"<Task>&line; &line; &line; &line;</Task>"
    )

    with pytest.raises(autostart.AutostartError, match="invalid task definition") as caught:
        autostart._parse_task(document)

    # A parse error would mean the document reached the parser.
    assert isinstance(caught.value.__cause__, ValueError)


def test_parse_task_decodes_utf16_task_documents(tmp_path: Path) -> None:
    home = tmp_path / "gateway-Ω"
    document = _exported_task(home)

    root = autostart._parse_task(document)

    assert root.findtext(".//{*}Exec/{*}Arguments") == f'"{home.resolve()}\\autostart.vbs"'


def test_parse_task_rejects_oversized_documents() -> None:
    document = b"<Task><!--" + b"x" * (1024 * 1024) + b"--></Task>"

    with pytest.raises(autostart.AutostartError, match="invalid task definition"):
        autostart._parse_task(document)


def test_start_gateway_probes_the_port_and_detaches_serve(tmp_path: Path) -> None:
    home, executable, _ = _install_fixture(tmp_path)
    calls: list[tuple[list[str], dict]] = []

    def popen(argv: list[str], **kwargs) -> object:
        calls.append((argv, kwargs))
        return object()

    started = autostart.start_gateway(
        home, executable, 8787, listening=lambda port: False, popen=popen
    )

    assert started is True
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == [str(executable.resolve()), "serve"]
    assert kwargs["env"]["AGENT_ROUTER_HOME"] == str(home.resolve())
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    flags = kwargs["creationflags"]
    assert flags & getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    assert flags & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert flags & getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


def test_start_gateway_leaves_an_existing_listener_alone(tmp_path: Path) -> None:
    home, executable, _ = _install_fixture(tmp_path)

    def unexpected_popen(*args, **kwargs) -> object:
        raise AssertionError("serve must not start")

    started = autostart.start_gateway(
        home, executable, 8787, listening=lambda port: True, popen=unexpected_popen
    )

    assert started is False


def test_port_listening_accepts_only_an_open_loopback_port() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        assert autostart.port_listening(port) is False
        listener.listen()
        assert autostart.port_listening(port) is True
    assert autostart.port_listening(port) is False


def test_task_scheduler_failure_is_a_clean_error(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)

    def fail(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == "whoami.exe":
            return _query_result(argv, home)
        return _done(argv, 1, b"access denied")

    with pytest.raises(autostart.AutostartError, match="access denied"):
        autostart.install(home, executable, user=user, run=fail)


def test_scheduler_calls_are_bounded_and_a_timely_command_succeeds(tmp_path: Path) -> None:
    home, executable, user = _install_fixture(tmp_path)
    calls: list[tuple[str, object]] = []

    def scheduler(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        calls.append((Path(argv[0]).name.lower(), kwargs["timeout"]))
        return _query_result(argv, home)

    autostart.install(home, executable, user=user, run=scheduler)

    assert autostart.status(home, executable, user=user, run=scheduler) == "installed"
    assert autostart.remove(home, executable, user=user, run=scheduler) is True
    assert {program for program, _ in calls} == {"whoami.exe", "schtasks.exe"}
    assert {timeout for _, timeout in calls} == {autostart._SCHEDULER_TIMEOUT_S}


@pytest.mark.parametrize("program", ["schtasks.exe", "whoami.exe"])
@pytest.mark.parametrize("operation", ["install", "status", "remove"])
def test_scheduler_timeout_is_a_clean_error(tmp_path: Path, operation: str, program: str) -> None:
    home, executable, user = _install_fixture(tmp_path)

    def scheduler(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        if Path(argv[0]).name.lower() == program:
            # like subprocess.run, a call gives up only when it was given a timeout
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return _query_result(argv, home)

    with pytest.raises(autostart.AutostartError) as raised:
        getattr(autostart, operation)(home, executable, user=user, run=scheduler)

    assert str(raised.value) == (
        f"task scheduler failed: {program} timed out after "
        f"{autostart._SCHEDULER_TIMEOUT_S:g} seconds"
    )


@pytest.mark.parametrize("operation", ["install", "status", "remove"])
def test_unsupported_platforms_fail_before_task_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    home, executable, _ = _install_fixture(tmp_path)
    monkeypatch.setattr(autostart.sys, "platform", "linux")

    def unexpected_run(*args, **kwargs) -> subprocess.CompletedProcess:
        raise AssertionError("Task Scheduler must not be called")

    function = getattr(autostart, operation)
    with pytest.raises(autostart.AutostartError, match="only on windows"):
        if operation == "install":
            function(home, executable, run=unexpected_run)
        else:
            function(home, executable, run=unexpected_run)
