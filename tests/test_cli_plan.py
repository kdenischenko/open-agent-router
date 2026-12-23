"""`agent-router plan check`: exit code and output for a valid plan and for every error case."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_router import cli
from test_plan_block import ERRORS, VALID, body, cheap_plan

VALID_LINES = "Tier: standard\nWork: implement\nScope: multi_module\nReady: true\n"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The command needs no gateway: its home is an empty directory, never the real one."""
    home = tmp_path / "дом шлюза"  # non-ascii on purpose
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def write(directory: Path, text: str, name: str = "issue.md") -> Path:
    """The issue body as a UTF-8 file with exactly the line endings of the text."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8", newline="")
    return path


def check(runner: CliRunner, path: Path, *options: str):
    return runner.invoke(cli.app, ["plan", "check", str(path), *options])


def test_valid_plan_prints_the_routing_fields(runner: CliRunner, tmp_path: Path) -> None:
    path = write(tmp_path / "дом шлюза", body(VALID), "задача.md")  # non-ascii on purpose
    result = check(runner, path)

    assert result.exit_code == 0
    assert result.stdout == VALID_LINES
    assert result.stderr == ""


def test_json_prints_the_plan(runner: CliRunner, tmp_path: Path) -> None:
    result = check(runner, write(tmp_path, body(VALID)), "--json")

    assert result.exit_code == 0
    assert json.loads(result.stdout) == VALID


def test_not_ready_plan_passes_and_says_so(runner: CliRunner, tmp_path: Path) -> None:
    plan = dict(VALID, ready=False, blockers=["the schema is still open"])
    result = check(runner, write(tmp_path, body(plan)))

    assert result.exit_code == 0
    assert result.stdout.endswith("Ready: false\n")


def test_block_is_read_from_a_windows_file(runner: CliRunner, tmp_path: Path) -> None:
    # a byte order mark and CRLF line endings, as Windows editors leave them
    path = tmp_path / "issue.md"
    path.write_bytes(b"\xef\xbb\xbf" + body(VALID).replace("\n", "\r\n").encode("utf-8"))

    assert check(runner, path).stdout == VALID_LINES


@pytest.mark.parametrize(("text", "code", "detail"), ERRORS)
def test_error_exits_non_zero_and_prints_the_code(
    runner: CliRunner, tmp_path: Path, text: str, code: str, detail: str
) -> None:
    result = check(runner, write(tmp_path, text))

    assert result.exit_code == 1
    assert result.stderr == f"{code}: {detail}\n"
    assert result.stdout == ""


@pytest.mark.parametrize(("text", "code", "detail"), ERRORS)
def test_error_as_json(
    runner: CliRunner, tmp_path: Path, text: str, code: str, detail: str
) -> None:
    result = check(runner, write(tmp_path, text), "--json")

    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"error": code, "detail": detail}
    assert result.stderr == ""


def test_malformed_json_exits_non_zero_with_its_code(runner: CliRunner, tmp_path: Path) -> None:
    path = write(tmp_path, body('{"tier": "standard",}'))
    result = check(runner, path, "--json")
    answer = json.loads(result.stdout)

    assert result.exit_code == 1
    assert answer["error"] == "plan_block_invalid"
    assert answer["detail"].startswith("json: ")


def test_file_that_is_not_utf8_is_a_read_error(runner: CliRunner, tmp_path: Path) -> None:
    path = tmp_path / "issue.md"
    path.write_bytes(b"## Classification\n\n```json\n\xff\xfe{}\n```\n")
    result = check(runner, path)

    assert result.exit_code == 1
    assert result.stderr == "read_error: plan file is not UTF-8\n"
    assert json.loads(check(runner, path, "--json").stdout) == {
        "error": "read_error",
        "detail": "plan file is not UTF-8",
    }


def test_unreadable_file_is_a_read_error(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path, body(VALID))

    def refuse(self: Path) -> bytes:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    result = check(runner, path)

    assert result.exit_code == 1
    assert result.stderr == "read_error: could not read plan file: Permission denied\n"


@pytest.mark.parametrize("kind", ["absent", "directory"])
def test_path_that_is_no_file_is_rejected(runner: CliRunner, tmp_path: Path, kind: str) -> None:
    path = tmp_path / "absent.md" if kind == "absent" else tmp_path
    result = check(runner, path)

    assert result.exit_code != 0
    assert result.stdout == ""
    assert "Tier:" not in result.output


def test_standard_input_is_not_read(runner: CliRunner) -> None:
    result = runner.invoke(cli.app, ["plan", "check"], input=body(VALID))

    assert result.exit_code != 0
    assert "Tier:" not in result.output


def test_cheap_plan_at_the_boundary(runner: CliRunner, tmp_path: Path) -> None:
    # one module with existing tests: the lowest tier the signals allow
    result = check(runner, write(tmp_path, body(cheap_plan()), name="cheap.md"), "--json")

    assert result.exit_code == 0
    assert json.loads(result.stdout)["tier"] == "cheap"
