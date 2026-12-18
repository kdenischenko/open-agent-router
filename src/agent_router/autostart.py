"""Per-user Windows Task Scheduler registration for the gateway."""

from __future__ import annotations

import csv
import io
import os
import re
import shutil
import socket
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree

TASK_NAME = "agent-router"
SCRIPT_NAME = "autostart.vbs"
_TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_SCHEDULER_TIMEOUT_S = 30.0  # schtasks.exe answers in under a second unless the machine is loaded
_MAX_TASK_DOCUMENT_SIZE = 1024 * 1024
_TASK_NOT_FOUND = 0x80070002
_UNSAFE_XML_DECLARATION = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>", re.IGNORECASE)

Run = Callable[..., subprocess.CompletedProcess]


class AutostartError(Exception):
    """A Task Scheduler operation or gateway launch could not be completed."""


def _require_windows() -> None:
    if sys.platform != "win32":
        raise AutostartError("autostart is available only on windows")


def executable_path() -> Path:
    """The absolute entry-point path, including when it is not on PATH."""
    invoked = Path(sys.argv[0])
    if invoked.name.lower() in {"agent-router", "agent-router.exe"}:
        for candidate in (invoked, Path(f"{invoked}.exe")):
            if candidate.is_file():
                return candidate.resolve()
    found = shutil.which("agent-router")
    if found is None:
        raise AutostartError("cannot locate the agent-router executable")
    return Path(found).resolve()


def _current_user(run: Run) -> str:
    output = _scheduler(["whoami.exe", "/user", "/fo", "csv", "/nh"], run)
    try:
        row = next(csv.reader([_output_text(output)]))
        return row[0]
    except (csv.Error, IndexError, StopIteration) as exc:
        raise AutostartError("failed to determine the current user") from exc


def _wscript() -> Path:
    return Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "wscript.exe"


def _add(
    parent: ElementTree.Element,
    name: str,
    text: str | None = None,
    attributes: dict[str, str] | None = None,
) -> ElementTree.Element:
    element = ElementTree.SubElement(parent, f"{{{_TASK_NAMESPACE}}}{name}", attributes or {})
    element.text = text
    return element


def _task_document(home: Path, user: str) -> bytes:
    ElementTree.register_namespace("", _TASK_NAMESPACE)
    task = ElementTree.Element(f"{{{_TASK_NAMESPACE}}}Task", {"version": "1.2"})
    registration = _add(task, "RegistrationInfo")
    _add(registration, "Description", "agent-router gateway")
    triggers = _add(task, "Triggers")
    logon = _add(triggers, "LogonTrigger")
    _add(logon, "Enabled", "true")
    _add(logon, "UserId", user)
    principals = _add(task, "Principals")
    principal = _add(principals, "Principal", attributes={"id": "Author"})
    _add(principal, "UserId", user)
    _add(principal, "LogonType", "InteractiveToken")
    _add(principal, "RunLevel", "LeastPrivilege")
    settings = _add(task, "Settings")
    _add(settings, "MultipleInstancesPolicy", "IgnoreNew")
    _add(settings, "DisallowStartIfOnBatteries", "false")
    _add(settings, "StopIfGoingOnBatteries", "false")
    _add(settings, "AllowHardTerminate", "true")
    _add(settings, "StartWhenAvailable", "true")
    _add(settings, "RunOnlyIfNetworkAvailable", "false")
    _add(settings, "AllowStartOnDemand", "true")
    _add(settings, "Enabled", "true")
    _add(settings, "Hidden", "false")
    _add(settings, "ExecutionTimeLimit", "PT0S")
    actions = _add(task, "Actions", attributes={"Context": "Author"})
    execute = _add(actions, "Exec")
    _add(execute, "Command", str(_wscript()))
    _add(execute, "Arguments", f'"{home / SCRIPT_NAME}"')
    tree = ElementTree.ElementTree(task)
    ElementTree.indent(tree, space="  ")
    document = io.BytesIO()
    tree.write(document, encoding="utf-16", xml_declaration=True)
    return document.getvalue()


def _vb_string(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _launcher(home: Path, executable: Path) -> str:
    command = f'"{executable}" autostart run'
    return (
        "Option Explicit\r\n"
        "Dim shell, command\r\n"
        'Set shell = CreateObject("WScript.Shell")\r\n'
        f'shell.Environment("Process")("AGENT_ROUTER_HOME") = {_vb_string(str(home))}\r\n'
        f"command = {_vb_string(command)}\r\n"
        "shell.Run command, 0, False\r\n"
    )


def _output_text(output: bytes | str | None) -> str:
    if output is None:
        return ""
    if isinstance(output, str):
        return output.strip()
    return output.decode("oem", "replace").strip()


def _scheduler(argv: list[str], run: Run, *, allow_absent: bool = False) -> bytes | str | None:
    try:
        result = run(
            argv,
            capture_output=True,
            check=False,
            creationflags=_NO_WINDOW,
            timeout=_SCHEDULER_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise AutostartError(
            f"task scheduler failed: {argv[0]} timed out after {_SCHEDULER_TIMEOUT_S:g} seconds"
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise AutostartError(f"failed to run task scheduler: {exc}") from exc
    if result.returncode != 0:
        detail = _output_text(result.stderr) or _output_text(result.stdout)
        if allow_absent and result.returncode & 0xFFFFFFFF == _TASK_NOT_FOUND:
            return None
        raise AutostartError(f"task scheduler failed: {detail or result.returncode}")
    return result.stdout


def install(
    home: Path, executable: Path, *, user: str | None = None, run: Run | None = None
) -> None:
    """Create or replace the current user's logon task without storing a password."""
    run = subprocess.run if run is None else run
    _require_windows()
    home = home.resolve()
    executable = executable.resolve()
    if not home.is_dir():
        raise AutostartError(f"no gateway home directory: {home}; run agent-router init first")
    if not executable.is_file():
        raise AutostartError(f"agent-router executable not found: {executable}")
    user = user or _current_user(run)
    task_name = _task_name(_current_user_sid(run))
    script = home / SCRIPT_NAME
    replacement = home / f".{SCRIPT_NAME}.{uuid.uuid4().hex}.tmp"
    document = home / ".autostart-task.xml"
    try:
        replacement.write_bytes(_launcher(home, executable).encode("utf-16"))
        document.write_bytes(_task_document(home, user))
    except OSError as exc:
        replacement.unlink(missing_ok=True)
        raise AutostartError(f"failed to write autostart files: {exc}") from exc
    try:
        _scheduler(
            ["schtasks.exe", "/Create", "/TN", task_name, "/XML", str(document), "/F"],
            run,
        )
        try:
            replacement.replace(script)
        except OSError as exc:
            raise AutostartError(f"failed to activate autostart launcher: {exc}") from exc
    finally:
        document.unlink(missing_ok=True)
        replacement.unlink(missing_ok=True)


def _parse_task(document: bytes | str) -> ElementTree.Element:
    try:
        if len(document) > _MAX_TASK_DOCUMENT_SIZE:
            raise ValueError("task document is too large")
        if isinstance(document, bytes):
            encoding = "utf-16" if document.startswith((b"\xff\xfe", b"\xfe\xff")) else "oem"
            document = document.decode(encoding)
        if _UNSAFE_XML_DECLARATION.search(document):
            raise ValueError("task document contains a declaration")
        document = _XML_DECLARATION.sub("", document, count=1)
        return ElementTree.fromstring(document)
    except (ElementTree.ParseError, UnicodeError, ValueError) as exc:
        raise AutostartError("task scheduler returned an invalid task definition") from exc


def _current_user_sid(run: Run) -> str:
    output = _scheduler(["whoami.exe", "/user", "/fo", "csv", "/nh"], run)
    try:
        row = next(csv.reader([_output_text(output)]))
        return row[1]
    except (csv.Error, IndexError, StopIteration) as exc:
        raise AutostartError("failed to determine the current user sid") from exc


def _task_name(user_sid: str) -> str:
    return f"{TASK_NAME}-{user_sid}"


def _matches(
    root: ElementTree.Element,
    home: Path,
    executable: Path,
    user: str,
    user_sid: str | None = None,
) -> bool:
    logons = root.findall(".//{*}LogonTrigger")
    actions = root.findall(".//{*}Exec")
    if len(logons) != 1 or len(actions) != 1:
        return False
    owners = {user.casefold()}
    if user_sid is not None:
        owners.add(user_sid.casefold())
    logon_user = root.findtext(".//{*}LogonTrigger/{*}UserId")
    if logon_user is None or logon_user.casefold() not in owners:
        return False
    expected = {
        ".//{*}LogonTrigger/{*}Enabled": ("true", "true"),
        ".//{*}Principal/{*}LogonType": ("InteractiveToken", None),
        ".//{*}Principal/{*}RunLevel": ("LeastPrivilege", "LeastPrivilege"),
        ".//{*}RunOnlyIfNetworkAvailable": ("false", "false"),
        ".//{*}Settings/{*}Enabled": ("true", "true"),
        ".//{*}Exec/{*}Command": (str(_wscript()), None),
        ".//{*}Exec/{*}Arguments": (f'"{home / SCRIPT_NAME}"', None),
    }
    for path, (value, default) in expected.items():
        found = root.findtext(path)
        if found is None:
            found = default
        if found is None or found.casefold() != value.casefold():
            return False
    principal = root.findtext(".//{*}Principal/{*}UserId")
    if principal is None or principal.casefold() not in owners:
        return False
    try:
        with (home / SCRIPT_NAME).open("r", encoding="utf-16", newline="") as stream:
            return stream.read() == _launcher(home, executable)
    except (OSError, UnicodeError):
        return False


def _state(
    home: Path,
    executable: Path,
    user: str | None,
    run: Run,
    user_sid: str | None = None,
) -> str:
    _require_windows()
    home = home.resolve()
    executable = executable.resolve()
    user = user or _current_user(run)
    user_sid = user_sid or _current_user_sid(run)
    document = _scheduler(
        ["schtasks.exe", "/Query", "/TN", _task_name(user_sid), "/XML", "/HRESULT"],
        run,
        allow_absent=True,
    )
    if document is None:
        return "absent"
    root = _parse_task(document)
    return "installed" if _matches(root, home, executable, user, user_sid) else "stale"


def status(home: Path, executable: Path, *, user: str | None = None, run: Run | None = None) -> str:
    """Return installed, absent or stale for the task and its hidden launcher."""
    run = subprocess.run if run is None else run
    return _state(home, executable, user, run)


def remove(
    home: Path, executable: Path, *, user: str | None = None, run: Run | None = None
) -> bool:
    """Delete this installation's task; refuse to delete a different installation's task."""
    run = subprocess.run if run is None else run
    _require_windows()
    user_sid = _current_user_sid(run)
    state = _state(home, executable, user, run, user_sid)
    if state == "absent":
        return False
    if state == "stale":
        raise AutostartError("autostart task does not belong to this gateway installation")
    _scheduler(["schtasks.exe", "/Delete", "/TN", _task_name(user_sid), "/F"], run)
    try:
        (home.resolve() / SCRIPT_NAME).unlink(missing_ok=True)
    except OSError as exc:
        raise AutostartError(f"failed to remove autostart launcher: {exc}") from exc
    return True


def port_listening(port: int) -> bool:
    """Whether a TCP service accepts loopback connections on the configured port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def start_gateway(
    home: Path,
    executable: Path,
    port: int,
    *,
    listening: Callable[[int], bool] = port_listening,
    popen: Callable[..., object] = subprocess.Popen,
) -> bool:
    """Start serve detached when the port is free; return whether a process was started."""
    _require_windows()
    if listening(port):
        return False
    home = home.resolve()
    executable = executable.resolve()
    flags = _DETACHED_PROCESS | _NEW_PROCESS_GROUP | _NO_WINDOW
    try:
        popen(
            [str(executable), "serve"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            env={**os.environ, "AGENT_ROUTER_HOME": str(home)},
            creationflags=flags,
        )
    except OSError as exc:
        raise AutostartError(f"failed to start gateway: {exc}") from exc
    return True
