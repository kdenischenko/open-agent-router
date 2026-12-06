"""Health checks built from data the gateway already records."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from agent_router.config_model import HealthSettings
from agent_router.jobs import VoteRow
from agent_router.jobstore import JobStore

HealthStatus = Literal["ok", "warn", "fail"]
_SEVERITY: dict[HealthStatus, int] = {"ok": 0, "warn": 1, "fail": 2}
# how far back to look for the last success of a check that is failing now
LAST_OK_LOOKBACK = timedelta(days=7)


@dataclass(frozen=True)
class HealthCheck:
    """Status of one subsystem with the reason a person can act on."""

    id: str
    status: HealthStatus
    reason: str
    since: datetime | None  # first failed vote in the window when status is not ok
    last_ok: datetime | None  # latest success among all rows given, not only the window
    details: dict[str, Any] = field(default_factory=dict)


def check_classifier(
    rows: Iterable[VoteRow],
    now: datetime,
    *,
    window: timedelta = timedelta(hours=24),
    min_votes: int = 5,
    warn_rate: float = 0.2,
) -> list[HealthCheck]:
    """Build one health check per classifier seen among live votes, sorted by id."""
    live_by_classifier: dict[str, list[VoteRow]] = {}
    for row in rows:
        if row.offline:
            continue
        live_by_classifier.setdefault(row.classifier_id, []).append(row)

    checks = []
    for classifier_id in sorted(live_by_classifier):
        live = live_by_classifier[classifier_id]
        window_rows = [row for row in live if now - window <= row.at <= now]
        failed = [row for row in window_rows if row.error is not None]
        kinds = _error_kinds(failed)
        votes, errors = len(window_rows), len(failed)
        last_ok_rows = [row for row in live if row.error is None]
        last_ok = max((row.at for row in last_ok_rows), default=None)
        model = max(live, key=lambda row: row.at).model
        details = {
            "model": model,
            "votes": votes,
            "errors": errors,
            "error_kinds": kinds,
        }
        span = _span(window)

        if votes < min_votes:
            status: HealthStatus = "ok"
            reason = f"{votes} votes in the last {span}, too few to judge"
        elif errors == votes:
            status = "fail"
            reason = f"all {votes} votes failed in the last {span}: {_kinds_text(kinds)}"
        else:
            failures = f"{errors} of {votes} votes failed in the last {span}: {_kinds_text(kinds)}"
            if errors == 0:
                status = "ok"
                reason = f"{votes} votes in the last {span}, none failed"
            elif errors / votes >= warn_rate:
                status = "warn"
                reason = failures
            else:
                status = "ok"
                reason = failures

        since = min((row.at for row in failed), default=None) if status != "ok" else None
        checks.append(
            HealthCheck(
                id=f"classifier:{classifier_id}",
                status=status,
                reason=reason,
                since=since,
                last_ok=last_ok,
                details=details,
            )
        )
    return checks


def overall(checks: Iterable[HealthCheck]) -> HealthStatus:
    """Return the worst status among the checks, "ok" when there are none."""
    result: HealthStatus = "ok"
    for check in checks:
        if _SEVERITY[check.status] > _SEVERITY[result]:
            result = check.status
    return result


def collect(
    jobs: JobStore | None, now: datetime, settings: HealthSettings | None = None
) -> list[HealthCheck]:
    """All checks the gateway can compute now; a gateway without tasks has none."""
    settings = settings or HealthSettings()
    if jobs is None:
        return []
    try:
        rows = jobs.votes_since(now - LAST_OK_LOOKBACK, offline=False)
    except NotImplementedError:  # a third-party job store may not keep votes
        return []
    return check_classifier(
        rows,
        now,
        window=timedelta(hours=settings.window_h),
        min_votes=settings.min_votes,
        warn_rate=settings.warn_rate,
    )


class HealthTracker:
    """Turns successive check results into change events, without threads or a clock.

    A check never seen before counts as ok: it is reported only when it is not ok, so the first
    update announces just the problems. Afterwards every check whose status differs from the
    last one seen is reported. A check that disappears is not reported and
    keeps its last status, so it is not announced again when it returns unchanged.
    """

    def __init__(self) -> None:
        self._last: dict[str, HealthStatus] = {}

    def update(self, checks: Iterable[HealthCheck]) -> list[dict[str, Any]]:
        events = []
        for check in checks:
            previous = self._last.get(check.id)
            self._last[check.id] = check.status
            if previous is None:
                # a check never seen before was fine as far as anyone knows
                if check.status == "ok":
                    continue
                previous = "ok"
            elif previous == check.status:
                continue
            events.append(
                {
                    "check": check.id,
                    "status": check.status,
                    "previous": previous,
                    "reason": check.reason,
                    "since": None if check.since is None else check.since.isoformat(),
                    "last_ok": None if check.last_ok is None else check.last_ok.isoformat(),
                }
            )
        return events


def check_json(check: HealthCheck) -> dict[str, Any]:
    return {
        "id": check.id,
        "status": check.status,
        "reason": check.reason,
        "since": None if check.since is None else check.since.isoformat(),
        "last_ok": None if check.last_ok is None else check.last_ok.isoformat(),
        "details": check.details,
    }


def health_json(checks: list[HealthCheck]) -> dict[str, Any]:
    return {"status": overall(checks), "checks": [check_json(check) for check in checks]}


def _error_kinds(failed: list[VoteRow]) -> dict[str, int]:
    """Count failures by error kind, sorted by count descending then name."""
    counts = Counter(str(row.error) for row in failed)
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def _kinds_text(kinds: dict[str, int]) -> str:
    return ", ".join(f"{kind} {count}" for kind, count in kinds.items())


def _span(window: timedelta) -> str:
    """Name the window in whole hours when it is a whole number of hours, else minutes."""
    seconds = window.total_seconds()
    if seconds % 3600 == 0:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 60)} min"
