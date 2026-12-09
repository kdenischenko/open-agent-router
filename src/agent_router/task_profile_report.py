"""Aggregates for shadow task profiles, keeping quality separate from technical failures."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from agent_router.config import Route, model_key


@dataclass(frozen=True)
class ProfileSample:
    work: str
    skills: tuple[str, ...]
    source: str
    route: str | None
    terminal: bool
    rating: str | None
    technical_failure: bool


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
    samples: Iterable[ProfileSample], routes: Iterable[Route], *, min_cell_jobs: int = 5
) -> dict[str, Any]:
    rows = list(samples)
    work = Counter(sample.work for sample in rows)
    source = Counter(sample.source for sample in rows)
    skills = Counter(skill for sample in rows for skill in sample.skills)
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
        "min_cell_jobs": min_cell_jobs,
        "outcomes": outcomes,
    }


def compare(records):
    from collections import defaultdict
    from itertools import combinations
    from statistics import median

    extractors = defaultdict(list)
    by_job = defaultdict(dict)
    for record in records:
        name = record.extractor_id
        if name not in {"rules", "caller"}:
            extractors[name].append(record)
        if record.extractor_error is None:
            by_job[record.job_id][name] = record.profile
    pairs = defaultdict(list)
    for profiles in by_job.values():
        for left, right in combinations(sorted(profiles), 2):
            a, b = profiles[left], profiles[right]
            union = set(a.skills) | set(b.skills)
            overlap = len(set(a.skills) & set(b.skills)) / len(union) if union else 1.0
            pairs[left, right].append((a.work == b.work, overlap))
    agreement = [
        {
            "left": left,
            "right": right,
            "n": len(values),
            "work_agreement": sum(x for x, _ in values) / len(values),
            "skills_jaccard": sum(y for _, y in values) / len(values),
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
