"""Classifier report: where a classifier is wrong, why votes fail, and two periods side by side."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agent_router import classifier_backends, cli
from agent_router.classifier_report import LENGTH_CUT_CHARS, report
from agent_router.jobs import Job, JobRequest, Vote, VoteRow
from agent_router.jobstore import SqliteJobStore
from agent_router.store import SqliteStore
from agent_router.task_profile import SCOPE_VALUES, WORK_VALUES, TaskProfile, TaskProfileRecord
from helpers import full_config_text, write_config

T0 = datetime(2026, 11, 13, 9, tzinfo=UTC)
T1 = T0 + timedelta(days=15)
ZERO: dict[str, Any] = {
    "labeled": 0,
    "matched": 0,
    "accuracy": None,
    "under": 0,
    "under_rate": None,
    "over": 0,
}


def zeros() -> dict[str, int]:
    return {"cheap": 0, "standard": 0, "strong": 0}


def row(
    job_id: str,
    predicted: str | None,
    *,
    job_tier: str = "standard",
    tier_source: str = "caller",
    rating: str | None = None,
    should: str | None = None,
    error: str | None = None,
    kind: str | None = None,
    prompt_chars: int | None = None,
    work: str | None = None,
    scope: str | None = None,
    at: datetime = T0,
) -> VoteRow:
    """A live vote of `tev1` on a job the caller sent as `standard`; `work=None`: no profile."""
    return VoteRow(
        job_id=job_id,
        classifier_id="tev1",
        model="tev1:4b",
        tier=predicted,  # type: ignore[arg-type]
        confidence=None if predicted is None else 0.5,
        latency_ms=100,
        error=error,
        offline=False,
        at=at,
        job_tier=job_tier,  # type: ignore[arg-type]
        tier_source=tier_source,  # type: ignore[arg-type]
        mode="read",
        created_at=at,
        rating_value=rating,  # type: ignore[arg-type]
        rating_should_tier=should,  # type: ignore[arg-type]
        job_kind=kind,
        prompt_chars=prompt_chars,
        profile_work=work,
        profile_scope=scope,
    )


def one(rows: list[VoteRow], **options: Any) -> dict[str, Any]:
    """The only classifier group of a report over `rows`."""
    [group] = report(rows, None, **options)["classifiers"]
    return group


def block(labeled: int, matched: int, under: int = 0, over: int = 0) -> dict[str, Any]:
    return {
        "labeled": labeled,
        "matched": matched,
        "accuracy": (matched / labeled) if labeled else None,
        "under": under,
        "under_rate": (under / labeled) if labeled else None,
        "over": over,
    }


def bucket(votes: int, truth: dict[str, Any], weak: dict[str, Any]) -> dict[str, Any]:
    return {"votes": votes, "truth": truth, "weak": weak}


# --- groups ----------------------------------------------------------------------------


def test_every_group_lists_its_buckets_in_a_fixed_order() -> None:
    groups = one([row("j1", "standard")])["groups"]
    assert list(groups) == ["true_tier", "kind", "prompt_length", "work", "scope"]
    assert list(groups["true_tier"]) == ["cheap", "standard", "strong"]
    assert list(groups["kind"]) == ["code", "review", "research", "other", "no_kind"]
    assert list(groups["prompt_length"]) == ["short", "long", "unknown"]
    assert list(groups["work"]) == [*WORK_VALUES, "no_profile"]
    assert list(groups["scope"]) == [*SCOPE_VALUES, "no_profile", "no_scope"]


def test_empty_bucket_and_bucket_without_a_label() -> None:
    # j1 has a confirmed label; j2 is a vote nobody labelled; `research` gets no vote at all
    rows = [
        row("j1", "cheap", should="cheap"),
        row("j2", "cheap", kind="other", tier_source="default"),
    ]
    groups = one(rows)["groups"]
    assert groups["kind"]["research"] == bucket(0, ZERO, ZERO)
    assert groups["kind"]["other"] == bucket(1, ZERO, ZERO)
    assert groups["work"]["implement"] == bucket(0, ZERO, ZERO)
    assert groups["work"]["no_profile"] == bucket(2, block(1, 1), ZERO)


def test_true_tier_counts_confirmed_and_weak_labels_by_their_tier() -> None:
    rows = [
        row("j1", "cheap", should="cheap"),  # confirmed cheap, matched
        row("j2", "standard", should="cheap"),  # confirmed cheap, over
        row("j3", "standard", should="strong"),  # confirmed strong, under
        row("j4", "strong"),  # weak standard, over
        row("j5", "standard"),  # weak standard, matched
        row("j6", "cheap"),  # weak standard, under
        row("j7", "cheap", tier_source="default"),  # no label: in no bucket
        row("j8", None, error="timeout"),
    ]
    tiers = one(rows)["groups"]["true_tier"]
    assert tiers["cheap"] == bucket(2, block(2, 1, over=1), ZERO)
    assert tiers["standard"] == bucket(3, ZERO, block(3, 1, under=1, over=1))
    assert tiers["strong"] == bucket(1, block(1, 0, under=1), ZERO)


def test_kind_length_work_and_scope_count_every_vote_and_its_labels() -> None:
    rows = [
        # a: confirmed strong, under
        row(
            "a",
            "standard",
            should="strong",
            kind="review",
            prompt_chars=5000,
            work="review",
            scope="multi_module",
        ),
        row("b", "cheap", job_tier="cheap", prompt_chars=4000),  # weak cheap, matched, no profile
        row("c", None, error="timeout", kind="code", prompt_chars=4001, work="fix"),  # failed
        row("d", "strong", kind="code", work="fix", scope="single_file"),  # weak standard, over
        row("e", "standard", kind="code", tier_source="default"),  # no label, no profile
    ]
    groups = one(rows)["groups"]
    assert groups["kind"]["review"] == bucket(1, block(1, 0, under=1), ZERO)
    assert groups["kind"]["code"] == bucket(3, ZERO, block(1, 0, over=1))
    assert groups["kind"]["no_kind"] == bucket(1, ZERO, block(1, 1))
    assert groups["prompt_length"]["short"] == bucket(1, ZERO, block(1, 1))
    assert groups["prompt_length"]["long"] == bucket(2, block(1, 0, under=1), ZERO)
    assert groups["prompt_length"]["unknown"] == bucket(2, ZERO, block(1, 0, over=1))
    assert groups["work"]["review"] == bucket(1, block(1, 0, under=1), ZERO)
    assert groups["work"]["fix"] == bucket(2, ZERO, block(1, 0, over=1))
    assert groups["work"]["no_profile"] == bucket(2, ZERO, block(1, 1))
    assert groups["scope"]["multi_module"] == bucket(1, block(1, 0, under=1), ZERO)
    assert groups["scope"]["single_file"] == bucket(1, ZERO, block(1, 0, over=1))
    assert groups["scope"]["no_scope"] == bucket(1, ZERO, ZERO)
    assert groups["scope"]["no_profile"] == bucket(2, ZERO, block(1, 1))


def test_a_missing_value_is_never_filled_with_the_most_frequent_one() -> None:
    rows = [
        row("a", "standard", work="fix", scope="single_file"),
        row("b", "standard", work="fix", scope="single_file"),
        row("c", "standard", work="fix", scope="single_file"),
        row("d", "standard", work="fix"),  # a profile without a scope
        row("e", "standard"),  # a job without a profile
    ]
    groups = one(rows)["groups"]

    def filled(group: str) -> dict[str, int]:
        return {name: b["votes"] for name, b in groups[group].items() if b["votes"]}

    assert filled("work") == {"fix": 4, "no_profile": 1}
    assert filled("scope") == {"single_file": 3, "no_profile": 1, "no_scope": 1}


def test_a_stored_value_outside_the_vocabulary_gets_its_own_bucket() -> None:
    rows = [row("a", "standard", kind="custom"), row("b", "standard")]
    assert list(one(rows)["groups"]["kind"]) == [
        "code",
        "review",
        "research",
        "other",
        "custom",
        "no_kind",
    ]


def test_prompt_length_buckets_follow_the_cut_of_the_vote_input() -> None:
    whole = "x" * LENGTH_CUT_CHARS
    assert classifier_backends._prompt(whole) == whole  # at the cut the prompt goes whole
    assert classifier_backends._prompt(whole + "x") != whole + "x"  # above it, it is cut
    rows = [
        row("edge", "standard", prompt_chars=LENGTH_CUT_CHARS),
        row("long", "standard", prompt_chars=LENGTH_CUT_CHARS + 1),
        row("unstored", "standard"),
    ]
    lengths = one(rows)["groups"]["prompt_length"]
    assert [name for name, b in lengths.items() if b["votes"]] == ["short", "long", "unknown"]


# --- errors by cause --------------------------------------------------------------------


def test_failed_votes_are_counted_by_their_stored_error() -> None:
    rows = [
        row("a", None, error="timeout"),
        row("b", None, error="timeout"),
        row("c", None, error="unavailable"),
        row("d", None, error="http_500"),
        row("e", "standard"),
    ]
    group = one(rows)
    assert group["errors"] == 4
    assert group["errors_by_cause"] == {"http_500": 1, "timeout": 2, "unavailable": 1}
    assert sum(group["errors_by_cause"].values()) == group["errors"]


def test_errors_by_cause_is_empty_without_a_failed_vote() -> None:
    assert one([row("a", "standard")])["errors_by_cause"] == {}


# --- the keys the report had before -----------------------------------------------------


def test_existing_keys_keep_their_names_and_values() -> None:
    rows = [
        row("j1", "cheap", should="cheap"),
        row("j2", "standard", should="cheap"),
        row("j3", "standard", should="strong"),
        row("j4", "strong"),
        row("j5", "standard"),
        row("j6", "standard"),
        row("j7", "cheap", tier_source="default"),
        row("j8", None, error="timeout"),
    ]
    result = report(rows, None)
    assert list(result) == ["mode_since", "classifiers"]
    [group] = result["classifiers"]
    assert list(group) == [
        "classifier_id",
        "offline",
        "model",
        "votes",
        "errors",
        "error_rate",
        "latency_p50_ms",
        "latency_p95_ms",
        "truth",
        "weak",
        "errors_by_cause",
        "groups",
    ]
    old_keys = (
        "classifier_id",
        "offline",
        "model",
        "votes",
        "errors",
        "error_rate",
        "latency_p50_ms",
        "latency_p95_ms",
    )
    assert {key: group[key] for key in old_keys} == {
        "classifier_id": "tev1",
        "offline": False,
        "model": "tev1:4b",
        "votes": 8,
        "errors": 1,
        "error_rate": pytest.approx(1 / 8),
        "latency_p50_ms": 100,
        "latency_p95_ms": 100,
    }
    zeros = {"cheap": 0, "standard": 0, "strong": 0}
    assert group["truth"] == {
        "labeled": 3,
        "matched": 1,
        "accuracy": pytest.approx(1 / 3),
        "under": 1,
        "under_rate": pytest.approx(1 / 3),
        "over": 1,
        "matrix": {
            "cheap": {"cheap": 1, "standard": 1, "strong": 0},
            "standard": zeros,
            "strong": {"cheap": 0, "standard": 1, "strong": 0},
        },
    }
    assert group["weak"] == {
        "labeled": 3,
        "matched": 2,
        "accuracy": pytest.approx(2 / 3),
        "under": 0,
        "under_rate": pytest.approx(0.0),
        "over": 1,
        "matrix": {
            "cheap": zeros,
            "standard": {"cheap": 0, "standard": 2, "strong": 1},
            "strong": zeros,
        },
    }
    with_mode = report(rows, f"active|{T1.isoformat()}")
    assert list(with_mode) == ["mode_since", "classifiers", "split"]
    with_both = report(rows, f"active|{T1.isoformat()}", compare_at=T1)
    assert list(with_both) == ["mode_since", "classifiers", "split", "comparison"]
    assert with_both["split"] == with_mode["split"]


def test_report_without_votes() -> None:
    assert report([], None) == {"mode_since": None, "classifiers": []}
    assert report([], None, compare_at=T1) == {
        "mode_since": None,
        "classifiers": [],
        "comparison": {"at": T1.isoformat(), "before": [], "after": []},
    }


# --- two periods ------------------------------------------------------------------------


def test_comparison_cuts_by_vote_time_and_counts_the_boundary_as_after() -> None:
    rows = [
        row("early", "cheap"),  # weak standard, under
        replace(row("last", "standard"), at=T1 - timedelta(microseconds=1)),
        replace(row("first", "strong"), at=T1),  # the boundary itself
        replace(row("late", "standard"), created_at=T0, at=T1 + timedelta(minutes=5)),
    ]
    result = report(rows, f"active|{T1.isoformat()}", compare_at=T1)
    comparison = result["comparison"]
    assert comparison["at"] == T1.isoformat()
    [before] = comparison["before"]
    [after] = comparison["after"]
    assert before["votes"] == 2 and after["votes"] == 2
    assert before["weak"] == {
        **block(2, 1, under=1),
        "matrix": {
            "cheap": zeros(),
            "standard": {"cheap": 1, "standard": 1, "strong": 0},
            "strong": zeros(),
        },
    }
    assert after["weak"] == {
        **block(2, 1, over=1),
        "matrix": {
            "cheap": zeros(),
            "standard": {"cheap": 0, "standard": 1, "strong": 1},
            "strong": zeros(),
        },
    }
    # every job was created before the cut, so the mode split, by job creation, keeps all four
    assert [group["votes"] for group in result["split"]["before"]] == [4]
    assert result["split"]["after"] == []


def test_comparison_keeps_the_moment_in_utc_and_the_groups_of_every_period() -> None:
    east = T1.astimezone(timezone(timedelta(hours=3)))
    rows = [
        replace(row("early", "cheap", kind="review"), at=T0),
        replace(row("late", "strong", kind="code"), at=T1),
    ]
    result = report(rows, None, compare_at=east)
    comparison = result["comparison"]
    assert comparison["at"] == T1.isoformat()
    assert list(comparison) == ["at", "before", "after"]
    for period, votes, kind in (("before", 1, "review"), ("after", 1, "code")):
        [group] = comparison[period]
        assert list(group) == list(result["classifiers"][0])
        assert group["votes"] == votes
        assert {name for name, b in group["groups"]["kind"].items() if b["votes"]} == {kind}


def test_comparison_lists_a_classifier_of_one_period_only() -> None:
    rows = [row("early", "cheap"), replace(row("late", "strong"), classifier_id="lfm3", at=T1)]
    comparison = report(rows, None, compare_at=T1)["comparison"]
    assert [g["classifier_id"] for g in comparison["before"]] == ["tev1"]
    assert [g["classifier_id"] for g in comparison["after"]] == ["lfm3"]
    assert [g["classifier_id"] for g in report(rows, None, compare_at=T1)["classifiers"]] == [
        "lfm3",
        "tev1",
    ]


# --- the store query --------------------------------------------------------------------


def test_votes_since_carries_kind_length_and_the_profile_the_job_shows(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        jobs = SqliteJobStore(store)
        shown = Job(
            "j_shown",
            JobRequest("task", Path("/work/project"), kind="review"),
            "completed",
            "standard",
            "caller",
            None,
            created_at=T0,
            prompt_chars=5000,
        )
        caller = TaskProfile("review", (), None, "caller")  # a profile without a scope
        jobs.create(shown, TaskProfileRecord("j_shown", caller, "caller-v1", "none", 0, None))
        # an extractor names a scope, but the caller's profile is the one the job shows
        answer = TaskProfile("fix", (), "single_file", "extractor")
        jobs.put_task_profile(TaskProfileRecord("j_shown", answer, "x-v1", "none", 0, None))
        bare = Job(
            "j_bare",
            JobRequest("task", Path("/work/project")),
            "completed",
            "standard",
            "caller",
            None,
            created_at=T0,
        )
        jobs.create(bare)  # no kind, no stored prompt length, no profile
        for job_id, tier in (("j_shown", "standard"), ("j_bare", "cheap")):
            jobs.add_vote(job_id, Vote("tev1", "tev1:4b", tier, 0.5, 100, None), T0)
        [shown_row, bare_row] = jobs.votes_since(T0)
    finally:
        store.close()
    assert (shown_row.job_kind, shown_row.prompt_chars) == ("review", 5000)
    assert (shown_row.profile_work, shown_row.profile_scope) == ("review", None)
    assert (bare_row.job_kind, bare_row.prompt_chars) == (None, None)
    assert (bare_row.profile_work, bare_row.profile_scope) == (None, None)


# --- the command ------------------------------------------------------------------------


@pytest.fixture
def report_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)
    write_config(home, full_config_text())
    return home


def seed(home: Path, *specs: dict[str, Any]) -> None:
    """One job per spec, sent by the caller as `standard` without a rating: a weak label."""
    store = SqliteStore(home / "agent-router.sqlite")
    try:
        jobs = SqliteJobStore(store)
        for number, spec in enumerate(specs):
            job_id = f"j_{number:02d}"
            request = JobRequest("task", Path("/work/project"), kind=spec.get("kind"))
            job = Job(
                job_id,
                request,
                "completed",
                "standard",
                "caller",
                None,
                created_at=T0,
                prompt_chars=spec.get("prompt_chars"),
            )
            profile = None
            if spec.get("work") is not None:
                declared = TaskProfile(spec["work"], (), spec.get("scope"), "caller")
                profile = TaskProfileRecord(job_id, declared, "caller-v1", "none", 0, None)
            jobs.create(job, profile)
            classifier = spec.get("classifier", "tev1")
            vote = Vote(
                classifier, f"{classifier}-model", spec.get("vote"), 0.5, 100, spec.get("error")
            )
            jobs.add_vote(job_id, vote, spec.get("at", T0))
    finally:
        store.close()


def lines_of(output: str) -> list[str]:
    return [line.strip() for line in output.splitlines()]


def cells(output: str) -> list[list[str]]:
    """The rows of a two-period table: label, cell before, cell after."""
    return [re.split(r"\s{2,}", line) for line in lines_of(output)]


def test_cli_text_lists_errors_by_cause_and_every_bucket_with_a_vote(report_home: Path) -> None:
    seed(
        report_home,
        {
            "kind": "review",
            "prompt_chars": 5000,
            "work": "review",
            "scope": "multi_module",
            "vote": "strong",
        },
        {"kind": "code", "prompt_chars": 100, "work": "fix", "vote": "standard"},
        {"kind": "code", "prompt_chars": 100, "work": "fix", "vote": None, "error": "timeout"},
        {"vote": None, "error": "unavailable"},
    )
    result = CliRunner().invoke(cli.app, ["classifier", "report"])
    assert result.exit_code == 0, result.output
    lines = lines_of(result.output)
    assert lines[:2] == [
        # the header keeps the confirmed accuracy; every seeded job carries a weak label only
        "Classifier tev1 (tev1-model, live): 4 votes, 2 errors, accuracy no data",
        "errors by cause: timeout 1, unavailable 1",
    ]
    # buckets come in the order of the vocabulary, and a bucket without a vote is not printed
    assert [line.split(":")[0] for line in lines[2:]] == [
        "true tier standard",
        "kind code",
        "kind review",
        "kind no_kind",
        "prompt length short",
        "prompt length long",
        "prompt length unknown",
        "work fix",
        "work review",
        "work no_profile",
        "scope multi_module",
        "scope no_profile",
        "scope no_scope",
    ]
    assert lines[2] == (
        "true tier standard: 2 votes, confirmed no data; weak 1/2 (50.0%) under 0 over 1"
    )
    assert lines[3] == "kind code: 2 votes, confirmed no data; weak 1/1 (100.0%) under 0 over 0"
    assert lines[4] == "kind review: 1 vote, confirmed no data; weak 0/1 (0.0%) under 0 over 1"
    assert lines[5] == "kind no_kind: 1 vote, confirmed no data; weak no data"


def test_cli_compare_at_prints_the_periods_side_by_side(report_home: Path) -> None:
    seed(
        report_home,
        {"kind": "review", "vote": "strong", "at": T0},
        {"kind": "code", "vote": "standard", "at": T1},
        {"kind": "code", "vote": "strong", "at": T1 + timedelta(minutes=1)},
    )
    result = CliRunner().invoke(cli.app, ["classifier", "report", "--compare-at", T1.isoformat()])
    assert result.exit_code == 0, result.output
    lines = lines_of(result.output)
    assert lines[:2] == [
        f"comparison at {T1.isoformat()}: 1 votes before, 2 votes after",
        "Classifier tev1 (tev1-model, live): 3 votes, 0 errors, accuracy no data",
    ]
    assert cells("\n".join(lines[2:])) == [
        ["before", "after"],
        ["votes", "1", "2"],
        ["errors", "0", "0"],
        ["errors by cause", "-", "-"],
        ["accuracy, confirmed", "no data", "no data"],
        ["accuracy, weak", "0.0%", "50.0%"],
        ["true tier standard, confirmed", "no data", "no data"],
        ["true tier standard, weak", "0/1 (0.0%) under 0 over 1", "1/2 (50.0%) under 0 over 1"],
        ["kind code, confirmed", "-", "no data"],
        ["kind code, weak", "-", "1/2 (50.0%) under 0 over 1"],
        ["kind review, confirmed", "no data", "-"],
        ["kind review, weak", "0/1 (0.0%) under 0 over 1", "-"],
        ["prompt length unknown, confirmed", "no data", "no data"],
        ["prompt length unknown, weak", "0/1 (0.0%) under 0 over 1", "1/2 (50.0%) under 0 over 1"],
        ["work no_profile, confirmed", "no data", "no data"],
        ["work no_profile, weak", "0/1 (0.0%) under 0 over 1", "1/2 (50.0%) under 0 over 1"],
        ["scope no_profile, confirmed", "no data", "no data"],
        ["scope no_profile, weak", "0/1 (0.0%) under 0 over 1", "1/2 (50.0%) under 0 over 1"],
    ]


def test_cli_compare_at_json(report_home: Path) -> None:
    seed(report_home, {"vote": "cheap", "at": T0}, {"vote": "strong", "at": T1})
    plain = CliRunner().invoke(cli.app, ["classifier", "report", "--json"])
    assert plain.exit_code == 0, plain.output
    assert "comparison" not in json.loads(plain.output)
    compared = CliRunner().invoke(
        cli.app, ["classifier", "report", "--json", "--compare-at", T1.isoformat()]
    )
    assert compared.exit_code == 0, compared.output
    body = json.loads(compared.output)
    comparison = body["comparison"]
    assert list(comparison) == ["at", "before", "after"]
    assert comparison["at"] == T1.isoformat()
    [before] = comparison["before"]
    [after] = comparison["after"]
    assert [g["classifier_id"] for g in comparison["before"]] == ["tev1"]
    assert list(before) == list(body["classifiers"][0])
    assert before["groups"]["true_tier"]["standard"] == bucket(1, ZERO, block(1, 0, under=1))
    assert after["groups"]["true_tier"]["standard"] == bucket(1, ZERO, block(1, 0, over=1))


def test_cli_compare_at_rejects_a_time_that_is_not_iso_8601(report_home: Path) -> None:
    result = CliRunner().invoke(cli.app, ["classifier", "report", "--compare-at", "yesterday"])
    assert result.exit_code == 1
    assert result.output == "invalid date: expected ISO 8601 format\n"


def test_cli_since_bounds_the_earlier_period(report_home: Path) -> None:
    seed(
        report_home,
        {"vote": "cheap", "at": T0 - timedelta(days=1)},
        {"vote": "cheap", "at": T0},
        {"vote": "strong", "at": T1},
    )
    arguments = ["classifier", "report", "--compare-at", T1.isoformat()]
    whole = CliRunner().invoke(cli.app, arguments)
    bounded = CliRunner().invoke(cli.app, [*arguments, "--since", T0.isoformat()])
    assert whole.exit_code == 0 and bounded.exit_code == 0
    assert lines_of(whole.output)[0] == (
        f"comparison at {T1.isoformat()}: 2 votes before, 1 votes after"
    )
    assert (
        lines_of(bounded.output)[0]
        == f"comparison at {T1.isoformat()}: 1 votes before, 1 votes after"
    )


def test_cli_compare_at_shows_a_dash_for_a_period_without_the_classifier(report_home: Path) -> None:
    seed(
        report_home,
        {"classifier": "tev1", "vote": "cheap", "at": T0},
        {"classifier": "lfm3", "vote": "strong", "at": T1},
    )
    result = CliRunner().invoke(cli.app, ["classifier", "report", "--compare-at", T1.isoformat()])
    assert result.exit_code == 0, result.output
    lines = lines_of(result.output)
    lfm3 = lines.index("Classifier lfm3 (lfm3-model, live): 1 votes, 0 errors, accuracy no data")
    tev1 = lines.index("Classifier tev1 (tev1-model, live): 1 votes, 0 errors, accuracy no data")
    assert cells("\n".join(lines[lfm3 + 1 : tev1]))[1] == ["votes", "-", "1"]
    assert cells("\n".join(lines[tev1 + 1 :]))[1] == ["votes", "1", "-"]
