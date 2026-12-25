"""MCP output schemas validated against the gateway's own response serializers."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import validate

from agent_router import api, health, mcp_server
from agent_router.client import GatewayError, GatewayReadTimeout, GatewayUnavailable
from agent_router.config_model import PoolRenewal, PoolUsage
from agent_router.jobs import Attempt, AttemptResult, Job, JobRequest, Rating
from agent_router.liveness import Liveness
from agent_router.policy import Choice, Decision, Exclusion, PoolBlock, ReasonCode
from agent_router.progress import AttemptLive
from agent_router.review_findings import CommandEvidence, Evidence, FileEvidence, ReviewFinding
from agent_router.service import advice_pool_summary, build_snapshot, decision_json, snapshot_json
from agent_router.task_profile import TaskProfile, TaskProfileRecord
from agent_router.usage_reader import UsageReadState
from test_mcp import EXPECTED_TOOLS, FakeGateway, _call, _tools

NOW = datetime(2026, 11, 25, 12, tzinfo=UTC)


def _assert_schema_covers(payload: Any, schema: dict[str, Any]) -> None:
    validate(payload, schema)
    if isinstance(payload, dict):
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties")
        for key, value in payload.items():
            if key in properties:
                _assert_schema_covers(value, properties[key])
            elif isinstance(additional, dict):
                _assert_schema_covers(value, additional)
            else:
                raise AssertionError(f"undeclared field: {key}")
    elif isinstance(payload, list):
        for item in payload:
            _assert_schema_covers(item, schema["items"])


def _schema(name: str) -> dict[str, Any]:
    return {tool.name: tool for tool in _tools(FakeGateway())}[name].output_schema


def _check_result(name: str, arguments: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    gateway = FakeGateway()
    gateway.answer = answer
    result = _call(gateway, name, arguments)
    assert not result.is_error, result.content
    payload = json.loads(result.content[0].text)
    assert result.structured_content == payload
    _assert_schema_covers(payload, _schema(name))
    return payload


def _job_data(tmp_path: Path, *, verbose: bool = False) -> tuple[dict[str, Any], Job]:
    started = NOW - timedelta(minutes=2)
    profile = TaskProfileRecord(
        job_id="j_1",
        profile=TaskProfile("review", ("python", "code-review"), "multi_module"),
        extractor_version="caller-v1",
        brief_resolved="all",
        brief_count=1,
        brief_sha256="abc123",
        extractor_error=None,
        extractor_latency_ms=12,
    )

    class Profiles:
        def task_profile(self, job_id: str) -> TaskProfileRecord:
            return profile

        def profile_records(self, job_id: str) -> list[TaskProfileRecord]:
            return [profile]

    job = Job(
        id="j_1",
        request=JobRequest(
            "review the change",
            tmp_path,
            mode="write",
            kind="review",
            caller="kimi-code",
            resume_of="j_previous",
            result_path="report.md",
            isolation="worktree",
        ),
        status="completed",
        tier="standard",
        tier_source="classifier",
        repo_root=tmp_path,
        route="kimi-cli/k3.1-pro",
        reason="most capacity",
        approval_route="kimi-cli/k3.1-pro",
        approval_deadline=NOW + timedelta(minutes=5),
        text="review text",
        work_state="needs_input",
        work_state_inputs=("choose the output directory",),
        work_state_provenance="footer_unverified",
        review_findings=(
            ReviewFinding(
                severity="blocker",
                category="correctness",
                claim="empty input is accepted",
                evidence=Evidence(
                    files=(FileEvidence("src/parser.py", "10-42"),),
                    commands=(CommandEvidence("uv run pytest -q"),),
                ),
                status="reported",
            ),
        ),
        changed_files=tuple(f"src/file_{index}.py" for index in range(25)),
        no_changes=False,
        violations=("head_moved",),
        classifier_tier="cheap",
        classifier_confidence=0.9,
        same_model=True,
        created_at=started,
        finished_at=NOW,
        prompt_sha256="abc123",
        prompt_chars=17,
        result_size=1024,
        result_head="review text",
        worktree_path=tmp_path / "worktree",
        worktree_branch="agent-router/j_1",
        base_commit="abc123",
    )
    attempt = Attempt(
        "j_1",
        1,
        "kimi-cli/k3.1-pro",
        "kimi-code",
        started,
        finished_at=NOW,
        outcome="timeout",
        duration_s=120.0,
        tokens_in=10,
        tokens_out=20,
        cost_usd=0.01,
        log_tail="executor output",
        result=AttemptResult("timeout", timeout_kind="hard", resumed=True),
        patch_unavailable="capture_failed",
        observed_model="k3.1-pro",
        model_evidence="reported",
        session_id="session-1",
    )
    rating = Rating("j_1", "good", "cheap", "kimi-code", "abc123", 4, NOW)
    return (
        api.stored_job_json(Profiles(), job, [attempt], rating, verbose=verbose, include_text=True),
        job,
    )


def test_job_result_verbose_schema_matches_the_full_serializer(tmp_path: Path) -> None:
    answer, _ = _job_data(tmp_path, verbose=True)

    payload = _check_result("job_result", {"request_id": "request-1", "verbose": True}, answer)

    assert payload == answer
    assert set(_schema("job_result")["properties"]) - {"changed_files_total"} == set(payload)


@pytest.mark.parametrize("name", ["wait_job", "job_result"])
def test_compact_job_schemas_cover_the_full_serializer(name: str, tmp_path: Path) -> None:
    answer, _ = _job_data(tmp_path)

    payload = _check_result(name, {"job_id": "j_1"}, answer)

    assert payload["changed_files"] == list(answer["changed_files"][:20])
    assert payload["changed_files_total"] == 25
    assert payload["review_findings"] == answer["review_findings"]


@pytest.mark.parametrize("name", ["wait_job", "cancel_job"])
def test_full_job_schemas_cover_the_cancel_and_wait_serializers(name: str, tmp_path: Path) -> None:
    answer, _ = _job_data(tmp_path)
    arguments = {"job_id": "j_1", "verbose": True} if name == "wait_job" else {"job_id": "j_1"}

    payload = _check_result(name, arguments, answer)

    assert payload == answer
    extra = {"progress", "changed_files_total"} if name == "wait_job" else set()
    assert set(_schema(name)["properties"]) - extra == set(payload)


@pytest.mark.parametrize("verbose", [False, True])
def test_list_jobs_schema_covers_compact_and_verbose_serializers(
    verbose: bool, tmp_path: Path
) -> None:
    answer, _ = _job_data(tmp_path)

    payload = _check_result("list_jobs", {"verbose": verbose}, {"jobs": [answer]})

    if verbose:
        assert payload == {"jobs": [answer]}
        assert set(_schema("list_jobs")["properties"]["jobs"]["items"]["properties"]) - {
            "error_code"
        } == set(answer)
    else:
        assert payload["jobs"][0]["error_code"] is None
        assert "text" not in payload["jobs"][0]


def test_wait_many_schema_matches_its_bounded_serializer(tmp_path: Path) -> None:
    _, job = _job_data(tmp_path)
    answer = {"jobs": [api._wait_many_job_json(job)]}

    payload = _check_result("wait_many", {"job_ids": ["j_1"]}, answer)

    assert payload == answer
    assert set(_schema("wait_many")["properties"]["jobs"]["items"]["properties"]) == set(
        payload["jobs"][0]
    )


def test_submit_and_rating_schemas_cover_gateway_responses(tmp_path: Path) -> None:
    answer, _ = _job_data(tmp_path)

    assert _check_result(
        "submit_job",
        {"prompt": "p", "cwd": str(tmp_path)},
        {"job_id": "j_1", "status": "queued"},
    ) == {"job_id": "j_1", "status": "queued"}
    assert _check_result("rate_job", {"job_id": "j_1", "value": "good"}, answer) == {
        "id": "j_1",
        "status": "completed",
        "rating": answer["rating"],
    }


def test_progress_schema_matches_the_live_attempt_serializer(tmp_path: Path) -> None:
    liveness = Liveness(10.0, 100.0, 30.0)
    liveness.touch(15.0)
    live = AttemptLive(
        "j_1",
        1,
        "kimi-cli/k3.1-pro",
        NOW - timedelta(seconds=12),
        10.0,
        tmp_path,
        tmp_path,
        100.0,
        30.0,
        liveness,
    )
    answer = {"job": "j_1", "status": "running", "attempt": live.attempt_json(NOW, 20.0)}

    assert _check_result("job_progress", {"job_id": "j_1"}, answer) == answer


def _snapshot_answer(config, store) -> dict[str, Any]:
    pool = replace(
        config.pools[0],
        usage=PoolUsage(source="manual"),
        renewal=PoolRenewal(NOW.date()),
        max_parallel=2,
    )
    configured = replace(
        config,
        pools=(pool, *config.pools[1:]),
        classifier=replace(config.classifier, kind="ollama"),
    )
    block = PoolBlock(pool.id, NOW + timedelta(hours=1), "limit reached")
    snapshot = build_snapshot(configured, store, NOW, UTC, {pool.id: block})
    state = UsageReadState(
        pool.id,
        last_attempt_at=NOW,
        last_success_at=NOW,
        last_reason="read failed",
        last_warning="field missing",
        missing_fields=("month",),
        format_changed=True,
        plan_type="plus",
    )
    answer = snapshot_json(snapshot, store, config=configured, usage_states={pool.id: state})
    return {
        **answer,
        "status": "draining",
        "running_jobs": ["j_1"],
        "concurrency": {
            "routes": {"kimi-cli/k3.1-pro": {"running": 1, "max_parallel": 2}},
            "pools": {pool.id: {"running": 1, "max_parallel": 2}},
        },
    }


def _health_answer() -> dict[str, Any]:
    checks = [
        health.HealthCheck(
            "classifier:primary",
            "fail",
            "classifier failed",
            NOW,
            NOW,
            {"model": "lfm3", "votes": 5, "errors": 2, "error_kinds": {"timeout": 2}},
        ),
        health.HealthCheck(
            "usage:kimi-code",
            "warn",
            "usage read failed",
            NOW,
            NOW,
            {
                "source": "manual",
                "last_error": "read failed",
                "missing_fields": ["month"],
                "format_changed": True,
            },
        ),
        health.HealthCheck(
            "sink:webhook",
            "fail",
            "delivery failed",
            NOW,
            NOW,
            {"delivered": 3, "errors": 2, "consecutive_errors": 2, "last_error": "boom"},
        ),
        health.HealthCheck(
            "queue",
            "warn",
            "queue is waiting",
            NOW,
            None,
            {"job": "j_1", "age_s": 60.0, "warn_after_s": 30.0},
        ),
    ]
    return health.health_json(checks)


def test_status_schema_covers_populated_snapshot_health_and_classifier(config, store) -> None:
    snapshot = _snapshot_answer(config, store)
    found_health = _health_answer()
    gateway = FakeGateway()
    gateway.get = lambda path, **params: (  # type: ignore[method-assign]
        snapshot if path == "/api/v1/snapshot" else found_health
    )

    result = _call(gateway, "status", {})
    assert not result.is_error, result.content
    payload = json.loads(result.content[0].text)
    assert result.structured_content == payload
    assert payload["pools"] and payload["health"]["checks"] and payload["classifier"]
    _assert_schema_covers(payload, _schema("status"))


def test_advice_schema_covers_decision_pool_summary_and_drain_state(config, store) -> None:
    snapshot = build_snapshot(config, store, NOW, UTC)
    route = config.routes[0]
    decision = Decision(
        chosen=(Choice(route, "behind pace", ReasonCode.BEHIND_PACE, "room available"),),
        excluded=(Exclusion(route, "route disabled", ReasonCode.ROUTE_DISABLED),),
        note="tier frame used",
    )
    answer = {
        "pool_summary": advice_pool_summary(snapshot),
        **decision_json("standard", decision, "write"),
        "status": "draining",
        "running_jobs": ["j_1"],
    }

    assert _check_result("advice", {}, answer) == answer


def test_coded_error_preserves_text_and_returns_structured_details() -> None:
    gateway = FakeGateway()
    gateway.error = GatewayError(422, "cwd_not_allowed", "directory is not in allowed_roots")

    result = _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/x"})

    assert result.is_error is True
    assert result.content[0].text == (
        "Error executing tool submit_job: cwd_not_allowed: directory is not in allowed_roots"
    )
    assert result.structured_content == {
        "code": "cwd_not_allowed",
        "message": "directory is not in allowed_roots",
        "retryable": False,
    }


@pytest.mark.parametrize("error", [GatewayUnavailable("offline"), GatewayReadTimeout("timeout")])
def test_unavailable_read_is_retryable(error: Exception) -> None:
    gateway = FakeGateway()
    gateway.error = error

    result = _call(gateway, "status", {})

    assert result.is_error is True
    assert result.content[0].text == (
        "Error executing tool status: gateway unavailable: check that agent-router serve is running"
    )
    assert result.structured_content == {
        "code": "gateway_unavailable",
        "message": "gateway unavailable: check that agent-router serve is running",
        "retryable": True,
    }


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("submit_job", {"prompt": "p", "cwd": "C:/x"}),
        ("cancel_job", {"job_id": "j_1"}),
        ("rate_job", {"job_id": "j_1", "value": "good"}),
    ],
)
def test_lost_write_answer_is_not_retryable(
    name: str, arguments: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "retry_pause", lambda _: None)
    gateway = FakeGateway()
    gateway.error = GatewayUnavailable("offline")

    result = _call(gateway, name, arguments)

    assert result.structured_content["code"] == "gateway_unavailable"
    assert result.structured_content["retryable"] is False


def test_queue_full_is_retryable() -> None:
    gateway = FakeGateway()
    gateway.error = GatewayError(429, "queue_full", "queue is full, try again later")

    result = _call(gateway, "submit_job", {"prompt": "p", "cwd": "C:/x"})

    assert result.content[0].text == (
        "Error executing tool submit_job: queue_full: queue is full, try again later"
    )
    assert result.structured_content == {
        "code": "queue_full",
        "message": "queue is full, try again later",
        "retryable": True,
    }


def test_uncoded_gateway_error_keeps_plain_text() -> None:
    gateway = FakeGateway()
    gateway.error = GatewayError(200, None, "gateway returned non-JSON")

    result = _call(gateway, "status", {})

    assert result.content[0].text == "Error executing tool status: gateway returned non-JSON"
    assert result.structured_content == {
        "code": "gateway_error",
        "message": "gateway returned non-JSON",
        "retryable": False,
    }


def test_argument_validation_has_structured_details() -> None:
    result = _call(FakeGateway(), "list_jobs", {"limit": "not-an-integer"})

    assert result.is_error is True
    assert result.content[0].text.startswith("Error executing tool list_jobs: ")
    assert result.structured_content == {
        "code": "invalid_arguments",
        "message": "tool arguments failed validation",
        "retryable": False,
    }


def test_every_tool_has_a_schema_and_all_serializer_cases_were_exercised() -> None:
    assert {tool.name for tool in _tools(FakeGateway()) if tool.output_schema} == EXPECTED_TOOLS
