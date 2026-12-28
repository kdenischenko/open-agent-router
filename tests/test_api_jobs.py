"""Job API: submit, read, wait, actions, worker loop."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from agent_router import api as api_module
from agent_router.adapters import RunOutcome
from agent_router.api import create_app, job_json
from agent_router.events import EventBus
from agent_router.jobs import TERMINAL, Attempt, AttemptResult, Job, JobRequest
from agent_router.jobstore import open_jobstore
from agent_router.policy import PoolBlock
from agent_router.review_findings import parse_review_findings
from agent_router.runner import Invocation, ProcessResult
from agent_router.service import AsyncWaiters, build_dispatcher, worker_loop
from helpers import (
    BASE_URL,
    STORE_FACTORIES,
    bearer,
    git,
    make_git_repo,
    pid_alive,
    requires_git,
    write_config,
)

HARNESS = Path(__file__).parent / "stubs" / "fake_harness.py"
PREFIX = "fake:"


class FakeAdapter:
    """The fake harness scenario comes from the prompt line `fake: <scenario> [args]`."""

    name = "fake"

    reports_progress = True
    supports_resume = True

    def build(self, text, mode, model, exe, prompt_file, *, resume_session=None) -> Invocation:
        line = next((ln for ln in text.splitlines() if ln.startswith(PREFIX)), PREFIX + " exit 0")
        scenario = line[len(PREFIX) :].split()
        if scenario == ["echo"]:
            scenario = ["echo-file", str(prompt_file)]
        if resume_session is not None:
            scenario += ["--native-resume", resume_session]
        return Invocation((str(exe.path), str(HARNESS), "--scenario", *scenario))

    def parse(self, stdout: str, stderr: str, exit_code: int | None) -> RunOutcome:
        if exit_code == 0:
            session_id = None
            if stdout.startswith("session "):
                session_id = stdout.split()[1]
            return RunOutcome(
                "ok", text=stdout.strip(), tokens_in=3, tokens_out=2, session_id=session_id
            )
        return RunOutcome("error", error=f"exit code {exit_code}")

    def is_final_line(self, line: str) -> bool:
        return False


def config_text(
    root: Path,
    *,
    confirm: bool = False,
    max_queued: int = 200,
    classifier_kind: str = "none",
    two_routes: bool = False,
    main_tiers: tuple[str, ...] = ("cheap", "standard", "strong"),
) -> str:
    lines = [
        "[tasks]",
        f"allowed_roots = ['{root.as_posix()}']",
        "max_parallel = 2",
        f"max_queued = {max_queued}",
        "max_attempts = 1",
        "",
        "[callers]",
        'agent-a = "pool-a"',
        'kimi-code = ""',
        "",
        "[backends.fake]",
        f"executable = '{Path(sys.executable).as_posix()}'",
        "",
        "[classifier]",
        f'kind = "{classifier_kind}"',
        "",
        "[[pools]]",
        'id = "pool-a"',
        'title = "pool-a"',
        'unit = "percent"',
        "  [[pools.windows]]",
        '  id = "5h"',
        '  duration = "5h"',
        '  kind = "rolling"',
        '  role = "guard"',
        "  [[pools.windows]]",
        '  id = "week"',
        '  duration = "7d"',
        '  kind = "fixed"',
        '  role = "pace"',
        "",
        "[[routes]]",
        'id = "fake/main"',
        'pool = "pool-a"',
        'backend = "fake"',
        'model = "model-x"',
        f"tiers = {json.dumps(list(main_tiers))}",
        "quality = 4",
        'modes = ["read", "write"]',
        f"confirm = {'true' if confirm else 'false'}",
        "",
    ]
    if two_routes:
        lines += [
            "[[pools]]",
            'id = "pool-b"',
            'title = "pool-b"',
            'unit = "percent"',
            "  [[pools.windows]]",
            '  id = "week"',
            '  duration = "7d"',
            '  kind = "fixed"',
            '  role = "pace"',
            "",
            "[[routes]]",
            'id = "fake/second"',
            'pool = "pool-b"',
            'backend = "fake"',
            'model = "model-y"',
            'tiers = ["cheap", "standard", "strong"]',
            "quality = 3",
            'modes = ["read", "write"]',
            f"confirm = {'true' if confirm else 'false'}",
            "",
        ]
    return "\n".join(lines)


class Rig:
    """Gateway with a real dispatcher and runner plus a fake harness."""

    def __init__(self, tmp_path, home, store, clock, tokens, background=False, **opts) -> None:
        self.root = tmp_path / "рабочие каталоги"  # non-ascii on purpose
        self.root.mkdir()
        self.config = write_config(home, config_text(self.root, **opts))
        self.tokens = tokens
        self.store = store
        self.bus = EventBus(clock)
        self.jobs = open_jobstore(self.config.storage, home, store)
        self.dispatcher = build_dispatcher(
            self.config, store, self.jobs, self.bus, clock, home, UTC
        )
        self.app = create_app(
            self.config,
            store,
            clock,
            tokens,
            home=home,
            bus=self.bus,
            dispatcher=self.dispatcher,
            background=background,
        )

    def plain(self, name: str = "каталог задачи") -> Path:  # non-ascii on purpose
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def repo(self, name: str = "репозиторий") -> Path:  # non-ascii on purpose
        return make_git_repo(self.root / name)

    def body(self, scenario: str = "exit 0", cwd: Path | None = None, **fields) -> dict:
        prompt = f"test job\n{PREFIX} {scenario}\n"
        return {"prompt": prompt, "cwd": str(cwd or self.plain()), **fields}

    def drive(self, job_id: str, seconds: float = 30) -> dict[str, Any]:
        """Ticks the dispatcher manually until the job finishes."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.dispatcher.tick()
            job = self.jobs.get(job_id)
            assert job is not None
            if job.status in TERMINAL:
                return {"status": job.status}
            time.sleep(0.05)
        raise AssertionError(f"job {job_id} did not finish in {seconds} s")


@pytest.fixture
def fake_backend(register_harness) -> None:
    from agent_router.registry import HarnessSpec

    register_harness("fake", HarnessSpec("fake", FakeAdapter(), ("fake",), "journal"))


@pytest.fixture
def make_rig(tmp_path, home, store, clock, tokens, fake_backend):
    def build(**opts) -> Rig:
        return Rig(tmp_path, home, store, clock, tokens, **opts)

    return build


@pytest.fixture
def rig(make_rig) -> Rig:
    return make_rig()


@pytest.fixture
def api(rig: Rig) -> Iterator[TestClient]:
    with TestClient(rig.app, base_url=BASE_URL) as instance:
        yield instance


def cl(rig: Rig) -> dict[str, str]:
    return bearer(rig.tokens.client)


def adm(rig: Rig) -> dict[str, str]:
    return bearer(rig.tokens.admin)


def post(api: TestClient, rig: Rig, **body) -> str:
    response = api.post("/api/v1/jobs", json=rig.body(**body), headers=cl(rig))
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "queued"
    return response.json()["job_id"]


def run_job(api: TestClient, rig: Rig, **body) -> dict[str, Any]:
    job_id = post(api, rig, **body)
    rig.drive(job_id)
    response = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig))
    assert response.status_code == 200
    return response.json()


@requires_git
def test_job_credential_rejects_nested_write_in_the_same_repository(api, rig) -> None:
    repo = rig.repo()
    parent_id = post(api, rig, scenario="sleep 60", cwd=repo, mode="write")
    rig.dispatcher.tick()
    deadline = time.monotonic() + 10
    while not rig.dispatcher._active and time.monotonic() < deadline:
        time.sleep(0.02)
    assert rig.dispatcher._active
    token = rig.dispatcher.credentials.issue(parent_id)
    writers = dict(rig.dispatcher._writers)

    try:
        approval = api.post(f"/api/v1/jobs/{parent_id}/approve", headers=bearer(token))
        assert approval.status_code == 403
        assert approval.json()["error"]["code"] == "forbidden"

        response = api.post(
            "/api/v1/jobs",
            json=rig.body(cwd=repo, mode="write"),
            headers=bearer(token),
        )

        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "nested_job"
        assert parent_id in response.json()["error"]["message"]
        assert [job.id for job in rig.jobs.list()] == [parent_id]
        assert len(rig.dispatcher._active) == 1
        assert rig.dispatcher._writers == writers
    finally:
        rig.dispatcher.cancel(parent_id)
        rig.drive(parent_id)

    expired = api.get("/api/v1/snapshot", headers=bearer(token))
    assert expired.status_code == 401
    assert expired.json()["error"]["code"] == "unauthorized"


JOB_FIELDS = {
    "id",
    "status",
    "mode",
    "tier",
    "tier_source",
    "classifier_tier",
    "classifier_confidence",
    "prompt_sha256",
    "prompt_chars",
    "kind",
    "caller",
    "route",
    "reason",
    "effort",
    "approval",
    "attempts",
    "text",
    "work_state",
    "work_state_inputs",
    "work_state_provenance",
    "review_findings",
    "changed_files",
    "violations",
    "error",
    "log_tail",
    "created_at",
    "finished_at",
    "rating",
    "cancel_requested",
    "task_profile",
    "same_model",
    "resume_of",
    "resumed",
    "isolation",
    "worktree_path",
    "worktree_branch",
    "base_commit",
}


# --- submit and read ----------------------------------------------------------------------


@requires_git
def test_job_runs_to_success_and_has_fields(api, rig) -> None:
    job = run_job(api, rig, scenario="exit 0")
    assert set(job) == JOB_FIELDS
    assert job["status"] == "completed"
    assert job["text"] == "exiting"
    assert job["work_state"] == "unverified"
    assert job["work_state_inputs"] == []
    assert job["work_state_provenance"] is None
    assert job["route"] == "fake/main" and job["mode"] == "read"
    assert job["tier"] == "standard" and job["tier_source"] == "default"
    assert job["error"] is None and job["approval"] is None
    assert "no_changes" not in job
    [attempt] = job["attempts"]
    assert attempt["route"] == "fake/main" and attempt["pool"] == "pool-a"
    assert attempt["timeout_kind"] is None
    assert attempt["tokens_in"] == 3 and attempt["tokens_out"] == 2
    assert job["same_model"] is False
    assert job["created_at"] and job["finished_at"]

    detail = api.get(f"/api/v1/jobs/{job['id']}?verbose=true", headers=cl(rig)).json()
    assert detail["attempts"][0]["observed_model"] is None
    assert detail["attempts"][0]["model_evidence"] == "unknown"


@requires_git
def test_read_file_result_is_compact_unless_text_is_requested(api, rig) -> None:
    job = run_job(api, rig, result_path="report.md")
    assert job["status"] == "completed"
    assert job["result_path"] == "report.md"
    assert job["result_size"] == len(b"exiting")
    assert job["result_head"] == "exiting"
    assert job["text"] is None
    for suffix in ("", "/wait"):
        url = f"/api/v1/jobs/{job['id']}{suffix}"
        compact = api.get(url, params={"include_text": "false"}, headers=cl(rig)).json()
        assert compact["result_head"] == "exiting"
        assert compact["text"] is None
        assert compact["log_tail"] is None
        full = api.get(url, params={"include_text": "true"}, headers=cl(rig)).json()
        assert full["text"] == "exiting"


@requires_git
def test_job_json_has_null_classifier_fields_by_default(api, rig) -> None:
    job_id = post(api, rig)
    job = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig)).json()
    assert job["classifier_tier"] is None
    assert job["classifier_confidence"] is None


@requires_git
def test_submit_worktree_isolation_returns_worktree_fields(api, rig) -> None:
    repo = rig.repo()
    base = git(repo, "rev-parse", "HEAD").strip()

    job_id = post(api, rig, cwd=repo, mode="write", isolation="worktree")
    response = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig))

    assert response.status_code == 200
    job = response.json()
    assert job["isolation"] == "worktree"
    assert job["worktree_branch"] == f"agent-router/{job_id}"
    assert Path(job["worktree_path"]).is_dir()
    assert job["base_commit"] == base


@requires_git
def test_isolated_write_with_a_missing_directory_is_refused_before_any_worktree(
    api, rig, home: Path
) -> None:
    repo = rig.repo()

    response = api.post(
        "/api/v1/jobs",
        json=rig.body(cwd=repo / "missing", mode="write", isolation="worktree"),
        headers=cl(rig),
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"] == {"code": "cwd_not_allowed", "message": "no such directory"}
    assert git(repo, "branch", "--list", "agent-router/*").strip() == ""
    assert not (home / "worktrees").exists()
    assert rig.jobs.list() == []


@requires_git
def test_job_json_has_prompt_hash_and_chars(api, rig) -> None:
    body = rig.body()
    job_id = post(api, rig, **body)
    job = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig)).json()
    assert job["prompt_chars"] == len(body["prompt"])
    assert job["prompt_sha256"] == hashlib.sha256(body["prompt"].encode("utf-8")).hexdigest()


def test_job_json_returns_findings_and_evidence_counts(tmp_path) -> None:
    findings = parse_review_findings(
        "```agent-router-findings\n"
        '{"findings": ['
        '{"severity":"blocker","category":"correctness","claim":"bad input",'
        '"evidence":{"files":[{"path":"src/a.py"}],"commands":[]}},'
        '{"severity":"blocker","category":"test_gap","claim":"no test",'
        '"evidence":{"files":[],"commands":[]}}'
        "]}\n```"
    )
    job = Job(
        id="j_findings",
        request=JobRequest("review", tmp_path, kind="review", structured_findings=True),
        status="completed",
        tier="standard",
        tier_source="default",
        repo_root=None,
        text="review text",
        review_findings=findings,
    )

    data = job_json(job, [])

    assert data["text"] == "review text"
    assert data["review_findings"] == [
        {
            "severity": "blocker",
            "category": "correctness",
            "claim": "bad input",
            "evidence": {
                "files": [{"path": "src/a.py", "lines": None}],
                "commands": [],
            },
            "status": "reported",
        },
        {
            "severity": "blocker",
            "category": "test_gap",
            "claim": "no test",
            "evidence": {"files": [], "commands": []},
            "status": "unverified",
        },
    ]
    assert data["blockers"] == 1
    assert data["with_evidence"] == 1
    assert data["without_evidence"] == 1


@requires_git
def test_submit_stores_caller_task_profile_and_resolved_brief(api, rig) -> None:
    cwd = rig.plain()
    (cwd / "docs").mkdir()
    (cwd / "docs" / "brief.md").write_text("Use the existing storage pattern.", encoding="utf-8")
    job_id = post(
        api,
        rig,
        prompt="Implement the change described in docs/brief.md",
        cwd=cwd,
        task_profile={
            "work": "implement",
            "skills": ["python", "testing"],
            "scope": "multi_file",
            "domain": "code",
        },
    )

    response = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig))

    assert response.status_code == 200
    profile = response.json()["task_profile"]
    assert profile["work"] == "implement"
    assert profile["skills"] == ["python", "testing"]
    assert profile["scope"] == "multi_file"
    assert profile["domain"] == "code"
    assert profile["domain_source"] == "caller"
    assert profile["domain_confidence"] is None
    assert profile["domain_reason"] is None
    assert profile["source"] == "caller"
    assert profile["taxonomy_version"] == "1"
    assert profile["brief_resolved"] == "all"
    assert profile["brief_count"] == 1
    brief = (rig.dispatcher.home / "jobs" / job_id / "brief.md").read_text(encoding="utf-8")
    assert "Use the existing storage pattern." in brief
    assert profile["brief_sha256"] == hashlib.sha256(brief.encode("utf-8")).hexdigest()
    assert profile["extractor_error"] is None
    assert profile["extractor_latency_ms"] is None
    detail = api.get(f"/api/v1/jobs/{job_id}?verbose=true", headers=cl(rig)).json()
    assert [r["extractor_id"] for r in detail["task_profiles"]] == ["caller", "rules"]


@requires_git
def test_submit_without_declaration_records_rules_profile_asynchronously(api, rig) -> None:
    job_id = post(api, rig, prompt="Fix the Python parser bug")

    for _ in range(100):
        rig.dispatcher.tick()
        profile = rig.jobs.task_profile(job_id)
        if profile is not None:
            break
    assert profile is not None
    assert profile.profile.source == "rules"
    assert profile.profile.work == "fix"
    assert "python" in profile.profile.skills
    assert profile.extractor_version == "rules-v1"


@requires_git
def test_slow_profile_extractor_does_not_delay_submit(api, rig) -> None:
    entered = threading.Event()
    release = threading.Event()
    from agent_router.config import TaskProfileSettings
    from agent_router.task_profile import TaskProfile
    from agent_router.task_profile_extractor import Extraction
    from agent_router.task_profile_queue import ProfileQueue

    def slow_extract(**kwargs):
        entered.set()
        assert release.wait(5)
        return Extraction(TaskProfile("research", (), None, "extractor"), "test", None, 1)

    rig.dispatcher.profile_executor.shutdown()
    rig.dispatcher.profile_executor = ProfileQueue(
        TaskProfileSettings(kind="openai"), extract=slow_extract
    )
    try:
        job_id = post(api, rig, prompt="Research the repository")
        assert entered.wait(1)
    finally:
        release.set()
    assert rig.jobs.task_profile(job_id).profile.source == "rules"


@pytest.mark.parametrize(
    ("profile", "message"),
    [
        ({"work": "code", "skills": []}, "work"),
        ({"work": "fix", "skills": ["Python"]}, "skills"),
        ({"work": "fix", "skills": ["a"] * 7}, "skills"),
        ({"work": "fix", "skills": [], "scope": "directory"}, "scope"),
        ({"work": "fix", "skills": [], "source": "extractor"}, "unknown"),
        ({"work": "fix", "skills": [], "domain": "visual"}, "domain"),
        ({"work": "fix", "skills": [], "domain": "code", "domain_confidence": 1.1}, "confidence"),
    ],
)
def test_submit_rejects_invalid_task_profile(api, rig, profile, message) -> None:
    response = api.post("/api/v1/jobs", json=rig.body(task_profile=profile), headers=cl(rig))

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "bad_task_profile"
    assert message in error["message"]


@requires_git
def test_failed_job_reports_error(api, rig) -> None:
    job = run_job(api, rig, scenario="exit 3")
    assert job["status"] == "failed"
    assert job["error"] is not None and job["error"]["code"]


@requires_git
def test_job_json_has_no_prompt_and_no_tokens(api, rig) -> None:
    job_id = post(api, rig, scenario="echo")
    rig.drive(job_id)
    for path in (f"/api/v1/jobs/{job_id}", "/api/v1/jobs", f"/api/v1/jobs/{job_id}/wait?timeout=0"):
        text = api.get(path, headers=cl(rig)).text
        assert rig.tokens.client not in text and rig.tokens.admin not in text
        assert '"prompt"' not in text


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"cwd": "."}, "bad_request"),  # no prompt
        ({"prompt": 1}, "bad_request"),
        ({"extra": "x"}, "bad_request"),
        ({"mode": "delete"}, "bad_mode"),
        ({"tier": "giant"}, "bad_tier"),
        ({"route": "no/such"}, "bad_route"),
        ({"caller": "stranger"}, "bad_caller"),
        ({"timeout_s": 1.5}, "bad_timeout"),
        ({"timeout_s": True}, "bad_timeout"),
        ({"prompt": "   "}, "bad_prompt"),
        ({"prompt": "x" * 200_001}, "bad_prompt"),  # default max_prompt_chars
        ({"kind": "nonsense"}, "bad_kind"),
        ({"isolation": "copy"}, "bad_isolation"),
        ({"isolation": "worktree"}, "isolation_requires_write"),
        ({"kind": "review", "structured_findings": 1}, "bad_request"),
    ],
)
def test_bad_request_is_422_with_code(api, rig, body, code) -> None:
    payload = rig.body()
    payload.update(body)
    if "prompt" not in body and body.get("cwd") == ".":
        del payload["prompt"]
    response = api.post("/api/v1/jobs", json=payload, headers=cl(rig))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == code


@requires_git
def test_submit_timeout_bounds(api, rig, timeout_boundary):
    timeout, accepted = timeout_boundary
    response = api.post("/api/v1/jobs", json=rig.body(timeout_s=timeout), headers=cl(rig))
    assert response.status_code == (201 if accepted else 422), response.text
    if not accepted:
        assert response.json()["error"] == {
            "code": "bad_timeout",
            "message": "timeout_s out of range 30..14400",
        }


def test_cwd_outside_roots_is_rejected(api, rig, tmp_path) -> None:
    outside = tmp_path / "outside dir"
    outside.mkdir()
    response = api.post("/api/v1/jobs", json=rig.body(cwd=outside), headers=cl(rig))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "cwd_not_allowed"


@requires_git
def test_known_caller_is_accepted(api, rig) -> None:
    job_id = post(api, rig, caller="agent-a")
    assert api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig)).json()["caller"] == "agent-a"


# --- routing modes: automatic or a pinned route, nothing in between ----------------------------

ROUTING_OVERRIDES = [
    {"exclude_pools": ["pool-a"]},
    {"prefer_routes": ["fake/main"]},
    {"exclude_pools": ["pool-a"], "prefer_routes": ["fake/main"]},
]


@pytest.mark.parametrize("override", ROUTING_OVERRIDES)
def test_automatic_job_with_routing_override_is_rejected(api, rig, override) -> None:
    response = api.post("/api/v1/jobs", json=rig.body(**override), headers=cl(rig))

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "routing_override"
    assert "pin a route instead" in error["message"]
    for name in override:
        assert name in error["message"]


@pytest.mark.parametrize("override", ROUTING_OVERRIDES)
def test_pinned_job_with_routing_override_is_rejected(api, rig, override) -> None:
    response = api.post(
        "/api/v1/jobs", json=rig.body(route="fake/main", **override), headers=cl(rig)
    )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "routing_override"
    assert "route is the whole choice" in error["message"]


def test_routing_override_is_rejected_before_unknown_ids_are_checked(api, rig) -> None:
    response = api.post(
        "/api/v1/jobs",
        json=rig.body(exclude_pools=["missing"], prefer_routes=["missing"]),
        headers=cl(rig),
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "routing_override"


@requires_git
def test_empty_routing_override_lists_leave_the_job_automatic(api, rig) -> None:
    job_id = post(api, rig, exclude_pools=[], prefer_routes=[])

    job = rig.jobs.get(job_id)
    assert job is not None
    assert job.request.excluded_pools == frozenset()
    assert job.request.preferred_routes == ()


@pytest.mark.parametrize("exclude_pools", ["pool-a", [1], ["pool-a", ""]])
def test_exclude_pools_rejects_invalid_values(api, rig, exclude_pools) -> None:
    response = api.post("/api/v1/jobs", json=rig.body(exclude_pools=exclude_pools), headers=cl(rig))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_request"
    assert "exclude_pools" in response.json()["error"]["message"]


@pytest.mark.parametrize(
    "params",
    [
        {"exclude_pools": ["pool-a"]},
        {"prefer_routes": ["fake/main"]},
        {"exclude_pools": ["missing"], "prefer_routes": ["missing"]},
    ],
)
def test_advice_rejects_routing_override(api, rig, params) -> None:
    response = api.get("/api/v1/advice", params=params, headers=cl(rig))

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "routing_override"
    assert "pin a route instead" in error["message"]


# --- review_of: a review stays off the model that wrote the code -------------------------


@requires_git
def test_review_of_is_accepted_and_stored(api, rig) -> None:
    author = run_job(api, rig)["id"]

    review = post(api, rig, kind="review", review_of=author)

    job = rig.jobs.get(review)
    assert job is not None
    assert job.request.kind == "review"
    assert job.request.review_of == author


@requires_git
def test_structured_findings_is_accepted_and_stored_for_a_review(api, rig) -> None:
    review = post(api, rig, kind="review", structured_findings=True)

    job = rig.jobs.get(review)
    assert job is not None
    assert job.request.structured_findings is True


def test_structured_findings_requires_review_kind(api, rig) -> None:
    response = api.post(
        "/api/v1/jobs",
        json=rig.body(kind="code", structured_findings=True),
        headers=cl(rig),
    )

    assert response.status_code == 422
    assert response.json()["error"] == {
        "code": "bad_structured_findings",
        "message": "structured_findings requires kind=review",
    }


@pytest.mark.parametrize("fields", [{"review_of": "j_x"}, {"kind": "code", "review_of": "j_x"}])
def test_review_of_requires_review_kind(api, rig, fields) -> None:
    response = api.post("/api/v1/jobs", json=rig.body(**fields), headers=cl(rig))

    assert response.status_code == 422
    assert response.json()["error"] == {
        "code": "bad_review_of",
        "message": "review_of requires kind=review",
    }


@requires_git
def test_review_of_rejects_unknown_job(api, rig) -> None:
    body = rig.body(kind="review", review_of="j_missing")
    response = api.post("/api/v1/jobs", json=body, headers=cl(rig))

    assert response.status_code == 422
    assert response.json()["error"] == {
        "code": "bad_review_of",
        "message": "unknown job: j_missing",
    }


@requires_git
def test_resume_of_runs_the_same_session_and_reports_the_lineage(api, rig) -> None:
    original = run_job(api, rig, scenario="session original-session")
    assert original["text"] == "session original-session"
    assert original["attempts"][0]["session_id"] == "original-session"

    follow = run_job(api, rig, scenario="session original-session", resume_of=original["id"])

    assert original["resumed"] is False and original["resume_of"] is None
    assert follow["status"] == "completed"
    assert follow["route"] == original["route"]
    assert follow["resume_of"] == original["id"] and follow["resumed"] is True
    assert follow["attempts"][0]["session_id"] == "original-session"
    assert follow["attempts"][0]["resumed"] is True
    assert "--native-resume original-session" in follow["text"]


@requires_git
def test_failed_resume_ends_with_resume_unavailable(api, rig) -> None:
    original = run_job(api, rig, scenario="session original-session")

    follow = run_job(api, rig, scenario="exit 1", resume_of=original["id"])

    assert follow["status"] == "failed"
    assert follow["error"]["code"] == "resume_unavailable"
    assert len(follow["attempts"]) == 1


def test_resume_of_rejects_an_unknown_job(api, rig) -> None:
    response = api.post("/api/v1/jobs", json=rig.body(resume_of="j_missing"), headers=cl(rig))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_resume_of"


@pytest.mark.parametrize("review_of", [7, ""])
def test_review_of_rejects_invalid_values(api, rig, review_of) -> None:
    body = rig.body(kind="review", review_of=review_of)
    response = api.post("/api/v1/jobs", json=body, headers=cl(rig))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_request"
    assert "review_of" in response.json()["error"]["message"]


@requires_git
def test_review_runs_on_another_route(make_rig) -> None:
    rig = make_rig(two_routes=True)
    with TestClient(rig.app, base_url=BASE_URL) as client:
        author = post(client, rig, route="fake/main")
        rig.drive(author)

        review = run_job(client, rig, kind="review", review_of=author)

        assert review["status"] == "completed"
        assert review["route"] == "fake/second"
        [attempt] = review["attempts"]
        assert attempt["route"] == "fake/second"
        stored = rig.jobs.attempts(review["id"])[0]
        assert stored.decision is not None
        assert {"route": "fake/main", "reason": "author of reviewed job"} in (
            stored.decision["excluded"]
        )


@requires_git
def test_review_falls_back_to_author_route_with_note(api, rig) -> None:
    author = run_job(api, rig)["id"]

    review = run_job(api, rig, kind="review", review_of=author)

    assert review["status"] == "completed"
    assert review["route"] == "fake/main"
    assert "review runs on the author's model: nothing else was eligible" in review["reason"]


@requires_git
def test_advice_excludes_author_route_of_the_reviewed_job(make_rig) -> None:
    rig = make_rig(two_routes=True)
    with TestClient(rig.app, base_url=BASE_URL) as api:
        author = post(api, rig, route="fake/main")
        rig.drive(author)

        response = api.get("/api/v1/advice", params={"review_of": author}, headers=cl(rig))

        assert response.status_code == 200
        body = response.json()
        assert body["note"] is None
        assert [(item["route"], item["reason"]) for item in body["excluded"]] == [
            ("fake/main", "author of reviewed job")
        ]
        assert [item["route"] for item in body["chosen"]] == ["fake/second"]


@requires_git
def test_inferred_review_author_matches_advice_and_dispatch(make_rig) -> None:
    rig = make_rig(two_routes=True)
    with TestClient(rig.app, base_url=BASE_URL) as api:
        repo = rig.repo()
        author = run_job(
            api,
            rig,
            scenario="write README.md",
            cwd=repo,
            mode="write",
            route="fake/main",
        )
        assert author["changed_files"] == ["README.md"]

        review = run_job(api, rig, cwd=repo, kind="review")
        response = api.get(
            "/api/v1/advice",
            params={"kind": "review", "cwd": str(repo)},
            headers=cl(rig),
        )

        assert review["route"] == "fake/second"
        assert response.status_code == 200
        body = response.json()
        assert [item["route"] for item in body["chosen"]] == ["fake/second"]
        assert [(item["route"], item["reason"], item["code"]) for item in body["excluded"]] == [
            ("fake/main", "author of reviewed job", "review_author")
        ]
        stored = rig.jobs.attempts(review["id"])[0]
        assert stored.decision is not None
        assert [
            {"route": item["route"], "reason": item["reason"]} for item in body["excluded"]
        ] == stored.decision["excluded"]


@requires_git
def test_advice_review_fallback_notes_the_author_model(api, rig) -> None:
    author = run_job(api, rig)["id"]

    response = api.get("/api/v1/advice", params={"review_of": author}, headers=cl(rig))

    assert response.status_code == 200
    body = response.json()
    assert body["note"] == "review runs on the author's model: nothing else was eligible"
    assert [item["route"] for item in body["chosen"]] == ["fake/main"]


def test_advice_rejects_unknown_review_of(api, rig) -> None:
    response = api.get("/api/v1/advice", params={"review_of": "j_missing"}, headers=cl(rig))

    assert response.status_code == 422
    assert response.json()["error"] == {
        "code": "bad_request",
        "message": "unknown job: j_missing",
    }


FRAME_NOTE = "tier frame: no route of the job's own tier was free, so the job runs one tier up"


@requires_git
def test_advice_names_the_tier_frame_and_the_job_runs_it(make_rig) -> None:
    """The only route serves strong: a standard job is taken one tier up, a cheap one is not."""
    rig = make_rig(main_tiers=("strong",))
    with TestClient(rig.app, base_url=BASE_URL) as api:
        response = api.get(
            "/api/v1/advice", params={"tier": "standard", "mode": "read"}, headers=cl(rig)
        )

        assert response.status_code == 200
        body = response.json()
        assert body["note"] == FRAME_NOTE
        assert [(item["route"], item["code"]) for item in body["chosen"]] == [
            ("fake/main", "usage_unknown")
        ]
        assert body["excluded"] == []

        body = api.get("/api/v1/advice", params={"tier": "cheap"}, headers=cl(rig)).json()
        assert (body["chosen"], body["note"]) == ([], None)
        assert [(item["route"], item["reason"], item["code"]) for item in body["excluded"]] == [
            ("fake/main", "does not serve tier cheap", "tier_not_served")
        ]

        job = run_job(api, rig)
    assert (job["status"], job["route"]) == ("completed", "fake/main")
    assert (job["tier"], job["tier_source"]) == ("standard", "default")
    assert job["reason"] is not None and job["reason"].endswith(f"; {FRAME_NOTE}")


@requires_git
def test_queue_full_is_429(make_rig) -> None:
    rig = make_rig(max_queued=1)
    with TestClient(rig.app, base_url=BASE_URL) as api:
        post(api, rig)
        response = api.post("/api/v1/jobs", json=rig.body(), headers=cl(rig))
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "queue_full"


JOB_ROUTES = (
    ("POST", "/api/v1/jobs"),
    ("GET", "/api/v1/jobs"),
    ("GET", "/api/v1/jobs/j-1"),
    ("GET", "/api/v1/jobs/j-1/wait?timeout=0"),
    ("POST", "/api/v1/jobs/j-1/cancel"),
    ("POST", "/api/v1/jobs/j-1/approve"),
    ("POST", "/api/v1/jobs/j-1/deny"),
    ("POST", "/api/v1/pools/pool-a/unblock"),
)
ADMIN_ROUTES = {"/api/v1/jobs/j-1/approve", "/api/v1/jobs/j-1/deny", "/api/v1/pools/pool-a/unblock"}


@pytest.mark.parametrize(("method", "path"), JOB_ROUTES)
def test_jobs_require_token(api, rig, method, path) -> None:
    assert api.request(method, path).status_code == 401
    if path in ADMIN_ROUTES:
        assert api.request(method, path, headers=cl(rig)).status_code == 403


def test_unknown_job_is_404(api, rig) -> None:
    for method, path in (
        ("get", "/api/v1/jobs/j-missing"),
        ("get", "/api/v1/jobs/j-missing/wait?timeout=0"),
        ("post", "/api/v1/jobs/j-missing/cancel"),
    ):
        response = api.request(method.upper(), path, headers=cl(rig))
        assert response.status_code == 404, path
        assert response.json()["error"]["code"] == "not_found"
    for path in ("/api/v1/jobs/j-missing/approve", "/api/v1/jobs/j-missing/deny"):
        assert api.post(path, headers=adm(rig)).status_code == 404


@requires_git
def test_cancel_queued_then_finished_is_409(api, rig) -> None:
    job_id = post(api, rig)
    first = api.post(f"/api/v1/jobs/{job_id}/cancel", headers=cl(rig))
    assert first.status_code == 200 and first.json()["status"] == "cancelled"
    again = api.post(f"/api/v1/jobs/{job_id}/cancel", headers=cl(rig))
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "wrong_state"


@requires_git
def test_cancel_reports_whether_a_cancel_was_requested(api, rig) -> None:
    queued = post(api, rig)
    running = post(api, rig)
    job = rig.jobs.get(running)
    assert job is not None
    job.status = "running"
    rig.jobs.update(job)

    first = api.post(f"/api/v1/jobs/{queued}/cancel", headers=cl(rig)).json()
    second = api.post(f"/api/v1/jobs/{running}/cancel", headers=cl(rig)).json()

    assert first["cancel_requested"] is False
    assert second["cancel_requested"] is True
    fetched = api.get(f"/api/v1/jobs/{running}", headers=cl(rig)).json()
    assert fetched["cancel_requested"] is True


@requires_git
def test_list_filters_by_status_and_checks_params(api, rig) -> None:
    done = run_job(api, rig)["id"]
    queued = post(api, rig)
    everything = api.get("/api/v1/jobs", headers=cl(rig)).json()["jobs"]
    assert [job["id"] for job in everything] == [queued, done]  # newest first
    only = api.get("/api/v1/jobs?status=queued", headers=cl(rig)).json()["jobs"]
    assert [job["id"] for job in only] == [queued]
    assert len(api.get("/api/v1/jobs?limit=1", headers=cl(rig)).json()["jobs"]) == 1
    for query in ("status=nonsense", "limit=0", "limit=201", "limit=x"):
        response = api.get(f"/api/v1/jobs?{query}", headers=cl(rig))
        assert response.status_code == 422, query
        assert response.json()["error"]["code"] == "bad_request"


@requires_git
def test_list_filters_by_tier_source_and_rejects_unknown(api, rig) -> None:
    """The list that labels jobs picks the ones no source was sure about, and only those."""
    triaged = run_job(api, rig)["id"]
    queued = post(api, rig)
    record = rig.jobs.get(triaged)
    assert record is not None
    record.tier_source = "needs_triage"  # what the dispatcher stores after an unsure vote
    rig.jobs.update(record)

    everything = api.get("/api/v1/jobs", headers=cl(rig)).json()["jobs"]
    assert [job["id"] for job in everything] == [queued, triaged]  # newest first
    picked = api.get("/api/v1/jobs?tier_source=needs_triage", headers=cl(rig)).json()["jobs"]
    assert [(job["id"], job["tier"], job["tier_source"]) for job in picked] == [
        (triaged, "standard", "needs_triage")
    ]
    finished = api.get(
        "/api/v1/jobs",
        params={"tier_source": "needs_triage", "status": "completed"},
        headers=cl(rig),
    ).json()["jobs"]
    assert [job["id"] for job in finished] == [triaged]
    assert api.get("/api/v1/jobs?tier_source=caller", headers=cl(rig)).json()["jobs"] == []

    response = api.get("/api/v1/jobs?tier_source=nonsense", headers=cl(rig))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_request"
    assert response.json()["error"]["message"] == "unknown tier source: nonsense"


# --- ratings ------------------------------------------------------------------------------


def rate(api: TestClient, rig: Rig, job_id: str, **body) -> Any:
    return api.post(f"/api/v1/jobs/{job_id}/rating", json=body, headers=cl(rig))


@requires_git
def test_job_json_has_null_rating_by_default(api, rig) -> None:
    job_id = post(api, rig)
    job = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig)).json()
    assert job["rating"] is None


@requires_git
def test_rate_returns_job_with_rating(api, rig) -> None:
    job_id = run_job(api, rig)["id"]
    secret = "заметка про C:/Users/<user>/секрет"  # non-ascii on purpose
    response = rate(api, rig, job_id, value="good", should_tier="cheap", by="agent-a", note=secret)

    assert response.status_code == 200, response.text
    rating = response.json()["rating"]
    assert rating["job_id"] == job_id
    assert rating["value"] == "good"
    assert rating["should_tier"] == "cheap"
    assert rating["by"] == "agent-a"
    assert rating["note_sha256"] == hashlib.sha256(secret.encode("utf-8")).hexdigest()
    assert rating["note_chars"] == len(secret)
    assert rating["at"]
    assert "note" not in rating
    assert secret not in response.text
    again = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig)).json()
    assert again["rating"] == rating


@requires_git
def test_rate_twice_last_wins_including_empty_should_tier(api, rig) -> None:
    job_id = run_job(api, rig)["id"]
    assert rate(api, rig, job_id, value="good", should_tier="strong").status_code == 200

    response = rate(api, rig, job_id, value="bad")

    assert response.status_code == 200
    rating = response.json()["rating"]
    assert rating["value"] == "bad"
    assert rating["should_tier"] is None
    stored = rig.jobs.last_rating(job_id)
    assert stored is not None
    assert stored.value == "bad" and stored.should_tier is None


def test_rate_unknown_job_is_404(api, rig) -> None:
    response = rate(api, rig, "j-missing", value="good")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "job_not_found"


@requires_git
def test_rate_running_job_is_409(api, rig) -> None:
    job_id = post(api, rig)
    job = rig.jobs.get(job_id)
    assert job is not None
    job.status = "running"
    rig.jobs.update(job)

    response = rate(api, rig, job_id, value="good")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "job_not_finished"


@requires_git
def test_rate_bad_value_is_422(api, rig) -> None:
    job_id = run_job(api, rig)["id"]

    response = rate(api, rig, job_id, value="ok")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_rating"


@requires_git
def test_rate_note_not_in_db_and_event_has_no_note(api, rig) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    rig.bus.subscribe("test-rating", lambda event: seen.append((event.type, dict(event.data))))

    job_id = run_job(api, rig)["id"]
    secret = "заметка про C:/Users/<user>/секрет"  # non-ascii on purpose
    response = rate(api, rig, job_id, value="partial", should_tier="standard", note=secret)

    assert response.status_code == 200
    rows = (
        rig.store.connection()
        .execute("SELECT job_id, value, should_tier, by, note_sha256, note_chars, at FROM ratings")
        .fetchall()
    )
    assert rows
    assert secret not in " ".join(str(part) for row in rows for part in row)
    rated = [data for kind, data in seen if kind == "job.rated"]
    assert rated == [
        {"job_id": job_id, "job": job_id, "value": "partial", "should_tier": "standard"}
    ]
    assert all("note" not in data for _, data in seen)


# --- confirmations and pools ----------------------------------------------------------------


def awaiting(api: TestClient, rig: Rig) -> str:
    job_id = post(api, rig)
    rig.dispatcher.tick()
    job = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig)).json()
    assert job["status"] == "awaiting_approval"
    assert job["approval"]["route"] == "fake/main" and job["approval"]["deadline"]
    return job_id


@requires_git
def test_approve_needs_admin_and_requeues(make_rig) -> None:
    rig = make_rig(confirm=True)
    with TestClient(rig.app, base_url=BASE_URL) as api:
        job_id = awaiting(api, rig)
        assert api.post(f"/api/v1/jobs/{job_id}/approve", headers=cl(rig)).status_code == 403
        response = api.post(f"/api/v1/jobs/{job_id}/approve", headers=adm(rig))
        assert response.status_code == 200
        assert response.json()["status"] == "queued" and response.json()["approval"] is None
        rig.drive(job_id)
        assert api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig)).json()["status"] == "completed"
        again = api.post(f"/api/v1/jobs/{job_id}/approve", headers=adm(rig))
        assert again.status_code == 409


@requires_git
def test_deny_needs_admin(make_rig) -> None:
    rig = make_rig(confirm=True)
    with TestClient(rig.app, base_url=BASE_URL) as api:
        job_id = awaiting(api, rig)
        assert api.post(f"/api/v1/jobs/{job_id}/deny", headers=cl(rig)).status_code == 403
        response = api.post(f"/api/v1/jobs/{job_id}/deny", headers=adm(rig))
        assert response.status_code == 200
        assert response.json()["approval"] is None
        again = api.post(f"/api/v1/jobs/{job_id}/deny", headers=adm(rig))
        assert again.status_code == 409  # job no longer awaits approval
        assert again.json()["error"]["code"] == "wrong_state"


@requires_git
def test_approve_and_deny_of_queued_job_are_409(api, rig) -> None:
    job_id = post(api, rig)
    for action in ("approve", "deny"):
        response = api.post(f"/api/v1/jobs/{job_id}/{action}", headers=adm(rig))
        assert response.status_code == 409, action
        assert response.json()["error"]["code"] == "wrong_state"


@requires_git
def test_approve_after_deadline_is_409_and_declines(make_rig, clock) -> None:
    rig = make_rig(confirm=True)
    with TestClient(rig.app, base_url=BASE_URL) as api:
        job_id = awaiting(api, rig)
        clock.advance(timedelta(seconds=600))
        response = api.post(f"/api/v1/jobs/{job_id}/approve", headers=adm(rig))
        assert response.status_code == 409
        assert response.json()["error"] == {
            "code": "wrong_state",
            "message": "approval deadline expired",
        }
        job = api.get(f"/api/v1/jobs/{job_id}", headers=cl(rig)).json()
        assert job["status"] == "declined" and job["error"]["code"] == "approval_expired"
        assert job["approval"] is None


def test_unblock_pool(api, rig, clock) -> None:
    rig.jobs.add_block(PoolBlock("pool-a", clock.now() + timedelta(hours=1), "test"), None)
    calibration = {"pool": "pool-a", "window": "5h", "percent": 10}
    assert api.post("/api/v1/observations", json=calibration, headers=adm(rig)).status_code == 200
    assert "pool-a" in rig.jobs.active_blocks(clock.now())  # calibration does not clear the block
    assert api.post("/api/v1/pools/pool-a/unblock", headers=cl(rig)).status_code == 403
    response = api.post("/api/v1/pools/pool-a/unblock", headers=adm(rig))
    assert response.status_code == 200
    assert response.json() == {
        "pool": "pool-a",
        "blocked": False,
        "blocked_by": None,
        "blocked_until": None,
    }
    assert "pool-a" not in rig.jobs.active_blocks(clock.now())
    missing = api.post("/api/v1/pools/no-such/unblock", headers=adm(rig))
    assert missing.status_code == 404


def test_unblock_reports_window_that_still_blocks_the_pool(api, rig, clock) -> None:
    rig.jobs.add_block(PoolBlock("pool-a", clock.now() + timedelta(hours=1), "test"), None)
    exhausted = {"pool": "pool-a", "window": "5h", "percent": 100}
    assert api.post("/api/v1/observations", json=exhausted, headers=adm(rig)).status_code == 200

    response = api.post("/api/v1/pools/pool-a/unblock", headers=adm(rig))

    assert response.status_code == 200
    body = response.json()
    assert body["pool"] == "pool-a"
    assert body["blocked"] is True
    assert body["blocked_by"] == "5h"
    assert "blocked_until" in body
    assert "pool-a" not in rig.jobs.active_blocks(clock.now())


@requires_git
def test_snapshot_counts_gateway_jobs(api, rig) -> None:
    run_job(api, rig)
    body = api.get("/api/v1/snapshot", headers=cl(rig)).json()
    [pool] = body["pools"]
    assert pool["via_gateway"] is not None
    assert pool["via_gateway"]["jobs"] == 1
    assert pool["via_gateway"]["tokens"] == 5


def add_classified_job(rig: Rig, job_id: str, tier: str, classifier_tier: str) -> None:
    rig.jobs.create(
        Job(
            id=job_id,
            request=JobRequest("job", rig.plain(), tier=tier),  # type: ignore[arg-type]
            status="completed",
            tier=tier,  # type: ignore[arg-type]
            tier_source="caller",
            repo_root=None,
            classifier_tier=classifier_tier,  # type: ignore[arg-type]
            classifier_confidence=0.8,
            created_at=rig.dispatcher.clock.now(),
        )
    )


def test_snapshot_has_classifier_agreement_for_systemone(make_rig) -> None:
    rig = make_rig(classifier_kind="systemone")
    add_classified_job(rig, "j_match", "cheap", "cheap")
    add_classified_job(rig, "j_mismatch", "strong", "cheap")
    with TestClient(rig.app, base_url=BASE_URL) as api:
        body = api.get("/api/v1/snapshot", headers=cl(rig)).json()
    assert body["classifier"] == {"kind": "systemone", "matched": 1, "compared": 2}


def test_snapshot_has_no_classifier_for_none(api, rig) -> None:
    body = api.get("/api/v1/snapshot", headers=cl(rig)).json()
    assert "classifier" not in body


@pytest.mark.parametrize(("kind", "enabled"), [("systemone", True), ("none", False)])
def test_build_dispatcher_wires_classifier_executor(make_rig, monkeypatch, kind, enabled) -> None:
    import agent_router.classifier as classifier_module

    monkeypatch.setattr(classifier_module, "classify", lambda prompt, settings: ("cheap", 0.8))
    rig = make_rig(classifier_kind=kind)
    with TestClient(rig.app, base_url=BASE_URL):
        assert (rig.dispatcher.classify_executor is not None) is enabled


# --- write jobs in git --------------------------------------------------------------------


@requires_git
def test_clean_write_job_reports_no_changes(api, rig) -> None:
    job = run_job(api, rig, cwd=rig.repo(), mode="write")
    assert job["status"] == "completed", job
    assert job["changed_files"] == []
    assert job["no_changes"] is True


@requires_git
def test_write_job_reports_changed_files(api, rig) -> None:
    repo = rig.repo()
    new_file = "новый.txt"  # non-ascii on purpose
    job = run_job(api, rig, scenario=f"write {new_file}", cwd=repo, mode="write")
    assert job["status"] == "completed", job
    assert job["changed_files"] == [new_file]
    assert job["no_changes"] is False
    assert job["violations"] == []


@requires_git
def test_commit_by_harness_is_a_violation(api, rig) -> None:
    repo = rig.repo()
    job = run_job(api, rig, scenario="commit", cwd=repo, mode="write")
    assert "head_moved" in job["violations"]
    assert job["no_changes"] is False


def test_job_json_reports_unknown_no_changes_for_write(rig) -> None:
    job = Job(
        id="j_unknown",
        request=JobRequest("job", rig.plain(), mode="write"),
        status="failed",
        tier="standard",
        tier_source="default",
        repo_root=None,
        no_changes=None,
    )
    assert api_module.job_json(job, [])["no_changes"] is None


@pytest.mark.parametrize(
    ("outcome", "timeout_kind", "expected"),
    [
        ("timeout", "hard", "hard"),
        ("timeout", "idle", "idle"),
        ("timeout", None, None),
        ("ok", None, None),
    ],
)
def test_job_json_reports_attempt_timeout_kind(rig, outcome, timeout_kind, expected) -> None:
    started = datetime(2026, 1, 1, tzinfo=UTC)
    attempt = Attempt(
        "j_timeout",
        1,
        "fake/main",
        "pool-a",
        started,
        finished_at=started,
        outcome=outcome,
        result=AttemptResult(outcome, timeout_kind=timeout_kind),
    )
    job = Job(
        id="j_timeout",
        request=JobRequest("job", rig.plain()),
        status="completed" if outcome == "ok" else "failed",
        tier="standard",
        tier_source="default",
        repo_root=None,
    )
    assert api_module.job_json(job, [attempt])["attempts"][0]["timeout_kind"] == expected


@requires_git
def test_write_outside_git_is_rejected(api, rig) -> None:
    response = api.post("/api/v1/jobs", json=rig.body(mode="write"), headers=cl(rig))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "not_a_git_repo"


@pytest.mark.parametrize("mode", ["read", "write"])
@requires_git
def test_git_failure_is_rejected_with_code(api, rig, monkeypatch, mode) -> None:
    repo = rig.repo()

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired(["git"], 30)

    monkeypatch.setattr("agent_router.worktree.subprocess.run", fail)

    response = api.post("/api/v1/jobs", json=rig.body(cwd=repo, mode=mode), headers=cl(rig))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "git_unavailable"
    assert rig.jobs.list(limit=10) == []


# --- no dispatcher ------------------------------------------------------------------------


def test_without_dispatcher_tasks_are_503(client, tokens) -> None:
    for method, path in JOB_ROUTES:
        token = tokens.admin if path in ADMIN_ROUTES else tokens.client
        kwargs: dict[str, Any] = {"headers": bearer(token)}
        if path == "/api/v1/jobs" and method == "POST":
            kwargs["json"] = {"prompt": "x", "cwd": "."}
        response = client.request(method, path, **kwargs)
        assert response.status_code == 503, path
        assert response.json()["error"]["code"] == "tasks_disabled"


# --- wait -----------------------------------------------------------------------------------


@requires_git
def test_wait_with_small_timeout_returns_current_state(api, rig) -> None:
    job_id = post(api, rig)
    started = time.monotonic()
    response = api.get(f"/api/v1/jobs/{job_id}/wait?timeout=0.3", headers=cl(rig))
    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert 0.25 <= time.monotonic() - started < 5


@requires_git
def test_wait_timeout_is_capped(api, rig, monkeypatch) -> None:
    monkeypatch.setattr(api_module, "WAIT_MAX_S", 0.3)
    job_id = post(api, rig)
    started = time.monotonic()
    response = api.get(f"/api/v1/jobs/{job_id}/wait?timeout=200", headers=cl(rig))
    assert response.json()["status"] == "queued"
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("timeout", ["-1", "nan", "x"])
@requires_git
def test_wait_rejects_bad_timeout(api, rig, timeout) -> None:
    job_id = post(api, rig)
    response = api.get(f"/api/v1/jobs/{job_id}/wait?timeout={timeout}", headers=cl(rig))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_request"


@requires_git
def test_wait_of_finished_job_returns_at_once(api, rig) -> None:
    job_id = run_job(api, rig)["id"]
    started = time.monotonic()
    response = api.get(f"/api/v1/jobs/{job_id}/wait?timeout=60", headers=cl(rig))
    assert response.json()["status"] == "completed"
    assert time.monotonic() - started < 5


@requires_git
def test_wait_returns_on_awaiting_approval(make_rig, monkeypatch) -> None:
    monkeypatch.setattr(api_module, "WAIT_MAX_S", 10.0)
    rig = make_rig(confirm=True)
    with TestClient(rig.app, base_url=BASE_URL) as api:
        job_id = awaiting(api, rig)
        started = time.monotonic()
        response = api.get(f"/api/v1/jobs/{job_id}/wait?timeout=100", headers=cl(rig))
        assert response.json()["status"] == "awaiting_approval"
        assert time.monotonic() - started < 5


async def _in_app(rig: Rig, body) -> Any:
    """Runs the body(client) coroutine inside the app lifespan."""
    async with rig.app.router.lifespan_context(rig.app):
        transport = httpx.ASGITransport(app=rig.app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            return await body(client)


@requires_git
def test_wait_wakes_on_event_not_on_safety_poll(rig, monkeypatch) -> None:
    monkeypatch.setattr(api_module, "WAIT_SAFETY_S", 30.0)
    job_id = rig.dispatcher.submit(rig_request(rig)).id

    async def body(client: httpx.AsyncClient) -> tuple[dict, float]:
        async def cancel_soon() -> None:
            await asyncio.sleep(0.3)
            await asyncio.to_thread(rig.dispatcher.cancel, job_id)

        started = time.monotonic()
        canceller = asyncio.create_task(cancel_soon())
        response = await client.get(f"/api/v1/jobs/{job_id}/wait?timeout=60", headers=cl(rig))
        await canceller
        return response.json(), time.monotonic() - started

    job, elapsed = asyncio.run(_in_app(rig, body))
    assert job["status"] == "cancelled"
    assert elapsed < 5  # without notification the response would take 30 s


@requires_git
def test_wait_does_not_miss_change_during_read(rig, monkeypatch) -> None:
    """The job changes while wait is reading it from the store: the notification is not lost."""
    monkeypatch.setattr(api_module, "WAIT_SAFETY_S", 30.0)
    job_id = rig.dispatcher.submit(rig_request(rig)).id
    real_get = rig.jobs.get
    calls = {"n": 0}

    def get_and_cancel(wanted: str):
        found = real_get(wanted)
        calls["n"] += 1
        if calls["n"] == 1:
            rig.dispatcher.cancel(wanted)  # read queued while the job is already cancelled
            time.sleep(0.2)  # the notification arrives before the wait starts
        return found

    monkeypatch.setattr(rig.jobs, "get", get_and_cancel)

    async def body(client: httpx.AsyncClient) -> tuple[dict, float]:
        started = time.monotonic()
        response = await client.get(f"/api/v1/jobs/{job_id}/wait?timeout=60", headers=cl(rig))
        return response.json(), time.monotonic() - started

    job, elapsed = asyncio.run(_in_app(rig, body))
    assert job["status"] == "cancelled"
    assert elapsed < 5


@requires_git
def test_wait_falls_back_to_safety_poll(make_rig, monkeypatch) -> None:
    """If notifications never arrive, the safety interval re-reads the job."""
    monkeypatch.setattr(AsyncWaiters, "notify", lambda self, event: None)
    monkeypatch.setattr(api_module, "WAIT_SAFETY_S", 0.2)
    rig = make_rig()
    job_id = rig.dispatcher.submit(rig_request(rig)).id

    async def body(client: httpx.AsyncClient) -> dict:
        async def cancel_soon() -> None:
            await asyncio.sleep(0.3)
            await asyncio.to_thread(rig.dispatcher.cancel, job_id)

        canceller = asyncio.create_task(cancel_soon())
        response = await client.get(f"/api/v1/jobs/{job_id}/wait?timeout=20", headers=cl(rig))
        await canceller
        return response.json()

    started = time.monotonic()
    assert asyncio.run(_in_app(rig, body))["status"] == "cancelled"
    assert time.monotonic() - started < 5


@requires_git
def test_client_disconnect_removes_waiter(rig) -> None:
    job_id = rig.dispatcher.submit(rig_request(rig)).id
    waiters = rig.app.state.waiters

    async def body(client: httpx.AsyncClient) -> tuple[int, int]:
        request = asyncio.create_task(
            client.get(f"/api/v1/jobs/{job_id}/wait?timeout=60", headers=cl(rig))
        )
        for _ in range(100):
            await asyncio.sleep(0.02)
            if waiters.watching():
                break
        during = waiters.watching()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await asyncio.sleep(0.05)
        return during, waiters.watching()

    during, after = asyncio.run(_in_app(rig, body))
    assert during == 1
    assert after == 0


def rig_request(rig: Rig, scenario: str = "exit 0"):
    from agent_router.jobs import JobRequest

    return JobRequest(f"{PREFIX} {scenario}", rig.plain(), "read")


def wait_many_request(job_ids: list[str], timeout: Any = 0, **extra: Any) -> dict[str, Any]:
    return {"job_ids": job_ids, "timeout": timeout, **extra}


@requires_git
def test_wait_many_wakes_on_first_completion_and_returns_all_current_states(
    rig, monkeypatch
) -> None:
    monkeypatch.setattr(api_module, "WAIT_SAFETY_S", 30.0)
    job_ids = [rig.dispatcher.submit(rig_request(rig)).id for _ in range(3)]
    waiters = rig.app.state.waiters

    async def body(client: httpx.AsyncClient) -> tuple[dict, float]:
        async def cancel_first() -> None:
            await asyncio.sleep(0.2)
            await asyncio.to_thread(rig.dispatcher.cancel, job_ids[0])

        started = time.monotonic()
        request = asyncio.create_task(
            client.post(
                "/api/v1/jobs/wait",
                json=wait_many_request(job_ids, 60),
                headers=cl(rig),
            )
        )
        for _ in range(100):
            if waiters.watching() == 3:
                break
            await asyncio.sleep(0.02)
        assert waiters.watching() == 3
        canceller = asyncio.create_task(cancel_first())
        response = await request
        await canceller
        assert response.status_code == 200, response.text
        return response.json(), time.monotonic() - started

    payload, elapsed = asyncio.run(_in_app(rig, body))
    assert elapsed < 5
    assert [job["id"] for job in payload["jobs"]] == job_ids
    # one cancelled job is enough: a second cancel would race the wake and the snapshot
    assert [job["status"] for job in payload["jobs"]] == ["cancelled", "queued", "queued"]
    assert waiters.watching() == 0


@requires_git
def test_wait_many_returns_on_awaiting_approval(make_rig) -> None:
    rig = make_rig(confirm=True)
    with TestClient(rig.app, base_url=BASE_URL) as api:
        first = awaiting(api, rig)
        others = [post(api, rig) for _ in range(2)]
        response = api.post(
            "/api/v1/jobs/wait",
            json=wait_many_request([first, *others], 60),
            headers=cl(rig),
        )
        assert response.status_code == 200, response.text
        assert [job["status"] for job in response.json()["jobs"]] == [
            "awaiting_approval",
            "queued",
            "queued",
        ]


@requires_git
def test_wait_many_known_omits_unchanged_and_does_not_rewake_for_terminal(api, rig) -> None:
    job_ids = [rig.dispatcher.submit(rig_request(rig)).id for _ in range(3)]
    rig.dispatcher.cancel(job_ids[0])
    first = api.post("/api/v1/jobs/wait", json=wait_many_request(job_ids), headers=cl(rig)).json()
    known = {job["id"]: job["status"] for job in first["jobs"]}

    started = time.monotonic()
    unchanged = api.post(
        "/api/v1/jobs/wait",
        json=wait_many_request(job_ids, 0.3, known=known),
        headers=cl(rig),
    )
    elapsed = time.monotonic() - started
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json() == {"jobs": []}
    assert 0.25 <= elapsed < 5

    rig.dispatcher.cancel(job_ids[1])
    changed = api.post(
        "/api/v1/jobs/wait",
        json=wait_many_request(job_ids, known=known),
        headers=cl(rig),
    )
    assert changed.status_code == 200, changed.text
    assert [job["id"] for job in changed.json()["jobs"]] == [job_ids[1]]


@requires_git
def test_wait_many_cancellation_removes_all_watchers(rig) -> None:
    job_ids = [rig.dispatcher.submit(rig_request(rig)).id for _ in range(3)]
    waiters = rig.app.state.waiters

    async def body(client: httpx.AsyncClient) -> tuple[int, int]:
        request = asyncio.create_task(
            client.post("/api/v1/jobs/wait", json=wait_many_request(job_ids, 60), headers=cl(rig))
        )
        for _ in range(100):
            await asyncio.sleep(0.02)
            if waiters.watching():
                break
        during = waiters.watching()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await asyncio.sleep(0.05)
        return during, waiters.watching()

    during, after = asyncio.run(_in_app(rig, body))
    assert during == 3
    assert after == 0


@requires_git
def test_wait_many_validates_ids_known_states_and_timeout(api, rig) -> None:
    job_id = post(api, rig)
    cases = [
        (wait_many_request([]), 422, "bad_request"),
        (wait_many_request([job_id, job_id]), 422, "bad_request"),
        (wait_many_request([f"j_missing_{n}" for n in range(51)]), 422, "bad_request"),
        (wait_many_request(["j_missing"]), 404, "not_found"),
        (wait_many_request([job_id], known={"j_missing": "queued"}), 422, "bad_request"),
        (wait_many_request([job_id], known={job_id: "finished"}), 422, "bad_request"),
    ]
    for body, status, code in cases:
        response = api.post("/api/v1/jobs/wait", json=body, headers=cl(rig))
        assert response.status_code == status, response.text
        assert response.json()["error"]["code"] == code

    for timeout in (-1, float("nan"), "x"):
        response = api.post(
            "/api/v1/jobs/wait",
            content=json.dumps(wait_many_request([job_id], timeout)),
            headers={**cl(rig), "Content-Type": "application/json"},
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "bad_request"


@requires_git
def test_wait_many_response_is_bounded_and_utf8_safe(api, rig) -> None:
    job_ids = [rig.dispatcher.submit(rig_request(rig)).id for _ in range(50)]
    rig.dispatcher.cancel(job_ids[0])
    job = rig.jobs.get(job_ids[0])
    assert job is not None
    job.text = "a" * 8191 + "é" + "unused"
    job.changed_files = tuple(f"src/file_{n}.py" for n in range(25))
    rig.jobs.update(job)

    response = api.post("/api/v1/jobs/wait", json=wait_many_request(job_ids), headers=cl(rig))
    assert response.status_code == 200, response.text
    jobs = response.json()["jobs"]
    assert len(jobs) == 50
    first = jobs[0]
    assert len(first["text"].encode("utf-8")) <= 8192
    assert first["text"] == "a" * 8191
    assert first["text_truncated"] is True
    assert first["changed_files"] == [f"src/file_{n}.py" for n in range(20)]
    assert first["changed_files_total"] == 25
    assert first["changed_files_truncated"] is True
    assert jobs[1]["text_truncated"] is False


@requires_git
def test_wait_many_finishes_with_general_pool_busy(rig) -> None:
    job_ids = [rig.dispatcher.submit(rig_request(rig)).id for _ in range(3)]
    rig.dispatcher.cancel(job_ids[0])

    @rig.app.middleware("http")
    async def occupy_general_pool(request, call_next):
        if request.url.path != "/api/v1/jobs/wait":
            return await call_next(request)
        limiter = anyio.to_thread.current_default_thread_limiter()
        capacity = limiter.total_tokens
        limiter.total_tokens = 1
        try:
            async with limiter:
                with anyio.fail_after(2):
                    return await call_next(request)
        finally:
            limiter.total_tokens = capacity

    async def body(client: httpx.AsyncClient) -> dict:
        response = await client.post(
            "/api/v1/jobs/wait",
            json=wait_many_request(job_ids),
            headers=cl(rig),
        )
        assert response.status_code == 200, response.text
        return response.json()

    payload = asyncio.run(_in_app(rig, body))
    assert [job["status"] for job in payload["jobs"]] == ["cancelled", "queued", "queued"]


@requires_git
def test_wait_many_file_result_returns_metadata_without_text(api, rig) -> None:
    job = run_job(api, rig, result_path="report.md")

    response = api.post(
        "/api/v1/jobs/wait",
        json=wait_many_request([job["id"]]),
        headers=cl(rig),
    )

    assert response.status_code == 200, response.text
    [record] = response.json()["jobs"]
    assert record["result_path"] == "report.md"
    assert record["result_size"] == len(b"exiting")
    assert record["result_head"] == "exiting"
    assert record["text"] is None
    assert record["text_truncated"] is False


@requires_git
def test_wait_many_isolated_record_carries_worktree_fields(api, rig) -> None:
    repo = rig.repo()
    isolated_id = post(api, rig, cwd=repo, mode="write", isolation="worktree")
    plain_id = post(api, rig)
    full = api.get(f"/api/v1/jobs/{isolated_id}", headers=cl(rig)).json()
    isolation_keys = {"isolation", "worktree_path", "worktree_branch", "base_commit"}

    response = api.post(
        "/api/v1/jobs/wait", json=wait_many_request([isolated_id, plain_id]), headers=cl(rig)
    )

    assert response.status_code == 200, response.text
    isolated, plain = response.json()["jobs"]
    assert isolation_keys <= isolated.keys()
    for key in isolation_keys:
        assert isolated[key] == full[key]
    assert not isolation_keys & plain.keys()


# --- worker loop --------------------------------------------------------------------------


class TickStub:
    def __init__(
        self,
        stop: threading.Event,
        fail_first: int = 0,
        stop_after: int = 3,
        bus: EventBus | None = None,
    ) -> None:
        self.stop = stop
        self.calls = 0
        self.fail_first = fail_first
        self.stop_after = stop_after
        self.bus = bus

    def tick(self) -> None:
        self.calls += 1
        if self.bus is not None and self.calls == 1:
            self.bus.publish("job.queued", {"job": "j-1"})  # event published during a tick
        if self.calls >= self.stop_after:
            self.stop.set()
        if self.calls <= self.fail_first:
            raise RuntimeError("tick failure")


def test_worker_loop_survives_tick_errors(clock, caplog) -> None:
    bus = EventBus(clock)
    stop = threading.Event()
    stub = TickStub(stop, fail_first=2, stop_after=3)
    try:
        worker_loop(stub, bus, stop, interval=0.01)  # type: ignore[arg-type]
    finally:
        bus.close()
    assert stub.calls == 3
    assert "tick failure" in caplog.text


def test_worker_loop_wakes_on_bus_event(clock) -> None:
    bus = EventBus(clock)
    stop = threading.Event()
    stub = TickStub(stop, stop_after=10**9)
    thread = threading.Thread(target=worker_loop, args=(stub, bus, stop, 30.0))
    thread.start()
    try:
        time.sleep(0.2)
        assert stub.calls == 1
        started = time.monotonic()
        bus.publish("job.queued", {"job": "j-1"})
        while stub.calls < 2 and time.monotonic() - started < 5:
            time.sleep(0.02)
        assert stub.calls >= 2
        assert time.monotonic() - started < 5  # did not wait for the 30 s interval
    finally:
        stop.set()
        bus.publish("stop")
        thread.join(10)
        bus.close()
    assert not thread.is_alive()


def test_worker_loop_does_not_lose_event_published_during_tick(clock) -> None:
    bus = EventBus(clock)
    stop = threading.Event()
    stub = TickStub(stop, stop_after=10**9, bus=bus)
    thread = threading.Thread(target=worker_loop, args=(stub, bus, stop, 30.0))
    started = time.monotonic()
    thread.start()
    try:
        while stub.calls < 2 and time.monotonic() - started < 5:
            time.sleep(0.02)
        assert stub.calls >= 2  # second tick without waiting for the 30 s interval
    finally:
        stop.set()
        bus.publish("stop")
        thread.join(10)
        bus.close()
    assert not thread.is_alive()


def test_worker_loop_stops_on_event(clock) -> None:
    bus = EventBus(clock)
    stop = threading.Event()
    stub = TickStub(stop, stop_after=10**9)
    thread = threading.Thread(target=worker_loop, args=(stub, bus, stop, 30.0))
    thread.start()
    time.sleep(0.2)
    stop.set()
    bus.publish("tick")  # wakes the bus wait
    thread.join(10)
    bus.close()
    assert not thread.is_alive()


# --- live server --------------------------------------------------------------------------


class LiveGateway:
    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.server = uvicorn.Server(
            uvicorn.Config(rig.app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
        )
        self.thread = threading.Thread(target=self.server.run, name="live-gateway", daemon=True)
        self.stopped = False

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started:
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.05)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        assert httpx.get(f"{self.url}/healthz", timeout=10).status_code == 200

    def stop(self, timeout: float = 60) -> float:
        if self.stopped:
            return 0.0
        self.stopped = True
        started = time.monotonic()
        self.server.should_exit = True
        self.thread.join(timeout)
        return time.monotonic() - started


@pytest.fixture
def live_gateway(make_rig) -> Iterator[LiveGateway]:
    rig = make_rig(background=True)
    gateway = LiveGateway(rig)
    gateway.start()
    try:
        yield gateway
    finally:
        gateway.stop()


def live_post(gateway: LiveGateway, scenario: str) -> str:
    rig = gateway.rig
    response = httpx.post(
        f"{gateway.url}/api/v1/jobs",
        json=rig.body(scenario=scenario),
        headers=cl(rig),
        timeout=10,
    )
    assert response.status_code == 201, response.text
    return response.json()["job_id"]


@requires_git
def test_fifty_parallel_waits_on_live_server(live_gateway) -> None:
    rig = live_gateway.rig
    job_id = live_post(live_gateway, "sleep 1")

    async def wait_all() -> tuple[float, list[httpx.Response]]:
        limits = httpx.Limits(max_connections=60)
        async with httpx.AsyncClient(timeout=60, limits=limits) as client:
            url = f"{live_gateway.url}/api/v1/jobs/{job_id}/wait?timeout=60"

            async def health() -> float:
                await asyncio.sleep(0.3)  # waits are already pending
                begin = time.monotonic()
                response = await client.get(f"{live_gateway.url}/healthz")
                assert response.status_code == 200
                return time.monotonic() - begin

            waits = [client.get(url, headers=cl(rig)) for _ in range(50)]
            health_s, *responses = await asyncio.gather(health(), *waits)
            return health_s, responses

    started = time.monotonic()
    health_s, responses = asyncio.run(wait_all())
    assert health_s < 5
    assert [r.status_code for r in responses] == [200] * 50
    assert {r.json()["status"] for r in responses} == {"completed"}
    assert time.monotonic() - started < 30
    assert rig.app.state.waiters.watching() == 0


@requires_git
def test_stop_with_running_job_finishes_attempt(live_gateway, tmp_path, home) -> None:
    rig = live_gateway.rig
    job_id = live_post(live_gateway, "sleep 60")
    deadline = time.monotonic() + 30
    pid = None
    while pid is None and time.monotonic() < deadline:
        attempts = rig.jobs.attempts(job_id)
        pid = attempts[0].pid if attempts and attempts[0].pid else None
        time.sleep(0.05)
    assert pid is not None and pid_alive(pid)

    elapsed = live_gateway.stop()

    assert elapsed < 30
    assert not live_gateway.thread.is_alive()
    reopened = STORE_FACTORIES["sqlite"](tmp_path)  # same file as the store fixture
    try:
        job = open_jobstore(rig.config.storage, home, reopened).get(job_id)
    finally:
        reopened.close()
    assert job is not None
    assert (job.status, job.error_code) == ("failed", "gateway_restarted")
    deadline = time.monotonic() + 10
    while pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_alive(pid)


# --- benchmarks ---------------------------------------------------------------------------


@pytest.mark.bench
@requires_git
def test_bench_jobs_api(live_gateway) -> None:
    """Medians: POST to job.running (outside and inside git); attempt.exited to wait
    answer; git write.

    One warmup run comes first; the write job uses a no-change scenario.
    """
    rig = live_gateway.rig
    marks: dict[tuple[str, str], int] = {}
    rig.bus.subscribe(
        "bench",
        lambda event: marks.setdefault(
            (event.type, str(event.data.get("job"))), time.perf_counter_ns()
        ),
    )
    to_running: list[float] = []
    to_running_git: list[float] = []
    exited_to_wait: list[float] = []
    write_total: list[float] = []
    repo = rig.repo()
    with httpx.Client(timeout=60) as client:

        def run(body: dict) -> dict:
            job_id = client.post(
                f"{live_gateway.url}/api/v1/jobs", json=body, headers=cl(rig)
            ).json()["job_id"]
            return client.get(
                f"{live_gateway.url}/api/v1/jobs/{job_id}/wait?timeout=60", headers=cl(rig)
            ).json()

        run(rig.body("exit 0"))  # warmup
        run(rig.body("exit 0", cwd=repo, mode="write"))
        for n in range(10):
            sent = time.perf_counter_ns()
            response = client.post(
                f"{live_gateway.url}/api/v1/jobs", json=rig.body("exit 0"), headers=cl(rig)
            )
            job_id = response.json()["job_id"]
            client.get(f"{live_gateway.url}/api/v1/jobs/{job_id}/wait?timeout=60", headers=cl(rig))
            answered = time.perf_counter_ns()
            to_running.append((marks[("job.running", job_id)] - sent) / 1e6)
            exited_to_wait.append((answered - marks[("attempt.exited", job_id)]) / 1e6)

            sent = time.perf_counter_ns()  # read job in git: rev-parse cost
            job_id = client.post(
                f"{live_gateway.url}/api/v1/jobs",
                json=rig.body("exit 0", cwd=repo),
                headers=cl(rig),
            ).json()["job_id"]
            client.get(f"{live_gateway.url}/api/v1/jobs/{job_id}/wait?timeout=60", headers=cl(rig))
            to_running_git.append((marks[("job.running", job_id)] - sent) / 1e6)

            if n < 5:  # write job in git with no changes: tree-check cost
                started = time.perf_counter_ns()
                done = run(rig.body("exit 0", cwd=repo, mode="write"))
                assert done["status"] == "completed", done
                write_total.append((time.perf_counter_ns() - started) / 1e6)
    for name, values in (
        ("post_to_running_ms", to_running),
        ("post_to_running_git_ms", to_running_git),
        ("exited_to_wait_ms", exited_to_wait),
        ("write_job_total_ms", write_total),
    ):
        assert all(math.isfinite(value) for value in values)
        print(f"bench {name} median={statistics.median(values):.1f}")


# --- serve command ------------------------------------------------------------------------


def test_serve_wires_dispatcher(home, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from agent_router import cli
    from agent_router.auth import ensure_tokens

    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    captured: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.update(app=app, **kw))
    runner = CliRunner()
    assert runner.invoke(cli.app, ["init"]).exit_code == 0
    assert runner.invoke(cli.app, ["serve", "--port", "8799"]).exit_code == 0
    assert captured["port"] == 8799
    tokens = ensure_tokens(home)
    with TestClient(captured["app"], base_url=BASE_URL) as api:
        response = api.get("/api/v1/jobs", headers=bearer(tokens.client))
    assert response.status_code == 200
    assert response.json() == {"jobs": []}


def test_serve_passes_no_fixed_tz(home, monkeypatch: pytest.MonkeyPatch) -> None:
    """None means the system zone at each moment, so a DST switch shows the right offset."""
    from typer.testing import CliRunner

    from agent_router import api, cli, service

    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    seen: dict[str, Any] = {}
    real_app, real_dispatcher = api.create_app, service.build_dispatcher

    def app_spy(*args, **kwargs):
        seen["app"] = kwargs.get("tz", "missing")
        return real_app(*args, **kwargs)

    def dispatcher_spy(*args, **kwargs):
        seen["dispatcher"] = args[6] if len(args) > 6 else kwargs.get("tz", "missing")
        return real_dispatcher(*args, **kwargs)

    monkeypatch.setattr(api, "create_app", app_spy)
    monkeypatch.setattr(service, "build_dispatcher", dispatcher_spy)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["init"]).exit_code == 0
    assert runner.invoke(cli.app, ["serve"]).exit_code == 0
    assert seen == {"app": None, "dispatcher": None}


def test_serve_closes_store_when_jobstore_fails(home, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from agent_router import cli, cli_gateway

    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    closed: list[bool] = []

    class Store:
        def close(self) -> None:
            closed.append(True)

    def broken(*args: Any) -> None:
        raise OSError("migration failed")

    monkeypatch.setattr(cli_gateway, "open_store", lambda storage, home: Store())
    monkeypatch.setattr(cli_gateway, "open_jobstore", broken)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["init"]).exit_code == 0
    result = runner.invoke(cli.app, ["serve"])
    assert result.exit_code == 1
    assert "failed to open the store" in result.output
    assert closed == [True]


@requires_git
def test_wait_releases_waiter_when_client_drops_connection(live_gateway) -> None:
    """A real TCP disconnect: uvicorn does not cancel the handler,
    so the wait must go away on its own.
    """
    import socket

    rig = live_gateway.rig
    job_id = live_post(live_gateway, "sleep 60")
    waiters = rig.app.state.waiters
    host, port = live_gateway.url.removeprefix("http://").split(":")
    token = cl(rig)["Authorization"]
    request = (
        f"GET /api/v1/jobs/{job_id}/wait?timeout=60 HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\nAuthorization: {token}\r\n\r\n"
    )
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        sock.sendall(request.encode())
        deadline = time.monotonic() + 5
        while waiters.watching() == 0:
            assert time.monotonic() < deadline, "wait was not registered"
            time.sleep(0.02)
    deadline = time.monotonic() + 5
    while waiters.watching():
        assert time.monotonic() < deadline, "wait remained after the disconnect"
        time.sleep(0.05)
    rig.dispatcher.cancel(job_id)


@requires_git
def test_wait_many_releases_watchers_when_client_drops_connection(live_gateway) -> None:
    import socket

    rig = live_gateway.rig
    job_id = live_post(live_gateway, "sleep 60")
    waiters = rig.app.state.waiters
    host, port = live_gateway.url.removeprefix("http://").split(":")
    token = cl(rig)["Authorization"]
    body = json.dumps(wait_many_request([job_id], 60)).encode()
    request = (
        "POST /api/v1/jobs/wait HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\nAuthorization: {token}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode() + body
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        sock.sendall(request)
        deadline = time.monotonic() + 5
        while waiters.watching() == 0:
            assert time.monotonic() < deadline, "wait was not registered"
            time.sleep(0.02)
        assert waiters.watching() == 1
    deadline = time.monotonic() + 5
    while waiters.watching():
        assert time.monotonic() < deadline, "wait remained after the disconnect"
        time.sleep(0.05)
    rig.dispatcher.cancel(job_id)


def test_failed_startup_still_releases_resources(make_rig, monkeypatch) -> None:
    rig = make_rig(background=True)
    closed: list[str] = []
    samplers: list[threading.Thread] = []
    real_start = api_module.Background.start

    def recording_start(background, name, target) -> None:
        real_start(background, name, target)
        if name == "counter-sampler":
            samplers.append(background._threads[-1])

    def broken_recover() -> None:
        raise RuntimeError("recover failed")

    real_close = rig.jobs.close

    def recording_close() -> None:
        closed.append("jobs")
        real_close()

    monkeypatch.setattr(rig.dispatcher, "recover", broken_recover)
    monkeypatch.setattr(rig.jobs, "close", recording_close)
    monkeypatch.setattr(api_module.Background, "start", recording_start)
    with pytest.raises(RuntimeError), TestClient(rig.app, base_url=BASE_URL):
        pass
    assert closed == ["jobs"]
    (sampler,) = samplers
    sampler.join(timeout=5)
    assert not sampler.is_alive()


@requires_git
def test_app_stop_is_bounded_with_stuck_attempt(make_rig) -> None:
    rig = make_rig()
    started = threading.Event()
    release = threading.Event()

    class StuckRunner:
        def run(
            self,
            inv,
            cwd,
            timeout_s,
            log_dir,
            cancel,
            is_final_line=None,
            is_progress_line=None,
            exit_grace_s=60,
            on_spawn=None,
            idle_timeout_s=None,
            quiet_while_working=False,
            on_liveness=None,
        ) -> ProcessResult:
            log_dir.mkdir(parents=True, exist_ok=True)
            stdout = log_dir / "stdout.log"
            stderr = log_dir / "stderr.log"
            stdout.write_text("", encoding="utf-8")
            stderr.write_text("", encoding="utf-8")
            started.set()
            if not release.wait(30):
                raise TimeoutError("stub runner was not released")
            return ProcessResult(None, stdout, stderr, 0, cancelled=True)

    rig.dispatcher.runner = StuckRunner()
    rig.dispatcher.stop_wait_s = 0.2
    future = None
    try:
        with TestClient(rig.app, base_url=BASE_URL) as api:
            job_id = post(api, rig)
            rig.dispatcher.tick()
            assert started.wait(30)
            future = rig.dispatcher._active[job_id].future
            assert future is not None
            stopped = time.monotonic()
        assert time.monotonic() - stopped < 5
    finally:
        release.set()
    assert future is not None
    future.result(timeout=30)


@pytest.mark.parametrize(("args", "hint"), [(["--port", "8799"], True), ([], False)])
def test_serve_names_the_client_url_for_another_port(
    home, monkeypatch: pytest.MonkeyPatch, args: list[str], hint: bool
) -> None:
    from typer.testing import CliRunner

    from agent_router import cli

    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["init"]).exit_code == 0

    result = runner.invoke(cli.app, ["serve", *args])

    assert result.exit_code == 0
    assert ("AGENT_ROUTER_URL=http://127.0.0.1:8799" in result.output) is hint


# --- live progress ---------------------------------------------------------------------------


def wait_for_output(rig: Rig, job_id: str, needle: str, seconds: float = 10) -> dict[str, Any]:
    """Ticks until the running attempt's live tail shows the needle and a sign of life."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        rig.dispatcher.tick()
        progress = rig.dispatcher.progress(job_id)
        assert progress is not None
        attempt = progress["attempt"]
        if attempt is not None and attempt["last_signal"] == "output" and needle in attempt["tail"]:
            return progress
        time.sleep(0.05)
    raise AssertionError(f"no live attempt output in {seconds} s")


def test_progress_of_a_running_attempt(api, rig) -> None:
    cwd = rig.plain("живой прогресс")  # non-ascii on purpose
    job_id = post(api, rig, scenario="path-then-sleep 60", cwd=cwd)
    try:
        wait_for_output(rig, job_id, "<dir>")

        response = api.get(f"/api/v1/jobs/{job_id}/progress", headers=cl(rig))

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["job"] == job_id and body["status"] == "running"
        attempt = body["attempt"]
        assert attempt["n"] == 1 and attempt["route"] == "fake/main"
        assert attempt["elapsed_s"] >= 0
        assert attempt["last_signal"] == "output" and attempt["last_signal_age_s"] >= 0
        assert 0 <= attempt["idle_left_s"] <= 600
        assert 0 <= attempt["cap_left_s"] <= 14400
        assert "<dir>" in attempt["tail"]  # the harness printed its working directory
        assert str(cwd) not in attempt["tail"]  # and the path is redacted from the tail
    finally:
        api.post(f"/api/v1/jobs/{job_id}/cancel", headers=cl(rig))
        rig.drive(job_id)


def test_progress_after_finish_and_unknown_id(api, rig) -> None:
    job_id = run_job(api, rig)["id"]

    response = api.get(f"/api/v1/jobs/{job_id}/progress", headers=cl(rig))

    assert response.status_code == 200, response.text
    assert response.json() == {"job": job_id, "status": "completed", "attempt": None}
    missing = api.get("/api/v1/jobs/j-missing/progress", headers=cl(rig))
    plain = api.get("/api/v1/jobs/j-missing", headers=cl(rig))
    assert missing.status_code == 404 == plain.status_code
    assert missing.json() == plain.json()


# --- preferred routes ------------------------------------------------------------------------


@pytest.mark.parametrize("prefer_routes", ["fake/main", [1], ["fake/main", ""]])
def test_prefer_routes_rejects_invalid_values(api, rig, prefer_routes) -> None:
    response = api.post("/api/v1/jobs", json=rig.body(prefer_routes=prefer_routes), headers=cl(rig))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_request"


# --- request_id ----------------------------------------------------------------------


def submit_body(api, rig, **fields):
    return api.post("/api/v1/jobs", json=rig.body(**fields), headers=cl(rig))


@requires_git
def test_repeated_request_id_returns_the_same_job(api, rig) -> None:
    first = submit_body(api, rig, request_id="req-1")
    again = submit_body(api, rig, request_id="req-1")

    assert first.status_code == 201, first.text
    assert again.status_code == 200, again.text
    assert again.json()["job_id"] == first.json()["job_id"]
    assert len(rig.jobs.list(limit=10)) == 1


@requires_git
def test_repeated_structured_review_request_id_returns_the_same_job(api, rig) -> None:
    fields = {"kind": "review", "structured_findings": True, "request_id": "req-review"}

    first = submit_body(api, rig, **fields)
    again = submit_body(api, rig, **fields)

    assert first.status_code == 201, first.text
    assert again.status_code == 200, again.text
    assert again.json()["job_id"] == first.json()["job_id"]


@requires_git
def test_different_request_ids_never_merge(api, rig) -> None:
    responses = [
        submit_body(api, rig, request_id="req-1"),
        submit_body(api, rig, request_id="req-2"),
        submit_body(api, rig),
        submit_body(api, rig),
    ]

    assert all(response.status_code == 201 for response in responses)
    assert len({response.json()["job_id"] for response in responses}) == 4


@requires_git
def test_request_id_is_scoped_per_caller(api, rig) -> None:
    mine = submit_body(api, rig, request_id="req-1", caller="agent-a")
    anonymous = submit_body(api, rig, request_id="req-1")

    assert mine.status_code == 201 and anonymous.status_code == 201
    assert mine.json()["job_id"] != anonymous.json()["job_id"]

    before = rig.jobs.list(limit=10)
    path = "/api/v1/jobs/by-request-id"
    params = {"request_id": "req-1"}
    for caller, expected in (("agent-a", mine), (None, anonymous)):
        query = {**params, "caller": caller} if caller else params
        response = api.get(path, params=query, headers=cl(rig))
        assert response.status_code == 200
        assert response.json()["id"] == expected.json()["job_id"]

    for headers in (cl(rig), adm(rig)):
        response = api.get(path, params={**params, "caller": "kimi-code"}, headers=headers)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
    assert rig.jobs.list(limit=10) == before


@requires_git
@pytest.mark.parametrize(
    "change",
    [
        {"scenario": "exit 1"},
        {"cwd": "другой каталог"},  # non-ascii on purpose
        {"mode": "write"},
        {"tier": "strong"},
        {"kind": "research"},
        {"route": "fake/main"},
        {"timeout_s": 30},
        {"effort": "high"},
        {"exclude_pools": ["pool-a"]},
        {"prefer_routes": ["fake/main"]},
        {"review_of": "j_missing"},
        {"structured_findings": True},
        {"resume_of": "j_missing"},
    ],
    ids=[
        "prompt",
        "cwd",
        "mode",
        "tier",
        "kind",
        "route",
        "timeout_s",
        "effort",
        "exclude_pools",
        "prefer_routes",
        "review_of",
        "structured_findings",
        "resume_of",
    ],
)
def test_conflicting_reuse_of_a_request_id_is_rejected(api, rig, change) -> None:
    assert submit_body(api, rig, request_id="req-1").status_code == 201
    if "cwd" in change:
        change["cwd"] = rig.plain(change["cwd"])

    response = submit_body(api, rig, request_id="req-1", **change)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "request_id_conflict"
    assert len(rig.jobs.list(limit=10)) == 1


@requires_git
def test_reuse_with_another_cwd_is_rejected(api, rig) -> None:
    assert submit_body(api, rig, request_id="req-1").status_code == 201

    other = rig.plain("другой каталог")  # non-ascii on purpose
    response = submit_body(api, rig, request_id="req-1", cwd=other)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "request_id_conflict"


@requires_git
@pytest.mark.parametrize("value", ["", "has space", "x" * 129, "слово", "a/b"])  # noqa: E501 - non-ascii on purpose
def test_malformed_request_id_is_rejected(api, rig, value) -> None:
    response = submit_body(api, rig, request_id=value)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bad_request_id"


@requires_git
@pytest.mark.parametrize("value", ["a", "x" * 128, "Az09._:-"])
def test_wellformed_request_id_is_accepted(api, rig, value) -> None:
    assert submit_body(api, rig, request_id=value).status_code == 201


@requires_git
def test_concurrent_submits_with_one_request_id_create_one_job(rig) -> None:
    request = replace(rig_request(rig), request_id="req-race")
    barrier = threading.Barrier(8)
    results: list[str] = []
    errors: list[BaseException] = []

    def go() -> None:
        try:
            barrier.wait()
            results.append(rig.dispatcher.submit(request).id)
        except BaseException as exc:  # noqa: BLE001 - reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(set(results)) == 1
    assert len(rig.jobs.list(limit=20)) == 1


@requires_git
def test_store_rejects_a_second_job_with_the_same_caller_and_request_id(rig) -> None:
    job = rig.dispatcher.submit(replace(rig_request(rig), request_id="req-1"))
    twin = replace(job, id="j_000000000099")

    with pytest.raises(sqlite3.IntegrityError):
        rig.jobs.create(twin)


def test_job_request_has_no_request_id_by_default(tmp_path) -> None:
    assert JobRequest("p", tmp_path).request_id is None


# --- health ------------------------------------------------------------------------


def add_votes(rig: Rig, api, error: str | None, count: int, classifier_id: str = "lfm3") -> None:
    from agent_router.jobs import Vote

    job_id = submit_body(api, rig).json()["job_id"]
    now = rig.dispatcher.clock.now()
    for _ in range(count):
        vote = Vote(
            classifier_id, f"{classifier_id}-model", None if error else "cheap", None, 9, error
        )
        rig.jobs.add_vote(job_id, vote, now)


def test_health_reports_a_classifier_whose_votes_all_fail(api, rig) -> None:
    add_votes(rig, api, "timeout", 5)

    response = api.get("/api/v1/health", headers=cl(rig))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "fail"
    [check] = [item for item in body["checks"] if item["id"].startswith("classifier:")]
    assert check["id"] == "classifier:lfm3"
    assert check["status"] == "fail"
    assert check["reason"] == "all 5 votes failed in the last 24 h: timeout 5"
    assert check["since"] is not None
    assert check["last_ok"] is None
    assert check["details"]["error_kinds"] == {"timeout": 5}


def test_health_is_ok_without_votes(api, rig) -> None:
    response = api.get("/api/v1/health", headers=cl(rig))

    body = response.json()
    assert body["status"] == "ok"
    assert [check["id"] for check in body["checks"]] == ["queue"]


def test_health_requires_a_token(api, rig) -> None:
    assert api.get("/api/v1/health").status_code == 401


def test_healthz_counts_failing_checks(api, rig) -> None:
    add_votes(rig, api, "timeout", 5)
    add_votes(rig, api, None, 5, classifier_id="tev1")

    body = api.get("/healthz").json()

    assert body["status"] == "ok"
    assert body["checks_failing"] == 1


def test_health_endpoints_use_the_health_settings(api, rig) -> None:
    from agent_router.config_model import HealthSettings

    add_votes(rig, api, "timeout", 5)
    gateway = rig.app.state.gateway
    gateway.config = replace(gateway.config, health=HealthSettings(min_votes=6))

    # with too few votes to fail, failing every one of them only warns
    assert api.get("/api/v1/health", headers=cl(rig)).json()["status"] == "warn"
    assert api.get("/healthz").json()["checks_failing"] == 0


@requires_git
def test_background_publishes_health_changed_for_a_failing_check(make_rig) -> None:
    from agent_router.jobs import Vote

    rig = make_rig(background=True)
    job = rig.dispatcher.submit(rig_request(rig))
    now = rig.dispatcher.clock.now()
    for _ in range(5):
        rig.jobs.add_vote(job.id, Vote("lfm3", "lfm3-model", None, None, 9, "timeout"), now)
    events = []
    rig.bus.subscribe("health-test", events.append)

    with TestClient(rig.app, base_url=BASE_URL):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not any(e.type == "health.changed" for e in events):
            time.sleep(0.05)

    changed = [event for event in events if event.type == "health.changed"]
    assert len(changed) == 1
    assert changed[0].data["check"] == "classifier:lfm3"
    assert (changed[0].data["status"], changed[0].data["previous"]) == ("fail", "ok")


def test_background_announces_that_health_checks_cannot_be_computed(make_rig, monkeypatch) -> None:
    def broken(gateway):
        raise RuntimeError("store is gone")

    monkeypatch.setattr(api_module, "collect_health", broken)
    rig = make_rig(background=True)
    events = []
    rig.bus.subscribe("health-test", events.append)

    with TestClient(rig.app, base_url=BASE_URL):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not any(e.type == "health.changed" for e in events):
            time.sleep(0.05)

    [changed] = [event for event in events if event.type == "health.changed"]
    assert changed.data["check"] == "health"
    assert changed.data["status"] == "fail"
    assert "store is gone" not in changed.data["reason"]


def test_healthz_answers_when_health_checks_fail(api, rig, monkeypatch) -> None:
    def broken(gateway):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(api_module, "collect_health", broken)

    response = api.get("/healthz")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["checks_failing"] is None


@requires_git
def test_background_announces_recovery_of_a_check_published_before_a_restart(make_rig) -> None:
    import json as json_module

    from agent_router.settings_store import SqliteSettings

    rig = make_rig(background=True)
    SqliteSettings(rig.store).set("health_published", json_module.dumps({"queue": "fail"}))
    events = []
    rig.bus.subscribe("health-test", events.append)

    def saved_queue() -> str | None:
        return json_module.loads(SqliteSettings(rig.store).get("health_published") or "{}").get(
            "queue"
        )

    with TestClient(rig.app, base_url=BASE_URL):
        # the event is published before the statuses are saved, so wait for both
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (
            any(e.type == "health.changed" for e in events) and saved_queue() == "ok"
        ):
            time.sleep(0.05)
        saved = saved_queue()

    [changed] = [event for event in events if event.type == "health.changed"]
    assert (changed.data["check"], changed.data["previous"], changed.data["status"]) == (
        "queue",
        "fail",
        "ok",
    )
    assert saved == "ok"
