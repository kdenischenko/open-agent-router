"""Shadow task profile validation, brief resolution, and storage."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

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
    assert jobstore.task_profile(job.id) == replacement


def test_declared_profile_rejects_duplicate_skills() -> None:
    with pytest.raises(ValueError, match="distinct"):
        declared_profile({"work": "fix", "skills": ["python", "python"]})
