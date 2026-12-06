"""Runtime health in doctor: findings from health checks and the printed section."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_router import cli
from agent_router.clock import FakeClock, format_local
from agent_router.config_model import ClassifierModel, ClassifierSettings
from agent_router.diagnostics import health_findings
from agent_router.health import HealthCheck
from agent_router.jobs import Job, JobRequest, Vote
from agent_router.jobstore import open_jobstore
from agent_router.runner import ResolvedExecutable
from agent_router.store import open_store
from helpers import full_config_text, write_config

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(hours=5)
LAST_OK = NOW - timedelta(days=9)


def classifier_config(config, *, url: str = "http://localhost:11434", kind: str = "ollama"):
    model = ClassifierModel("lfm3", kind, url, "lfm3:1b", 8)  # type: ignore[arg-type]
    return replace(config, classifier=ClassifierSettings(kind=kind, models=(model,)))  # type: ignore[arg-type]


def failing(error_kinds: dict[str, int], *, status: str = "fail", id: str = "classifier:lfm3"):
    return HealthCheck(
        id=id,
        status=status,  # type: ignore[arg-type]
        reason="all 6 votes failed in the last 24 h",
        since=SINCE,
        last_ok=LAST_OK,
        details={"error_kinds": error_kinds},
    )


def test_ok_check_is_one_info_line(config) -> None:
    check = HealthCheck(
        "classifier:lfm3", "ok", "40 votes in the last 24 h, none failed", None, None
    )

    [finding] = health_findings([check], config)

    assert finding.level == "info"
    assert finding.message == "Health classifier:lfm3: ok, 40 votes in the last 24 h, none failed"
    assert finding.hint is None


def test_failing_check_is_a_warning_with_times_in_local_time(config) -> None:
    [finding] = health_findings([failing({"unavailable": 6})], config)

    assert finding.level == "warning"
    assert finding.message == (
        "Health classifier:lfm3: fail, all 6 votes failed in the last 24 h; "
        f"since {format_local(SINCE)}, last ok {format_local(LAST_OK)}"
    )


def test_never_succeeded_check_says_so(config) -> None:
    check = replace(failing({"unavailable": 6}), last_ok=None)

    [finding] = health_findings([check], config)

    assert finding.message.endswith(f"since {format_local(SINCE)}, never ok")


def test_timeouts_on_local_ollama_hint_at_cold_load(config) -> None:
    config = classifier_config(config)

    [finding] = health_findings([failing({"timeout": 6})], config)

    assert finding.hint is not None
    assert "cold" in finding.hint
    assert "aborting load" in finding.hint
    assert "server.log" in finding.hint
    assert "timeout_s" in finding.hint


def test_timeouts_on_a_remote_endpoint_do_not_blame_ollama(config) -> None:
    config = classifier_config(config, url="https://api.example.com", kind="openai")

    [finding] = health_findings([failing({"timeout": 6})], config)

    assert finding.hint is not None
    assert "aborting load" not in finding.hint
    assert "timeout_s" in finding.hint


def test_mixed_errors_follow_the_most_common_kind(config) -> None:
    config = classifier_config(config)

    [finding] = health_findings([failing({"unavailable": 4, "timeout": 2})], config)

    assert finding.hint is not None
    assert "endpoint" in finding.hint
    assert "aborting load" not in finding.hint


@pytest.mark.parametrize("kind", ["http_401", "http_500", "no_api_key"])
def test_key_and_status_errors_hint_at_key_and_url(config, kind: str) -> None:
    [finding] = health_findings([failing({kind: 6})], classifier_config(config))

    assert finding.hint is not None
    assert "key" in finding.hint
    assert "url" in finding.hint


def test_unknown_check_prints_the_reason_without_a_hint(config) -> None:
    [finding] = health_findings([failing({}, id="queue")], config)

    assert finding.level == "warning"
    assert finding.hint is None


def test_warn_check_of_an_unknown_error_kind_has_no_hint(config) -> None:
    [finding] = health_findings([failing({"weird": 3}, status="warn")], classifier_config(config))

    assert finding.level == "warning"
    assert finding.hint is None


# --- the doctor command ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "SystemClock", lambda: FakeClock(NOW))


@pytest.fixture
def fake_harnesses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "resolve_executable", lambda name: ResolvedExecutable(None, False))
    monkeypatch.setattr(cli, "_harness_version", lambda exe: None)


@pytest.fixture
def gateway_up(monkeypatch: pytest.MonkeyPatch) -> None:
    class Gateway:
        def get(self, path: str, **params) -> dict:
            if path == "/api/v1/snapshot":
                return {"pools": []}
            return {"seq": 0, "subscribers": {}}

    monkeypatch.setattr(cli, "_gateway", lambda: Gateway())


def record_votes(home: Path, config, error: str | None, count: int) -> None:
    store = open_store(config.storage, home)
    try:
        jobs = open_jobstore(config.storage, home, store)
        jobs.create(
            Job(
                id="j_1",
                request=JobRequest("task", Path("/work/project")),
                status="completed",
                tier="standard",
                tier_source="caller",
                repo_root=None,
                created_at=NOW - timedelta(hours=1),
            )
        )
        for n in range(count):
            vote = Vote("lfm3", "lfm3:1b", None if error else "cheap", None, 8000, error)
            jobs.add_vote("j_1", vote, NOW - timedelta(minutes=30 + n))
    finally:
        store.close()


def test_doctor_prints_runtime_health_with_hint(
    home, frozen_clock, gateway_up, fake_harnesses
) -> None:
    config = write_config(home, full_config_text())
    record_votes(home, config, "timeout", 6)

    result = CliRunner().invoke(cli.app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert "Runtime health" in result.output
    assert "Warning: Health classifier:lfm3: fail, all 6 votes failed" in result.output
    assert "last ok never" not in result.output
    assert "never ok" in result.output
    assert "  hint: " in result.output


def test_doctor_runtime_health_says_ok_briefly(
    home, frozen_clock, gateway_up, fake_harnesses
) -> None:
    config = write_config(home, full_config_text())
    record_votes(home, config, None, 6)

    result = CliRunner().invoke(cli.app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert "Health classifier:lfm3: ok" in result.output
    assert "Warning: Health" not in result.output


def test_doctor_without_votes_shows_only_the_queue_check(
    home, frozen_clock, gateway_up, fake_harnesses, config
) -> None:
    result = CliRunner().invoke(cli.app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert "Health classifier:" not in result.output
    assert "Health queue: ok, no queued jobs" in result.output


def test_doctor_skips_runtime_health_on_a_non_sqlite_store(home, config, capsys) -> None:
    other = replace(config, storage=replace(config.storage, backend="other"))

    cli._doctor_health(other, home, NOW)

    assert "runtime health skipped: supports only the sqlite store" in capsys.readouterr().out


def test_doctor_reports_a_store_that_breaks_runtime_health(
    home, config, capsys, monkeypatch
) -> None:
    import sqlite3

    from agent_router import health

    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(health, "collect", broken)

    cli._doctor_health(config, home, NOW)

    assert "Warning: runtime health: error: file is not a database" in capsys.readouterr().out
