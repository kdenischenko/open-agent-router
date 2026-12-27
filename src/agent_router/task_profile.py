"""Shadow task profiles, caller declarations, and local Markdown brief resolution."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

TAXONOMY_VERSION = "1"
RULES_VERSION = "rules-v1"
CALLER_VERSION = "caller-v1"
BRIEF_LIMIT_CHARS = 12_000
DEFAULT_DOMAIN_CONFIDENCE_FLOOR = 0.6

DOMAIN_VALUES = ("code", "interface", "text", "analysis", "other")
DOMAIN_REASON_VALUES = ("no_extractor", "disagreement", "low_confidence")
WORK_VALUES = (
    "implement",
    "fix",
    "refactor",
    "review",
    "research",
    "content",
    "ops",
    "smoke",
)
SCOPE_VALUES = ("single_file", "multi_file", "multi_module")
SOURCE_VALUES = ("caller", "extractor", "rules")
SKILL_VOCABULARY = (
    "python",
    "kotlin-android",
    "compose-ui",
    "web-frontend",
    "sqlite-sql",
    "windows-process",
    "http-api",
    "packaging-release",
    "docs-markdown",
    "ru-writing",
    "game-design-balance",
    "audio-dsp",
    "graphics-assets",
    "finance-analysis",
    "market-research",
    "fact-checking",
    "code-review",
    "testing",
    "infra-ci",
    "telegram-bot",
    "garmin-monkeyc",
    "llm-routing",
    "data-analysis",
    "security",
    "git-worktree",
)

Work = Literal["implement", "fix", "refactor", "review", "research", "content", "ops", "smoke"]
Scope = Literal["single_file", "multi_file", "multi_module"]
Domain = Literal["code", "interface", "text", "analysis", "other"]
DomainReason = Literal["no_extractor", "disagreement", "low_confidence"]
ProfileSource = Literal["caller", "extractor", "rules"]
BriefResolved = Literal["all", "partial", "none"]

_SKILL = re.compile(r"[a-z0-9-]{1,32}")
_BRIEF_REFERENCE = re.compile(
    r"(?<![\w:/.\-])((?:[A-Za-z]:[\\/]|\.{0,2}[\\/]|/)?"
    r"(?:[\w@().-]+[\\/])*[\w@().-]+\.md)\b",
    re.IGNORECASE,
)


class ProfileError(ValueError):
    """A caller declaration or extractor answer does not match the task profile schema."""


@dataclass(frozen=True)
class TaskProfile:
    work: Work
    skills: tuple[str, ...] = ()
    scope: Scope | None = None
    source: ProfileSource = "caller"
    taxonomy_version: str = TAXONOMY_VERSION
    domain: Domain | None = None
    domain_source: str | None = None
    domain_confidence: float | None = None
    domain_reason: DomainReason | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "skills", tuple(self.skills))
        if self.work not in WORK_VALUES:
            raise ProfileError(f"task_profile.work: unknown work: {self.work}")
        if len(self.skills) > 6 or len(set(self.skills)) != len(self.skills):
            raise ProfileError("task_profile.skills: expected at most 6 distinct tags")
        for skill in self.skills:
            if not isinstance(skill, str) or _SKILL.fullmatch(skill) is None:
                raise ProfileError("task_profile.skills: tags must match [a-z0-9-]{1,32}")
        if self.scope is not None and self.scope not in SCOPE_VALUES:
            raise ProfileError(f"task_profile.scope: unknown scope: {self.scope}")
        if self.source not in SOURCE_VALUES:
            raise ProfileError(f"task_profile.source: unknown source: {self.source}")
        if self.taxonomy_version != TAXONOMY_VERSION:
            raise ProfileError(f"task_profile.taxonomy_version: expected {TAXONOMY_VERSION}")
        if self.domain is not None and self.domain not in DOMAIN_VALUES:
            raise ProfileError(f"task_profile.domain: unknown domain: {self.domain}")
        confidence = self.domain_confidence
        if confidence is not None:
            if (
                isinstance(confidence, bool)
                or not isinstance(confidence, int | float)
                or not 0.0 <= confidence <= 1.0
            ):
                raise ProfileError("task_profile.domain_confidence: expected a number from 0 to 1")
            object.__setattr__(self, "domain_confidence", float(confidence))
        if self.domain is None and (confidence is not None or self.domain_reason is not None):
            raise ProfileError("task_profile.domain: required with domain confidence or reason")
        if self.domain_reason is not None:
            if self.domain_reason not in DOMAIN_REASON_VALUES:
                raise ProfileError(
                    f"task_profile.domain_reason: unknown reason: {self.domain_reason}"
                )
            if self.domain != "other":
                raise ProfileError("task_profile.domain_reason: expected domain other")


@dataclass(frozen=True)
class TaskProfileRecord:
    job_id: str
    profile: TaskProfile
    extractor_version: str
    brief_resolved: BriefResolved
    brief_count: int
    brief_sha256: str | None
    extractor_error: str | None = None
    extractor_latency_ms: int | None = None
    extractor_id: str = ""
    priority: int = 0

    def __post_init__(self) -> None:
        if not self.extractor_id:
            object.__setattr__(self, "extractor_id", self.profile.source)


@dataclass(frozen=True)
class Brief:
    text: str
    resolved: BriefResolved
    count: int
    sha256: str | None


def declared_profile(raw: Any, *, source: ProfileSource = "caller") -> TaskProfile:
    """Validate the public declaration shape and assign its trusted source and version."""
    if not isinstance(raw, dict):
        raise ProfileError("task_profile: expected an object")
    unknown = set(raw) - {"work", "skills", "scope", "domain", "domain_confidence"}
    if unknown:
        raise ProfileError(f"task_profile.{sorted(unknown)[0]}: unknown key")
    if source == "extractor":
        if raw.get("domain") is None:
            raise ProfileError("task_profile.domain: required")
        if raw.get("domain_confidence") is None:
            raise ProfileError("task_profile.domain_confidence: required")
    skills = raw.get("skills", [])
    if not isinstance(skills, list):
        raise ProfileError("task_profile.skills: expected a list of tags")
    return TaskProfile(
        work=raw.get("work"),
        skills=tuple(skills),
        scope=raw.get("scope"),
        source=source,
        taxonomy_version=TAXONOMY_VERSION,
        domain=raw.get("domain"),
        domain_source=source if raw.get("domain") is not None else None,
        domain_confidence=raw.get("domain_confidence"),
    )


def profile_json(record: TaskProfileRecord) -> dict[str, Any]:
    profile = record.profile
    return {
        "extractor_id": record.extractor_id,
        "work": profile.work,
        "skills": list(profile.skills),
        "scope": profile.scope,
        "domain": profile.domain,
        "domain_source": profile.domain_source,
        "domain_confidence": profile.domain_confidence,
        "domain_reason": profile.domain_reason,
        "source": profile.source,
        "taxonomy_version": profile.taxonomy_version,
        "extractor_version": record.extractor_version,
        "brief_resolved": record.brief_resolved,
        "brief_count": record.brief_count,
        "brief_sha256": record.brief_sha256,
        "extractor_error": record.extractor_error,
        "extractor_latency_ms": record.extractor_latency_ms,
    }


def caller_record(job_id: str, profile: TaskProfile, brief: Brief) -> TaskProfileRecord:
    return TaskProfileRecord(
        job_id=job_id,
        profile=profile,
        extractor_version=CALLER_VERSION,
        brief_resolved=brief.resolved,
        brief_count=brief.count,
        brief_sha256=brief.sha256,
    )


def select_profile(
    records: Iterable[TaskProfileRecord],
    *,
    domain_confidence_floor: float = DEFAULT_DOMAIN_CONFIDENCE_FLOOR,
) -> TaskProfileRecord | None:
    """Select a profile in stored priority order and resolve its domain from all answers."""
    rows = list(records)
    if not rows:
        return None
    selected = rows[0]
    caller = next(
        (
            record
            for record in rows
            if record.extractor_id == "caller" and record.profile.domain is not None
        ),
        None,
    )
    answers = [
        record
        for record in rows
        if record.profile.source == "extractor"
        and record.extractor_error is None
        and record.profile.domain is not None
    ]
    chosen = caller or (answers[0] if answers else None)
    if chosen is not None:
        profile = chosen.profile
        domain = profile.domain
        reason = None
        if caller is None:
            if any(record.profile.domain != domain for record in answers):
                domain = "other"
                reason = "disagreement"
            elif (
                profile.domain_confidence is None
                or profile.domain_confidence < domain_confidence_floor
            ):
                domain = "other"
                reason = "low_confidence"
        return replace(
            selected,
            profile=replace(
                selected.profile,
                domain=domain,
                domain_source=profile.domain_source or chosen.extractor_id,
                domain_confidence=profile.domain_confidence,
                domain_reason=reason,
            ),
        )
    missing = next(
        (record for record in rows if record.profile.domain_reason == "no_extractor"), None
    )
    if missing is not None:
        return replace(
            selected,
            profile=replace(
                selected.profile,
                domain="other",
                domain_source=missing.profile.domain_source or "rules",
                domain_confidence=None,
                domain_reason="no_extractor",
            ),
        )
    return selected


def _inside(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath((str(path), str(root))) == str(root)
    except (OSError, ValueError):
        return False


def _read_reference(reference: str, cwd: Path, repo_root: Path | None) -> str | None:
    candidate = Path(reference)
    roots = (cwd.resolve(),) if repo_root is None else (cwd.resolve(), repo_root.resolve())
    candidates = (
        (candidate,) if candidate.is_absolute() else tuple(root / candidate for root in roots)
    )
    for item in candidates:
        try:
            resolved = item.resolve(strict=True)
            if not resolved.is_file() or not any(_inside(resolved, root) for root in roots):
                continue
            return resolved.read_text(encoding="utf-8")
        except (OSError, RuntimeError, UnicodeError, ValueError):
            continue
    return None


def resolve_brief(
    prompt: str, cwd: Path, repo_root: Path | None, *, limit: int = BRIEF_LIMIT_CHARS
) -> Brief:
    """Read referenced local Markdown files without following a path outside the accepted roots."""
    references = list(dict.fromkeys(match.group(1) for match in _BRIEF_REFERENCE.finditer(prompt)))
    sections: list[str] = []
    complete = 0
    truncated = False
    used = 0
    for reference in references:
        text = _read_reference(reference, cwd, repo_root)
        if text is None:
            continue
        complete += 1
        section = f"## {reference}\n\n{text}"
        addition = section if not sections else f"\n\n{section}"
        remaining = limit - used
        if remaining <= 0:
            truncated = True
            break
        if len(addition) > remaining:
            addition = addition[:remaining]
            truncated = True
        sections.append(addition)
        used += len(addition)
        if truncated:
            break
    text = "".join(sections)
    if complete == 0:
        resolved: BriefResolved = "none"
    elif complete == len(references) and not truncated:
        resolved = "all"
    else:
        resolved = "partial"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest() if complete else None
    return Brief(text, resolved, len(references), digest)


def extract_profile(**kwargs: Any) -> Any:
    """Late import keeps the core profile model independent of classifier backends."""
    from agent_router.task_profile_extractor import extract_profile as extract

    return extract(**kwargs)
