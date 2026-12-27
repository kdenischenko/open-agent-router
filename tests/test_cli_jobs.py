"""Job client commands through a stubbed GatewayClient, without a live server."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from agent_router import cli, cli_common, cli_jobs
from agent_router.client import GatewayError, GatewayUnavailable
from agent_router.clock import format_local
from helpers import requires_git

_RUN_PROMPT = "сделай задачу"  # non-ascii on purpose
_STDIN_PROMPT = "текст из stdin\n"  # non-ascii on purpose
_BOM_PAYLOAD = "строка 1\r\nстрока 2\r\n"  # non-ascii on purpose
_STRIPPED_PROMPT = "строка 1\nстрока 2\n\rа"  # non-ascii on purpose


def make_job(status: str = "completed", **changes) -> dict:
    job = {
        "id": "job-1",
        "status": status,
        "mode": "read",
        "tier": "standard",
        "tier_source": "default",
        "kind": None,
        "caller": None,
        "route": "fake/main",
        "reason": "test reason",
        "approval": None,
        "attempts": [],
        "text": "done",
        "changed_files": [],
        "violations": [],
        "error": None,
        "log_tail": None,
        "created_at": "2026-11-13T09:00:00+00:00",
        "finished_at": "2026-11-13T09:00:01+00:00" if status != "running" else None,
    }
    job.update(changes)
    return job


def make_label_job(job_id: str, **changes) -> dict:
    job = {
        "id": job_id,
        "created_at": "2026-11-13T09:00:00+00:00",
        "kind": "code",
        "tier": "standard",
        "tier_source": "caller",
        "votes": [{"classifier_id": "systemone", "tier": "cheap", "error": None}],
        "prompt": "fix the parser",
        "should_tier": None,
    }
    job.update(changes)
    return job


class FakeGateway:
    def __init__(self, client_token: str, admin_token: str) -> None:
        self.client_token = client_token
        self.admin_token = admin_token
        self.tokens_used: list[str] = []
        self.job = make_job()
        self.error: Exception | None = None
        self.calls: list[tuple[str, str, object]] = []
        self.unblocked: dict = {"blocked": False, "blocked_by": None, "blocked_until": None}
        self.label_jobs: list[dict] = []
        self.stored_labels: dict[str, str] = {}
        self.label_errors: dict[str, GatewayError] = {}

    def get(self, path: str, **params) -> dict:
        self.calls.append(("GET", path, params))
        if self.error is not None:
            raise self.error
        if path == "/api/v1/jobs":
            return {"jobs": [self.job]}
        if path == "/api/v1/tier-labels":
            return {"jobs": self.label_jobs}
        return self.job

    def post(self, path: str, body: dict | None = None) -> dict:
        self.calls.append(("POST", path, body))
        if self.error is not None:
            raise self.error
        if path == "/api/v1/jobs":
            return {"job_id": self.job["id"], "status": "queued"}
        if path.endswith("/unblock"):
            return {"pool": path.rsplit("/", 2)[-2], **self.unblocked}
        if path.endswith("/tier-label"):
            job_id = path.rsplit("/", 2)[-2]
            if job_id in self.label_errors:
                raise self.label_errors[job_id]
            tier = body["should_tier"]
            already = self.stored_labels.get(job_id) == tier
            self.stored_labels[job_id] = tier
            return {
                "job_id": job_id,
                "should_tier": tier,
                "already_labelled": already,
                "rating": {"value": None, "should_tier": tier},
            }
        return self.job


@pytest.fixture(autouse=True)
def isolated_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch, config, tokens) -> FakeGateway:
    fake = FakeGateway(tokens.client, tokens.admin)

    def factory(base_url: str, token: str) -> FakeGateway:
        fake.tokens_used.append(token)
        return fake

    monkeypatch.setattr(cli_common, "make_client", factory)
    return fake


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [("completed", 0), ("partial", 2), ("failed", 3), ("declined", 3), ("cancelled", 3)],
)
def test_result_maps_terminal_status_to_exit_code(
    runner: CliRunner, gateway: FakeGateway, status: str, exit_code: int
) -> None:
    gateway.job = make_job(status)

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == exit_code
    assert gateway.calls == [("GET", "/api/v1/jobs/job-1", {})]


def test_run_keeps_service_line_out_of_stdout(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", _RUN_PROMPT])

    assert result.exit_code == 0
    assert result.stdout == "done\n"
    assert "[agent-router]" not in result.stdout
    assert result.stderr == (
        "[agent-router] job job-1, status completed, route fake/main, "
        "route choice test reason, files changed: 0\n"
        "rate: agent-router rate job-1 good|bad|partial\n"
    )


@pytest.mark.parametrize(("status", "exit_code"), [("failed", 3), ("partial", 2)])
def test_summary_prints_error_for_failed(
    runner: CliRunner, gateway: FakeGateway, status: str, exit_code: int
) -> None:
    gateway.job = make_job(
        status, text=None, error={"code": "executor_error", "message": "empty output"}
    )

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == exit_code
    assert "error executor_error: empty output" in result.stderr


def _attempt(n: int) -> dict:
    return {"n": n, "route": "fake/main", "pool": "pool-a", "outcome": "error"}


@pytest.mark.parametrize(("status", "exit_code"), [("failed", 3), ("partial", 2)])
def test_summary_names_violations_and_the_log_directory(
    runner: CliRunner, gateway: FakeGateway, home: Path, status: str, exit_code: int
) -> None:
    gateway.job = make_job(
        status,
        text=None,
        attempts=[_attempt(1), _attempt(2)],
        violations=["head_moved", "orphan_process"],
        error={"code": "executor_error", "message": "exit code 1"},
    )

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == exit_code
    assert "violations: head_moved, orphan_process" in result.stderr
    assert f"logs: {home / 'jobs' / 'job-1' / 'attempt-2'}" in result.stderr


def test_summary_shows_the_last_log_lines_of_a_failed_job(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    tail = "\n".join(f"line {n}" for n in range(1, 9)) + "\n"
    gateway.job = make_job(
        "failed",
        text=None,
        attempts=[_attempt(1)],
        log_tail=tail,
        error={"code": "executor_error", "message": "exit code 1"},
    )

    result = runner.invoke(cli.app, ["result", "job-1"])

    lines = result.stderr.splitlines()
    start = lines.index("last log lines:")
    assert lines[start + 1 : start + 6] == [f"  line {n}" for n in range(4, 9)]
    assert lines[start + 6].startswith("rate:")


def test_summary_warns_when_a_read_job_changed_files(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    changed = [f"src/file{n}.py" for n in range(7)]
    gateway.job = make_job("partial", mode="read", changed_files=changed)

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 2
    expected = (
        "warning: the read job changed 7 files: src/file0.py, src/file1.py, src/file2.py, "
        "src/file3.py, src/file4.py and 2 more"
    )
    assert expected in result.stderr


def test_summary_of_a_clean_job_has_no_extra_lines(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job = make_job("completed", mode="write", changed_files=["src/demo.py"])

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 0
    assert "warning" not in result.stderr
    assert "violations" not in result.stderr
    assert "logs:" not in result.stderr


def test_summary_explains_declined(runner: CliRunner, gateway: FakeGateway) -> None:
    # the gateway sends no error for a declined job
    gateway.job = make_job("declined", text=None, error=None)

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 3
    assert "declined: confirmation refused and no other route matches" in result.stderr


def test_summary_labels_reason_as_route_choice(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 0
    assert "route choice test reason" in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["run", _RUN_PROMPT, "--json"],
        ["wait", "job-1", "--json"],
        ["result", "job-1", "--json"],
    ],
)
def test_json_output_is_parseable(runner: CliRunner, gateway: FakeGateway, args: list[str]) -> None:
    result = runner.invoke(cli.app, args)

    assert result.exit_code == 0
    assert json.loads(result.stdout) == gateway.job


def test_run_reads_prompt_from_file(
    runner: CliRunner, gateway: FakeGateway, tmp_path: Path
) -> None:
    file_prompt = "текст из файла\nвторая строка"  # non-ascii on purpose
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text(file_prompt, encoding="utf-8")

    result = runner.invoke(cli.app, ["run", "--no-wait", "--prompt-file", str(prompt_file)])

    assert result.exit_code == 0
    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs")
    assert body["prompt"] == file_prompt


def test_run_reads_prompt_from_stdin(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "-"], input=_STDIN_PROMPT)

    assert result.exit_code == 0
    assert gateway.calls[0][2]["prompt"] == _STDIN_PROMPT


def test_run_rejects_non_utf8_stdin(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "-"], input=b"\xff")

    assert result.exit_code == 1
    assert "prompt on stdin is not UTF-8" in result.stderr
    assert gateway.calls == []


def test_run_reads_utf8_stdin_bytes(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "-"], input=_STDIN_PROMPT.encode())

    assert result.exit_code == 0
    assert gateway.calls[0][2]["prompt"] == _STDIN_PROMPT


def test_run_prompt_file_error_hides_path(
    runner: CliRunner, gateway: FakeGateway, tmp_path: Path
) -> None:
    missing = tmp_path / "отсутствующий промпт.txt"  # non-ascii on purpose

    result = runner.invoke(cli.app, ["run", "--prompt-file", str(missing)])

    assert result.exit_code == 1
    assert "could not read prompt file:" in result.stderr
    assert missing.name not in result.stderr
    assert gateway.calls == []


def test_run_prompt_file_not_utf8_is_short_error(
    runner: CliRunner, gateway: FakeGateway, tmp_path: Path
) -> None:
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_bytes(b"\xff\xfe\x00broken")

    result = runner.invoke(cli.app, ["run", "--prompt-file", str(prompt_file)])

    assert result.exit_code == 1
    assert "prompt file is not UTF-8" in result.stderr
    assert not isinstance(result.exception, UnicodeDecodeError)
    assert gateway.calls == []


_BOM_CRLF = b"\xef\xbb\xbf" + _BOM_PAYLOAD.encode() + b"\r\xd0\xb0"


def test_run_stdin_drops_bom_and_crlf(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "-"], input=_BOM_CRLF)

    assert result.exit_code == 0, result.output
    assert gateway.calls[0][2]["prompt"] == _STRIPPED_PROMPT


def test_run_prompt_file_drops_bom_and_crlf(
    runner: CliRunner, gateway: FakeGateway, tmp_path: Path
) -> None:
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_bytes(_BOM_CRLF)

    result = runner.invoke(cli.app, ["run", "--no-wait", "--prompt-file", str(prompt_file)])

    assert result.exit_code == 0, result.output
    assert gateway.calls[0][2]["prompt"] == _STRIPPED_PROMPT


def test_prompt_file_content_is_not_parsed_as_options(
    runner: CliRunner, gateway: FakeGateway, tmp_path: Path
) -> None:
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("--mode write", encoding="utf-8")

    result = runner.invoke(cli.app, ["run", "--no-wait", "--prompt-file", str(prompt_file)])

    assert result.exit_code == 0
    assert gateway.calls[0][2]["prompt"] == "--mode write"
    assert gateway.calls[0][2]["mode"] == "read"


def test_no_wait_prints_only_job_id(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 0
    assert result.stdout == "job-1\n"
    assert result.stderr == ""
    assert len(gateway.calls) == 1


def test_wait_for_running_job_returns_four_and_hint(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    gateway.job = make_job("running", text=None)

    result = runner.invoke(cli.app, ["wait", "job-1", "--timeout", "1"])

    assert result.exit_code == 4
    assert result.stdout == ""
    assert "agent-router wait job-1" in result.stderr
    assert gateway.calls == [("GET", "/api/v1/jobs/job-1/wait", {"timeout": 1.0})]


class FakeClock:
    """Test clock: time advances only by the amount of each requested sleep."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class ScriptedGateway:
    """Client with scripted responses; a request may advance the clock."""

    def __init__(
        self,
        responses: list[dict] | None,
        clock: FakeClock,
        advance: float = 0.0,
        unavailable: int = 0,
    ) -> None:
        self.responses = responses
        self.clock = clock
        self.advance = advance
        self.unavailable = unavailable
        self.calls: list[tuple[str, str, object]] = []

    def get(self, path: str, **params) -> dict:
        self.calls.append(("GET", path, params))
        self.clock.now += self.advance
        if self.unavailable:
            self.unavailable -= 1
            raise GatewayUnavailable("gateway unavailable")
        if self.responses is None:
            return make_job("running", text=None)
        return self.responses.pop(0)


def _emit_exit_code(job: dict) -> int:
    try:
        cli_jobs._emit_job(job, as_json=False)
    except typer.Exit as exc:
        return exc.exit_code
    return 0


def test_wait_long_timeout_joins_short_waits() -> None:
    clock = FakeClock()
    gateway = ScriptedGateway(
        [
            make_job("running", text=None),
            make_job("running", text=None),
            make_job("completed"),
        ],
        clock,
        advance=100.0,
    )

    job = cli_jobs._wait_until(gateway, "job-1", 250, clock=clock, sleep=clock.sleep)

    assert job["status"] == "completed"
    assert [call[2]["timeout"] for call in gateway.calls] == [100.0, 100.0, 50.0]
    assert _emit_exit_code(job) == 0


def test_wait_survives_short_outage() -> None:
    clock = FakeClock()
    gateway = ScriptedGateway([make_job("completed")], clock, unavailable=2)

    job = cli_jobs._wait_until(gateway, "job-1", 250, clock=clock, sleep=clock.sleep)

    assert job["status"] == "completed"
    assert clock.sleeps == [1.0, 1.0]
    assert _emit_exit_code(job) == 0


def test_wait_gives_up_after_10s_outage() -> None:
    clock = FakeClock()
    gateway = ScriptedGateway([], clock, unavailable=11)

    with pytest.raises(GatewayUnavailable):
        cli_jobs._wait_until(gateway, "job-1", 250, clock=clock, sleep=clock.sleep)

    assert clock.sleeps == [1.0] * 10
    assert len(gateway.calls) == 11


def test_wait_outage_measured_in_seconds_not_attempts() -> None:
    clock = FakeClock()
    gateway = ScriptedGateway([], clock, advance=4.0, unavailable=100)

    with pytest.raises(GatewayUnavailable):
        cli_jobs._wait_until(gateway, "job-1", 250, clock=clock, sleep=clock.sleep)

    assert len(gateway.calls) == 3
    assert clock.now <= 16.0


def test_wait_timeout_returns_running(capsys: pytest.CaptureFixture[str]) -> None:
    clock = FakeClock()
    gateway = ScriptedGateway(None, clock, advance=100.0)

    job = cli_jobs._wait_until(gateway, "job-1", 250, clock=clock, sleep=clock.sleep)

    assert job["status"] == "running"
    with pytest.raises(typer.Exit) as exc:
        cli_jobs._emit_job(job, as_json=False)
    assert exc.value.exit_code == 4
    assert "agent-router wait job-1" in capsys.readouterr().err


def test_wait_zero_timeout_one_request() -> None:
    clock = FakeClock()
    gateway = ScriptedGateway([make_job("running", text=None)], clock)

    job = cli_jobs._wait_until(gateway, "job-1", 0, clock=clock, sleep=clock.sleep)

    assert job["status"] == "running"
    assert gateway.calls == [("GET", "/api/v1/jobs/job-1/wait", {"timeout": 0.0})]


def test_wait_instant_running_no_busy_loop() -> None:
    clock = FakeClock()
    gateway = ScriptedGateway(None, clock)

    job = cli_jobs._wait_until(gateway, "job-1", 250, clock=clock, sleep=clock.sleep)

    assert job["status"] == "running"
    assert len(gateway.calls) <= 250
    assert len(clock.sleeps) >= len(gateway.calls) - 1
    assert set(clock.sleeps) == {1.0}


def test_queue_full_returns_six_with_specific_message(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    gateway.error = GatewayError(429, "queue_full", "queue is full, try again later")

    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 6
    assert "queue is full, try again later" in result.stderr


@pytest.mark.parametrize(
    "error",
    [
        GatewayUnavailable("gateway unavailable"),
        GatewayError(401, "unauthorized", "no token or it is invalid"),
        GatewayError(403, "forbidden", "admin token required"),
    ],
)
def test_unavailable_or_rejected_token_returns_five(
    runner: CliRunner, gateway: FakeGateway, error: Exception
) -> None:
    gateway.error = error

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 5


def test_unprocessable_request_returns_six(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.error = GatewayError(422, "bad_prompt", "empty prompt")

    result = runner.invoke(cli.app, ["run", "--no-wait", " "])

    assert result.exit_code == 6
    assert "empty prompt" in result.stderr


@requires_git
def test_run_timeout_bounds(runner, monkeypatch, home, submit_gateway, timeout_boundary):
    timeout, accepted = timeout_boundary
    monkeypatch.setattr(cli_common, "make_client", lambda *_: submit_gateway)
    result = runner.invoke(
        cli.app, ["run", "--cwd", str(home), "--timeout", str(timeout), "--no-wait", "job"]
    )
    assert result.exit_code == (0 if accepted else 6), result.output
    if not accepted:
        assert "timeout_s out of range 30..14400" in result.stderr


def test_run_sends_options_and_absolute_cwd(
    runner: CliRunner, gateway: FakeGateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "каталог задачи"  # non-ascii on purpose
    work.mkdir()
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        cli.app,
        [
            "run",
            "--cwd",
            "каталог задачи",  # non-ascii on purpose
            "--mode",
            "write",
            "--tier",
            "strong",
            "--caller",
            "agent-a",
            "--route",
            "fake/main",
            "--timeout",
            "45",
            "--no-wait",
            _RUN_PROMPT,
        ],
    )

    assert result.exit_code == 0
    body = gateway.calls[0][2]
    request_id = body.pop("request_id")
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)
    assert body == {
        "prompt": _RUN_PROMPT,
        "cwd": str(work.resolve()),
        "mode": "write",
        "tier": "strong",
        "caller": "agent-a",
        "route": "fake/main",
        "timeout_s": 45,
    }
    assert gateway.tokens_used == [gateway.client_token]


def test_run_saves_read_result(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job.update(text=None, result_path="report.md", result_size=1500, result_head="preview")
    result = runner.invoke(cli.app, ["run", "prompt", "--out", "report.md", "--overwrite"])
    assert result.exit_code == 0
    assert "report.md (1500 bytes)\npreview" in result.stdout
    body = gateway.calls[0][2]
    assert isinstance(body, dict)
    assert body["result_path"] == "report.md"
    assert body["overwrite"] is True


def test_run_sends_effort(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "--effort", "high", _RUN_PROMPT])

    assert result.exit_code == 0
    assert gateway.calls[0][2]["effort"] == "high"


def test_run_sends_worktree_isolation(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(
        cli.app, ["run", "--no-wait", "--mode", "write", "--worktree", _RUN_PROMPT]
    )

    assert result.exit_code == 0
    assert gateway.calls[0][2]["isolation"] == "worktree"


def test_run_sends_task_profile(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(
        cli.app,
        [
            "run",
            "--no-wait",
            "--work",
            "fix",
            "--skill",
            "python",
            "--skill",
            "testing",
            "--scope",
            "multi_file",
            "--domain",
            "interface",
            _RUN_PROMPT,
        ],
    )

    assert result.exit_code == 0
    body = gateway.calls[0][2]
    assert body["task_profile"] == {
        "work": "fix",
        "skills": ["python", "testing"],
        "scope": "multi_file",
        "domain": "interface",
    }


def test_run_sends_exclude_pools_as_a_list(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(
        cli.app,
        [
            "run",
            "--no-wait",
            "--exclude-pool",
            "claude-pro",
            "--exclude-pool",
            "kimi-code",
            _RUN_PROMPT,
        ],
    )

    assert result.exit_code == 0
    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs")
    assert body["exclude_pools"] == ["claude-pro", "kimi-code"]


def test_run_omits_exclude_pools_without_the_option(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 0
    assert "exclude_pools" not in gateway.calls[0][2]


def test_run_sends_review_of_as_a_review_job(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "--review-of", "j_1", _RUN_PROMPT])

    assert result.exit_code == 0
    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs")
    assert body["review_of"] == "j_1"
    assert body["kind"] == "review"


def test_run_sends_resume_of(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "--resume-of", "j_1", _RUN_PROMPT])

    assert result.exit_code == 0
    method, path, body = gateway.calls[0]
    assert (method, path) == ("POST", "/api/v1/jobs")
    assert body["resume_of"] == "j_1"
    assert "kind" not in body


def test_run_omits_resume_of_without_the_option(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 0
    assert "resume_of" not in gateway.calls[0][2]


def test_run_omits_review_of_without_the_option(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 0
    body = gateway.calls[0][2]
    assert "review_of" not in body
    assert "kind" not in body


def test_run_sends_structured_findings_only_with_the_option(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    ordinary = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])
    structured = runner.invoke(
        cli.app,
        ["run", "--no-wait", "--kind", "review", "--structured-findings", _RUN_PROMPT],
    )

    assert ordinary.exit_code == 0
    assert structured.exit_code == 0
    assert "structured_findings" not in gateway.calls[0][2]
    assert gateway.calls[1][2]["structured_findings"] is True


def test_result_reads_job_with_client_token(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 0
    assert gateway.calls == [("GET", "/api/v1/jobs/job-1", {})]
    assert gateway.tokens_used == [gateway.client_token]


def test_client_command_inside_a_job_prefers_its_job_credential(
    runner: CliRunner, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_JOB_TOKEN", "job-credential")

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 0
    assert gateway.tokens_used == ["job-credential"]


def test_admin_command_inside_a_job_still_requires_the_admin_token(
    gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_JOB_TOKEN", "job-credential")

    cli_common._gateway(admin=True)

    assert gateway.tokens_used == [gateway.admin_token]


def test_nested_job_rejection_reaches_the_cli_user(
    runner: CliRunner, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_JOB_TOKEN", "job-credential")
    gateway.error = GatewayError(
        422, "nested_job", "gateway jobs cannot submit nested jobs: parent job j_parent"
    )

    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 6
    assert "request denied" in result.stderr
    assert "parent job j_parent" in result.stderr
    assert gateway.tokens_used == ["job-credential"]


def test_result_reads_by_request_id(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(
        cli.app, ["result", "--request-id", "req-1", "--caller", "agent-a", "--verbose", "--json"]
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout)["id"] == "job-1"
    assert gateway.calls == [
        (
            "GET",
            "/api/v1/jobs/by-request-id",
            {"request_id": "req-1", "caller": "agent-a", "verbose": "true"},
        )
    ]


@pytest.mark.parametrize(
    "args", [[], ["job-1", "--request-id", "req-1"], ["job-1", "--caller", "x"]]
)
def test_result_requires_one_identifier(runner, gateway, args) -> None:
    result = runner.invoke(cli.app, ["result", *args])

    assert result.exit_code == 2
    message = (
        "specify --request-id when using --caller" if "--caller" in args else "provide exactly one"
    )
    # a narrow console boxes the error and wraps the message: compare it without colours and borders
    flat = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.output).replace("│", " ").split())
    assert message in flat
    assert gateway.calls == []


# --- ratings ------------------------------------------------------------------------


def test_rate_posts_rating_and_prints_summary(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(
        cli.app,
        [
            "rate",
            "job-1",
            "good",
            "--should-tier",
            "cheap",
            "--by",
            "agent-a",
            "--note",
            "a note",
        ],
    )

    assert result.exit_code == 0
    assert gateway.calls == [
        (
            "POST",
            "/api/v1/jobs/job-1/rating",
            {"value": "good", "should_tier": "cheap", "by": "agent-a", "note": "a note"},
        )
    ]
    assert gateway.tokens_used == [gateway.client_token]
    assert "rating recorded" in result.stdout
    assert "job-1" in result.stdout


def test_rate_sends_only_given_options(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["rate", "job-1", "bad"])

    assert result.exit_code == 0
    assert gateway.calls == [("POST", "/api/v1/jobs/job-1/rating", {"value": "bad"})]


def test_rate_conflict_returns_six(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.error = GatewayError(409, "job_not_finished", "job not finished yet: running")

    result = runner.invoke(cli.app, ["rate", "job-1", "good"])

    assert result.exit_code == 6
    assert "job not finished yet: running" in result.stderr


def test_labels_lists_text_and_forwards_filters(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.label_jobs = [
        make_label_job(
            "job-1",
            kind="research",
            votes=[{"classifier_id": "gemma", "tier": None, "error": "timeout"}],
        )
    ]

    result = runner.invoke(
        cli.app,
        [
            "tier-labels",
            "--kind",
            "research",
            "--since",
            "2026-11-01",
            "--until",
            "2026-12-01",
            "--limit",
            "10",
            "--all",
        ],
    )

    assert result.exit_code == 0, result.output
    assert gateway.calls == [
        (
            "GET",
            "/api/v1/tier-labels",
            {
                "kind": "research",
                "since": "2026-11-01",
                "until": "2026-12-01",
                "limit": 10,
                "unlabelled": "false",
            },
        )
    ]
    assert "job-1\t" in result.stdout
    assert "research\tstandard (caller)\tgemma: failed (timeout)\tfix the parser" in result.stdout


def test_labels_json_returns_the_same_job_data(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.label_jobs = [make_label_job("job-1")]

    result = runner.invoke(cli.app, ["tier-labels", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"jobs": gateway.label_jobs}
    assert gateway.calls[0][2]["unlabelled"] is None


def test_label_ids_posts_each_and_a_repeat_is_already_labelled(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    first = runner.invoke(cli.app, ["tier-label", "job-1", "job-2", "--tier", "strong"])
    second = runner.invoke(cli.app, ["tier-label", "job-1", "--tier", "strong"])

    assert first.exit_code == 0, first.output
    assert first.stdout.count("labelled:") == 2
    assert "labelled 2, already labelled 0, rejected 0" in first.stdout
    assert second.exit_code == 0
    assert "already labelled: job-1 — strong" in second.stdout
    assert "labelled 0, already labelled 1, rejected 0" in second.stdout
    assert gateway.stored_labels == {"job-1": "strong", "job-2": "strong"}


def test_label_stdin_continues_and_reports_all_counts(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    gateway.label_errors["missing"] = GatewayError(404, "job_not_found", "job not found: missing")

    result = runner.invoke(
        cli.app,
        ["tier-label", "-"],
        input="job-1 cheap\njob-2 huge\nmissing standard\nbadline\njob-1 cheap\n",
    )

    assert result.exit_code == 1
    assert "labelled 1, already labelled 1, rejected 3" in result.stdout
    assert "rejected job-2: unknown tier: huge" in result.stderr
    assert "rejected missing: job not found: missing" in result.stderr
    assert "rejected stdin line 4: expected 'job-id tier'" in result.stderr
    assert gateway.stored_labels == {"job-1": "cheap"}


def test_label_bad_common_tier_rejects_every_id_without_writes(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    result = runner.invoke(cli.app, ["tier-label", "job-1", "job-2", "--tier", "huge"])

    assert result.exit_code == 1
    assert "labelled 0, already labelled 0, rejected 2" in result.stdout
    assert gateway.calls == []


def test_label_interactive_confirm_correct_and_stop(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    gateway.label_jobs = [make_label_job(f"job-{n}") for n in (1, 2, 3)]

    result = runner.invoke(cli.app, ["tier-label"], input="\nstrong\nq\n")

    assert result.exit_code == 0, result.output
    assert gateway.stored_labels == {"job-1": "standard", "job-2": "strong"}
    assert "labelled 2, already labelled 0, rejected 0" in result.stdout
    assert "job-3" in result.stdout
    assert result.stdout.count("enter confirms") == 3


def test_label_interactive_bad_tier_reprompts_and_skip_stores_nothing(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    gateway.label_jobs = [make_label_job("job-1")]

    result = runner.invoke(cli.app, ["tier-label"], input="huge\ns\n")

    assert result.exit_code == 0, result.output
    assert "unknown tier: huge; choose cheap, standard or strong" in result.stderr
    assert "skipped: job-1" in result.stdout
    assert "labelled 0, already labelled 0, rejected 0" in result.stdout
    assert gateway.stored_labels == {}


def test_label_interactive_empty_list(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["tier-label"])

    assert result.exit_code == 0
    assert result.stdout == "no jobs to label\n"


@pytest.mark.parametrize(
    "arguments",
    [
        ["tier-label", "--tier", "cheap"],
        ["tier-label", "job-1"],
        ["tier-label", "-", "job-1"],
        ["tier-label", "-", "--tier", "cheap"],
    ],
)
def test_label_rejects_ambiguous_arguments(
    runner: CliRunner, gateway: FakeGateway, arguments: list[str]
) -> None:
    result = runner.invoke(cli.app, arguments)

    assert result.exit_code == 1
    assert gateway.calls == []


def test_result_hints_rate_for_unrated_job(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 0
    assert "rate: agent-router rate job-1 good|bad|partial" in result.stderr


def test_result_hints_rate_for_tier_only_label(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job = make_job(rating={"value": None, "should_tier": "standard"})

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 0
    assert "rate: agent-router rate job-1 good|bad|partial" in result.stderr


def test_result_has_no_rate_hint_for_rated_job(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job = make_job(rating={"value": "good", "should_tier": None})

    result = runner.invoke(cli.app, ["result", "job-1"])

    assert result.exit_code == 0
    assert "rate:" not in result.stderr


def test_wait_hints_rate_for_unrated_job(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["wait", "job-1", "--timeout", "1"])

    assert result.exit_code == 0
    assert "rate: agent-router rate job-1 good|bad|partial" in result.stderr


def test_cancel_posts_action(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job = make_job("cancelled", text=None)

    result = runner.invoke(cli.app, ["cancel", "job-1"])

    assert result.exit_code == 0
    assert gateway.calls == [("POST", "/api/v1/jobs/job-1/cancel", None)]
    assert result.stdout == "Job job-1: cancelled\n"


def test_cancel_of_running_job_says_it_is_stopping(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job = make_job("running", text=None, cancel_requested=True)

    result = runner.invoke(cli.app, ["cancel", "job-1"])

    assert result.exit_code == 0
    assert result.stdout.startswith("Job job-1: cancel requested")
    assert "agent-router wait job-1" in result.stdout


def test_jobs_lists_route_tier_and_creation_time(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["jobs"])

    assert result.exit_code == 0
    created = format_local("2026-11-13T09:00:00+00:00")
    assert result.stdout.splitlines() == [f"job-1\tcompleted\tfake/main\tstandard\t{created}"]


def test_approve_names_the_next_step(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job = make_job("queued", text=None, route=None, finished_at=None)

    result = runner.invoke(cli.app, ["approve", "job-1"])

    assert result.exit_code == 0
    assert "approved: follow the job with agent-router wait job-1" in result.stderr


def test_approve_of_a_finished_job_shows_no_next_step(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    result = runner.invoke(cli.app, ["approve", "job-1"])

    assert result.exit_code == 0
    assert "agent-router wait" not in result.stderr


def test_jobs_filters_by_status(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["jobs", "--status", "running"])

    assert result.exit_code == 0
    assert "job-1" in result.stdout
    assert gateway.calls == [("GET", "/api/v1/jobs", {"status": "running", "tier_source": None})]


def test_jobs_filters_by_tier_source(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["jobs", "--tier-source", "needs_triage"])

    assert result.exit_code == 0
    assert "job-1" in result.stdout
    assert gateway.calls == [
        ("GET", "/api/v1/jobs", {"status": None, "tier_source": "needs_triage"})
    ]


@pytest.mark.parametrize("action", ["approve", "deny"])
def test_approval_commands_use_admin_token(
    runner: CliRunner, gateway: FakeGateway, action: str
) -> None:
    result = runner.invoke(cli.app, [action, "job-1"])

    assert result.exit_code == 0
    assert gateway.calls == [("POST", f"/api/v1/jobs/job-1/{action}", None)]
    assert gateway.tokens_used == [gateway.admin_token]


def test_unblock_uses_admin_token(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["unblock", "pool-a"])

    assert result.exit_code == 0
    assert gateway.calls == [("POST", "/api/v1/pools/pool-a/unblock", None)]
    assert gateway.tokens_used == [gateway.admin_token]
    assert result.stdout == "Pool pool-a: unblocked\n"


def test_unblock_says_which_window_still_blocks(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.unblocked = {
        "blocked": True,
        "blocked_by": "5h",
        "blocked_until": "2026-11-13T12:00:00+00:00",
    }

    result = runner.invoke(cli.app, ["unblock", "pool-a"])

    assert result.exit_code == 0
    assert result.stdout.startswith("Pool pool-a: manual block removed, but window 5h is exhausted")
    assert "until" in result.stdout
    assert "the pool stays excluded" in result.stdout


def test_unblock_without_window_deadline(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.unblocked = {"blocked": True, "blocked_by": "week", "blocked_until": None}

    result = runner.invoke(cli.app, ["unblock", "pool-a"])

    assert result.exit_code == 0
    assert "window week is exhausted;" in result.stdout
    assert "exhausted until" not in result.stdout


# --- exit codes through the real client ---------------------------------------------------


@pytest.mark.parametrize("command", [["status"], ["result", "job-1"]])
@pytest.mark.parametrize(
    ("status", "body", "headers", "exit_code"),
    [
        (404, b'{"error": {"code": "not_found", "message": "x"}}', None, 6),
        (401, b'{"error": {"code": "unauthorized", "message": "x"}}', None, 5),
        (500, b"<html>", None, 1),
        (302, b"", {"Location": "http://127.0.0.1:9/x"}, 1),
        (200, b"<html>", None, 1),
    ],
)
def test_cli_exit_codes_through_real_client(
    runner: CliRunner,
    config,
    tokens,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    status: int,
    body: bytes,
    headers: dict[str, str] | None,
    exit_code: int,
) -> None:
    from helpers import http_server

    with http_server(status=status, body=body, headers=headers) as (url, seen):
        monkeypatch.setenv("AGENT_ROUTER_URL", url)
        result = runner.invoke(cli.app, command)
    assert result.exit_code == exit_code, result.output
    assert len(seen) == 1


@pytest.mark.parametrize("command", [["status"], ["result", "job-1"]])
def test_cli_closed_port_through_real_client_returns_five(
    runner: CliRunner, config, tokens, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    from helpers import closed_port_url

    monkeypatch.setenv("AGENT_ROUTER_URL", closed_port_url())
    assert runner.invoke(cli.app, command).exit_code == 5


# --- approve waits for a queued job -------------------------------------------------------


class ApprovalGateway:
    """Answers approve/deny with scripted errors before the final job."""

    def __init__(self, errors: list[Exception], clock: FakeClock, forever: bool = False) -> None:
        self.errors = errors
        self.clock = clock
        self.forever = forever
        self.calls: list[str] = []

    def post(self, path: str, body: dict | None = None) -> dict:
        self.calls.append(path)
        if self.forever:
            raise self.errors[0]
        if self.errors:
            raise self.errors.pop(0)
        return make_job("queued", text=None)


def _queued() -> GatewayError:
    return GatewayError(409, "wrong_state", "job is not awaiting approval: queued")


def test_approve_retries_while_job_is_queued() -> None:
    clock = FakeClock()
    gateway = ApprovalGateway([_queued(), _queued()], clock)

    job = cli_jobs._approve_when_ready(gateway, "job-1", "approve", clock=clock, sleep=clock.sleep)

    assert job["status"] == "queued"
    assert gateway.calls == ["/api/v1/jobs/job-1/approve"] * 3
    assert clock.sleeps == [0.5, 0.5]


def test_approve_gives_up_after_deadline() -> None:
    clock = FakeClock()
    gateway = ApprovalGateway([_queued()], clock, forever=True)

    with pytest.raises(GatewayError) as caught:
        cli_jobs._approve_when_ready(gateway, "job-1", "deny", clock=clock, sleep=clock.sleep)

    assert caught.value.status == 409
    assert clock.now <= 10.5
    assert len(gateway.calls) > 2


@pytest.mark.parametrize(
    "error",
    [
        GatewayError(409, "wrong_state", "job is not awaiting approval: running"),
        GatewayError(409, "wrong_state", "approval deadline expired"),
        GatewayError(404, "not_found", "job not found: job-1"),
    ],
)
def test_approve_does_not_retry_other_errors(error: GatewayError) -> None:
    clock = FakeClock()
    gateway = ApprovalGateway([error], clock)

    with pytest.raises(GatewayError):
        cli_jobs._approve_when_ready(gateway, "job-1", "approve", clock=clock, sleep=clock.sleep)

    assert len(gateway.calls) == 1
    assert clock.sleeps == []


def test_run_stops_early_when_the_job_awaits_approval(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    gateway.job = make_job("awaiting_approval", text=None, finished_at=None)

    result = runner.invoke(cli.app, ["run", _RUN_PROMPT])

    assert result.exit_code == 4
    waits = [call for call in gateway.calls if call[1].endswith("/wait")]
    assert waits == [("GET", "/api/v1/jobs/job-1/wait", {"timeout": 2})]
    assert "job awaits approval: agent-router approve job-1" in result.stderr
    assert "still running" not in result.stderr


def test_run_keeps_waiting_while_the_job_runs(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job = make_job("running", text=None)

    result = runner.invoke(cli.app, ["run", _RUN_PROMPT])

    assert result.exit_code == 4
    waits = [call[2] for call in gateway.calls if call[1].endswith("/wait")]
    assert waits == [{"timeout": 2}, {"timeout": 98}]
    assert "job still running; retry: agent-router wait job-1" in result.stderr


def test_wait_on_a_job_awaiting_approval_names_approve(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    gateway.job = make_job("awaiting_approval", text=None, finished_at=None)

    result = runner.invoke(cli.app, ["wait", "job-1"])

    assert result.exit_code == 4
    assert "job awaits approval: agent-router approve job-1" in result.stderr


_DEADLINE = "2026-11-13T09:10:00+00:00"


def test_cli_wait_stops_on_awaiting_approval(capsys: pytest.CaptureFixture[str]) -> None:
    clock = FakeClock()
    waiting = make_job(
        "awaiting_approval",
        text=None,
        finished_at=None,
        approval={"route": "fake/main", "deadline": _DEADLINE},
    )
    gateway = ScriptedGateway([waiting] * 5, clock)

    job = cli_jobs._wait_until(gateway, "job-1", 250, clock=clock, sleep=clock.sleep)

    assert job["status"] == "awaiting_approval"
    assert len(gateway.calls) == 1
    assert _emit_exit_code(job) == 4
    err = capsys.readouterr().err
    assert (
        f"job awaits approval: agent-router approve job-1 before {format_local(_DEADLINE)}, "
        "then agent-router wait job-1"
    ) in err


def test_cli_deny_names_denied_route(runner: CliRunner, gateway: FakeGateway) -> None:
    gateway.job = make_job("queued", text=None, finished_at=None, route="fake/main")

    result = runner.invoke(cli.app, ["deny", "job-1"])

    assert result.exit_code == 0
    assert "denied route fake/main: the job looks for another route" in result.stderr


def test_run_sends_prefer_routes_as_a_list(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(
        cli.app,
        ["run", "--no-wait", "--prefer-route", "b/main", "--prefer-route", "a/main", _RUN_PROMPT],
    )

    assert result.exit_code == 0
    body = gateway.calls[0][2]
    assert body["prefer_routes"] == ["b/main", "a/main"]
    assert "route" not in body


def test_run_omits_prefer_routes_without_the_option(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 0
    assert "prefer_routes" not in gateway.calls[0][2]


def test_run_generates_a_request_id(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 0
    request_id = gateway.calls[0][2]["request_id"]
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)


def test_run_sends_the_given_request_id(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "--request-id", "my-id", _RUN_PROMPT])

    assert result.exit_code == 0
    assert gateway.calls[0][2]["request_id"] == "my-id"


def test_run_retries_a_lost_submit_with_the_same_request_id(
    runner: CliRunner, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(cli_jobs, "retry_pause", pauses.append)
    failures = [GatewayUnavailable("gateway unavailable")] * 2
    plain_post = gateway.post

    def flaky_post(path: str, body: dict | None = None) -> dict:
        if path == "/api/v1/jobs" and failures:
            gateway.calls.append(("POST", path, body))
            raise failures.pop()
        return plain_post(path, body)

    monkeypatch.setattr(gateway, "post", flaky_post)

    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 0, result.output
    submits = [body for _, path, body in gateway.calls if path == "/api/v1/jobs"]
    assert len(submits) == 3
    assert len({body["request_id"] for body in submits}) == 1
    assert len(pauses) == 2


def test_run_gives_up_after_two_retries(
    runner: CliRunner, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_jobs, "retry_pause", lambda seconds: None)
    gateway.error = GatewayUnavailable("gateway unavailable")

    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 5
    assert len([call for call in gateway.calls if call[1] == "/api/v1/jobs"]) == 3


def test_run_does_not_retry_a_rejected_submit(
    runner: CliRunner, gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_jobs, "retry_pause", lambda seconds: None)
    gateway.error = GatewayError(422, "request_id_conflict", "request id reused")

    result = runner.invoke(cli.app, ["run", "--no-wait", _RUN_PROMPT])

    assert result.exit_code == 6
    assert len(gateway.calls) == 1


def test_run_forwards_an_empty_request_id_for_the_gateway_to_reject(
    runner: CliRunner, gateway: FakeGateway
) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "--request-id", "", _RUN_PROMPT])

    assert result.exit_code == 0
    assert gateway.calls[0][2]["request_id"] == ""


def test_run_sends_the_kind(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "--kind", "research", _RUN_PROMPT])

    assert result.exit_code == 0
    assert gateway.calls[0][2]["kind"] == "research"


def test_run_accepts_kind_review_with_review_of(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(
        cli.app, ["run", "--no-wait", "--kind", "review", "--review-of", "j_1", _RUN_PROMPT]
    )

    assert result.exit_code == 0
    assert gateway.calls[0][2]["kind"] == "review"


def test_run_rejects_another_kind_with_review_of(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(
        cli.app, ["run", "--no-wait", "--kind", "code", "--review-of", "j_1", _RUN_PROMPT]
    )

    assert result.exit_code == 1
    assert "--review-of" in result.output
    assert gateway.calls == []


def test_run_rejects_an_unknown_kind_locally(runner: CliRunner, gateway: FakeGateway) -> None:
    result = runner.invoke(cli.app, ["run", "--no-wait", "--kind", "bogus", _RUN_PROMPT])

    assert result.exit_code == 1
    assert "bogus" in result.output
    assert gateway.calls == []


class RevertJobs:
    def __init__(self, job, attempts) -> None:
        self.job = job
        self.rows = attempts

    def get(self, job_id):
        return self.job if job_id == self.job.id else None

    def attempts(self, job_id):
        return self.rows if job_id == self.job.id else []


class RevertStore:
    def close(self) -> None:
        pass


def _revert_client(monkeypatch, job, attempts) -> None:
    monkeypatch.setattr(cli_jobs, "open_store", lambda *args: RevertStore())
    monkeypatch.setattr(cli_jobs, "open_jobstore", lambda *args: RevertJobs(job, attempts))


def _revert_job(repo: Path, status: str = "completed"):
    return SimpleNamespace(
        id="j_revert",
        status=status,
        repo_root=repo,
        worktree_cwd=None,
        request=SimpleNamespace(mode="write", cwd=repo),
    )


@requires_git
def test_revert_dry_run_then_apply(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config, home: Path
) -> None:
    from agent_router import worktree
    from helpers import git, make_git_repo

    repo = make_git_repo(tmp_path / "repo")
    original = (repo / "README.md").read_bytes()
    artifacts = home / "jobs" / "j_revert" / "attempt-1"
    worktree.capture_before(repo, artifacts)
    (repo / "README.md").write_bytes(b"attempt\r\n")
    (repo / "new.bin").write_bytes(b"\x00\xff\x00")
    assert worktree.capture_after(repo, artifacts) is None
    attempt = SimpleNamespace(n=1, patch_unavailable=None)
    _revert_client(monkeypatch, _revert_job(repo), [attempt])

    dry = runner.invoke(cli.app, ["revert", "j_revert", "--dry-run"])

    assert dry.exit_code == 0, dry.output
    assert "would revert attempt 1" in dry.stdout
    assert "README.md" in dry.stdout and "new.bin" in dry.stdout
    assert (repo / "README.md").read_bytes() == b"attempt\r\n"
    assert (repo / "new.bin").read_bytes() == b"\x00\xff\x00"

    done = runner.invoke(cli.app, ["revert", "j_revert"])

    assert done.exit_code == 0, done.output
    assert "reverted attempt 1" in done.stdout
    assert (repo / "README.md").read_bytes() == original
    assert not (repo / "new.bin").exists()
    assert git(repo, "rev-parse", "HEAD").strip()


@requires_git
def test_revert_isolated_job_changes_only_its_worktree(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config, home: Path
) -> None:
    from agent_router import worktree
    from helpers import make_git_repo

    repo = make_git_repo(tmp_path / "repo")
    original = (repo / "README.md").read_bytes()
    created = worktree.create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")
    artifacts = home / "jobs" / "j_revert" / "attempt-1"
    worktree.capture_before(created.cwd, artifacts)
    (created.cwd / "README.md").write_bytes(b"attempt\n")
    assert worktree.capture_after(created.cwd, artifacts) is None
    (repo / "README.md").write_bytes(b"attempt\n")
    job = _revert_job(repo)
    job.worktree_cwd = created.cwd
    _revert_client(monkeypatch, job, [SimpleNamespace(n=1, patch_unavailable=None)])

    done = runner.invoke(cli.app, ["revert", "j_revert"])

    assert done.exit_code == 0, done.output
    assert (created.cwd / "README.md").read_bytes() == original
    assert (repo / "README.md").read_bytes() == b"attempt\n"


@requires_git
def test_revert_reports_later_edit_and_unavailable_patch(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config, home: Path
) -> None:
    from agent_router import worktree
    from helpers import make_git_repo

    repo = make_git_repo(tmp_path / "repo")
    artifacts = home / "jobs" / "j_revert" / "attempt-1"
    worktree.capture_before(repo, artifacts)
    (repo / "README.md").write_bytes(b"attempt\n")
    assert worktree.capture_after(repo, artifacts) is None
    (repo / "README.md").write_bytes(b"later edit\n")
    attempt = SimpleNamespace(n=1, patch_unavailable=None)
    _revert_client(monkeypatch, _revert_job(repo, "partial"), [attempt])

    refused = runner.invoke(cli.app, ["revert", "j_revert"])

    assert refused.exit_code == 1
    assert "working tree changed after the attempt" in refused.stderr
    assert (repo / "README.md").read_bytes() == b"later edit\n"

    attempt.patch_unavailable = "patch_too_large"
    unavailable = runner.invoke(cli.app, ["revert", "j_revert"])

    assert unavailable.exit_code == 1
    assert "patch_too_large" in unavailable.stderr
