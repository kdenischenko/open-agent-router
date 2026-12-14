"""Updating a uv tool install to the latest PyPI release."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import uvicorn
from typer.testing import CliRunner

from agent_router import cli, cli_gateway, selfupdate

TOOL_DIR = Path("/tools")
BIN_DIR = Path("/bin-dir")


def _fetch(version: str):
    def fetch(url: str, timeout: float) -> bytes:
        assert url == selfupdate.PYPI_URL
        return json.dumps({"info": {"version": version}}).encode()

    return fetch


def _run(args):
    out = str(BIN_DIR) if "--bin" in args else str(TOOL_DIR)
    return subprocess.CompletedProcess(args, 0, stdout=out + "\n", stderr="")


def _check(latest: str = "0.6.0", current: str = "0.5.0", prefix: Path = TOOL_DIR / "pkg"):
    return selfupdate.check(
        current=current,
        prefix=str(prefix),
        fetch=_fetch(latest),
        run=_run,
        which=lambda name: "uv",
    )


@pytest.mark.parametrize(
    ("latest", "current", "expected"),
    [
        ("0.6.0", "0.5.0", True),
        ("0.10.0", "0.9.0", True),
        ("0.5.0", "0.5.0", False),
        ("0.4.9", "0.5.0", False),
        ("0.6.0rc1", "0.5.0", False),
        ("0.6.0", "0.0.0+unknown", False),
    ],
)
def test_is_newer_compares_plain_releases(latest: str, current: str, expected: bool) -> None:
    assert selfupdate.is_newer(latest, current) is expected


def test_check_finds_a_newer_release() -> None:
    update = _check()
    assert update == selfupdate.Update(current="0.5.0", latest="0.6.0", uv="uv", bin_dir=BIN_DIR)
    assert update.requirement == "open-agent-router==0.6.0"


def test_check_returns_none_on_the_latest_release() -> None:
    assert _check(latest="0.5.0") is None


def test_check_refuses_an_install_outside_uv_tools() -> None:
    with pytest.raises(selfupdate.UpdateError, match="not installed with uv tool install"):
        _check(prefix=Path("/repo/.venv"))


def test_check_refuses_a_development_version() -> None:
    with pytest.raises(selfupdate.UpdateError, match="not a release"):
        _check(current="0.0.0+unknown")


def test_check_needs_uv() -> None:
    with pytest.raises(selfupdate.UpdateError, match="uv is not on PATH"):
        selfupdate.check(current="0.5.0", which=lambda name: None)


def test_latest_version_reports_a_network_failure() -> None:
    def fetch(url: str, timeout: float) -> bytes:
        raise OSError("offline")

    with pytest.raises(selfupdate.UpdateError, match="offline"):
        selfupdate.latest_version(fetch)


def test_windows_script_installs_after_exit_and_relaunches() -> None:
    update = selfupdate.Update("0.5.0", "0.6.0", r"C:\uv's\uv.exe", Path(r"C:\bin"))
    script = selfupdate.windows_script(update, 42, ["serve", "--port", "8799"])
    assert script.startswith("Wait-Process -Id 42")
    assert r"& 'C:\uv''s\uv.exe' tool install 'open-agent-router==0.6.0'" in script
    assert f"$env:{selfupdate.SKIP_ENV} = '1'" in script
    assert script.endswith("'serve' '--port' '8799'")
    assert script.index("tool install") < script.index("'serve'")


def test_windows_script_appends_install_output_only(tmp_path) -> None:
    update = selfupdate.Update("0.5.0", "0.6.0", "uv", BIN_DIR)
    path = tmp_path / "gateway's home" / "serve.log"
    script = selfupdate.windows_script(update, 42, ["serve"], path)
    target = str(path).replace("'", "''")
    assert f"2>&1 | ForEach-Object {{ Add-Content -LiteralPath '{target}'" in script
    assert "Write-Output $_ }" in script
    assert "Add-Content" not in script.split(selfupdate.SKIP_ENV)[-1]


def test_windows_script_without_relaunch_only_installs() -> None:
    update = selfupdate.Update("0.5.0", "0.6.0", "uv", Path("bin"))
    script = selfupdate.windows_script(update, 42, None)
    assert "tool install" in script
    assert "serve" not in script
    assert selfupdate.SKIP_ENV not in script


@pytest.mark.skipif(os.name != "nt", reason="Windows installs from a detached helper")
def test_apply_on_windows_starts_a_detached_helper() -> None:
    calls: list[tuple[list[str], dict]] = []
    update = selfupdate.Update("0.5.0", "0.6.0", "uv", Path("bin"))

    selfupdate.apply(update, ["serve"], popen=lambda cmd, **kw: calls.append((cmd, kw)))

    ((command, kwargs),) = calls
    assert command[0] == "powershell"
    assert f"Wait-Process -Id {os.getpid()}" in command[-1]
    assert kwargs["creationflags"] & 0x00000008  # DETACHED_PROCESS


# --- serve ---------------------------------------------------------------------------------


@pytest.fixture
def gateway(home: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv(selfupdate.SKIP_ENV, raising=False)
    assert CliRunner().invoke(cli.app, ["init"]).exit_code == 0
    calls: dict[str, list] = {"started": [], "checked": [], "applied": []}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls["started"].append(kw["port"]))
    return calls


def _auto_update(home: Path) -> None:
    path = home / "config.toml"
    text = path.read_text(encoding="utf-8")
    assert "auto_update = false" in text
    path.write_text(text.replace("auto_update = false", "auto_update = true", 1), "utf-8")


def _stub(monkeypatch, calls, update=None, check_error=None, apply_error=None) -> None:
    def check():
        calls["checked"].append(True)
        if check_error:
            raise selfupdate.UpdateError(check_error)
        return update

    def apply(found, relaunch, *, log_path=None):
        calls["applied"].append(relaunch)
        if relaunch is not None:
            assert log_path.name == "serve.log"
        else:
            assert log_path is None
        if apply_error:
            raise selfupdate.UpdateError(apply_error)

    monkeypatch.setattr(cli_gateway.selfupdate, "check", check)
    monkeypatch.setattr(cli_gateway.selfupdate, "apply", apply)


NEWER = selfupdate.Update("0.5.0", "0.6.0", "uv", BIN_DIR)


def test_serve_does_not_check_without_auto_update(gateway, monkeypatch) -> None:
    _stub(monkeypatch, gateway, update=NEWER)

    assert CliRunner().invoke(cli.app, ["serve"]).exit_code == 0

    assert gateway["checked"] == []
    assert gateway["started"] == [8787]


def test_serve_installs_a_newer_release_instead_of_starting(home, gateway, monkeypatch) -> None:
    _auto_update(home)
    _stub(monkeypatch, gateway, update=NEWER)

    result = CliRunner().invoke(cli.app, ["serve", "--port", "8799"])

    assert result.exit_code == 0, result.output
    assert "updating agent-router 0.5.0 -> 0.6.0" in result.output
    assert gateway["applied"] == [["serve", "--port", "8799"]]
    assert gateway["started"] == []


def test_serve_starts_on_the_latest_release(home, gateway, monkeypatch) -> None:
    _auto_update(home)
    _stub(monkeypatch, gateway, update=None)

    assert CliRunner().invoke(cli.app, ["serve"]).exit_code == 0

    assert gateway["checked"] == [True]
    assert gateway["started"] == [8787]


def test_serve_starts_when_the_check_fails(home, gateway, monkeypatch) -> None:
    _auto_update(home)
    _stub(monkeypatch, gateway, check_error="failed to read the latest version from PyPI: x")

    result = CliRunner().invoke(cli.app, ["serve"])

    assert result.exit_code == 0
    assert "auto-update skipped: failed to read the latest version" in result.output
    assert gateway["started"] == [8787]


def test_serve_starts_the_current_version_when_the_install_fails(
    home, gateway, monkeypatch
) -> None:
    _auto_update(home)
    _stub(monkeypatch, gateway, update=NEWER, apply_error="uv tool install failed: boom")

    result = CliRunner().invoke(cli.app, ["serve"])

    assert result.exit_code == 0
    assert "auto-update failed: uv tool install failed: boom; starting 0.5.0" in result.output
    assert gateway["checked"] == [True]
    assert gateway["started"] == [8787]


def test_serve_skips_the_check_after_an_update(home, gateway, monkeypatch) -> None:
    _auto_update(home)
    _stub(monkeypatch, gateway, update=NEWER)
    monkeypatch.setenv(selfupdate.SKIP_ENV, "1")

    assert CliRunner().invoke(cli.app, ["serve"]).exit_code == 0

    assert gateway["checked"] == []
    assert gateway["started"] == [8787]
    assert selfupdate.SKIP_ENV not in os.environ


def test_self_update_reports_the_latest_release(gateway, monkeypatch) -> None:
    _stub(monkeypatch, gateway, update=None)

    result = CliRunner().invoke(cli.app, ["self-update"])

    assert result.exit_code == 0
    assert "is the latest release" in result.output
    assert gateway["applied"] == []


def test_self_update_installs_without_relaunch(gateway, monkeypatch) -> None:
    _stub(monkeypatch, gateway, update=NEWER)

    result = CliRunner().invoke(cli.app, ["self-update"])

    assert result.exit_code == 0
    assert gateway["applied"] == [None]


def test_self_update_reports_a_failed_check(gateway, monkeypatch) -> None:
    _stub(monkeypatch, gateway, check_error="uv is not on PATH")

    result = CliRunner().invoke(cli.app, ["self-update"])

    assert result.exit_code == 1
    assert "uv is not on PATH" in result.output
