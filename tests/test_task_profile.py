"""Shadow task profile validation, brief resolution, and storage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agent_router import task_profile
from agent_router.task_profile import (
    Brief,
    TaskProfile,
    TaskProfileRecord,
    caller_record,
    declared_profile,
    resolve_brief,
)
from test_jobs import _link_dir
from test_jobstore import make_job


def test_unknown_skill_tag_is_valid_and_source_is_assigned() -> None:
    profile = declared_profile({"work": "research", "skills": ["novel-specialty"], "scope": None})

    assert profile == TaskProfile("research", ("novel-specialty",), None, "caller", "1")


def test_brief_does_not_read_outside_accepted_roots(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "inside.md").write_text("inside brief", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside secret", encoding="utf-8")

    brief = resolve_brief("Read inside.md and ../outside.md", root, root)

    assert brief.resolved == "partial"
    assert brief.count == 2
    assert "inside brief" in brief.text
    assert "outside secret" not in brief.text
    assert brief.sha256 == hashlib.sha256(brief.text.encode("utf-8")).hexdigest()


def test_brief_does_not_follow_symlink_outside_accepted_roots(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "linked.md").write_text("outside secret", encoding="utf-8")
    _link_dir(root / "linked", outside)

    brief = resolve_brief("Read linked/linked.md", root, root)

    assert brief == Brief("", "none", 1, None)


def test_brief_limit_marks_partial_and_hashes_stored_text(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "large.md").write_text("x" * 200, encoding="utf-8")

    brief = resolve_brief("Read large.md", root, root, limit=40)

    assert brief.resolved == "partial"
    assert brief.count == 1
    assert len(brief.text) == 40
    assert brief.sha256 == hashlib.sha256(brief.text.encode("utf-8")).hexdigest()


def test_brief_limit_includes_separators_between_files(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.md").write_text("a" * 30, encoding="utf-8")
    (root / "b.md").write_text("b" * 30, encoding="utf-8")

    brief = resolve_brief("a.md b.md", root, root, limit=40)

    assert len(brief.text) == 40
    assert brief.resolved == "partial"


def test_task_profile_store_roundtrip_and_upsert(jobstore) -> None:
    job = make_job("j_profile")
    profile = TaskProfile("fix", ("python", "testing"), "single_file")
    brief = Brief("brief", "all", 1, hashlib.sha256(b"brief").hexdigest())
    record = caller_record(job.id, profile, brief)

    jobstore.create(job, record)

    assert jobstore.task_profile(job.id) == record
    assert jobstore.task_profile("j_missing") is None
    replacement = TaskProfileRecord(
        job.id,
        TaskProfile("implement", ("python",), "multi_file", "rules"),
        "rules-v1",
        "none",
        0,
        None,
        "timeout",
        25,
    )
    jobstore.put_task_profile(replacement)
    assert jobstore.task_profile(job.id) == record
    assert jobstore.profile_records(job.id) == [record, replacement]


def test_declared_profile_rejects_duplicate_skills() -> None:
    with pytest.raises(ValueError, match="distinct"):
        declared_profile({"work": "fix", "skills": ["python", "python"]})


class Response:
    def __init__(self, content: str, status_code: int = 200) -> None:
        self.content = content
        self.status_code = status_code

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": self.content}}]}


class Ticks:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        self.value += 0.125
        return self.value


def extractor_settings(**changes: Any) -> SimpleNamespace:
    values = {
        "kind": "openai",
        "url": "https://extractor.example.com/v1",
        "model": "cheap-model",
        "timeout_s": 7.0,
        "api_key_env": "TASK_PROFILE_TEST_KEY",
    }
    values.update(changes)
    return SimpleNamespace(**values)


def test_openai_extractor_uses_strict_schema_and_returns_extractor_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TASK_PROFILE_TEST_KEY", "secret")
    calls: list[tuple[str, dict[str, Any]]] = []
    content = json.dumps(
        {
            "work": "fix",
            "skills": ["python", "testing"],
            "scope": "single_file",
            "domain": "code",
            "domain_confidence": 0.95,
        }
    )

    def post(address: str, **kwargs: Any) -> Response:
        calls.append((address, kwargs))
        return Response(content)

    result = task_profile.extract_profile(
        job_id="j_123",
        prompt="Fix the parser",
        brief="Follow the parser brief",
        mode="write",
        request_kind="code",
        settings=extractor_settings(),
        post=post,
        clock=Ticks(),
    )

    assert result.profile == TaskProfile(
        "fix",
        ("python", "testing"),
        "single_file",
        "extractor",
        domain="code",
        domain_source="extractor",
        domain_confidence=0.95,
    )
    assert result.error is None
    assert result.latency_ms == 125
    assert result.extractor_version == "openai-v1:cheap-model"
    [(address, request)] = calls
    assert address == "https://extractor.example.com/v1/chat/completions"
    assert request["timeout"] == 7.0
    assert request["headers"] == {
        "Authorization": "Bearer secret",
        "x-opencode-session": "task-profile-j_123",
    }
    body = request["json"]
    assert body["response_format"]["json_schema"]["strict"] is True
    schema = body["response_format"]["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["work", "skills", "scope", "domain", "domain_confidence"]
    assert schema["properties"]["domain"]["enum"] == list(task_profile.DOMAIN_VALUES)
    assert schema["properties"]["domain_confidence"] == {
        "type": "number",
        "minimum": 0,
        "maximum": 1,
    }
    assert "Fix the parser" in body["messages"][1]["content"]
    assert "Follow the parser brief" in body["messages"][1]["content"]


@pytest.mark.parametrize(
    "payload",
    [
        {"work": "research", "skills": [], "scope": None},
        {"work": "research", "skills": [], "scope": None, "domain": "analysis"},
    ],
)
def test_openai_extractor_requires_domain_and_confidence(payload: dict[str, Any]) -> None:
    result = task_profile.extract_profile(
        job_id="j_123",
        prompt="Research the repository",
        brief="",
        mode="read",
        request_kind=None,
        settings=extractor_settings(api_key_env=None),
        post=lambda *args, **kwargs: Response(json.dumps(payload)),
        clock=Ticks(),
    )

    assert result.error == "bad_answer"
    assert result.profile.domain_reason == "no_extractor"


@pytest.mark.parametrize("error_kind", ["timeout", "bad_answer", "http_503"])
def test_openai_extractor_failures_fall_back_to_rules(error_kind: str) -> None:
    def post(*args: Any, **kwargs: Any) -> Response:
        if error_kind == "timeout":
            raise httpx.ReadTimeout("slow")
        if error_kind == "http_503":
            return Response("unavailable", 503)
        return Response("not json")

    result = task_profile.extract_profile(
        job_id="j_123",
        prompt="Fix a Python bug and add pytest coverage",
        brief="",
        mode="write",
        request_kind="code",
        settings=extractor_settings(api_key_env=None),
        post=post,
        clock=Ticks(),
    )

    assert result.error == error_kind
    assert result.profile.source == "rules"
    assert result.profile.work == "fix"
    assert "python" in result.profile.skills
    assert "testing" in result.profile.skills


def test_openai_extractor_without_key_makes_no_request_and_uses_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TASK_PROFILE_TEST_KEY", raising=False)
    calls: list[str] = []

    def post(address: str, **kwargs: Any) -> Response:
        calls.append(address)
        return Response("{}")

    result = task_profile.extract_profile(
        job_id="j_123",
        prompt="Investigate the failure",
        brief="",
        mode="read",
        request_kind=None,
        settings=extractor_settings(),
        post=post,
        clock=Ticks(),
    )

    assert result.error == "no_api_key"
    assert result.profile.source == "rules"
    assert result.profile.work == "research"
    assert calls == []


def test_extractor_without_configuration_uses_rules_without_a_request() -> None:
    def post(*args: Any, **kwargs: Any) -> Response:
        raise AssertionError("unexpected request")

    result = task_profile.extract_profile(
        job_id="j_123",
        prompt="Write the user guide",
        brief="",
        mode="write",
        request_kind=None,
        settings=extractor_settings(kind="none", api_key_env=None),
        post=post,
        clock=Ticks(),
    )

    assert result.error is None
    assert result.profile.source == "rules"
    assert result.profile.work == "content"
    assert result.extractor_version == "rules-v1"


def test_extractor_limits_prompt_and_brief_input() -> None:
    seen: list[str] = []

    def post(address: str, **kwargs: Any) -> Response:
        seen.append(kwargs["json"]["messages"][1]["content"])
        return Response(
            '{"work":"research","skills":[],"scope":null,'
            '"domain":"analysis","domain_confidence":0.8}'
        )

    result = task_profile.extract_profile(
        job_id="j_123",
        prompt="p" * 10_000,
        brief="b" * 10_000,
        mode="read",
        request_kind=None,
        settings=extractor_settings(api_key_env=None),
        post=post,
        clock=Ticks(),
    )

    assert result.error is None
    assert len(seen[0]) <= 9_100


def test_parallel_profiles_compare_only_successful_pairs(jobstore):
    from dataclasses import replace
    from threading import Barrier, Event

    from agent_router.config import _parse_task_profile
    from agent_router.task_profile_extractor import Extraction
    from agent_router.task_profile_queue import ProfileQueue
    from agent_router.task_profile_report import compare

    ids = ("slow", "fast", "primary")
    errors = []
    config = _parse_task_profile(
        {"extractors": [{"id": name} for name in ids], "primary": "primary"}, errors
    )
    assert not errors
    barrier = Barrier(len(ids))
    release = Event()
    done = {name: Event() for name in ids}
    job = make_job("j_parallel")
    brief = Brief("one input", "all", 1, None)
    caller = caller_record(job.id, TaskProfile("fix", ("python", "testing"), None), brief)
    jobstore.create(job, caller)

    def extract(*, settings, brief, **kwargs):
        assert brief == "one input"
        barrier.wait(3)
        if settings.id == "slow":
            assert release.wait(3)
        done[settings.id].set()
        error = "timeout" if settings.id == "slow" else None
        return Extraction(TaskProfile("fix", ("python",), None, "extractor"), "test", error, 10)

    queue = ProfileQueue(config, extract=extract)
    try:
        queue.submit(job.id, "prompt", brief, "read", None)
        assert done["primary"].wait(3) and done["fast"].wait(3)
    finally:
        release.set()
        queue.shutdown()
    for record in queue.drain():
        jobstore.put_task_profile(record)
    assert jobstore.task_profile(job.id) == caller
    rows = jobstore.profile_records(job.id)
    assert [r.extractor_id for r in rows] == ["caller", "primary", "fast", "slow"]
    stats = compare(rows)
    pair = next(x for x in stats["agreement"] if (x["left"], x["right"]) == ("caller", "primary"))
    assert pair["work_agreement"] == 1 and pair["skills_jaccard"] == 0.5
    assert all("slow" not in (p["left"], p["right"]) for p in stats["agreement"])
    assert next(x for x in stats["extractors"] if x["extractor_id"] == "slow")["timeout_share"] == 1
    other = make_job("j_no_caller")
    jobstore.create(other)
    for record in reversed(rows[1:]):
        jobstore.put_task_profile(replace(record, job_id=other.id))
    assert jobstore.task_profile(other.id).extractor_id == "primary"
    jobstore.put_task_profile(replace(rows[1], job_id=other.id, extractor_error="bad_answer"))
    assert jobstore.task_profile(other.id).extractor_id == "fast"


def _domain_record(
    job_id: str,
    extractor_id: str,
    domain: str,
    confidence: float = 0.9,
    *,
    priority: int = 0,
    source: str = "extractor",
    reason: str | None = None,
) -> TaskProfileRecord:
    return TaskProfileRecord(
        job_id,
        TaskProfile(
            "research",
            (),
            None,
            source,  # type: ignore[arg-type]
            domain=domain,  # type: ignore[arg-type]
            domain_source=extractor_id,
            domain_confidence=confidence,
            domain_reason=reason,  # type: ignore[arg-type]
        ),
        "test-v1",
        "none",
        0,
        None,
        extractor_id=extractor_id,
        priority=priority,
    )


def test_extractor_answer_with_a_domain_outside_the_vocabulary_is_refused() -> None:
    content = json.dumps(
        {
            "work": "research",
            "skills": [],
            "scope": None,
            "domain": "visual",
            "domain_confidence": 0.9,
        }
    )

    result = task_profile.extract_profile(
        job_id="j_123",
        prompt="Research the repository",
        brief="",
        mode="read",
        request_kind=None,
        settings=extractor_settings(api_key_env=None),
        post=lambda *args, **kwargs: Response(content),
        clock=Ticks(),
    )

    assert result.error == "bad_answer"
    assert result.profile.domain == "other"
    assert result.profile.domain_reason == "no_extractor"


def test_domain_is_the_caller_declaration_when_one_is_given(jobstore) -> None:
    job = make_job("j_caller_domain")
    brief = Brief("", "none", 0, None)
    caller = caller_record(
        job.id,
        declared_profile({"work": "implement", "skills": [], "domain": "interface"}),
        brief,
    )
    jobstore.create(job, caller)
    jobstore.put_task_profile(_domain_record(job.id, "primary", "code"))

    selected = jobstore.task_profile(job.id)

    assert selected is not None
    assert selected.profile.domain == "interface"
    assert selected.profile.domain_source == "caller"
    assert selected.profile.domain_reason is None


def test_domain_is_other_with_no_extractor_when_none_answers(jobstore) -> None:
    from agent_router.task_profile_extractor import rules_profile

    job = make_job("j_no_extractor")
    rules = rules_profile("Research the repository", "", "read", None)
    jobstore.create(job, TaskProfileRecord(job.id, rules, "rules-v1", "none", 0, None))

    selected = jobstore.task_profile(job.id)

    assert selected is not None
    assert selected.profile.domain == "other"
    assert selected.profile.domain_source == "rules"
    assert selected.profile.domain_confidence is None
    assert selected.profile.domain_reason == "no_extractor"


def test_domain_is_other_with_disagreement_when_extractors_differ(jobstore) -> None:
    job = make_job("j_disagreement")
    jobstore.create(job)
    jobstore.put_task_profile(_domain_record(job.id, "primary", "code", priority=0))
    jobstore.put_task_profile(_domain_record(job.id, "secondary", "text", priority=1))

    selected = jobstore.task_profile(job.id)

    assert selected is not None
    assert selected.profile.domain == "other"
    assert selected.profile.domain_source == "primary"
    assert selected.profile.domain_reason == "disagreement"


def test_domain_is_other_with_low_confidence_under_the_floor(jobstore) -> None:
    job = make_job("j_low_confidence")
    jobstore.create(job)
    jobstore.put_task_profile(_domain_record(job.id, "primary", "analysis", confidence=0.59))

    selected = jobstore.task_profile(job.id, domain_confidence_floor=0.6)

    assert selected is not None
    assert selected.profile.domain == "other"
    assert selected.profile.domain_source == "primary"
    assert selected.profile.domain_confidence == 0.59
    assert selected.profile.domain_reason == "low_confidence"


def test_job_record_stores_domain_source_confidence_and_reason(jobstore) -> None:
    job = make_job("j_domain_record")
    record = _domain_record(
        job.id,
        "primary",
        "other",
        confidence=0.4,
        source="extractor",
        reason="low_confidence",
    )
    jobstore.create(job, record)

    stored = jobstore.task_profile(job.id, domain_confidence_floor=0.6)

    assert stored is not None
    assert stored.profile.domain == "other"
    assert stored.profile.domain_source == "primary"
    assert stored.profile.domain_confidence == 0.4
    assert stored.profile.domain_reason == "low_confidence"
