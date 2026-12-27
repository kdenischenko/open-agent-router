"""Aggregates for shadow task profiles, keeping quality separate from technical failures."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from agent_router.config import Route, model_key
from agent_router.task_profile import DEFAULT_DOMAIN_CONFIDENCE_FLOOR


@dataclass(frozen=True)
class ProfileSample:
    work: str
    skills: tuple[str, ...]
    source: str
    route: str | None
    terminal: bool
    rating: str | None
    technical_failure: bool
    domain: str | None = None
    domain_source: str | None = None
    domain_confidence: float | None = None
    domain_reason: str | None = None


def model_family(route_id: str | None, routes: dict[str, Route]) -> str:
    if route_id is None:
        return "unrouted"
    route = routes.get(route_id)
    name = route.model or route.model_group if route is not None else route_id
    key = model_key(name).lower()
    if key.startswith(("claude", "sonnet", "opus", "haiku")):
        return "claude"
    if key.startswith(("kimi", "k2", "k3")):
        return "kimi"
    if key.startswith(("gpt", "codex")):
        return "gpt"
    if key.startswith("qwen"):
        return "qwen"
    if key.startswith("longcat"):
        return "longcat"
    if key.startswith("glm"):
        return "glm"
    if key.startswith("gemini"):
        return "gemini"
    return key.split("-", 1)[0].split(".", 1)[0] or "unknown"


def build(
    samples: Iterable[ProfileSample],
    routes: Iterable[Route],
    *,
    min_cell_jobs: int = 5,
    domain_confidence_floor: float = DEFAULT_DOMAIN_CONFIDENCE_FLOOR,
) -> dict[str, Any]:
    rows = list(samples)
    work = Counter(sample.work for sample in rows)
    source = Counter(sample.source for sample in rows)
    skills = Counter(skill for sample in rows for skill in sample.skills)
    domain = Counter(sample.domain for sample in rows if sample.domain is not None)
    other_reasons = Counter(
        sample.domain_reason
        for sample in rows
        if sample.domain == "other" and sample.domain_reason is not None
    )
    domain_total = sum(domain.values())
    route_map = {route.id: route for route in routes}
    grouped: dict[tuple[str, str], list[ProfileSample]] = {}
    for sample in rows:
        if sample.terminal:
            family = model_family(sample.route, route_map)
            grouped.setdefault((family, sample.work), []).append(sample)
    outcomes = []
    for (family, work_name), group in sorted(grouped.items()):
        technical = sum(sample.technical_failure for sample in group)
        quality = [sample for sample in group if not sample.technical_failure and sample.rating]
        good = sum(sample.rating == "good" for sample in quality)
        total = len(group)
        outcomes.append(
            {
                "model_family": family,
                "work": work_name,
                "n": total,
                "rated_n": len(quality),
                "good_ratings": good,
                "good_share": good / len(quality) if quality else None,
                "technical_failures": technical,
                "technical_failure_share": technical / total,
                "low_sample": total < min_cell_jobs,
            }
        )
    return {
        "profiles": len(rows),
        "work": dict(sorted(work.items())),
        "skills": dict(sorted(skills.items())),
        "source": dict(sorted(source.items())),
        "domain": dict(sorted(domain.items())),
        "domain_other": {
            "share": domain["other"] / domain_total if domain_total else None,
            "reasons": dict(sorted(other_reasons.items())),
        },
        "domain_confidence_floor": domain_confidence_floor,
        "min_cell_jobs": min_cell_jobs,
        "outcomes": outcomes,
    }


def compare(records):
    from collections import defaultdict
    from itertools import combinations
    from statistics import median

    extractors = defaultdict(list)
    by_job = defaultdict(dict)
    domain_by_job = defaultdict(dict)
    for record in records:
        name = record.extractor_id
        if name not in {"rules", "caller"}:
            extractors[name].append(record)
        if record.extractor_error is None:
            by_job[record.job_id][name] = record.profile
            if record.profile.source == "extractor" and record.profile.domain not in {
                None,
                "other",
            }:
                domain_by_job[record.job_id][name] = record.profile.domain
    pairs = defaultdict(list)
    domain_pairs = defaultdict(list)
    for profiles in by_job.values():
        for left, right in combinations(sorted(profiles), 2):
            a, b = profiles[left], profiles[right]
            union = set(a.skills) | set(b.skills)
            overlap = len(set(a.skills) & set(b.skills)) / len(union) if union else 1.0
            pairs[left, right].append((a.work == b.work, overlap))
    for domains in domain_by_job.values():
        for left, right in combinations(sorted(domains), 2):
            domain_pairs[left, right].append(domains[left] == domains[right])
    agreement = [
        {
            "left": left,
            "right": right,
            "n": len(values),
            "work_agreement": sum(x for x, _ in values) / len(values),
            "skills_jaccard": sum(y for _, y in values) / len(values),
            "domain_n": len(domain_pairs[left, right]),
            "domain_agreement": (
                sum(domain_pairs[left, right]) / len(domain_pairs[left, right])
                if domain_pairs[left, right]
                else None
            ),
        }
        for (left, right), values in sorted(pairs.items())
    ]
    stats = []
    for name, rows in sorted(extractors.items()):
        latency = [r.extractor_latency_ms for r in rows if r.extractor_latency_ms is not None]
        stats.append(
            {
                "extractor_id": name,
                "n": len(rows),
                "error_share": sum(r.extractor_error is not None for r in rows) / len(rows),
                "timeout_share": sum(r.extractor_error == "timeout" for r in rows) / len(rows),
                "median_latency_ms": median(latency) if latency else None,
            }
        )
    return {"agreement": agreement, "extractors": stats}
