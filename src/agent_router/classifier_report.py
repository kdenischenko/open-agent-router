"""Classifier accuracy and latency report over stored votes."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Any

from agent_router.clock import to_utc
from agent_router.config import TIERS, Tier
from agent_router.jobs import KINDS, VoteRow
from agent_router.task_profile import SCOPE_VALUES, WORK_VALUES

# the cut of the vote input: the classifier receives a prompt of at most this many characters
# whole, a longer one as its first 3000 and last 1000 characters (classifier_backends._prompt)
LENGTH_CUT_CHARS = 4000
LENGTH_BUCKETS: tuple[str, ...] = ("short", "long")

# the groups of a classifier: each lists its buckets in the vocabulary order, then any other stored
# value, then a bucket for a job without a value. A missing value is never filled with another one
_GROUPS: dict[str, tuple[Sequence[str], tuple[str, ...]]] = {
    "true_tier": (TIERS, ()),
    "kind": (KINDS, ("no_kind",)),
    "prompt_length": (LENGTH_BUCKETS, ("unknown",)),
    "work": (WORK_VALUES, ("no_profile",)),
    "scope": (SCOPE_VALUES, ("no_profile", "no_scope")),
}


def _empty_matrix() -> dict[str, dict[str, int]]:
    return {truth: {vote: 0 for vote in TIERS} for truth in TIERS}


def _truth_of(row: VoteRow) -> tuple[Tier, bool] | None:
    """Ground-truth tier and a weak-label flag; None — the row does not count toward accuracy."""
    if row.rating_should_tier is not None:
        return row.rating_should_tier, False
    if row.tier_source == "caller" and row.rating_value == "good":
        return row.job_tier, False
    if row.tier_source == "caller" and row.rating_value is None:
        return row.job_tier, True
    return None


def _percentile(values: list[int], fraction: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


class _Tally:
    """Labelled votes against their labels: `under` and `over` count a vote below and above it."""

    def __init__(self) -> None:
        self.labeled = self.matched = self.under = self.over = 0
        self.matrix = _empty_matrix()

    def add(self, vote: Tier, truth: Tier) -> None:
        self.labeled += 1
        self.matched += int(vote == truth)
        self.under += int(TIERS.index(vote) < TIERS.index(truth))
        self.over += int(TIERS.index(vote) > TIERS.index(truth))
        self.matrix[truth][vote] += 1

    def counts(self) -> dict[str, Any]:
        labeled = self.labeled
        return {
            "labeled": labeled,
            "matched": self.matched,
            "accuracy": (self.matched / labeled) if labeled else None,
            "under": self.under,
            "under_rate": (self.under / labeled) if labeled else None,
            "over": self.over,
        }


def _labelled(rows: list[VoteRow]) -> Iterator[tuple[VoteRow, Tier, bool]]:
    """Votes with a tier, no error and a label: the row, its label tier and the weak-label flag."""
    for row in rows:
        if row.tier is None or row.error is not None:
            continue
        found = _truth_of(row)
        if found is not None:
            yield row, found[0], found[1]


def _group_stats(rows: list[VoteRow]) -> dict[str, Any]:
    errors = sum(1 for row in rows if row.error is not None)
    latencies = [row.latency_ms for row in rows if row.error is None]
    truth = _Tally()
    weak = _Tally()
    for row, label_tier, is_weak in _labelled(rows):
        (weak if is_weak else truth).add(row.tier, label_tier)
    votes = len(rows)
    return {
        "votes": votes,
        "errors": errors,
        "error_rate": (errors / votes) if votes else 0.0,
        "latency_p50_ms": _percentile(latencies, 0.5),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "truth": {**truth.counts(), "matrix": truth.matrix},
        "weak": {**weak.counts(), "matrix": weak.matrix},
    }


def _errors_by_cause(rows: list[VoteRow]) -> dict[str, int]:
    """Failed votes counted by their stored error, in alphabetical order."""
    causes = Counter(str(row.error) for row in rows if row.error is not None)
    return dict(sorted(causes.items()))


def _job_bucket(group: str, row: VoteRow) -> str:
    """The bucket of the job of a vote in a group other than `true_tier`."""
    if group == "kind":
        return row.job_kind or "no_kind"
    if group == "prompt_length":
        if row.prompt_chars is None:
            return "unknown"
        return "short" if row.prompt_chars <= LENGTH_CUT_CHARS else "long"
    if group == "work":
        return row.profile_work or "no_profile"
    if row.profile_work is None:
        return "no_profile"
    return row.profile_scope or "no_scope"


def _ordered_tallies(
    group: str, tallies: dict[str, tuple[_Tally, _Tally]]
) -> dict[str, tuple[_Tally, _Tally]]:
    values, missing = _GROUPS[group]
    known = (*values, *missing)
    others = sorted(name for name in tallies if name not in known)
    return {name: tallies[name] for name in (*values, *others, *missing)}


def _group_blocks(rows: list[VoteRow]) -> dict[str, dict[str, dict[str, Any]]]:
    """Each group with every bucket, also an empty one: its votes, then the labelled votes against
    confirmed tiers and against weak labels."""
    tallies: dict[str, dict[str, tuple[_Tally, _Tally]]] = {
        group: {name: (_Tally(), _Tally()) for name in (*values, *missing)}
        for group, (values, missing) in _GROUPS.items()
    }
    for row, label_tier, is_weak in _labelled(rows):
        for group in _GROUPS:
            name = label_tier if group == "true_tier" else _job_bucket(group, row)
            pair = tallies[group].setdefault(name, (_Tally(), _Tally()))
            pair[is_weak].add(row.tier, label_tier)
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for group in _GROUPS:
        # under true_tier a vote sits in a bucket exactly when that tier is its label
        votes = None if group == "true_tier" else Counter(_job_bucket(group, row) for row in rows)
        result[group] = {
            name: {
                "votes": truth.labeled + weak.labeled if votes is None else votes[name],
                "truth": truth.counts(),
                "weak": weak.counts(),
            }
            for name, (truth, weak) in _ordered_tallies(group, tallies[group]).items()
        }
    return result


def _classifier_groups(rows: list[VoteRow]) -> list[dict[str, Any]]:
    """Report groups by classifier and the live/offline flag (shared shape for all slices)."""
    groups: dict[tuple[str, bool], list[VoteRow]] = {}
    models: dict[tuple[str, bool], str] = {}
    for row in rows:
        key = (row.classifier_id, row.offline)
        groups.setdefault(key, []).append(row)
        models.setdefault(key, row.model)
    result: list[dict[str, Any]] = []
    for key in sorted(groups):
        classifier_id, offline = key
        result.append(
            {
                "classifier_id": classifier_id,
                "offline": offline,
                "model": models[key],
                **_group_stats(groups[key]),
                "errors_by_cause": _errors_by_cause(groups[key]),
                "groups": _group_blocks(groups[key]),
            }
        )
    return result


def _mode_since_parts(mode_since: str | None) -> tuple[str, str, datetime] | None:
    """Parse `"<mode>|<ISO timestamp>"`; an unparseable string yields None without raising."""
    if not mode_since:
        return None
    mode, separator, moment_text = mode_since.partition("|")
    if not separator or not mode:
        return None
    try:
        moment = datetime.fromisoformat(moment_text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None  # a naive timestamp cannot be compared with job created_at
    return mode, moment_text, moment


def report(
    rows: list[VoteRow], mode_since: str | None, *, compare_at: datetime | None = None
) -> dict[str, Any]:
    """Classifier report: live and offline separately, ground truth and weak labels apart.

    Every classifier group carries `errors_by_cause` and `groups`: the labelled votes by true tier,
    job kind, prompt length, and the `work` and `scope` of the task profile.

    With a `mode_since` string of the form `"<mode>|<ISO timestamp>"`, adds `split` — the
    same groups computed over jobs before and after the mode change.

    With `compare_at`, adds `comparison`: the same groups over the votes before and from that
    moment. It cuts by the time of the vote, like `--since`; the mode split cuts by the creation
    time of the job.
    """
    result: dict[str, Any] = {
        "mode_since": mode_since,
        "classifiers": _classifier_groups(rows),
    }
    parts = _mode_since_parts(mode_since)
    if parts is not None:
        mode, moment_text, moment = parts
        result["split"] = {
            "mode": mode,
            "since": moment_text,
            "before": _classifier_groups([row for row in rows if row.created_at < moment]),
            "after": _classifier_groups([row for row in rows if row.created_at >= moment]),
        }
    if compare_at is not None:
        boundary = to_utc(compare_at)
        result["comparison"] = {
            "at": boundary.isoformat(),
            "before": _classifier_groups([row for row in rows if row.at < boundary]),
            "after": _classifier_groups([row for row in rows if row.at >= boundary]),
        }
    return result
