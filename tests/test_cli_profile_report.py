"""Shadow task profile report over a seeded SQLite job history."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_router import cli
from agent_router.jobs import Rating
from agent_router.jobstore import SqliteJobStore
from agent_router.store import SqliteStore
from agent_router.task_profile import TaskProfile, TaskProfileRecord
from helpers import full_config_text, write_config
from test_jobstore_route_samples import make_attempt, make_job, rate

T0 = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)


@pytest.fixture
def profile_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)
    write_config(home, full_config_text())
    return home


def seed(
    home: Path,
    job_id: str,
    *,
    work: str = "fix",
    skills: tuple[str, ...] = ("python", "testing"),
    source: str = "rules",
    route: str | None = "kimi-cli/k3.1-pro",
    status: str = "completed",
    error_code: str | None = None,
    rating: str | None = "good",
    tier_label: str | None = None,
    attempt_outcome: str = "ok",
    domain: str | None = None,
    domain_source: str | None = None,
    domain_confidence: float | None = None,
    domain_reason: str | None = None,
) -> None:
    store = SqliteStore(home / "agent-router.sqlite")
    try:
        jobs = SqliteJobStore(store)
        job = make_job(job_id, route=route, status=status)
        job.error_code = error_code
        domain_fields = {}
        if domain is not None or domain_reason is not None:
            domain_fields = {
                "domain": domain,
                "domain_source": domain_source,
                "domain_confidence": domain_confidence,
                "domain_reason": domain_reason,
            }
        record = TaskProfileRecord(
            job_id,
            TaskProfile(work, skills, "multi_file", source, **domain_fields),
            "rules-v1" if source == "rules" else "caller-v1",
            "none",
            0,
            None,
        )
        jobs.create(job, record)
        if route is not None:
            jobs.add_attempt(make_attempt(job_id, 1, route=route, outcome=attempt_outcome))
        if rating is not None:
            rate(jobs, job_id, rating)
        if tier_label is not None:
            jobs.add_rating(Rating(job_id, None, tier_label, None, None, None, T0))  # type: ignore[arg-type]
    finally:
        store.close()


def add_extractor(
    home: Path,
    job_id: str,
    extractor_id: str,
    domain: str,
    *,
    confidence: float = 0.9,
    priority: int = 0,
) -> None:
    store = SqliteStore(home / "agent-router.sqlite")
    try:
        jobs = SqliteJobStore(store)
        jobs.put_task_profile(
            TaskProfileRecord(
                job_id,
                TaskProfile(
                    "research",
                    (),
                    None,
                    "extractor",
                    domain=domain,  # type: ignore[arg-type]
                    domain_source=extractor_id,
                    domain_confidence=confidence,
                ),
                "test-v1",
                "none",
                0,
                None,
                extractor_id=extractor_id,
                priority=priority,
            )
        )
    finally:
        store.close()


def test_profile_report_empty_history(profile_home: Path) -> None:
    result = CliRunner().invoke(cli.app, ["profile", "report"])

    assert result.exit_code == 0, result.output
    assert "no task profiles" in result.output
    as_json = CliRunner().invoke(cli.app, ["profile", "report", "--json"])
    assert json.loads(as_json.output)["profiles"] == 0


def test_profile_report_separates_quality_and_technical_failures(profile_home: Path) -> None:
    seed(profile_home, "j_good_1")
    seed(profile_home, "j_good_2")
    seed(profile_home, "j_good_3")
    seed(profile_home, "j_bad_quality", rating="bad")
    seed(profile_home, "j_executor", status="failed", error_code="executor_error", rating="bad")
    seed(profile_home, "j_timeout", status="failed", attempt_outcome="timeout", rating="bad")
    seed(profile_home, "j_research", work="research", skills=("data-analysis",), rating=None)

    result = CliRunner().invoke(cli.app, ["profile", "report", "--json"])

    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["profiles"] == 7
    assert body["work"] == {"fix": 6, "research": 1}
    assert body["source"] == {"rules": 7}
    assert body["skills"] == {"data-analysis": 1, "python": 6, "testing": 6}
    assert body["min_cell_jobs"] == 5
    rows = {(row["model_family"], row["work"]): row for row in body["outcomes"]}
    fix = rows[("kimi", "fix")]
    assert fix["n"] == 6
    assert fix["rated_n"] == 4
    assert fix["good_share"] == 0.75
    assert fix["technical_failures"] == 2
    assert fix["technical_failure_share"] == 1 / 3
    assert fix["low_sample"] is False
    research = rows[("kimi", "research")]
    assert research["n"] == 1
    assert research["rated_n"] == 0
    assert research["good_share"] is None
    assert research["low_sample"] is True


def test_profile_report_does_not_count_tier_only_label_as_outcome(profile_home: Path) -> None:
    seed(profile_home, "j_label", rating=None, tier_label="strong")

    result = CliRunner().invoke(cli.app, ["profile", "report", "--json"])

    assert result.exit_code == 0, result.output
    [row] = json.loads(result.output)["outcomes"]
    assert row["n"] == 1
    assert row["rated_n"] == 0
    assert row["good_ratings"] == 0
    assert row["good_share"] is None


@pytest.mark.parametrize("error_code", ["no_route", "resume_unavailable"])
def test_profile_report_counts_prelaunch_failures_as_technical_not_quality(
    profile_home: Path, error_code: str
) -> None:
    seed(
        profile_home,
        f"j_{error_code}",
        work="ops",
        route=None,
        status="failed",
        error_code=error_code,
        rating="bad",
    )

    result = CliRunner().invoke(cli.app, ["profile", "report", "--json"])

    assert result.exit_code == 0, result.output
    [row] = json.loads(result.output)["outcomes"]
    assert row["model_family"] == "unrouted"
    assert row["technical_failures"] == 1
    assert row["technical_failure_share"] == 1.0
    assert row["rated_n"] == 0
    assert row["good_share"] is None
    assert row["low_sample"] is True


def test_profile_report_text_marks_small_cells(profile_home: Path) -> None:
    seed(profile_home, "j_1")

    result = CliRunner().invoke(cli.app, ["profile", "report"])

    assert result.exit_code == 0, result.output
    assert "Work: fix 1" in result.output
    assert "Source: rules 1" in result.output
    assert "good 1/1 (100%)" in result.output
    assert "technical failures 0/1 (0%)" in result.output
    assert "(n<5)" in result.output


def test_profile_report_counts_domains_and_the_reasons_for_other(profile_home: Path) -> None:
    seed(profile_home, "j_code_1", domain="code", domain_source="primary")
    seed(profile_home, "j_code_2", domain="code", domain_source="primary")
    seed(profile_home, "j_interface", domain="interface", domain_source="primary")
    seed(
        profile_home,
        "j_no_extractor",
        domain="other",
        domain_source="rules",
        domain_reason="no_extractor",
    )
    seed(
        profile_home,
        "j_disagreement",
        domain="other",
        domain_source="primary",
        domain_confidence=0.8,
        domain_reason="disagreement",
    )
    seed(
        profile_home,
        "j_low_confidence",
        domain="other",
        domain_source="primary",
        domain_confidence=0.4,
        domain_reason="low_confidence",
    )

    result = CliRunner().invoke(cli.app, ["profile", "report", "--json"])

    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["domain"] == {"code": 2, "interface": 1, "other": 3}
    assert body["domain_other"] == {
        "share": 0.5,
        "reasons": {"disagreement": 1, "low_confidence": 1, "no_extractor": 1},
    }
    assert body["domain_confidence_floor"] == 0.6
    text = CliRunner().invoke(cli.app, ["profile", "report"])
    assert "task_profile.domain_confidence_floor = 0.6" in text.output
    assert "Domain: code 2, interface 1, other 3" in text.output
    assert "Other domain reasons: disagreement 1, low_confidence 1, no_extractor 1" in text.output


def test_profile_report_shows_how_often_two_extractors_agree(profile_home: Path) -> None:
    for job_id, left, right in (
        ("j_same", "code", "code"),
        ("j_different", "code", "text"),
        ("j_other", "other", "other"),
    ):
        seed(profile_home, job_id)
        add_extractor(profile_home, job_id, "a", left, priority=0)
        add_extractor(profile_home, job_id, "b", right, priority=1)

    result = CliRunner().invoke(cli.app, ["profile", "report", "--json"])

    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    pair = next(row for row in body["agreement"] if (row["left"], row["right"]) == ("a", "b"))
    assert pair["domain_n"] == 2
    assert pair["domain_agreement"] == 0.5
    text = CliRunner().invoke(cli.app, ["profile", "report"])
    assert "domain agreement 50.0% (2 comparable jobs)" in text.output


def test_optimizer_report_counts_only_paired_costs(profile_home):
    seed(profile_home, "j_comparison")
    store = SqliteStore(profile_home / "agent-router.sqlite")
    actual = "kimi-cli/k3.1-pro"
    try:
        jobs = SqliteJobStore(store)
        jobs.record_optimizer(
            "j_comparison",
            1,
            {
                "version": 1,
                "actual": actual,
                "selected": "other",
                "reason": "cheaper",
                "candidates": {
                    actual: {"cost": 0.02, "pool": "a", "share": 0.01},
                    "other": {"cost": 0.01, "pool": "b", "share": 0.005},
                },
            },
        )
    finally:
        store.close()
    result = CliRunner().invoke(cli.app, ["report", "optimizer", "--json"])
    assert result.exit_code == 0, result.output
    stats = json.loads(result.output)
    assert stats["n"] == stats["comparisons"] == stats["comparable_costs"] == 1
    assert stats["match_share"] == 0
    assert stats["cost"] == {"actual": 0.02, "selected": 0.01}
    assert stats["pool_shares"] == {"actual": {"a": 0.01}, "selected": {"b": 0.005}}
    assert stats["substitutions"] == [{"actual": actual, "selected": "other", "n": 1}]
    assert stats["outcomes"]["disagree"] == {"good": 1}
