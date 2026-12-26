"""Tier labels: reusable job list and outcome-preserving gateway writes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agent_router import cli, cli_common
from agent_router.api import create_app
from agent_router.classifier_report import report
from agent_router.client import GatewayClient
from agent_router.jobs import Job, JobRequest, Rating, Vote
from agent_router.jobstore import open_jobstore
from agent_router.service import build_dispatcher
from helpers import BASE_URL, bearer

T0 = datetime(2026, 11, 13, 9, tzinfo=UTC)


def make_job(
    job_id: str,
    *,
    created_at: datetime = T0,
    kind: str | None = "code",
    prompt: str = "fix the parser",
    status: str = "completed",
    tier: str = "standard",
) -> Job:
    return Job(
        id=job_id,
        request=JobRequest(prompt, Path("/work/project"), kind=kind),
        status=status,  # type: ignore[arg-type]
        tier=tier,  # type: ignore[arg-type]
        tier_source="caller",
        repo_root=None,
        created_at=created_at,
        finished_at=None if status == "running" else created_at + timedelta(minutes=1),
    )


def add_vote(jobs, job_id: str, *, tier: str | None = "cheap", error: str | None = None) -> None:
    jobs.add_vote(job_id, Vote("systemone", "model", tier, 0.8, 25, error), T0)  # type: ignore[arg-type]


@pytest.fixture
def rig(config, store, clock, tokens, home, bus):
    jobs = open_jobstore(config.storage, home, store)
    dispatcher = build_dispatcher(config, store, jobs, bus, clock, home, UTC)
    app = create_app(
        config, store, clock, tokens, home=home, bus=bus, dispatcher=dispatcher, background=False
    )
    with TestClient(app, base_url=BASE_URL) as api:
        yield SimpleNamespace(
            api=api,
            jobs=jobs,
            store=store,
            clock=clock,
            headers=bearer(tokens.client),
            home=home,
            tokens=tokens,
        )


def labels(rig, **params):
    response = rig.api.get("/api/v1/tier-labels", params=params, headers=rig.headers)
    assert response.status_code == 200, response.text
    return response.json()["jobs"]


def label(rig, job_id: str, tier: str):
    return rig.api.post(
        f"/api/v1/jobs/{job_id}/tier-label", json={"should_tier": tier}, headers=rig.headers
    )


def test_list_has_votes_bounded_single_line_prompt_and_oldest_first(rig) -> None:
    long_prompt = "first line\nsecond   line " + "x" * 200
    rig.jobs.create(make_job("j_new", created_at=T0 + timedelta(days=1), prompt="newer"))
    rig.jobs.create(make_job("j_old", prompt=long_prompt))
    for job_id in ("j_new", "j_old"):
        add_vote(rig.jobs, job_id)
    rig.jobs.add_vote("j_old", Vote("gemma", "other", None, None, 100, "timeout"), T0)

    found = labels(rig)

    assert [job["id"] for job in found] == ["j_old", "j_new"]
    old = found[0]
    assert old["created_at"] == T0.isoformat()
    assert old["kind"] == "code"
    assert (old["tier"], old["tier_source"], old["should_tier"]) == (
        "standard",
        "caller",
        None,
    )
    assert old["votes"] == [
        {"classifier_id": "systemone", "tier": "cheap", "error": None},
        {"classifier_id": "gemma", "tier": None, "error": "timeout"},
    ]
    assert "\n" not in old["prompt"]
    assert old["prompt"] == "first line second line " + "x" * 97
    assert len(old["prompt"]) == 120


def test_list_requires_finished_jobs_and_votes(rig) -> None:
    for job in (
        make_job("j_running", status="running"),
        make_job("j_without_votes"),
        make_job("j_ready"),
    ):
        rig.jobs.create(job)
    add_vote(rig.jobs, "j_running")
    add_vote(rig.jobs, "j_ready")

    assert [job["id"] for job in labels(rig)] == ["j_ready"]


def test_list_filters_by_kind_date_range_and_limit(rig) -> None:
    for n, kind in enumerate(("code", "research", "research", "review")):
        job_id = f"j_{n}"
        rig.jobs.create(make_job(job_id, created_at=T0 + timedelta(days=n), kind=kind))
        add_vote(rig.jobs, job_id)

    assert [job["id"] for job in labels(rig, kind="research")] == ["j_1", "j_2"]
    assert [
        job["id"]
        for job in labels(
            rig,
            since=(T0 + timedelta(days=1)).isoformat(),
            until=(T0 + timedelta(days=3)).isoformat(),
        )
    ] == ["j_1", "j_2"]
    assert [job["id"] for job in labels(rig, limit=2)] == ["j_0", "j_1"]
    assert len(labels(rig, since="2026-11-12", until="2026-11-20")) == 4


def test_list_defaults_to_unlabelled_and_all_supports_review(rig) -> None:
    for job_id in ("j_done", "j_next"):
        rig.jobs.create(make_job(job_id))
        add_vote(rig.jobs, job_id)
    assert label(rig, "j_done", "standard").status_code == 200

    assert [job["id"] for job in labels(rig)] == ["j_next"]
    assert [job["id"] for job in labels(rig, unlabelled="false")] == ["j_done", "j_next"]
    assert labels(rig, unlabelled="false")[0]["should_tier"] == "standard"


def test_list_rejects_bad_filters(rig) -> None:
    for params in (
        {"kind": "unknown"},
        {"limit": 0},
        {"limit": 201},
        {"since": T0.isoformat(), "until": T0.isoformat()},
        {"since": "not-a-date"},
    ):
        response = rig.api.get("/api/v1/tier-labels", params=params, headers=rig.headers)
        assert response.status_code == 422


def test_label_without_rating_stores_no_outcome_and_replaces_only_tier(rig) -> None:
    rig.jobs.create(make_job("j_a"))

    first = label(rig, "j_a", "standard")
    assert first.status_code == 200, first.text
    assert first.json()["already_labelled"] is False
    assert first.json()["rating"]["value"] is None
    assert first.json()["rating"]["should_tier"] == "standard"

    repeated = label(rig, "j_a", "standard")
    assert repeated.status_code == 200
    assert repeated.json()["already_labelled"] is True
    assert rig.jobs.last_rating("j_a").value is None

    corrected = label(rig, "j_a", "strong")
    assert corrected.status_code == 200
    assert corrected.json()["already_labelled"] is False
    stored = rig.jobs.last_rating("j_a")
    assert (stored.value, stored.should_tier) == (None, "strong")
    count = (
        rig.store.connection()
        .execute("SELECT COUNT(*) FROM ratings WHERE job_id = 'j_a'")
        .fetchone()[0]
    )
    assert count == 2


@pytest.mark.parametrize("outcome", ["good", "partial", "bad"])
def test_label_preserves_existing_outcome(rig, outcome: str) -> None:
    rig.jobs.create(make_job("j_a"))
    rig.jobs.add_rating(Rating("j_a", outcome, None, "agent", "ab" * 32, 4, T0))  # type: ignore[arg-type]

    response = label(rig, "j_a", "cheap")

    assert response.status_code == 200
    stored = rig.jobs.last_rating("j_a")
    assert (stored.value, stored.should_tier) == (outcome, "cheap")
    assert (stored.by, stored.note_sha256, stored.note_chars) == ("agent", "ab" * 32, 4)


def test_label_error_cases(rig) -> None:
    rig.jobs.create(make_job("j_running", status="running"))
    rig.jobs.create(make_job("j_done"))

    unknown = label(rig, "j_missing", "cheap")
    running = label(rig, "j_running", "cheap")
    bad_tier = label(rig, "j_done", "huge")
    extra = rig.api.post(
        "/api/v1/jobs/j_done/tier-label",
        json={"should_tier": "cheap", "value": "good"},
        headers=rig.headers,
    )

    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "job_not_found"
    assert running.status_code == 409
    assert running.json()["error"]["code"] == "job_not_finished"
    assert bad_tier.status_code == 422
    assert bad_tier.json()["error"]["code"] == "bad_tier"
    assert extra.status_code == 422


def test_new_label_is_confirmed_truth_in_classifier_report(rig) -> None:
    rig.jobs.create(make_job("j_a", tier="cheap"))
    add_vote(rig.jobs, "j_a", tier="cheap")

    response = label(rig, "j_a", "strong")

    assert response.status_code == 200
    rows = rig.jobs.votes_since(datetime(1970, 1, 1, tzinfo=UTC))
    [classifier] = report(rows, None)["classifiers"]
    assert classifier["truth"]["labeled"] == 1
    assert classifier["truth"]["matched"] == 0
    assert classifier["truth"]["under"] == 1
    assert classifier["weak"]["labeled"] == 0
    assert classifier["groups"]["true_tier"]["strong"]["truth"]["labeled"] == 1


def test_cli_labels_through_gateway_and_resumes(rig, monkeypatch: pytest.MonkeyPatch) -> None:
    for job_id in ("j_a", "j_b"):
        rig.jobs.create(make_job(job_id))
        add_vote(rig.jobs, job_id)
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(rig.home))
    monkeypatch.delenv("AGENT_ROUTER_URL", raising=False)
    monkeypatch.setattr(
        cli_common,
        "make_client",
        lambda base_url, token: GatewayClient(base_url, token, client=rig.api),
    )
    monkeypatch.setattr(cli, "open_store", lambda *args: rig.store)
    monkeypatch.setattr(cli, "open_jobstore", lambda *args: rig.jobs)
    monkeypatch.setattr(rig.store, "close", lambda: None)
    runner = CliRunner()

    before = runner.invoke(cli.app, ["tier-labels", "--json"])
    written = runner.invoke(cli.app, ["tier-label", "-"], input="j_a strong\nj_b standard\n")
    after = runner.invoke(cli.app, ["tier-labels", "--json"])
    reported = runner.invoke(cli.app, ["classifier", "report", "--json"])

    assert before.exit_code == 0, before.output
    assert [job["id"] for job in json.loads(before.stdout)["jobs"]] == ["j_a", "j_b"]
    assert written.exit_code == 0, written.output
    assert "labelled 2, already labelled 0, rejected 0" in written.stdout
    assert after.exit_code == 0, after.output
    assert json.loads(after.stdout) == {"jobs": []}
    assert rig.jobs.last_rating("j_a").value is None
    assert rig.jobs.last_rating("j_a").should_tier == "strong"
    assert rig.jobs.last_rating("j_b").value is None
    assert rig.jobs.last_rating("j_b").should_tier == "standard"
    assert reported.exit_code == 0, reported.output
    [classifier] = json.loads(reported.stdout)["classifiers"]
    assert classifier["truth"]["labeled"] == 2
    assert classifier["truth"]["matched"] == 0
    assert classifier["truth"]["under"] == 2
    assert classifier["weak"]["labeled"] == 0
    true_tiers = classifier["groups"]["true_tier"]
    assert true_tiers["standard"]["truth"]["labeled"] == 1
    assert true_tiers["strong"]["truth"]["labeled"] == 1
